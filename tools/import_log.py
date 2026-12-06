#!/usr/bin/env python3
"""Convert a verified Bio-Band ``.bbin`` log into owner_data-ready CSV.

The CSV has exactly the seven columns owner_data.py accepts and nothing else:

    timestamp,ax,ay,az,gx,gy,gz

Timestamps are 0, 20, 40, ... ms at 50 Hz (the capture_labeled.py convention).
Mode labels NEVER become a CSV column: they go to ``<name>.modes.jsonl`` and
``<name>.labels.json`` so a mode change can never make owner_data reject the
file ("unexpected column(s) in header").

Mode mapping (canonical slot mode -> owner_data label):

    WALK -> walk
    RUN  -> run_slow   (default; use --run-label run_fast if the recording is fast)
    FALL -> fall
    ADL  -> adl        (default; use --adl-label static for static ADL)
    IDLE -> refused

An IDLE/zero mode is refused unless --mode names it, or the pull_log sidecar
says the whole session had exactly one known mode.  --map overrides individual
entries, but only with labels owner_data knows:
walk, run_slow, run_fast, fall, adl, static.

Canonical int16 payload conversion (accel mg, gyro 0.1 deg/s):

    acc  = raw * 0.00980665
    gyro = raw * 0.0017453292519943296

Examples:
    python tools/import_log.py dataset/owner/2027-01-04/raw/S01.bbin
    python tools/import_log.py S01.bbin --out /tmp/S01 --run-label run_fast
    python tools/import_log.py S01.bbin --split --subject P01 \
        --labels-csv dataset/owner/2027-01-04/meta/labels.csv
    python tools/import_log.py S01.bbin --mode WALK --dry-run

This tool reads and writes files only.  It does not open a serial port, contact
the board, call the cloud, or modify collect_2027.py.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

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

# Reuse the project's own constants/helpers when the file is importable.  Never
# modify collect_2027.py; this only reads its public names.
try:  # pragma: no cover - the fallback is for a copied tool directory
    import collect_2027 as c27
    FS = c27.FS
    _now_iso = c27.now_iso
    _append_row = c27.append_row
    _labels_header = c27.LABELS_HEADER
except Exception:  # pragma: no cover
    c27 = None
    FS = 50
    _now_iso = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    _append_row = None
    _labels_header = ["file", "subject", "label", "activity", "start_s", "end_s",
                      "impact_s", "source", "notes"]

CSV_HEADER = ["timestamp", "ax", "ay", "az", "gx", "gy", "gz"]
OWNER_LABELS = ("walk", "run_slow", "run_fast", "fall", "adl", "static")
OWNER_LABEL_SET = frozenset(OWNER_LABELS)
SUBJECT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,15}$")


def die(msg: str, code: int = 2) -> "NoReturn":
    print("error: " + msg, file=sys.stderr)
    raise SystemExit(code)


def now_iso() -> str:
    return _now_iso()


def sha256_file(path: Path) -> str:
    return pl.sha256_file(path)


def default_mapping(run_label: str, adl_label: str) -> dict[str, str]:
    return {
        "WALK": "walk",
        "RUN": run_label,
        "FALL": "fall",
        "ADL": adl_label,
    }


def parse_map(text: str, mapping: dict[str, str]) -> dict[str, str]:
    if not text:
        return mapping
    out = dict(mapping)
    for item in str(text).split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            die(f"--map cần dạng MODE=label, nhận {item!r}")
        mode, label = item.split("=", 1)
        mode, label = mode.strip().upper(), label.strip().lower()
        if mode not in pl.MODE_IDS or mode == "IDLE":
            die(f"--map dùng mode lạ: {mode} (hợp lệ: WALK,RUN,FALL,ADL)")
        if label not in OWNER_LABEL_SET:
            die(f"--map dùng nhãn owner_data lạ: {label} (hợp lệ: {', '.join(OWNER_LABELS)})")
        out[mode] = label
    return out


def mode_name(value) -> str:
    """Normalise one mode from an int id or a string; None if unknown."""
    if isinstance(value, int) and not isinstance(value, bool):
        name = pl.MODE_NAMES.get(value, "")
        return "" if name == "IDLE" else name
    text = str(value or "").strip().upper()
    if text in pl.MODE_IDS and text != "IDLE":
        return text
    return ""


def meta_modes(meta: dict | None) -> list[str]:
    if not isinstance(meta, dict):
        return []
    board = meta.get("board") if isinstance(meta.get("board"), dict) else {}
    raw = meta.get("modes")
    if not isinstance(raw, list):
        raw = board.get("modes") if isinstance(board.get("modes"), list) else []
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            item = item.get("mode", item.get("name"))
        name = mode_name(item)
        if name and name not in out:
            out.append(name)
    return out


def read_meta(path: Path | None, sid: str) -> dict | None:
    if path is None or not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        die(f"không đọc được metadata {path}: {exc}")
    if not isinstance(payload, dict):
        die(f"metadata {path} phải là JSON object")
    got = payload.get("session_id")
    if got is not None and str(got) != sid:
        die(f"metadata session_id {got!r} != {sid!r}")
    return payload


def mode_for_block(block: pl.Block, mapping: dict[str, str], forced: str | None,
                   fallback: str | None, current: str | None = None) -> tuple[str, str]:
    """Return (mode name, owner_data label) or die on an unmapped mode."""
    name = forced or mode_name(block.mode_id) or current or fallback
    if not name:
        die(f"mode id {block.mode_id} ở slot {block.seq} chưa map; "
            "dùng --mode WALK|RUN|FALL|ADL hoặc --map")
    name = name.upper()
    if name not in mapping:
        die(f"mode {name!r} ở slot {block.seq} không map sang owner_data; "
            "chỉ dùng WALK,RUN,FALL,ADL")
    return name, mapping[name]


def build_segments(blocks: list[pl.Block], mapping: dict[str, str],
                   forced: str | None, fallback: str | None) -> list[dict]:
    segments: list[dict] = []
    sample_index = 0
    current = None
    saw_mode_slot = False
    prev_end_t_ms: int | None = None
    for block in blocks:
        if block.slot_type == pl.TYPE_MODE:
            current = mode_name(block.mode_id) or None
            saw_mode_slot = True
            continue
        if not block.is_data:
            continue
        name, label = mode_for_block(block, mapping, forced, fallback, current)
        time_jump = prev_end_t_ms is not None and (
            block.t_ms + 50 < prev_end_t_ms or block.t_ms > prev_end_t_ms + 5000
        )
        if (not segments or segments[-1]["mode"] != name
                or segments[-1]["owner_label"] != label
                or saw_mode_slot or time_jump):
            segments.append({
                "mode": name,
                "mode_id": pl.MODE_IDS.get(name, 0),
                "owner_label": label,
                "start_seq": block.seq,
                "end_seq": block.seq,
                "start_t_ms": block.t_ms,
                "end_t_ms": block.t_ms,
                "start_sample": sample_index,
                "samples": 0,
            })
        saw_mode_slot = False
        seg = segments[-1]
        seg["end_seq"] = block.seq
        seg["end_t_ms"] = block.t_ms + max(0, block.n_samples - 1) * 20
        seg["samples"] += block.n_samples
        sample_index += block.n_samples
        prev_end_t_ms = block.t_ms + block.n_samples * pl.SAMPLE_PERIOD_MS
    for seg in segments:
        seg["end_sample"] = seg["start_sample"] + seg["samples"]
        seg["start_s"] = round(seg["start_sample"] / FS, 6)
        seg["end_s"] = round(seg["end_sample"] / FS, 6)
    return segments


def build_marks(blocks: list[pl.Block]) -> list[dict]:
    marks: list[dict] = []
    sample_index = 0
    current_mode = ""
    for block in blocks:
        if block.slot_type == pl.TYPE_MODE:
            current_mode = mode_name(block.mode_id) or current_mode
        elif block.is_data:
            current_mode = mode_name(block.mode_id) or current_mode
            sample_index += block.n_samples
        elif block.slot_type == pl.TYPE_MARK:
            marks.append({
                "seq": block.seq,
                "t_ms": block.t_ms,
                "sample_index": sample_index,
                "csv_ms": sample_index * pl.SAMPLE_PERIOD_MS,
                "csv_s": round(sample_index / FS, 6),
                "mode": mode_name(block.mode_id) or current_mode or "UNKNOWN",
                "label": block.payload.decode("ascii", "replace").strip(),
            })
    return marks


def iter_rows(blocks: list[pl.Block], start_sample: int = 0):
    index = 0
    for block in blocks:
        for raw in block.raw_samples:
            yield (start_sample + index) * pl.SAMPLE_PERIOD_MS, pl.decode_raw_sample(raw)
            index += 1


def write_csv_atomic(path: Path, blocks: list[pl.Block], start_sample: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".part")
    try:
        with temp.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, lineterminator="\n")
            writer.writerow(CSV_HEADER)
            for t_ms, values in iter_rows(blocks, start_sample):
                writer.writerow([int(round(t_ms)), *[f"{v:.6f}" for v in values]])
        temp.replace(path)
    except Exception:
        temp.unlink(missing_ok=True)
        raise


def write_jsonl_atomic(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".part")
    with temp.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    temp.replace(path)


def split_segments(blocks: list[pl.Block], segments: list[dict]) -> list[tuple[dict, list[pl.Block]]]:
    """Slice DATA blocks to the segment boundaries (segments were built block by block)."""
    out = []
    for seg in segments:
        chunk = [b for b in blocks if b.is_data and seg["start_seq"] <= b.seq <= seg["end_seq"]]
        out.append((seg, chunk))
    return out


def write_labels_csv(path: Path, rows: list[dict]) -> None:
    if _append_row is None:
        die("không import được collect_2027.py nên không ghi được --labels-csv")
    for row in rows:
        _append_row(path, _labels_header, row)


def convert(args) -> int:
    source = Path(args.bbin).expanduser().resolve()
    if not source.is_file():
        die(f"không thấy .bbin: {source}")
    if source.suffix.lower() != ".bbin":
        die(f"input phải có đuôi .bbin: {source}")
    try:
        blocks = pl.read_bbin(source)
    except pl.BlockError as exc:
        die(str(exc))
    if not blocks:
        die("không có block nào")
    gapped = [block.seq for block in blocks if block.is_data and
              (block.flags & (pl.FLAG_GAP | pl.FLAG_FIFO_OVERRUN))]
    if gapped and not args.allow_gap:
        die(f"{len(gapped)} DATA slot có cờ gap/FIFO overrun (seq {gapped[:8]}...); "
            "không dùng cho owner_data. Dùng --allow-gap chỉ khi chấp nhận mất mẫu.")

    meta_path = Path(args.meta).expanduser().resolve() if args.meta else source.with_suffix(".json")
    try:
        sid = pl.valid_session_id(args.session_id or source.stem)
    except ValueError as exc:
        die(str(exc))
    meta = read_meta(meta_path, sid)
    if meta is not None:
        if meta.get("verified") is False:
            die("sidecar ghi verified=false; pull_log chưa xác minh log này, không import")
        claimed = str(meta.get("sha256") or "").lower()
        if claimed:
            if not pl.SHA256_RE.match(claimed):
                die("sha256 trong metadata không phải 64 ký tự hex")
            actual = sha256_file(source)
            if actual != claimed:
                die(f"sha256 không khớp: file {actual}, metadata {claimed}; không import")
        if meta.get("session_id_u32") is not None:
            if int(meta["session_id_u32"]) != blocks[0].session_id:
                die(f"session_id u32 {blocks[0].session_id} != metadata "
                    f"{meta['session_id_u32']}")
        if (int(meta.get("first_seq") or 0) == 0 and meta.get("samples") is not None
                and sum(block.n_samples for block in blocks if block.is_data)
                != int(meta["samples"])):
            die("số mẫu DATA không khớp metadata")
    fallback = None
    names = meta_modes(meta)
    if len(names) == 1:
        fallback = names[0]
    elif len(names) > 1 and all(block.mode_id == 0 for block in blocks):
        die("log không có mode id trong block và metadata có nhiều mode (" +
            ", ".join(names) + "); dùng --mode để chỉ rõ")

    run_label = args.run_label
    adl_label = args.adl_label
    if run_label not in ("run_slow", "run_fast"):
        die("--run-label chỉ nhận run_slow hoặc run_fast")
    if adl_label not in ("adl", "static"):
        die("--adl-label chỉ nhận adl hoặc static")
    mapping = parse_map(args.map, default_mapping(run_label, adl_label))
    forced = mode_name(args.mode) if args.mode else None
    if args.mode and not forced:
        die(f"--mode lạ: {args.mode}")
    if forced and forced not in mapping:
        die(f"--mode {forced} không map sang owner_data")

    segments = build_segments(blocks, mapping, forced, fallback)
    if not segments:
        die("log không có slot DATA (1..50 mẫu) nào để import")
    out_dir = Path(args.out).expanduser().resolve() if args.out else source.parent
    name = Path(args.name).name if args.name else source.stem
    if name.lower().endswith(".csv"):
        name = name[:-4]
    if not name or name in (".", ".."):
        die("--name không hợp lệ")
    marks = build_marks(blocks)
    csv_path = out_dir / f"{name}.csv"
    modes_path = out_dir / f"{name}.modes.jsonl"
    labels_path = out_dir / f"{name}.labels.json"
    marks_path = out_dir / f"{name}.marks.jsonl"

    if args.dry_run:
        print(json.dumps({
            "dry_run": True,
            "session_id": sid,
            "input": str(source),
            "blocks": len(blocks),
            "samples": sum(block.n_samples for block in blocks),
            "csv": str(csv_path),
            "marks": str(marks_path) if marks else None,
            "mark_count": len(marks),
            "segments": [{k: seg[k] for k in
                          ("mode", "owner_label", "start_seq", "end_seq", "start_s",
                           "end_s", "samples")} for seg in segments],
        }, ensure_ascii=False, indent=2))
        return 0

    for path in (csv_path, modes_path, labels_path, *([marks_path] if marks else [])):
        if path.exists() and not args.force:
            die(f"đã tồn tại: {path} (dùng --force để ghi đè)")

    out_dir.mkdir(parents=True, exist_ok=True)
    if not _is_ignored_output(out_dir):
        print(f"note: {out_dir} không nằm dưới dataset/; không commit dữ liệu thô",
              file=sys.stderr)

    split_files: list[dict] = []
    if args.split:
        subject = str(args.subject or "").strip()
        if not SUBJECT_RE.match(subject):
            die("--split cần --subject như P01 (mã ẩn danh, không dùng tên thật)")
        index = int(args.start_index)
        if index < 1:
            die("--start-index phải >= 1")
        for seg, chunk in split_segments(blocks, segments):
            target = out_dir / seg["owner_label"] / f"{seg['owner_label']}_{subject}_{index:03d}.csv"
            if target.exists() and not args.force:
                die(f"đã tồn tại: {target} (dùng --force để ghi đè)")
            write_csv_atomic(target, chunk)
            split_files.append({
                "file": target.relative_to(out_dir).as_posix(),
                "segment": seg,
            })
            index += 1

    write_csv_atomic(csv_path, blocks)

    mode_rows = []
    for seg in segments:
        mode_rows.append({
            "schema": "bioband-modes-v1",
            "session_id": sid,
            "start_seq": seg["start_seq"],
            "end_seq": seg["end_seq"],
            "start_sample": seg["start_sample"],
            "end_sample": seg["end_sample"],
            "start_s": seg["start_s"],
            "end_s": seg["end_s"],
            "start_t_ms": seg["start_t_ms"],
            "end_t_ms": seg["end_t_ms"],
            "mode": seg["mode"],
            "mode_id": seg["mode_id"],
            "owner_label": seg["owner_label"],
            "samples": seg["samples"],
        })
    write_jsonl_atomic(modes_path, mode_rows)

    if args.split and marks:
        print(f"note: log có {len(marks)} MARK slot; --split chỉ cắt theo MODE slot, "
              f"dùng {marks_path.name} (sample_index/csv_ms) để cắt từng trial",
              file=sys.stderr)

    # MARK slots: operator labels written with /mark or "#MARK <label>" (aligned to CSV sample_index).
    if marks:
        write_jsonl_atomic(marks_path, marks)

    labels = {
        "schema": "bioband-labels-v1",
        "session_id": sid,
        "source": source.name,
        "csv": csv_path.name,
        "marks": marks_path.name if marks else None,
        "mark_count": len(marks),
        "fs_hz": FS,
        "first_seq": blocks[0].seq,
        "samples": sum(block.n_samples for block in blocks),
        "sha256": sha256_file(source),
        "slot_types": {name: sum(1 for block in blocks if block.type_name == name)
                       for name in pl.TYPE_NAMES.values()},
        "created_at": now_iso(),
        "segments": mode_rows,
        "split_files": [entry["file"] for entry in split_files],
    }
    labels_temp = labels_path.with_name(labels_path.name + ".part")
    labels_temp.write_text(json.dumps(labels, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    labels_temp.replace(labels_path)

    if args.labels_csv:
        labels_csv = Path(args.labels_csv).expanduser().resolve()
        # collect_2027 writes labels.csv under <session>/meta and stores paths
        # relative to <session>, not to meta/.  Match that format.
        labels_root = (labels_csv.parent.parent
                       if labels_csv.parent.name == "meta" else labels_csv.parent)
        rows = []
        if split_files:
            for entry in split_files:
                seg = entry["segment"]
                target = out_dir / entry["file"]
                rows.append({
                    "file": os.path.relpath(target, labels_root).replace("\\", "/"),
                    "subject": args.subject or "",
                    "label": seg["owner_label"],
                    "activity": seg["mode"].lower(),
                    "start_s": "0",
                    "end_s": f"{seg['samples'] / FS:g}",
                    "impact_s": "",
                    "source": "import_log",
                    "notes": f"session={sid}",
                })
        else:
            for seg in segments:
                rows.append({
                    "file": os.path.relpath(csv_path, labels_root).replace("\\", "/"),
                    "subject": args.subject or "",
                    "label": seg["owner_label"],
                    "activity": seg["mode"].lower(),
                    "start_s": f"{seg['start_s']:g}",
                    "end_s": f"{seg['end_s']:g}",
                    "impact_s": "",
                    "source": "import_log",
                    "notes": f"session={sid}",
                })
        write_labels_csv(labels_csv, rows)

    print(f"session : {sid}  blocks={len(blocks)}  samples={labels['samples']}")
    print(f"csv     : {csv_path}")
    print(f"modes   : {modes_path} ({len(segments)} segment)")
    print(f"labels  : {labels_path}")
    if split_files:
        print(f"split   : {len(split_files)} file dưới {out_dir}")
    if args.labels_csv:
        print(f"meta    : {Path(args.labels_csv)}")
    return 0


def _is_ignored_output(path: Path) -> bool:
    try:
        path.resolve().relative_to((ROOT / "dataset").resolve())
        return True
    except ValueError:
        return False


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Convert a Bio-Band .bbin log to 7-column CSV.")
    ap.add_argument("bbin", help="verified .bbin from tools/pull_log.py or upload_server.py")
    ap.add_argument("--out", default=None, help="output directory (default: next to .bbin)")
    ap.add_argument("--name", default=None, help="output base name (default: .bbin stem)")
    ap.add_argument("--meta", default=None, help="pull_log JSON sidecar (default: <bbin>.json)")
    ap.add_argument("--session-id", default=None)
    ap.add_argument("--mode", default=None, help="force every DATA slot to WALK/RUN/FALL/ADL")
    ap.add_argument("--run-label", choices=("run_slow", "run_fast"), default="run_slow")
    ap.add_argument("--adl-label", choices=("adl", "static"), default="adl")
    ap.add_argument("--map", default="", help="extra mapping, e.g. RUN=run_fast,ADL=static")
    ap.add_argument("--split", action="store_true",
                    help="also write <label>/<label>_<subject>_<NNN>.csv trials")
    ap.add_argument("--subject", default="PILOT", help="anonymized subject for --split")
    ap.add_argument("--start-index", type=int, default=1)
    ap.add_argument("--labels-csv", default=None,
                    help="append rows to a collect_2027 meta/labels.csv")
    ap.add_argument("--allow-gap", action="store_true",
                    help="chấp nhận DATA slot có cờ gap/FIFO overrun (mặc định từ chối)")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return convert(args)


if __name__ == "__main__":
    raise SystemExit(main())
