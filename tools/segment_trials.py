#!/usr/bin/env python
"""Turn a session's MARK slots into trials and check them against the 20-person SOP.

    python tools/segment_trials.py dataset/owner/2026-12-10/csv/S01.marks.jsonl
    python tools/segment_trials.py S01.marks.jsonl --csv S01.csv --out-dir trials/ --json S01.trials.json

Input is the `<name>.marks.jsonl` written by tools/import_log.py (one object per MARK slot with
`sample_index`, `label`, ...).  Protocol (docs/SOP_THU_20NGUOI.md): two rounds (left hand, then
`HAND_R`, then right hand); each round has the 19 trials F01..F08, NF1..NF4, D01..D07 in that order; a
trial is `<code>` ... `END`.  A bad trial is closed with `VOID_<code>` instead of `END` and redone.

Output: trials with sample ranges, plus a list of problems.  Exit code 1 when any problem has
severity "error".  Nothing here changes the raw data; slices are written only with --csv/--out-dir.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_run_sheets import EXPECTED_MARKS, TRIALS  # noqa: E402  (single source of the trial list)

FS = 50
CODES = [c for c, _ in TRIALS]
KIND = {"F": "fall", "N": "near_fall", "D": "adl"}
IGNORED = {"START", "TEST"}          # operator/device markers, not trials
MIN_TRIAL_S, MAX_TRIAL_S = 1.5, 120.0


def kind_of(code: str) -> str:
    return KIND[code[0]]


def load_marks(path: Path) -> list[dict]:
    rows = []
    for ln in Path(path).read_text(encoding="utf-8").splitlines():
        if ln.strip():
            rows.append(json.loads(ln))
    return rows


def _problem(problems: list[dict], severity: str, msg: str, mark: dict | None = None) -> None:
    p = {"severity": severity, "message": msg}
    if mark is not None:
        p["seq"] = mark.get("seq")
        p["label"] = mark.get("label")
    problems.append(p)


def segment(marks: list[dict]) -> dict:
    """Return {"trials": [...], "problems": [...], "summary": {...}} for one session."""
    problems: list[dict] = []
    trials: list[dict] = []
    hand = "L"
    open_trial: dict | None = None
    hand_switches = 0
    ignored = 0
    last_sample = -1

    def close(tr: dict, mark: dict, by: str, void: bool = False) -> None:
        tr["end_sample"] = int(mark["sample_index"])
        tr["end_s"] = round(tr["end_sample"] / FS, 3)
        tr["duration_s"] = round((tr["end_sample"] - tr["start_sample"]) / FS, 3)
        tr["closed_by"] = by
        tr["void"] = void
        trials.append(tr)

    for m in marks:
        label = str(m.get("label", "")).strip()
        if "sample_index" not in m:
            _problem(problems, "error", "mark has no sample_index (re-import with the current tools/import_log.py)", m)
            continue
        si = int(m["sample_index"])
        if si < last_sample:
            _problem(problems, "error", "marks are not in time order", m)
        last_sample = max(last_sample, si)

        if label in IGNORED:
            ignored += 1
            if label == "TEST":
                _problem(problems, "warning", "TEST mark inside the session (SOP: only the evening before)", m)
            continue
        if label == "HAND_R":
            if open_trial is not None:
                _problem(problems, "error", f"HAND_R while trial {open_trial['code']} is still open", m)
                open_trial = None
            if hand == "R":
                _problem(problems, "error", "second HAND_R", m)
            hand = "R"
            hand_switches += 1
            continue
        if label == "END":
            if open_trial is None:
                _problem(problems, "error", "END without an open trial", m)
            else:
                close(open_trial, m, "END")
                open_trial = None
            continue
        if label.startswith("VOID_"):
            code = label[5:]
            if open_trial is not None:
                if open_trial["code"] != code:
                    _problem(problems, "warning", f"{label} closes trial {open_trial['code']}", m)
                close(open_trial, m, "VOID", void=True)
                open_trial = None
            else:
                prev = next((t for t in reversed(trials) if t["code"] == code and not t["void"]), None)
                if prev is None:
                    _problem(problems, "error", f"{label} with no matching trial", m)
                else:
                    prev["void"] = True
                    prev["closed_by"] = "END,VOID"
                    _problem(problems, "warning", f"{label} sent after END: trial marked void", m)
            continue
        if label in CODES:
            if open_trial is not None:
                _problem(problems, "error", f"{label} while trial {open_trial['code']} has no END", m)
                close(open_trial, m, "unterminated", void=True)
            open_trial = {"hand": hand, "code": label, "kind": kind_of(label), "start_sample": si,
                          "start_s": round(si / FS, 3), "seq": m.get("seq")}
            continue
        _problem(problems, "error", f"unknown label {label!r}", m)

    if open_trial is not None:
        _problem(problems, "error", f"trial {open_trial['code']} never closed (no END)")
        open_trial["end_sample"] = None
        open_trial["void"] = True
        open_trial["closed_by"] = "open"
        trials.append(open_trial)

    # duration sanity and protocol completeness
    for t in trials:
        if t.get("end_sample") is not None and not t["void"]:
            if t["duration_s"] < MIN_TRIAL_S or t["duration_s"] > MAX_TRIAL_S:
                _problem(problems, "warning", f"{t['hand']}/{t['code']} lasts {t['duration_s']} s")
    valid = [t for t in trials if not t["void"]]
    for h in ("L", "R"):
        got = [t["code"] for t in valid if t["hand"] == h]
        missing = [c for c in CODES if c not in got]
        dup = sorted({c for c in got if got.count(c) > 1})
        if missing:
            _problem(problems, "error", f"hand {h}: missing trials {','.join(missing)}")
        if dup:
            _problem(problems, "error", f"hand {h}: repeated valid trials {','.join(dup)} (void the bad ones)")
        elif not missing and got != CODES:
            _problem(problems, "warning", f"hand {h}: trials not in the SOP order")
    if hand_switches != 1:
        _problem(problems, "error", f"expected exactly one HAND_R, got {hand_switches}")

    voids = sum(1 for t in trials if t["void"])
    total = len(marks)
    counted = total - ignored
    nominal = EXPECTED_MARKS + 2 * voids          # a void adds VOID_<code> and the repeated <code>
    if abs(counted - nominal) > 2:
        _problem(problems, "error", f"{counted} trial marks, expected about {nominal} (77 + 2 per void); SOP gate: off by more than 2")
    summary = {
        "marks_total": total,
        "marks_trial": counted,
        "marks_expected": nominal,
        "trials_valid": len(valid),
        "trials_void": voids,
        "errors": sum(1 for p in problems if p["severity"] == "error"),
        "warnings": sum(1 for p in problems if p["severity"] == "warning"),
    }
    return {"summary": summary, "trials": trials, "problems": problems}


def slice_csv(csv_path: Path, trials: list[dict], out_dir: Path, subject: str) -> list[str]:
    """Write one CSV per valid trial (rows start_sample..end_sample-1 of the session CSV)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with Path(csv_path).open(newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    header, body = rows[0], rows[1:]
    written = []
    for t in trials:
        if t["void"] or t.get("end_sample") is None:
            continue
        name = f"{subject}_{t['hand']}_{t['code']}.csv"
        with (out_dir / name).open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(body[t["start_sample"]:t["end_sample"]])
        written.append(name)
    return written


def check_file(marks_path: Path) -> dict:
    return segment(load_marks(Path(marks_path)))


def one_line(res: dict) -> str:
    s = res["summary"]
    status = "OK" if s["errors"] == 0 else f"{s['errors']} LỖI"
    return (f"Mark {s['marks_trial']}/{s['marks_expected']}: {s['trials_valid']} trial hợp lệ, "
            f"{s['trials_void']} void, {status}" + (f", {s['warnings']} cảnh báo" if s["warnings"] else ""))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("marks", type=Path, help="<name>.marks.jsonl from import_log.py")
    ap.add_argument("--csv", type=Path, help="session CSV, needed for --out-dir")
    ap.add_argument("--out-dir", type=Path, help="write one CSV slice per valid trial here")
    ap.add_argument("--subject", default=None, help="prefix for the slice names (default: file stem)")
    ap.add_argument("--json", type=Path, help="write the full result as JSON")
    a = ap.parse_args()
    res = check_file(a.marks)
    for p in res["problems"]:
        extra = f" [seq {p['seq']} {p['label']}]" if "seq" in p else ""
        print(f"{p['severity'].upper():7s} {p['message']}{extra}")
    print(one_line(res))
    if a.json:
        a.json.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    if a.out_dir:
        if not a.csv:
            ap.error("--out-dir needs --csv")
        subject = a.subject or a.marks.name.split(".")[0]
        names = slice_csv(a.csv, res["trials"], a.out_dir, subject)
        print(f"wrote {len(names)} trial slices to {a.out_dir}")
    return 1 if res["summary"]["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
