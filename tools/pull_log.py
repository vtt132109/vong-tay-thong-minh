#!/usr/bin/env python3
"""Pull a Bio-Band on-board log over HTTP, verify it, and keep resume metadata.

The board is expected to expose four endpoints (firmware side is not part of this
repository change):

    GET  /log/info
         {"session_id": "...", "state": "ready", "slots": 3600, "samples": 180000,
          "sha256": "<sha256 of the complete .bbin>", "free": 123456,
          "modes": ["WALK", "FALL"], "impacts": [...]}
    GET  /log/block?from=<seq>&n=<1..256>
         binary, n * 628 bytes (see the block layout below)
    POST /log/ack    {"session_id": ..., "slots": ..., "sha256": ...}
    POST /log/delete {"session_id": ..., "sha256": ...}

Block layout (628 bytes, little-endian), exactly include/local_log_format.h.
One hour at 50 Hz is 3600 DATA + ~60 CHECKPOINT + ~20 event + 1 FOOTER slots
(the codec plans 3681 slots = 2.31 MB; the 4161-slot partition has ~8 min spare).

    offset  size  field
    0       4     magic b"BBLG"
    4       4     session_id (u32), copied into every slot
    8       4     seq (u32), 0-based slot number; every slot increments it
    12      4     t_ms (u32), millis since session start
    16      1     version (1)
    17      1     type: 1 DATA, 2 MODE, 3 IMPACT, 4 CHECKPOINT, 5 FOOTER
    18      1     mode: 0 IDLE, 1 WALK, 2 RUN, 3 FALL, 4 ADL
    19      1     flags: bit0 gap, bit1 partial, bit2 impact, bit3 FIFO, bit4 clock
    20      2     n_samples (u16), 1..50 for DATA, 0 for other types
    22      2     payload_len (u16), <= 600 (n_samples * 12 for DATA)
    24      4     CRC32 over bytes [0:24] + [28:628]
    28      600   payload: 50 samples x 6 int16, order ax, ay, az, gx, gy, gz

Raw payload conversion:
    acc_m_s2   = raw * 0.00980665        # mg, 1 LSB = 0.001 g
    gyro_rad_s = raw * 0.00174532925     # 0.1 deg/s, 1 LSB = 100 mdps

``sha256`` in /log/info is the SHA-256 of the complete ``.bbin`` byte stream
(concatenated slots, including their 28-byte headers).  The pull is only
considered verified when the local file hash, slot count and sample count match.

Examples:
    python tools/pull_log.py --host 192.168.1.50 --out dataset/owner/2027-01-04/raw
    python tools/pull_log.py --host 192.168.1.50 --out dataset/owner/2027-01-04/raw --ack
    python tools/pull_log.py --host 192.168.1.50 --out ... --from 120 --n 8 --dry-run

Exit codes: 0 ok, 2 usage/network, 3 verification failure, 4 incomplete log,
5 ACK failure.  This tool never opens a serial port and never flashes the board.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import date as date_cls, datetime, timezone
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[1]
RAW_ROOT = ROOT / "dataset" / "owner"
FS = 50
SAMPLE_PERIOD_MS = 1000.0 / FS
BLOCK_SIZE = 628
HEADER_SIZE = 28
PAYLOAD_SIZE = 600
SAMPLES_PER_BLOCK = 50
SAMPLE_BYTES = 12
MAGIC = b"BBLG"              # mirrors include/local_log_format.h
VERSION = 1
TYPE_DATA = 1
TYPE_MODE = 2
TYPE_IMPACT = 3
TYPE_CHECKPOINT = 4
TYPE_FOOTER = 5
TYPE_MARK = 6
TYPE_NAMES = {1: "DATA", 2: "MODE", 3: "IMPACT", 4: "CHECKPOINT", 5: "FOOTER", 6: "MARK"}
FLAG_GAP = 1 << 0
FLAG_PARTIAL = 1 << 1
FLAG_IMPACT = 1 << 2
FLAG_FIFO_OVERRUN = 1 << 3
FLAG_CLOCK_UNSYNCED = 1 << 4
MG_TO_MPS2 = 0.00980665
GYRO_LSB_TO_RAD_S = 0.0017453292519943296  # 1 LSB = 0.1 deg/s

MODE_NAMES = {0: "IDLE", 1: "WALK", 2: "RUN", 3: "FALL", 4: "ADL"}
MODE_IDS = {name: value for value, name in MODE_NAMES.items()}
ALLOWED_MODE_NAMES = frozenset(name for name in MODE_NAMES.values() if name != "IDLE")
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# <magic 4s, session_id u32, seq u32, t_ms u32, version u8, type u8,
#  mode u8, flags u8, n_samples u16, payload_len u16, crc32 u32>
HEADER_STRUCT = struct.Struct("<4sIIIBBBBHHI")


class BlockError(ValueError):
    """A block is truncated, has a bad header, or fails its CRC32."""


class BoardError(RuntimeError):
    """The HTTP exchange with the board failed."""


@dataclass
class Block:
    session_id: int
    seq: int
    t_ms: int
    slot_type: int
    mode_id: int
    flags: int
    n_samples: int
    payload_len: int
    raw_samples: tuple[tuple[int, int, int, int, int, int], ...]
    payload: bytes
    crc32: int

    @property
    def mode_name(self) -> str:
        return MODE_NAMES.get(self.mode_id, f"UNKNOWN_{self.mode_id}")

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.slot_type, f"UNKNOWN_{self.slot_type}")

    @property
    def is_data(self) -> bool:
        return self.slot_type == TYPE_DATA

    @property
    def is_partial(self) -> bool:
        return bool(self.flags & FLAG_PARTIAL)

    @property
    def is_last(self) -> bool:
        return self.slot_type == TYPE_FOOTER


@dataclass
class ScanResult:
    first_seq: int
    next_seq: int
    blocks: int
    samples: int
    bytes: int
    sha256: str
    trailing_bytes: int
    session_u32: int | None = None


def die(msg: str, code: int = 2) -> "NoReturn":
    print("error: " + msg, file=sys.stderr)
    raise SystemExit(code)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def valid_session_id(value: str) -> str:
    if value is None or isinstance(value, bool):
        raise ValueError("session_id phải khớp [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    sid = str(value).strip()
    if not SID_RE.match(sid):
        raise ValueError("session_id phải khớp [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    return sid


def _u32(name: str, value) -> int:
    number = int(value)
    if not 0 <= number <= 0xFFFFFFFF:
        raise ValueError(f"{name} ngoài u32: {value}")
    return number


def _u8(name: str, value) -> int:
    number = int(value)
    if not 0 <= number <= 0xFF:
        raise ValueError(f"{name} ngoài u8: {value}")
    return number


def _u16(name: str, value) -> int:
    number = int(value)
    if not 0 <= number <= 0xFFFF:
        raise ValueError(f"{name} ngoài u16: {value}")
    return number


def pack_block(seq: int, raw_samples=None, t_ms: int = 0, mode_id: int = 0,
               flags: int = 0, slot_type: int = TYPE_DATA, session_id: int = 0,
               payload: bytes = b"") -> bytes:
    """Build one canonical 628-byte slot (include/local_log_format.h).

    DATA slots pass ``raw_samples`` (1..50 rows of 6 int16 in mg / 0.1 dps).
    MODE/IMPACT/CHECKPOINT/FOOTER slots pass ``payload`` bytes instead and have
    n_samples = 0.  CRC32 covers bytes 0..23 + 28..627.
    """
    sq = _u32("seq", seq)
    t = _u32("t_ms", t_ms)
    sid = _u32("session_id", session_id)
    st = int(slot_type)
    if st not in TYPE_NAMES:
        raise ValueError(f"slot_type lạ: {slot_type}")
    md = int(mode_id)
    if md not in MODE_NAMES:
        raise ValueError(f"mode_id lạ: {mode_id}")
    fl = _u8("flags", flags)

    if st == TYPE_DATA:
        if payload:
            raise ValueError("DATA slot nhận samples, không nhận payload")
        samples = list(raw_samples or [])
        if not 1 <= len(samples) <= SAMPLES_PER_BLOCK:
            raise ValueError(f"cần 1..{SAMPLES_PER_BLOCK} mẫu, nhận {len(samples)}")
        body = bytearray(len(samples) * SAMPLE_BYTES)
        for i, sample in enumerate(samples):
            if len(sample) != 6:
                raise ValueError("mỗi mẫu phải có 6 giá trị")
            for axis, value in enumerate(sample):
                iv = int(round(float(value)))
                if not -32768 <= iv <= 32767:
                    raise ValueError(f"giá trị int16 ngoài dải: {value}")
                struct.pack_into("<h", body, i * SAMPLE_BYTES + axis * 2, iv)
        n_samples = len(samples)
        if n_samples < SAMPLES_PER_BLOCK:
            fl |= FLAG_PARTIAL
    else:
        if raw_samples:
            raise ValueError("slot sự kiện không nhận samples")
        body = bytes(payload)
        if len(body) > PAYLOAD_SIZE:
            raise ValueError(f"payload {len(body)} B > {PAYLOAD_SIZE} B")
        n_samples = 0
    payload_len = len(body)
    padded = bytes(body) + bytes(PAYLOAD_SIZE - payload_len)
    header = HEADER_STRUCT.pack(
        MAGIC, sid, sq, t, VERSION, st, md, fl, n_samples, payload_len, 0,
    )
    crc = zlib.crc32(header[:24] + padded) & 0xFFFFFFFF
    header = HEADER_STRUCT.pack(
        MAGIC, sid, sq, t, VERSION, st, md, fl, n_samples, payload_len, crc,
    )
    block = header + padded
    assert len(block) == BLOCK_SIZE
    return block


def unpack_block(data: bytes, expected_seq: int | None = None) -> Block:
    """Validate one canonical 628-byte slot (header, sizes, CRC32)."""
    if len(data) != BLOCK_SIZE:
        raise BlockError(f"block dài {len(data)} B, cần {BLOCK_SIZE} B")
    (magic, session_id, seq, t_ms, version, slot_type, mode_id, flags,
     n_samples, payload_len, crc) = HEADER_STRUCT.unpack(data[:HEADER_SIZE])
    if magic != MAGIC:
        raise BlockError(f"magic {magic!r} != {MAGIC!r}")
    if version != VERSION:
        raise BlockError(f"version {version} != {VERSION}")
    if slot_type not in TYPE_NAMES:
        raise BlockError(f"slot_type {slot_type} lạ")
    if mode_id not in MODE_NAMES:
        raise BlockError(f"mode {mode_id} lạ")
    if payload_len > PAYLOAD_SIZE:
        raise BlockError(f"payload_len {payload_len} > {PAYLOAD_SIZE}")
    if n_samples > SAMPLES_PER_BLOCK:
        raise BlockError(f"n_samples {n_samples} > {SAMPLES_PER_BLOCK}")
    if slot_type == TYPE_DATA:
        if n_samples == 0 or payload_len != n_samples * SAMPLE_BYTES:
            raise BlockError(
                f"DATA seq {seq}: n_samples={n_samples} payload_len={payload_len} "
                f"(cần {n_samples * SAMPLE_BYTES})")
    elif n_samples != 0:
        raise BlockError(f"slot không phải DATA có n_samples={n_samples}")
    if expected_seq is not None and seq != expected_seq:
        raise BlockError(f"seq {seq} != {expected_seq}")
    calc = zlib.crc32(data[:24] + data[HEADER_SIZE:]) & 0xFFFFFFFF
    if calc != crc:
        raise BlockError(f"CRC32 sai ở seq {seq}: {crc:08x} != {calc:08x}")
    if slot_type == TYPE_DATA:
        values = struct.unpack("<300h", data[HEADER_SIZE:])
        raw = tuple(tuple(values[i * 6:(i + 1) * 6]) for i in range(n_samples))
    else:
        raw = ()
    return Block(session_id, seq, t_ms, slot_type, mode_id, flags, n_samples,
                 payload_len, raw, data[HEADER_SIZE:HEADER_SIZE + payload_len], crc)


def decode_raw_sample(raw) -> tuple[float, float, float, float, float, float]:
    """Canonical raw int16 -> (ax, ay, az) m/s^2, (gx, gy, gz) rad/s.

    accel: mg (1 LSB = 0.001 g), gyro: 0.1 deg/s (1 LSB = 100 mdps).
    """
    ax, ay, az, gx, gy, gz = (float(v) for v in raw)
    return (ax * MG_TO_MPS2, ay * MG_TO_MPS2, az * MG_TO_MPS2,
            gx * GYRO_LSB_TO_RAD_S, gy * GYRO_LSB_TO_RAD_S, gz * GYRO_LSB_TO_RAD_S)


def read_bbin(path: Path, expected_first_seq: int | None = None) -> list[Block]:
    """Read and fully validate a .bbin, requiring contiguous seq numbers."""
    data = Path(path).read_bytes()
    if not data:
        raise BlockError("file .bbin rỗng")
    if len(data) % BLOCK_SIZE:
        raise BlockError(f"{path}: {len(data)} B không phải bội số của {BLOCK_SIZE}")
    blocks: list[Block] = []
    first = expected_first_seq
    session_u32 = None
    for offset in range(0, len(data), BLOCK_SIZE):
        block = unpack_block(data[offset:offset + BLOCK_SIZE])
        if first is None:
            first = block.seq
        expected = first + len(blocks)
        if block.seq != expected:
            raise BlockError(f"{path}: seq {block.seq} != {expected}")
        if session_u32 is None:
            session_u32 = block.session_id
        elif block.session_id != session_u32:
            raise BlockError(
                f"{path}: session_id {block.session_id} != {session_u32} trong cùng file")
        blocks.append(block)
    return blocks


def scan_bbin(path: Path, allow_trailing: bool = False,
              expected_first_seq: int | None = None) -> ScanResult:
    """Validate every complete block and return counts plus the file SHA-256.

    With ``allow_trailing`` a partial last block (crash during a write) is
    reported in ``trailing_bytes`` instead of raising; the caller may truncate.
    """
    path = Path(path)
    size = path.stat().st_size
    if size == 0:
        return ScanResult(expected_first_seq or 0, expected_first_seq or 0, 0, 0, 0,
                          sha256_bytes(b""), 0)
    h = hashlib.sha256()
    count = 0
    samples = 0
    first = expected_first_seq
    session_u32 = None
    with path.open("rb") as fh:
        while True:
            data = fh.read(BLOCK_SIZE)
            if not data:
                break
            if len(data) < BLOCK_SIZE:
                if allow_trailing:
                    break
                raise BlockError(f"{path}: block cuối bị cắt ({len(data)} B)")
            block = unpack_block(data)
            if first is None:
                first = block.seq
            expected = first + count
            if block.seq != expected:
                raise BlockError(f"{path}: seq {block.seq} != {expected}")
            if session_u32 is None:
                session_u32 = block.session_id
            elif block.session_id != session_u32:
                raise BlockError(
                    f"{path}: session_id {block.session_id} != {session_u32} trong cùng file")
            h.update(data)
            count += 1
            if block.slot_type == TYPE_DATA:
                samples += block.n_samples
    valid = count * BLOCK_SIZE
    return ScanResult(first or 0, (first or 0) + count, count, samples, valid,
                      h.hexdigest(), size - valid, session_u32)


# --------------------------------------------------------------------------- HTTP
def normalize_base(host: str, port: int = 80) -> str:
    text = str(host or "").strip().rstrip("/")
    if not text:
        raise BoardError("thiếu --host")
    if not text.startswith(("http://", "https://")):
        text = "http://" + text
    parts = urllib.parse.urlsplit(text)
    if not parts.hostname:
        raise BoardError(f"host không hợp lệ: {host}")
    netloc = parts.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    use_port = parts.port if parts.port is not None else port
    if use_port:
        netloc = f"{netloc}:{use_port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def _request(url: str, timeout: float, retries: int, method: str = "GET",
             data: bytes | None = None, headers: dict | None = None) -> bytes:
    last = None
    for attempt in range(max(0, int(retries)) + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()[:400].decode("utf-8", "replace")
            last = BoardError(f"HTTP {exc.code} {url}: {body}")
            if exc.code < 500 and exc.code != 429:
                raise last from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = BoardError(f"không kết nối được {url}: {exc}")
        if attempt < retries:
            time.sleep(0.4 * (attempt + 1))
    assert last is not None
    raise last


def get_json(base: str, path: str, timeout: float, retries: int) -> dict:
    raw = _request(base + path, timeout, retries)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BoardError(f"{path} không trả JSON hợp lệ: {exc}") from exc
    if not isinstance(payload, dict):
        raise BoardError(f"{path} phải trả JSON object")
    return payload


def post_json(base: str, path: str, payload: dict, timeout: float, retries: int) -> dict:
    raw = _request(
        base + path, timeout, retries, method="POST",
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Bioband": "1"},
    )
    try:
        reply = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BoardError(f"{path} không trả JSON hợp lệ: {exc}") from exc
    return reply if isinstance(reply, dict) else {"ok": True}


def get_info(base: str, timeout: float, retries: int) -> dict:
    info = get_json(base, "/log/info", timeout, retries)
    required = ("session_id", "state", "slots", "samples", "sha256")
    missing = [key for key in required if key not in info]
    if missing:
        raise BoardError("/log/info thiếu khóa: " + ", ".join(missing))
    try:
        info["session_id"] = valid_session_id(info["session_id"])
        info["slots"] = int(info["slots"])
        info["samples"] = int(info["samples"])
    except (TypeError, ValueError) as exc:
        raise BoardError(f"/log/info sai định dạng: {exc}") from exc
    if info["slots"] < 0 or info["samples"] < 0:
        raise BoardError("/log/info có slots/samples âm")
    digest = str(info.get("sha256") or "")
    if digest and not SHA256_RE.match(digest):
        raise BoardError("sha256 trong /log/info không phải 64 ký tự hex")
    info["sha256"] = digest.lower()
    info["modes"] = info.get("modes") if isinstance(info.get("modes"), list) else []
    info["impacts"] = info.get("impacts") if isinstance(info.get("impacts"), list) else []
    info["state"] = str(info.get("state") or "unknown").lower()
    return info


ACTIVE_STATES = {"recording", "capturing", "logging", "busy", "active", "open"}


def is_active(info: dict) -> bool:
    return str(info.get("state") or "").lower() in ACTIVE_STATES


# --------------------------------------------------------------------------- files
def default_out_dir() -> Path:
    return RAW_ROOT / date_cls.today().isoformat() / "raw"


def resolve_outputs(out: str | None, sid: str) -> tuple[Path, Path]:
    path = Path(out).expanduser() if out else default_out_dir()
    if path.suffix.lower() == ".bbin":
        bbin = path
    else:
        bbin = path / f"{sid}.bbin"
    return bbin, bbin.with_suffix(".json")


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".part")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def truncate_to_blocks(path: Path, blocks: int) -> None:
    with path.open("r+b") as fh:
        fh.truncate(blocks * BLOCK_SIZE)


def hash_file_into(path: Path, hasher) -> None:
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            hasher.update(chunk)


def metadata_payload(info: dict, bbin: Path, first_seq: int, next_seq: int,
                     samples: int, digest: str, started_at: str,
                     complete: bool, verified: bool, ack: dict | None = None,
                     session_u32: int | None = None) -> dict:
    board_slots = int(info.get("slots") or 0)
    board_sha = str(info.get("sha256") or "")
    return {
        "schema": "bioband-log-v1",
        "session_id": info["session_id"],
        "session_id_u32": session_u32,
        "state": info.get("state"),
        "first_seq": first_seq,
        "next_seq": next_seq,
        "slots": next_seq,
        "samples": samples,
        "sha256": digest,
        "sha256_board": board_sha,
        "sha256_match": bool(complete and board_sha and digest == board_sha),
        "board": {
            "slots": board_slots,
            "samples": int(info.get("samples") or 0),
            "sha256": board_sha,
            "free": info.get("free"),
            "modes": info.get("modes") or [],
            "impacts": info.get("impacts") or [],
        },
        "format": {
            "name": "bbin-v1",
            "block_size": BLOCK_SIZE,
            "header_size": HEADER_SIZE,
            "payload_size": PAYLOAD_SIZE,
            "samples_per_block": SAMPLES_PER_BLOCK,
            "sample_units": "accel=mg, gyro=0.1 deg/s",
            "slot_types": TYPE_NAMES,
        },
        "bytes": bbin.stat().st_size if bbin.exists() else 0,
        "complete": bool(complete),
        "verified": bool(verified),
        "ack": ack or {"sent": False},
        "started_at": started_at,
        "updated_at": now_iso(),
        "file": bbin.name,
    }


# --------------------------------------------------------------------------- pull
def _prepare(args, info: dict, bbin: Path, state_path: Path):
    """Return (first_seq, next_seq, samples, started_at, file_mode)."""
    sid = info["session_id"]
    state = read_json(state_path)
    if state and state.get("session_id") not in (None, sid) and not args.force:
        die(f"{bbin} thuộc session {state.get('session_id')!r}, không phải {sid!r}; "
            "dùng --out khác hoặc --force")
    exists = bbin.exists() and bbin.stat().st_size > 0
    started_at = (state or {}).get("started_at") or now_iso()

    if not exists:
        first = next_ = args.from_seq if args.from_seq is not None else 0
        if args.from_seq is not None and args.from_seq < 0:
            die("--from phải >= 0")
        return first, next_, 0, started_at, "wb"

    if state is None and not args.force:
        die(f"{bbin} đã tồn tại nhưng không có metadata; dùng --force để ghi đè")

    if args.force and args.from_seq is None:
        truncate_to_blocks(bbin, 0)
        return 0, 0, 0, started_at, "wb"

    expected_first = (state or {}).get("first_seq")
    if expected_first is not None:
        try:
            expected_first = int(expected_first)
        except (TypeError, ValueError):
            die(f"first_seq trong metadata không hợp lệ: {expected_first!r}")
    try:
        scan = scan_bbin(bbin, allow_trailing=True, expected_first_seq=expected_first)
    except BlockError as exc:
        die(f"file hiện có không đọc được: {exc}; dùng --force để bắt đầu lại")
    if scan.trailing_bytes:
        print(f"note: cắt {scan.trailing_bytes} B cuối chưa đủ block khỏi {bbin.name}")
        truncate_to_blocks(bbin, scan.blocks)

    first, next_, samples = scan.first_seq, scan.next_seq, scan.samples
    if args.from_seq is not None:
        if args.from_seq < first:
            die(f"--from {args.from_seq} nhỏ hơn block đầu của file ({first})")
        if args.from_seq > next_:
            die(f"--from {args.from_seq} lớn hơn next_seq {next_}; không tạo lỗ hổng")
        keep = args.from_seq - first
        truncate_to_blocks(bbin, keep)
        if keep == 0:
            return args.from_seq, args.from_seq, 0, started_at, "wb"
        scan = scan_bbin(bbin, expected_first_seq=first)
        first, next_, samples = scan.first_seq, scan.next_seq, scan.samples
    return first, next_, samples, started_at, "ab"


def pull(args) -> int:
    try:
        base = normalize_base(args.host, args.port)
    except BoardError as exc:
        die(str(exc))
    try:
        info = get_info(base, args.timeout, args.retries)
    except BoardError as exc:
        die(str(exc))

    sid = info["session_id"]
    bbin, state_path = resolve_outputs(args.out, sid)
    if bbin.suffix.lower() != ".bbin":
        die(f"--out phải là thư mục hoặc đường dẫn .bbin: {bbin}")
    planned_slots = max(0, int(info.get("slots") or 0))
    planned_bytes = planned_slots * BLOCK_SIZE
    if args.dry_run:
        print(json.dumps({
            "dry_run": True,
            "session_id": sid,
            "state": info["state"],
            "board_slots": planned_slots,
            "board_samples": info["samples"],
            "board_sha256": info["sha256"],
            "block_size": BLOCK_SIZE,
            "bytes": planned_bytes,
            "out": str(bbin),
            "from": args.from_seq if args.from_seq is not None else None,
            "n": args.n,
        }, ensure_ascii=False, indent=2))
        return 0

    first_seq, next_seq, samples, started_at, mode = _prepare(args, info, bbin, state_path)
    bbin.parent.mkdir(parents=True, exist_ok=True)

    hasher = hashlib.sha256()
    if mode == "ab":
        hash_file_into(bbin, hasher)
    elif bbin.exists():
        bbin.unlink()

    ack_result = {"sent": False}
    meta = metadata_payload(info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
                            started_at, complete=False, verified=False, ack=ack_result)
    write_json_atomic(state_path, meta)

    refreshed = False
    with bbin.open(mode) as out:
        out.seek(0, 2)
        while True:
            target_slots = int(info.get("slots") or 0)
            if target_slots and next_seq >= target_slots:
                break
            remaining = (target_slots - next_seq) if target_slots else args.n
            want = max(1, min(int(args.n), int(remaining)))
            path = f"/log/block?from={next_seq}&n={want}"
            try:
                body = _request(base + path, args.timeout, args.retries)
            except BoardError as exc:
                write_json_atomic(state_path, metadata_payload(
                    info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
                    started_at, complete=False, verified=False, ack=ack_result))
                die(f"{exc}\nđã giữ {next_seq - first_seq} slot; chạy lại để resume")
            if not body:
                break
            if len(body) % BLOCK_SIZE:
                die(f"response dài {len(body)} B, không phải bội số {BLOCK_SIZE}")
            if len(body) > want * BLOCK_SIZE:
                die(f"board trả {len(body) // BLOCK_SIZE} slot, yêu cầu tối đa {want}")
            parsed: list[tuple[bytes, Block]] = []
            expected = next_seq
            try:
                for offset in range(0, len(body), BLOCK_SIZE):
                    raw = body[offset:offset + BLOCK_SIZE]
                    block = unpack_block(raw, expected_seq=expected)
                    parsed.append((raw, block))
                    expected += 1
            except BlockError as exc:
                write_json_atomic(state_path, metadata_payload(
                    info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
                    started_at, complete=False, verified=False, ack=ack_result))
                die(f"{exc}\nđã giữ {next_seq - first_seq} slot; chạy lại để resume", 3)
            for raw, block in parsed:
                out.write(raw)
                hasher.update(raw)
                samples += block.n_samples
                next_seq = block.seq + 1
            out.flush()
            write_json_atomic(state_path, metadata_payload(
                info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
                started_at, complete=False, verified=False, ack=ack_result))
            if not parsed:
                break

    try:
        final_info = get_info(base, args.timeout, args.retries)
    except BoardError as exc:
        write_json_atomic(state_path, metadata_payload(
            info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
            started_at, complete=False, verified=False, ack=ack_result))
        die(f"không đọc lại được /log/info: {exc}")
    if final_info["session_id"] != sid:
        die(f"session đổi giữa lúc pull ({sid} -> {final_info['session_id']}); không trộn dữ liệu")
    info = final_info
    if int(info.get("slots") or 0) > next_seq and not refreshed:
        # The board appended slots while we were downloading; pull the rest.
        refreshed = True
        with bbin.open("ab") as out:
            while next_seq < int(info.get("slots") or 0):
                want = max(1, min(int(args.n), int(info["slots"]) - next_seq))
                try:
                    body = _request(base + f"/log/block?from={next_seq}&n={want}",
                                    args.timeout, args.retries)
                except BoardError as exc:
                    die(f"{exc}\nđã giữ {next_seq - first_seq} slot; chạy lại để resume")
                if not body:
                    break
                if len(body) % BLOCK_SIZE or len(body) > want * BLOCK_SIZE:
                    die(f"response cuối không hợp lệ ({len(body)} B, cần <= {want * BLOCK_SIZE})")
                try:
                    for offset in range(0, len(body), BLOCK_SIZE):
                        raw = body[offset:offset + BLOCK_SIZE]
                        block = unpack_block(raw, expected_seq=next_seq)
                        out.write(raw)
                        hasher.update(raw)
                        samples += block.n_samples
                        next_seq = block.seq + 1
                except BlockError as exc:
                    write_json_atomic(state_path, metadata_payload(
                        info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
                        started_at, complete=False, verified=False, ack=ack_result))
                    die(f"{exc}\nđã giữ {next_seq - first_seq} slot; chạy lại để resume", 3)
                out.flush()
                write_json_atomic(state_path, metadata_payload(
                    info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
                    started_at, complete=False, verified=False, ack=ack_result))
        try:
            info = get_info(base, args.timeout, args.retries)
        except BoardError as exc:
            die(f"không đọc lại được /log/info: {exc}")

    # Re-scan the finished file: this re-checks every CRC/seq/session id and
    # gives the authoritative digest/sample count used for verification.
    try:
        final_scan = scan_bbin(bbin)
    except BlockError as exc:
        write_json_atomic(state_path, metadata_payload(
            info, bbin, first_seq, next_seq, samples, hasher.hexdigest(),
            started_at, complete=False, verified=False, ack=ack_result))
        die(f"file sau khi ghép không hợp lệ: {exc}", 3)
    digest = final_scan.sha256
    samples = final_scan.samples
    next_seq = final_scan.next_seq
    first_seq = final_scan.first_seq
    session_u32 = final_scan.session_u32
    board_slots = int(info.get("slots") or 0)
    board_sha = str(info.get("sha256") or "")
    complete = (first_seq == 0 and not is_active(info) and next_seq >= board_slots
                and (not info.get("samples") or samples == int(info["samples"])))
    verified = bool(complete and board_sha and digest == board_sha)
    mismatch = bool(complete and board_sha and digest != board_sha)

    if mismatch:
        write_json_atomic(state_path, metadata_payload(
            info, bbin, first_seq, next_seq, samples, digest, started_at,
            complete=True, verified=False, ack=ack_result))
        die(f"sha256 không khớp: local {digest}, board {board_sha}", 3)
    if not complete and not args.allow_partial:
        write_json_atomic(state_path, metadata_payload(
            info, bbin, first_seq, next_seq, samples, digest, started_at,
            complete=False, verified=False, ack=ack_result))
        if is_active(info):
            die(f"log đang ghi (state={info.get('state')!r}): đã lấy {next_seq}/{board_slots} slot; "
                f"dừng ghi (giữ BOOT 3 s hoặc 3 chạm) rồi chạy lại để verify/ACK", 4)
        die(f"log chưa đủ: local {next_seq}/{board_slots} slot, {samples} mẫu, "
            f"state={info.get('state')!r}; dùng --allow-partial nếu chỉ muốn phần hiện có", 4)
    if complete and not board_sha:
        write_json_atomic(state_path, metadata_payload(
            info, bbin, first_seq, next_seq, samples, digest, started_at,
            complete=True, verified=False, ack=ack_result))
        die("board không cung cấp sha256 nên không thể xác minh toàn bộ log", 3)

    meta = metadata_payload(info, bbin, first_seq, next_seq, samples, digest,
                            started_at, complete=complete, verified=verified,
                            session_u32=session_u32)
    write_json_atomic(state_path, meta)

    if args.ack and verified:
        if first_seq != 0:
            die("chỉ ACK khi đã pull từ slot 0", 5)
        try:
            reply = post_json(base, "/log/ack", {
                "session_id": sid,
                "slots": board_slots,
                "sha256": board_sha,
            }, args.timeout, args.retries)
        except BoardError as exc:
            meta["ack"] = {"sent": False, "error": str(exc)}
            write_json_atomic(state_path, meta)
            die(f"ACK thất bại: {exc}", 5)
        ack_result = {"sent": True, "reply": reply, "at": now_iso()}
        meta["ack"] = ack_result
        write_json_atomic(state_path, meta)
        if args.delete:
            try:
                del_reply = post_json(base, "/log/delete", {
                    "session_id": sid,
                    "sha256": board_sha,
                }, args.timeout, args.retries)
            except BoardError as exc:
                meta["delete"] = {"sent": False, "error": str(exc)}
                write_json_atomic(state_path, meta)
                die(f"DELETE thất bại (dữ liệu đã lưu & ACK ở PC): {exc}", 5)
            meta["delete"] = {"sent": True, "reply": del_reply, "at": now_iso()}
            write_json_atomic(state_path, meta)
    elif args.ack:
        meta["ack"] = {"sent": False, "reason": "log chưa verified"}
        write_json_atomic(state_path, meta)

    print(f"session : {sid}  state={info.get('state')}")
    print(f"slots   : {next_seq - first_seq} local / {board_slots} board (from {first_seq})")
    print(f"samples : {samples}")
    print(f"bytes   : {bbin.stat().st_size}  sha256={digest[:16]}...")
    print(f"verified: {verified}  complete={complete}")
    print(f"file    : {bbin}")
    print(f"meta    : {state_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Pull and verify a Bio-Band /log over HTTP.")
    ap.add_argument("--host", required=True, help="board IP or http://host[:port]")
    ap.add_argument("--port", type=int, default=80, help="port when --host has none")
    ap.add_argument("--out", default=None,
                    help="output directory or .bbin path (default dataset/owner/<today>/raw)")
    ap.add_argument("--from", dest="from_seq", type=int, default=None,
                    help="first slot to fetch (default: resume from the existing file)")
    ap.add_argument("--n", type=int, default=32, help="slots per request (1..256, default 32)")
    ap.add_argument("--dry-run", action="store_true", help="read /log/info only, write nothing")
    ap.add_argument("--ack", action="store_true", help="POST /log/ack after a full verified pull")
    ap.add_argument("--delete", action="store_true",
                    help="POST /log/delete after verified --ack so flash is ready for next session")
    ap.add_argument("--force", action="store_true", help="restart/overwrite an existing output")
    ap.add_argument("--allow-partial", action="store_true",
                    help="accept a recording/partial log without sha256 verification")
    ap.add_argument("--timeout", type=float, default=5.0, help="HTTP timeout seconds")
    ap.add_argument("--retries", type=int, default=2, help="retries for 5xx/network errors")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not 1 <= args.n <= 256:
        die("--n phải trong 1..256")
    if args.from_seq is not None and args.from_seq < 0:
        die("--from phải >= 0")
    if args.timeout <= 0:
        die("--timeout phải > 0")
    if args.delete and not args.ack:
        die("--delete cần đi cùng --ack để chỉ xóa sau khi đã xác minh SHA-256")
    return pull(args)


if __name__ == "__main__":
    raise SystemExit(main())
