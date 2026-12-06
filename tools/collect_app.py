#!/usr/bin/env python3
"""Local Web App for Bio-Band ESP32-S3 data collection, monitoring, and log management.

Runs a localhost-only web UI (default http://127.0.0.1:8090) that gives the user
one-click buttons instead of CLI commands:
  - Monitor live ESP32 flash usage, session state, mode, and sensor telemetry
    over EITHER WiFi HTTP OR USB Serial (or both together)
  - Pull/upload .bbin logs from ESP32 to PC over WiFi or USB with CRC32 + SHA-256 verification
  - Optionally convert .bbin logs into owner_data-ready 7-column CSV
  - Safely ACK + Delete flash logs and start the next recording session
  - Configure ESP32 WiFi using just SSID + Password (auto-reconnects & captures IP)

Zero PII is stored; WiFi passwords sent via #WIFI or /wifi_save are redacted from logs.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import deque
from datetime import date as date_cls, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pull_log as pl  # noqa: E402
import segment_trials as st_trials  # noqa: E402  (SOP trial list + mark checker)
import re as _re  # noqa: E402

_SUBJECT_RE = _re.compile(r"^[SP][0-9]{2}$")


def validate_subject(value: Any) -> str:
    """Subject code of the SOP run-sheet (S01..S99 / P01..P99); empty means 'not given'."""
    s = str(value or "").strip().upper()
    if s and not _SUBJECT_RE.match(s):
        raise ValueError("Mã người phải dạng S01..S99 (hoặc P01..P99).")
    return s

try:
    import serial  # type: ignore
    import serial.tools.list_ports  # type: ignore
    HAS_SERIAL = True
except ImportError:
    serial = None
    HAS_SERIAL = False

HTML_PATH = HERE / "collect_app.html"
DEFAULT_PORT = 8090
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
IP_LINE_RE = re.compile(r"\[NET\]\s+(?:STA\s+(?:IP|back|reconnected)|AP\s+IP)\s+(\d+\.\d+\.\d+\.\d+)")
_META_IO_LOCK = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _rel_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def _write_meta_locked(path: Path, payload: dict[str, Any]) -> None:
    with _META_IO_LOCK:
        pl.write_json_atomic(path, payload)


def valid_date(value: str | None) -> str:
    text = str(value or "").strip() or date_cls.today().isoformat()
    if not DATE_RE.match(text):
        raise ValueError("Ngày phải có dạng YYYY-MM-DD")
    date_cls.fromisoformat(text)
    return text


def list_serial_ports() -> list[dict[str, Any]]:
    """Return available serial ports with ESP32-S3 friendly hints."""
    if not HAS_SERIAL:
        return []
    ports: list[dict[str, Any]] = []
    for p in serial.tools.list_ports.comports():
        vid = getattr(p, "vid", None)
        pid = getattr(p, "pid", None)
        desc = getattr(p, "description", "") or ""
        hwid = getattr(p, "hwid", "") or ""
        is_espressif = (vid == 0x303A) or ("303A" in hwid.upper())
        is_usb_uart = any(k in desc.upper() for k in ("CH343", "CH340", "CP210", "USB", "ESP32", "JTAG"))
        ports.append({
            "device": p.device,
            "description": desc,
            "vid": f"{vid:04X}" if vid is not None else None,
            "pid": f"{pid:04X}" if pid is not None else None,
            "is_espressif": bool(is_espressif),
            "recommended": bool(is_espressif or is_usb_uart),
        })
    ports.sort(key=lambda item: (not item["is_espressif"], not item["recommended"], item["device"]))
    return ports


def redact_serial_line(line: str) -> str:
    """Never echo WiFi passwords or AP setup passwords into UI logs."""
    stripped = line.strip()
    if stripped.upper().startswith("#WIFIHEX,"):
        parts = stripped.split(",", 2)
        ssid_hex = parts[1] if len(parts) > 1 else ""
        try:
            ssid_txt = bytes.fromhex(ssid_hex).decode("utf-8", "replace")
        except ValueError:
            ssid_txt = "<hex>"
        return f"#WIFIHEX,{ssid_txt},<redacted>"
    if stripped.upper().startswith("#WIFI,"):
        parts = stripped.split(",", 2)
        ssid = parts[1] if len(parts) > 1 else ""
        return f"#WIFI,{ssid},<redacted>"
    if "password " in line and "BioBand-Setup" in line:
        return re.sub(r"password\s+\S+", "password <redacted>", line)
    return line


def _normalize_info_dict(info: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a /log/info or #LOGINFO JSON dictionary."""
    required = ("session_id", "state", "slots", "samples", "sha256")
    missing = [key for key in required if key not in info]
    if missing:
        raise pl.BoardError("Thiếu khóa thông tin log: " + ", ".join(missing))
    try:
        info["session_id"] = pl.valid_session_id(info["session_id"])
        info["slots"] = int(info["slots"])
        info["samples"] = int(info["samples"])
    except (TypeError, ValueError) as exc:
        raise pl.BoardError(f"Thông tin log sai định dạng: {exc}") from exc
    if info["slots"] < 0 or info["samples"] < 0:
        raise pl.BoardError("Thông tin log có slots/samples âm")
    digest = str(info.get("sha256") or "")
    if digest and not pl.SHA256_RE.match(digest):
        raise pl.BoardError("sha256 không phải 64 ký tự hex")
    info["sha256"] = digest.lower()
    info["modes"] = info.get("modes") if isinstance(info.get("modes"), list) else []
    info["impacts"] = info.get("impacts") if isinstance(info.get("impacts"), list) else []
    info["state"] = str(info.get("state") or "unknown").lower()
    return info


class SerialManager:
    """Thread-safe USB Serial connection manager with protocol RPC and reboot auto-reconnect."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rpc_lock = threading.RLock()
        self._ser: Any = None
        self._port: str = ""
        self._baud: int = 115200
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lines: deque[dict[str, str]] = deque(maxlen=300)
        self._discovered_ip: str = ""
        self._last_error: str = ""
        self._rx_count: int = 0
        self._reconnect_until: float = 0.0
        self._reconnecting: bool = False
        self._proto_queue: queue.Queue[str] | None = None
        self._suppress_protocol_logs: bool = False
        self._wifi_status_msg: str = ""

    def status(self) -> dict[str, Any]:
        with self._lock:
            connected = self._ser is not None and bool(getattr(self._ser, "is_open", False))
            return {
                "has_pyserial": HAS_SERIAL,
                "connected": connected,
                "reconnecting": self._reconnecting,
                "port": self._port if (connected or self._reconnecting) else "",
                "baud": self._baud,
                "discovered_ip": self._discovered_ip,
                "wifi_status": self._wifi_status_msg,
                "last_error": self._last_error,
                "rx_count": self._rx_count,
                "lines": list(self._lines)[-80:],
            }

    def expect_reboot_reconnect(self, seconds: float = 25.0, message: str = "") -> None:
        with self._lock:
            if seconds <= 0:
                self._reconnect_until = 0.0
                self._reconnecting = False
            else:
                self._reconnect_until = time.monotonic() + max(5.0, seconds)
                self._discovered_ip = ""
            if message:
                self._wifi_status_msg = message

    def connect(self, port: str, baud: int = 115200) -> dict[str, Any]:
        if not HAS_SERIAL:
            raise RuntimeError("Thiếu pyserial trong môi trường Python.")
        port_clean = str(port or "").strip()
        if not port_clean:
            raise ValueError("Chưa chọn cổng COM.")
        self.disconnect()
        try:
            ser = serial.Serial(port_clean, baudrate=int(baud), timeout=0.25, write_timeout=1.0)
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            raise RuntimeError(f"Không mở được {port_clean}: {exc}") from exc

        with self._lock:
            self._ser = ser
            self._port = port_clean
            self._baud = int(baud)
            self._last_error = ""
            self._reconnecting = False
            self._reconnect_until = 0.0
            self._stop.clear()
            self._append_line_locked(f"[PC] Đã kết nối USB {port_clean} @ {baud}")
            self._thread = threading.Thread(target=self._reader_loop, daemon=True)
            self._thread.start()
        return self.status()

    def disconnect(self) -> dict[str, Any]:
        self._stop.set()
        thread: threading.Thread | None = None
        with self._lock:
            thread = self._thread
            self._thread = None
            self._reconnect_until = 0.0
            self._reconnecting = False
            ser = self._ser
            self._ser = None
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
                self._append_line_locked(f"[PC] Đã ngắt kết nối {self._port}")
            self._port = ""
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        return self.status()

    def send_command(self, command: str, log_echo: bool = True) -> dict[str, Any]:
        cmd = str(command or "").strip()
        if not cmd or "\n" in cmd or "\r" in cmd:
            raise ValueError("Lệnh Serial không hợp lệ.")
        with self._rpc_lock:
            with self._lock:
                if self._ser is None or not getattr(self._ser, "is_open", False):
                    raise RuntimeError("Chưa kết nối cổng USB Serial.")
                try:
                    self._ser.write((cmd + "\n").encode("utf-8"))
                    self._ser.flush()
                    if log_echo:
                        self._append_line_locked(f">>> {redact_serial_line(cmd)}")
                except Exception as exc:
                    self._last_error = str(exc)
                    raise RuntimeError(f"Gửi lệnh thất bại: {exc}") from exc
        return {"ok": True, "sent": redact_serial_line(cmd)}

    def clear_lines(self) -> None:
        with self._lock:
            self._lines.clear()

    def _run_rpc(self, command: str, on_line: Callable[[str], bool], timeout: float = 3.0,
                 suppress_console: bool = True) -> None:
        """Send a command and route incoming serial lines to `on_line` until it returns True."""
        with self._rpc_lock:
            q: queue.Queue[str] = queue.Queue()
            with self._lock:
                self._proto_queue = q
                self._suppress_protocol_logs = suppress_console
            try:
                self.send_command(command, log_echo=not suppress_console)
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    rem = max(0.05, deadline - time.monotonic())
                    try:
                        line = q.get(timeout=min(0.25, rem))
                    except queue.Empty:
                        continue
                    if on_line(line):
                        return
                raise pl.BoardError(f"Hết thời gian chờ phản hồi USB cho lệnh {command.split(',')[0]}")
            finally:
                with self._lock:
                    self._proto_queue = None
                    self._suppress_protocol_logs = False

    def usb_get_log_info(self, timeout: float = 2.5) -> dict[str, Any]:
        """Query #LOGINFO over USB Serial and parse the JSON payload."""
        result: dict[str, Any] = {}

        def _handle(line: str) -> bool:
            if line.startswith("LOGINFO "):
                raw = line[8:].strip()
                payload = json.loads(raw)
                if "error" in payload:
                    raise pl.BoardError(f"USB #LOGINFO: {payload['error']}")
                result["data"] = payload
                return True
            return False

        self._run_rpc("#LOGINFO", _handle, timeout=timeout, suppress_console=True)
        payload = result["data"]
        # Separate telemetry fields vs normalized log_info
        telemetry = {
            "mode": payload.get("mode", "--"),
            "mode_code": payload.get("mode_code"),
            "acc": payload.get("acc"),
            "chip_c": payload.get("chip_c"),
            "wifi": payload.get("wifi"),
            "ip": payload.get("ip"),
        }
        info = _normalize_info_dict(dict(payload))
        return {"info": info, "telemetry": telemetry}

    def usb_read_blocks(self, from_seq: int, count: int, timeout: float = 8.0) -> list[bytes]:
        """Read `count` (1..32) 628-byte slots over USB Serial (#LOGREAD,<from>,<n>)."""
        blocks_by_seq: dict[int, bytes] = {}
        err_msg: list[str] = []

        def _handle(line: str) -> bool:
            if line.startswith("LOGBLK "):
                parts = line.split(" ", 2)
                if len(parts) == 3:
                    seq = int(parts[1])
                    raw = base64.b64decode(parts[2].encode("ascii"))
                    if len(raw) != pl.BLOCK_SIZE:
                        raise pl.BlockError(f"USB LOGBLK seq={seq} dài {len(raw)} B != {pl.BLOCK_SIZE} B")
                    blocks_by_seq[seq] = raw
                return False
            if line.startswith("LOGREAD_ERR "):
                err_msg.append(line[12:].strip())
                return True
            if line.startswith("LOGREAD_END "):
                return True
            return False

        self._run_rpc(f"#LOGREAD,{int(from_seq)},{int(count)}", _handle, timeout=timeout, suppress_console=True)
        if err_msg:
            raise pl.BoardError(f"USB #LOGREAD lỗi: {err_msg[0]}")
        out: list[bytes] = []
        seq = int(from_seq)
        while seq in blocks_by_seq:
            out.append(blocks_by_seq[seq])
            seq += 1
        return out

    def usb_ack(self, session_id: str, slots: int, sha256: str, timeout: float = 3.0) -> dict[str, Any]:
        res: list[str] = []

        def _handle(line: str) -> bool:
            if line.startswith("LOGACK "):
                res.append(line[7:].strip())
                return True
            return False

        self._run_rpc(f"#LOGACK,{session_id},{int(slots)},{sha256}", _handle, timeout=timeout, suppress_console=False)
        if not res or not res[0].startswith("OK"):
            raise pl.BoardError(f"USB #LOGACK thất bại: {res[0] if res else 'timeout'}")
        return {"ok": True, "acked": True, "via": "usb"}

    def usb_delete(self, session_id: str, sha256: str, timeout: float = 4.0) -> dict[str, Any]:
        res: list[str] = []

        def _handle(line: str) -> bool:
            if line.startswith("LOGDEL "):
                res.append(line[7:].strip())
                return True
            return False

        self._run_rpc(f"#LOGDEL,{session_id},{sha256}", _handle, timeout=timeout, suppress_console=False)
        if not res or not res[0].startswith("OK"):
            raise pl.BoardError(f"USB #LOGDEL thất bại: {res[0] if res else 'timeout'}")
        return {"ok": True, "deleted": True, "via": "usb"}

    def usb_set_record_mode(self, mode_code: int, timeout: float = 1.5) -> dict[str, Any]:
        reply: list[str] = []
        err: list[str] = []

        def _handle(line: str) -> bool:
            if line.startswith("MODE "):
                reply.append(line[5:].strip())
                return True
            if line.startswith("MODE_ERR "):
                err.append(line[9:].strip())
                return True
            return False

        self._run_rpc(f"#MODE,{int(mode_code)}", _handle, timeout=timeout, suppress_console=False)
        if err:
            code = err[0]
            if code == "need_upload":
                raise pl.BoardError("Phiên trước chưa Upload lên máy tính (need_upload).")
            if code == "need_delete":
                raise pl.BoardError("Phiên trước chưa Xóa khỏi ESP32 (need_delete).")
            if code == "replay_active":
                raise pl.BoardError("ESP32 đang chạy chế độ Replay.")
            raise pl.BoardError(f"ESP32 từ chối đổi mode ({code}).")
        return {"ok": True, "via": "usb", "mode_code": int(mode_code), "reply": reply[0] if reply else ""}

    def usb_configure_wifi_hex(self, ssid: str, password: str, timeout: float = 2.5) -> dict[str, Any]:
        reply: list[str] = []
        err: list[str] = []

        def _handle(line: str) -> bool:
            if line.startswith("WIFI "):
                rest = line[5:].strip()
                if rest == "OK":
                    reply.append(rest)
                else:
                    err.append(rest)
                return True
            return False

        ssid_hex = ssid.encode("utf-8").hex()
        pass_hex = password.encode("utf-8").hex()
        self.expect_reboot_reconnect(25.0, f"Đang kết nối ESP32 vào WiFi '{ssid}'...")
        try:
            self._run_rpc(f"#WIFIHEX,{ssid_hex},{pass_hex}", _handle, timeout=timeout, suppress_console=False)
        except Exception:
            self.expect_reboot_reconnect(0.0)
            raise
        if err:
            self.expect_reboot_reconnect(0.0)
            raise ValueError(f"ESP32 từ chối cấu hình WiFi: {err[0]}")
        return {"ok": True, "via": "usb"}

    def _append_line_locked(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        clean = redact_serial_line(text)
        self._lines.append({"ts": ts, "text": clean})
        m = IP_LINE_RE.search(clean)
        if m:
            self._discovered_ip = m.group(1)
            self._wifi_status_msg = f"ESP32 đã vào mạng: {self._discovered_ip}"
        elif "[NET] STA failed" in clean:
            self._wifi_status_msg = "ESP32 không vào được WiFi (kiểm tra tên/mật khẩu hoặc băng tần 2.4 GHz)"

    def _reader_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                ser = self._ser
                port = self._port
                baud = self._baud
                reconnect_until = self._reconnect_until
            if ser is None:
                if time.monotonic() < reconnect_until and port and HAS_SERIAL:
                    with self._lock:
                        self._reconnecting = True
                    try:
                        new_ser = serial.Serial(port, baudrate=baud, timeout=0.25, write_timeout=1.0)
                        with self._lock:
                            self._ser = new_ser
                            self._reconnecting = False
                            self._last_error = ""
                            self._append_line_locked(f"[PC] Đã tự nối lại USB {port} sau khởi động lại")
                    except Exception:
                        time.sleep(0.5)
                        continue
                else:
                    with self._lock:
                        self._reconnecting = False
                    break
            try:
                raw = ser.readline()
            except Exception as exc:
                with self._lock:
                    try:
                        ser.close()
                    except Exception:
                        pass
                    self._ser = None
                    if time.monotonic() < self._reconnect_until:
                        self._reconnecting = True
                        self._append_line_locked("[PC] ESP32 đang khởi động lại, chờ cổng USB nối lại...")
                        continue
                    self._last_error = f"Mất kết nối USB: {exc}"
                    self._append_line_locked(f"[PC] {self._last_error}")
                    self._port = ""
                break
            if not raw:
                continue
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not text:
                continue
            with self._lock:
                self._rx_count += 1
                q = self._proto_queue
                suppress = self._suppress_protocol_logs and text.startswith(
                    ("LOGINFO ", "LOGBLK ", "LOGREAD_END ", "LOGREAD_ERR ", "LOGACK ", "LOGDEL ")
                )
                if not suppress:
                    self._append_line_locked(text)
            if q is not None:
                q.put(text)


def fetch_board_snapshot(host: str, conn_mode: str, serial_mgr: SerialManager,
                         pull_running: bool = False, timeout: float = 2.0) -> dict[str, Any]:
    """Read live status over WiFi HTTP, USB Serial, or both depending on `conn_mode`."""
    host_clean = str(host or "").strip()
    ser_st = serial_mgr.status()
    usb_connected = bool(ser_st.get("connected"))

    # 1. Try WiFi HTTP if mode allows and host is provided
    if conn_mode in ("both", "wifi") and host_clean:
        try:
            base = pl.normalize_base(host_clean, 80)
        except pl.BoardError as exc:
            return {"reachable": False, "transport": None, "error": str(exc)}

        data_json: dict[str, Any] | None = None
        log_info: dict[str, Any] | None = None
        errors: list[str] = []
        try:
            data_json = pl.get_json(base, "/data", timeout=timeout, retries=0)
        except pl.BoardError as exc:
            errors.append(f"/data: {exc}")
        try:
            log_info = pl.get_info(base, timeout=timeout, retries=0)
        except pl.BoardError as exc:
            errors.append(f"/log/info: {exc}")

        if data_json is not None or log_info is not None:
            return {
                "reachable": True,
                "transport": "wifi",
                "base_url": base,
                "data": data_json,
                "log_info": log_info,
                "error": "",
                "warning": "; ".join(errors) if errors else "",
            }
        # In "both" mode, fall through to USB if WiFi is unreachable
        if conn_mode == "wifi":
            return {
                "reachable": False,
                "transport": None,
                "base_url": base,
                "error": "; ".join(errors) or "Không kết nối được ESP32 qua WiFi.",
            }

    # 2. Try USB Serial (#LOGINFO) if connected and not currently pulling blocks
    if conn_mode in ("both", "usb") and usb_connected:
        if pull_running:
            return {
                "reachable": True,
                "transport": "usb",
                "base_url": f"USB:{ser_st['port']}",
                "data": None,
                "log_info": None,
                "warning": "Đang tải dữ liệu qua USB...",
            }
        try:
            res = serial_mgr.usb_get_log_info(timeout=2.0)
            return {
                "reachable": True,
                "transport": "usb",
                "base_url": f"USB:{ser_st['port']}",
                "data": res["telemetry"],
                "log_info": res["info"],
                "error": "",
            }
        except Exception as exc:
            return {
                "reachable": False,
                "transport": None,
                "error": f"USB ({ser_st['port']}): {exc} (Lưu ý: cần nạp firmware 2.5-rec mới để đọc #LOGINFO qua USB)",
            }

    if conn_mode == "usb":
        return {"reachable": False, "transport": None, "error": "Chưa kết nối dây USB Serial."}
    return {"reachable": False, "transport": None, "error": "Chưa nhập IP ESP32 hoặc kết nối USB."}


def session_out_dir(date_str: str) -> Path:
    return pl.RAW_ROOT / valid_date(date_str) / "raw"


def has_verified_local_copy(date_str: str, session_id: str, board_sha: str) -> Path | None:
    """Return path to local .bbin if a verified matching copy already exists on PC."""
    if not session_id or not board_sha:
        return None
    raw_dir = session_out_dir(date_str)
    candidates = [raw_dir / f"{session_id}.json"]
    if pl.RAW_ROOT.exists():
        for p in pl.RAW_ROOT.glob(f"*/raw/{session_id}.json"):
            if p not in candidates:
                candidates.append(p)
    for meta_path in candidates:
        with _META_IO_LOCK:
            meta = pl.read_json(meta_path)
        if not meta:
            continue
        if (meta.get("verified") is True
                and str(meta.get("sha256") or "").lower() == board_sha.lower()
                and meta_path.with_suffix(".bbin").is_file()):
            return meta_path.with_suffix(".bbin")
    return None


def list_local_sessions(date_str: str) -> list[dict[str, Any]]:
    """List downloaded .bbin logs and imported CSVs for a collection date."""
    raw_dir = session_out_dir(date_str)
    imported_dir = raw_dir.parent / "imported"
    if not raw_dir.exists():
        return []
    items: list[dict[str, Any]] = []
    for bbin in sorted(raw_dir.glob("*.bbin"), key=lambda p: p.stat().st_mtime, reverse=True):
        sid = bbin.stem
        with _META_IO_LOCK:
            meta = pl.read_json(bbin.with_suffix(".json")) or {}
        csv_in_imported = imported_dir / f"{sid}.csv"
        csv_in_raw = raw_dir / f"{sid}.csv"
        csv_path = csv_in_imported if csv_in_imported.exists() else (csv_in_raw if csv_in_raw.exists() else None)
        stat = bbin.stat()
        items.append({
            "session_id": sid,
            "file": bbin.name,
            "path": _rel_path(bbin),
            "bytes": stat.st_size,
            "slots": meta.get("slots"),
            "samples": meta.get("samples"),
            "subject": str(meta.get("subject") or ""),
            "verified": bool(meta.get("verified")),
            "complete": bool(meta.get("complete")),
            "acked": bool((meta.get("ack") or {}).get("sent")),
            "modes": (meta.get("board") or {}).get("modes") or [],
            "updated_at": meta.get("updated_at") or "",
            "csv_path": _rel_path(csv_path) if csv_path else None,
        })
    return items


def run_import_bbin(bbin_path: Path, out_dir: Path, run_label: str = "run_slow",
                    adl_label: str = "adl", allow_gap: bool = False) -> dict[str, Any]:
    """Run tools/import_log.py on a verified .bbin file and return output summary."""
    cmd = [
        sys.executable,
        str(HERE / "import_log.py"),
        str(bbin_path),
        "--out", str(out_dir),
        "--run-label", run_label,
        "--adl-label", adl_label,
    ]
    if allow_gap:
        cmd.append("--allow-gap")
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or f"import_log exit {proc.returncode}").strip()
        raise RuntimeError(msg)
    csv_path = out_dir / f"{bbin_path.stem}.csv"
    return {
        "ok": True,
        "csv_path": _rel_path(csv_path) if csv_path.exists() else str(csv_path),
        "output": proc.stdout.strip(),
    }


def _resolve_transport(transport: str, host: str, serial_mgr: SerialManager) -> str:
    """Resolve 'auto'|'wifi'|'usb'|'both' into concrete 'wifi' or 'usb'."""
    t = str(transport or "auto").lower()
    if t == "usb":
        if not serial_mgr.status()["connected"]:
            raise ValueError("Chưa kết nối dây USB Serial.")
        return "usb"
    if t == "wifi":
        if not host:
            raise ValueError("Chưa nhập địa chỉ IP WiFi của ESP32.")
        return "wifi"
    # 'auto' or 'both': prefer WiFi if host is given & reachable, else USB
    if host:
        try:
            base = pl.normalize_base(host, 80)
            pl.get_info(base, timeout=1.5, retries=0)
            return "wifi"
        except Exception:
            if serial_mgr.status()["connected"]:
                return "usb"
            raise
    if serial_mgr.status()["connected"]:
        return "usb"
    raise ValueError("Hãy kết nối WiFi (nhập IP) hoặc cắm dây USB (chọn cổng COM).")


class PullJobManager:
    """Runs block-by-block log pulls over WiFi OR USB Serial with live progress."""

    def __init__(self, serial_mgr: SerialManager) -> None:
        self._serial_mgr = serial_mgr
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "transport": "",
            "session_id": "",
            "done_slots": 0,
            "total_slots": 0,
            "samples": 0,
            "bytes": 0,
            "percent": 0.0,
            "verified": False,
            "acked": False,
            "file": "",
            "csv_path": "",
            "error": "",
            "message": "",
            "started_at": "",
            "finished_at": "",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start_pull(self, host: str, date_str: str, transport: str = "auto",
                   ack: bool = True, auto_import: bool = True,
                   allow_partial: bool = False, force: bool = False,
                   batch_n: int = 32, run_label: str = "run_slow",
                   adl_label: str = "adl", subject: str = "") -> dict[str, Any]:
        with self._lock:
            if self._state["running"]:
                raise RuntimeError("Đang có tiến trình tải dữ liệu chạy, vui lòng đợi xong.")
            chosen = _resolve_transport(transport, host, self._serial_mgr)
            base = pl.normalize_base(host, 80) if chosen == "wifi" else ""
            valid_d = valid_date(date_str)
            self._state = {
                "running": True,
                "phase": "connecting",
                "transport": chosen,
                "session_id": "",
                "done_slots": 0,
                "total_slots": 0,
                "samples": 0,
                "bytes": 0,
                "percent": 0.0,
                "verified": False,
                "acked": False,
                "file": "",
                "csv_path": "",
                "trial_check": None,
                "error": "",
                "message": f"Đang đọc thông tin phiên từ ESP32 qua {'WiFi' if chosen == 'wifi' else 'Dây USB'}...",
                "started_at": now_iso(),
                "finished_at": "",
            }
        t = threading.Thread(
            target=self._run_pull,
            args=(chosen, base, valid_d, ack, auto_import, allow_partial, force, batch_n, run_label, adl_label,
                  validate_subject(subject)),
            daemon=True,
        )
        t.start()
        return self.status()

    def _update(self, **kwargs: Any) -> None:
        with self._lock:
            self._state.update(kwargs)

    def _run_pull(self, chosen: str, base: str, date_str: str, ack: bool, auto_import: bool,
                  allow_partial: bool, force: bool, batch_n: int,
                  run_label: str, adl_label: str, subject: str = "") -> None:
        def fetch_info() -> dict[str, Any]:
            if chosen == "wifi":
                return pl.get_info(base, timeout=5.0, retries=2)
            return self._serial_mgr.usb_get_log_info(timeout=3.0)["info"]

        def fetch_blocks(from_seq: int, want: int) -> list[bytes]:
            if chosen == "wifi":
                body = pl._request(base + f"/log/block?from={from_seq}&n={want}", timeout=5.0, retries=2)
                if not body:
                    return []
                if len(body) % pl.BLOCK_SIZE or len(body) > want * pl.BLOCK_SIZE:
                    raise RuntimeError(f"ESP32 trả kích thước block không hợp lệ ({len(body)} B).")
                return [body[off:off + pl.BLOCK_SIZE] for off in range(0, len(body), pl.BLOCK_SIZE)]
            return self._serial_mgr.usb_read_blocks(from_seq, min(want, 16), timeout=10.0)

        def send_ack(sid: str, slots: int, sha: str) -> dict[str, Any]:
            if chosen == "wifi":
                return pl.post_json(base, "/log/ack", {
                    "session_id": sid, "slots": slots, "sha256": sha,
                }, timeout=5.0, retries=2)
            return self._serial_mgr.usb_ack(sid, slots, sha, timeout=4.0)

        try:
            info = fetch_info()
            sid = info["session_id"]
            total_slots = max(0, int(info.get("slots") or 0))
            state_str = str(info.get("state") or "").lower()
            if total_slots == 0 or state_str == "deleted":
                raise RuntimeError("ESP32 hiện không có dữ liệu log nào để tải.")
            if pl.is_active(info) and not allow_partial:
                raise RuntimeError(
                    "Phiên trên ESP32 vẫn đang ghi (state=open). Hãy bấm 'Dừng & Đóng phiên' trước khi tải."
                )

            out_dir = session_out_dir(date_str)
            bbin, state_path = pl.resolve_outputs(str(out_dir), sid)
            bbin.parent.mkdir(parents=True, exist_ok=True)

            args_ns = argparse.Namespace(from_seq=None, force=force)
            try:
                first_seq, next_seq, samples, started_at, mode = pl._prepare(args_ns, info, bbin, state_path)
            except SystemExit:
                first_seq, next_seq, samples, started_at, mode = 0, 0, 0, now_iso(), "wb"

            hasher = hashlib.sha256()
            if mode == "ab":
                pl.hash_file_into(bbin, hasher)
            elif bbin.exists():
                bbin.unlink()

            ack_result: dict[str, Any] = {"sent": False}
            self._update(
                phase="downloading",
                session_id=sid,
                done_slots=next_seq,
                total_slots=total_slots,
                samples=samples,
                bytes=next_seq * pl.BLOCK_SIZE,
                percent=round((next_seq * 100.0 / total_slots) if total_slots else 0.0, 1),
                file=_rel_path(bbin),
                message=f"Đang tải {sid} qua {'WiFi' if chosen == 'wifi' else 'USB'} ({next_seq}/{total_slots} slot)...",
            )

            with bbin.open(mode) as out_fh:
                out_fh.seek(0, 2)
                while next_seq < total_slots:
                    want = max(1, min(int(batch_n if chosen == "wifi" else 16), total_slots - next_seq))
                    raw_blocks = fetch_blocks(next_seq, want)
                    if not raw_blocks:
                        break
                    parsed: list[tuple[bytes, pl.Block]] = []
                    expected = next_seq
                    for raw in raw_blocks:
                        block = pl.unpack_block(raw, expected_seq=expected)
                        parsed.append((raw, block))
                        expected += 1
                    for raw, block in parsed:
                        out_fh.write(raw)
                        hasher.update(raw)
                        samples += block.n_samples
                        next_seq = block.seq + 1
                    out_fh.flush()
                    _write_meta_locked(state_path, pl.metadata_payload(
                        info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
                        started_at, complete=False, verified=False, ack=ack_result,
                    ))
                    self._update(
                        done_slots=next_seq,
                        samples=samples,
                        bytes=next_seq * pl.BLOCK_SIZE,
                        percent=round(min(100.0, next_seq * 100.0 / total_slots), 1),
                        message=f"Đang tải {sid}: {next_seq}/{total_slots} slot ({samples:,} mẫu)...",
                    )
                    if len(parsed) < want:
                        break

            self._update(phase="verifying", message="Đang kiểm tra CRC32 và SHA-256 toàn file...")
            info = fetch_info()
            if info["session_id"] != sid:
                raise RuntimeError(f"Session trên ESP32 đã đổi giữa lúc tải ({sid} -> {info['session_id']}).")

            final_scan = pl.scan_bbin(bbin)
            digest = final_scan.sha256
            samples = final_scan.samples
            next_seq = final_scan.next_seq
            board_slots = int(info.get("slots") or 0)
            board_sha = str(info.get("sha256") or "")
            complete = (final_scan.first_seq == 0 and not pl.is_active(info)
                        and next_seq >= board_slots
                        and (not info.get("samples") or samples == int(info["samples"])))
            verified = bool(complete and board_sha and digest == board_sha)

            if complete and board_sha and not verified:
                _write_meta_locked(state_path, pl.metadata_payload(
                    info, bbin, final_scan.first_seq, next_seq, samples, digest,
                    started_at, complete=True, verified=False, ack=ack_result,
                    session_u32=final_scan.session_u32,
                ))
                raise RuntimeError(f"SHA-256 không khớp! Máy={digest[:12]}... ESP={board_sha[:12]}...")

            if not complete and not allow_partial:
                raise RuntimeError(f"Log chưa đủ ({next_seq}/{board_slots} slot, state={info.get('state')}).")

            meta = pl.metadata_payload(
                info, bbin, final_scan.first_seq, next_seq, samples, digest,
                started_at, complete=complete, verified=verified, ack=ack_result,
                session_u32=final_scan.session_u32,
            )
            if subject:
                meta["subject"] = subject
            _write_meta_locked(state_path, meta)

            acked = False
            if ack and verified:
                self._update(phase="acking", message="Đang gửi xác nhận ACK tới ESP32...")
                reply = send_ack(sid, board_slots, board_sha)
                acked = True
                meta["ack"] = {"sent": True, "reply": reply, "at": now_iso()}
                _write_meta_locked(state_path, meta)

            csv_rel = ""
            trial_msg = ""
            if auto_import and verified:
                self._update(phase="importing", message="Đang chuyển .bbin sang file CSV...")
                imported_dir = out_dir.parent / "imported"
                try:
                    imp = run_import_bbin(bbin, imported_dir, run_label=run_label, adl_label=adl_label)
                    csv_rel = imp.get("csv_path", "")
                    marks_file = imported_dir / f"{bbin.stem}.marks.jsonl"
                    # Only sessions that carry SOP-style marks are checked (a plain WALK/RUN recording has none).
                    sop_marks = [m for m in st_trials.load_marks(marks_file)
                                 if str(m.get("label", "")).strip() not in st_trials.IGNORED] if marks_file.is_file() else []
                    if sop_marks:
                        try:
                            tcheck = st_trials.check_file(marks_file)
                            trial_msg = " Mark: " + st_trials.one_line(tcheck)
                            self._update(trial_check=tcheck["summary"])
                        except Exception as exc:  # a malformed marks file must not hide the download
                            trial_msg = f" Mark: không kiểm được ({exc})"
                except Exception as exc:
                    self._update(
                        running=False,
                        phase="done_with_warning",
                        done_slots=next_seq,
                        total_slots=board_slots,
                        samples=samples,
                        bytes=bbin.stat().st_size,
                        percent=100.0,
                        verified=verified,
                        acked=acked,
                        file=_rel_path(bbin),
                        message=f"Đã tải & xác minh {sid}.bbin, nhưng chưa xuất CSV: {exc}",
                        finished_at=now_iso(),
                    )
                    return

            self._update(
                running=False,
                phase="done",
                done_slots=next_seq,
                total_slots=board_slots or next_seq,
                samples=samples,
                bytes=bbin.stat().st_size,
                percent=100.0,
                verified=verified,
                acked=acked,
                file=_rel_path(bbin),
                csv_path=csv_rel,
                message=f"Hoàn tất qua {'WiFi' if chosen == 'wifi' else 'USB'}! Đã tải {samples:,} mẫu ({next_seq} slot)." + (
                    f" Đã xuất CSV: {csv_rel}" if csv_rel else ""
                ) + trial_msg + (f" Mã người: {subject}." if subject else ""),
                finished_at=now_iso(),
            )
        except Exception as exc:
            self._update(
                running=False,
                phase="error",
                error=str(exc),
                message=f"Lỗi: {exc}",
                finished_at=now_iso(),
            )


def set_record_mode(mode_code: int, transport: str, host: str, serial_mgr: SerialManager) -> dict[str, Any]:
    """Switch record mode (0=IDLE/close, 1=WALK, 2=RUN, 3=FALL, 4=ADL) over WiFi or USB."""
    code = int(mode_code)
    if not 0 <= code <= 4:
        raise ValueError("mode_code phải từ 0..4")
    chosen = _resolve_transport(transport, host, serial_mgr)
    if chosen == "wifi":
        base = pl.normalize_base(host, 80)
        raw = pl._request(base + f"/log/mode?val={code}", timeout=3.0, retries=0,
                          method="POST", data=b"", headers={"X-Bioband": "1"})
        try:
            reply = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            reply = {"ok": True}
        return {"ok": True, "via": "wifi", "reply": reply}
    return serial_mgr.usb_set_record_mode(code, timeout=1.5)


def wipe_and_optionally_restart(
    host: str,
    date_str: str,
    serial_mgr: SerialManager,
    transport: str = "auto",
    skip_verify_local: bool = False,
    auto_close: bool = True,
    next_mode: int | None = None,
) -> dict[str, Any]:
    """Safely ACK + Delete the flash session over WiFi OR USB and optionally start a new mode."""
    date_clean = valid_date(date_str)
    if next_mode is not None and not (0 <= int(next_mode) <= 4):
        raise ValueError("next_mode phải nằm từ 0..4")
    chosen = _resolve_transport(transport, host, serial_mgr)
    base = pl.normalize_base(host, 80) if chosen == "wifi" else ""

    def get_info() -> dict[str, Any]:
        if chosen == "wifi":
            return pl.get_info(base, timeout=3.0, retries=1)
        return serial_mgr.usb_get_log_info(timeout=2.5)["info"]

    def close_session() -> None:
        if chosen == "wifi":
            pl._request(base + "/log/mode?val=0", timeout=3.0, retries=0,
                        method="POST", data=b"", headers={"X-Bioband": "1"})
        else:
            serial_mgr.usb_set_record_mode(0, timeout=1.5)

    info = get_info()
    state_str = str(info.get("state") or "").lower()

    if pl.is_active(info):
        if not skip_verify_local:
            raise RuntimeError(
                "Phiên vẫn đang ghi (state=open) nên chưa thể có bản sao đầy đủ trên máy tính. "
                "Hãy bấm 'Dừng & Đóng phiên' và 'Upload từ ESP lên máy tính' trước, hoặc bật 'Xóa nhanh' nếu muốn bỏ dữ liệu."
            )
        if not auto_close:
            raise RuntimeError("Phiên vẫn đang ghi (state=open). Hãy bấm 'Dừng & Đóng phiên' trước.")
        close_session()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            time.sleep(0.35)
            info = get_info()
            state_str = str(info.get("state") or "").lower()
            if not pl.is_active(info):
                break
        if pl.is_active(info):
            raise RuntimeError("Hết thời gian chờ ESP32 đóng phiên & chốt SHA-256.")

    if state_str == "deleted" or int(info.get("slots") or 0) == 0:
        started_mode = None
        if next_mode is not None and 1 <= int(next_mode) <= 4:
            set_record_mode(int(next_mode), chosen, host, serial_mgr)
            if chosen == "wifi":
                t_wait = time.monotonic() + 1.5
                while time.monotonic() < t_wait:
                    if pl.is_active(get_info()):
                        break
                    time.sleep(0.1)
            started_mode = int(next_mode)
        return {
            "ok": True,
            "via": chosen,
            "already_empty": True,
            "started_mode": started_mode,
            "message": "Bộ nhớ ESP32 đã trống sẵn (4.161 slot)." + (
                f" Đã bắt đầu mode #{started_mode}." if started_mode else ""
            ),
        }

    sid = info["session_id"]
    slots = int(info.get("slots") or 0)
    sha = str(info.get("sha256") or "")
    if not sha:
        raise RuntimeError("Board chưa có SHA-256 cho phiên hiện tại; chưa thể ACK/Xóa.")

    if not skip_verify_local:
        local_file = has_verified_local_copy(date_clean, sid, sha)
        if local_file is None:
            raise RuntimeError(
                f"Chưa thấy bản sao đã verify của phiên {sid} trên máy tính. "
                "Hãy bấm 'Upload từ ESP lên máy tính' trước, hoặc bật 'Xóa nhanh' nếu muốn bỏ dữ liệu."
            )

    if not info.get("acked"):
        if chosen == "wifi":
            pl.post_json(base, "/log/ack", {"session_id": sid, "slots": slots, "sha256": sha}, timeout=4.0, retries=1)
        else:
            serial_mgr.usb_ack(sid, slots, sha, timeout=3.0)

    if chosen == "wifi":
        pl.post_json(base, "/log/delete", {"session_id": sid, "sha256": sha}, timeout=4.0, retries=1)
    else:
        serial_mgr.usb_delete(sid, sha, timeout=4.0)

    started_mode = None
    if next_mode is not None and 1 <= int(next_mode) <= 4:
        set_record_mode(int(next_mode), chosen, host, serial_mgr)
        if chosen == "wifi":
            t_wait = time.monotonic() + 1.5
            while time.monotonic() < t_wait:
                if pl.is_active(get_info()):
                    break
                time.sleep(0.1)
        started_mode = int(next_mode)

    return {
        "ok": True,
        "via": chosen,
        "deleted_session": sid,
        "started_mode": started_mode,
        "message": f"Đã xóa sạch phiên {sid} qua {'WiFi' if chosen == 'wifi' else 'USB'}." + (
            f" Đã bắt đầu ngay phiên mới (mode {started_mode})."
            if started_mode
            else " Chưa tự bắt đầu lại — chờ bạn bấm 'Bắt đầu thu lại'."
        ),
    }


def validate_wifi_credentials(ssid: str, password: str) -> tuple[str, str]:
    """Validate WiFi SSID (1..32 UTF-8 bytes) and WPA2 pass (empty, 8..63 printable ASCII, or 64 hex)."""
    if ssid is None:
        raise ValueError("Chưa nhập Tên WiFi (SSID).")
    ssid_str = str(ssid)
    pwd_str = str(password or "")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ssid_str):
        raise ValueError("Tên WiFi chứa ký tự điều khiển không hợp lệ.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in pwd_str):
        raise ValueError("Mật khẩu WiFi chứa ký tự điều khiển không hợp lệ.")
    ssid_bytes = ssid_str.encode("utf-8")
    if not (1 <= len(ssid_bytes) <= 32):
        raise ValueError(f"Tên WiFi (SSID) phải dài 1..32 byte UTF-8 (hiện tại: {len(ssid_bytes)} byte).")
    if pwd_str != "":
        is_raw_psk = bool(HEX64_RE.match(pwd_str))
        is_ascii_pass = (
            8 <= len(pwd_str) <= 63
            and all(0x20 <= ord(ch) <= 0x7E for ch in pwd_str)
        )
        if not (is_raw_psk or is_ascii_pass):
            raise ValueError(
                "Mật khẩu WiFi phải bỏ trống (mạng mở) hoặc dài 8..63 ký tự ASCII không dấu (hoặc 64 ký tự hex)."
            )
    return ssid_str, pwd_str


def configure_wifi_credentials(ssid: str, password: str, host: str,
                               serial_mgr: SerialManager, via: str = "auto") -> dict[str, Any]:
    """Send SSID + password to ESP32 over USB (#WIFIHEX) or HTTP (/wifi_save); ESP32 saves & connects."""
    ssid_valid, pwd_valid = validate_wifi_credentials(ssid, password)

    use_usb = (via == "usb") or (via == "auto" and serial_mgr.status()["connected"])
    if use_usb:
        serial_mgr.usb_configure_wifi_hex(ssid_valid, pwd_valid, timeout=2.5)
        return {
            "ok": True,
            "via": "usb",
            "message": f"Đã gửi WiFi '{ssid_valid}' qua USB. ESP32 đang khởi động lại và tự lấy IP...",
        }

    if not host:
        raise ValueError("Chưa kết nối USB và chưa nhập IP ESP32 (vd: 192.168.4.1).")
    base = pl.normalize_base(host, 80)
    form = urllib.parse.urlencode({"ssid": ssid_valid, "pass": pwd_valid}).encode("utf-8")
    pl._request(base + "/wifi_save", timeout=4.0, retries=0, method="POST", data=form,
                headers={"X-Bioband": "1", "Content-Type": "application/x-www-form-urlencoded"})
    return {
        "ok": True,
        "via": "wifi",
        "message": f"Đã lưu WiFi '{ssid_valid}'. ESP32 đang khởi động lại để kết nối vào mạng mới.",
    }


def make_handler(serial_mgr: SerialManager, pull_mgr: PullJobManager):
    class AppHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 1_048_576:
                raise ValueError("Payload quá lớn")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("JSON body phải là object")
            return data

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                if not HTML_PATH.is_file():
                    self.send_error(404, "collect_app.html not found")
                    return
                body = HTML_PATH.read_bytes()
                ctype = mimetypes.guess_type(str(HTML_PATH))[0] or "text/html; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", f"{ctype}; charset=utf-8" if "charset" not in ctype else ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/ports":
                self._send_json(200, {"has_pyserial": HAS_SERIAL, "ports": list_serial_ports()})
                return

            if path == "/api/sop/protocol":
                self._send_json(200, {
                    "trials": [{"code": c, "text": t, "kind": st_trials.kind_of(c)} for c, t in st_trials.TRIALS],
                    "expected_marks": st_trials.EXPECTED_MARKS,
                })
                return

            if path == "/api/state":
                host = (qs.get("host") or [""])[0].strip()
                conn_mode = (qs.get("conn_mode") or ["both"])[0].strip().lower()
                date_raw = (qs.get("date") or [""])[0].strip()
                try:
                    date_str = valid_date(date_raw)
                except ValueError:
                    date_str = date_cls.today().isoformat()
                serial_st = serial_mgr.status()
                effective_host = host or serial_st.get("discovered_ip") or ""
                pull_st = pull_mgr.status()
                board = fetch_board_snapshot(
                    effective_host, conn_mode, serial_mgr,
                    pull_running=bool(pull_st.get("running")), timeout=1.5,
                )
                self._send_json(200, {
                    "ts": now_iso(),
                    "date": date_str,
                    "host": effective_host,
                    "board": board,
                    "serial": serial_st,
                    "pull": pull_st,
                    "local_files": list_local_sessions(date_str),
                })
                return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()

                if path == "/api/serial/connect":
                    st = serial_mgr.connect(body.get("port", ""), int(body.get("baud") or 115200))
                    self._send_json(200, st)
                    return

                if path == "/api/serial/disconnect":
                    self._send_json(200, serial_mgr.disconnect())
                    return

                if path == "/api/serial/clear":
                    serial_mgr.clear_lines()
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/serial/cmd":
                    res = serial_mgr.send_command(body.get("command", ""))
                    self._send_json(200, res)
                    return

                if path == "/api/wifi/connect":
                    res = configure_wifi_credentials(
                        ssid=body.get("ssid", ""),
                        password=body.get("password", ""),
                        host=str(body.get("host") or "").strip(),
                        serial_mgr=serial_mgr,
                        via=str(body.get("via") or "auto"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/board/mode":
                    res = set_record_mode(
                        mode_code=int(body.get("mode")),
                        transport=str(body.get("via") or "auto"),
                        host=str(body.get("host") or "").strip(),
                        serial_mgr=serial_mgr,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/board/mark":
                    label = str(body.get("label") or "").strip()
                    if not label:
                        raise ValueError("Chưa nhập nhãn MARK.")
                    via = str(body.get("via") or "auto").lower()
                    host = str(body.get("host") or "").strip()
                    chosen = _resolve_transport(via, host, serial_mgr)
                    if chosen == "usb":
                        self._send_json(200, serial_mgr.send_command(f"#MARK {label}"))
                        return
                    base = pl.normalize_base(host, 80)
                    q = urllib.parse.urlencode({"label": label})
                    raw = pl._request(base + "/mark?" + q, timeout=3.0, retries=0,
                                      method="POST", data=b"", headers={"X-Bioband": "1"})
                    self._send_json(200, {"ok": True, "via": "wifi", "reply": raw.decode("utf-8", "replace")})
                    return

                if path == "/api/pull":
                    st = pull_mgr.start_pull(
                        host=str(body.get("host") or "").strip(),
                        date_str=valid_date(body.get("date")),
                        transport=str(body.get("transport") or "auto"),
                        ack=bool(body.get("ack", True)),
                        auto_import=bool(body.get("auto_import", True)),
                        allow_partial=bool(body.get("allow_partial", False)),
                        force=bool(body.get("force", False)),
                        run_label=str(body.get("run_label") or "run_slow"),
                        adl_label=str(body.get("adl_label") or "adl"),
                        subject=validate_subject(body.get("subject")),
                    )
                    self._send_json(200, st)
                    return

                if path == "/api/wipe":
                    next_mode = body.get("next_mode")
                    nm = int(next_mode) if next_mode not in (None, "", 0, "0") else None
                    res = wipe_and_optionally_restart(
                        host=str(body.get("host") or "").strip(),
                        date_str=valid_date(body.get("date")),
                        serial_mgr=serial_mgr,
                        transport=str(body.get("transport") or "auto"),
                        skip_verify_local=bool(body.get("skip_verify_local", False)),
                        auto_close=bool(body.get("auto_close", True)),
                        next_mode=nm,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/import":
                    rel_path = str(body.get("path") or "").strip()
                    if not rel_path:
                        raise ValueError("Thiếu đường dẫn file .bbin.")
                    raw_target = Path(rel_path)
                    target = (raw_target if raw_target.is_absolute() else (ROOT / raw_target)).resolve()
                    if not target.is_relative_to(pl.RAW_ROOT.resolve()) or not target.is_file():
                        raise ValueError("File .bbin không hợp lệ hoặc không nằm trong dataset/owner.")
                    out_dir = target.parent.parent / "imported"
                    res = run_import_bbin(
                        target,
                        out_dir,
                        run_label=str(body.get("run_label") or "run_slow"),
                        adl_label=str(body.get("adl_label") or "adl"),
                    )
                    self._send_json(200, res)
                    return

                self._send_json(404, {"error": "not_found"})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})

    return AppHandler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Bio-Band Data Collection Web Studio")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="Localhost port (default 8090)")
    ap.add_argument("--no-browser", action="store_true", help="Do not open web browser automatically")
    args = ap.parse_args(argv)

    serial_mgr = SerialManager()
    pull_mgr = PullJobManager(serial_mgr)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(serial_mgr, pull_mgr))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Bio-Band Thu Dữ Liệu đang chạy tại: {url}")
    print("Nhấn Ctrl+C để tắt.")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nĐang đóng kết nối...")
    finally:
        serial_mgr.disconnect()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
