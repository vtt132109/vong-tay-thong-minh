#!/usr/bin/env python
"""Generate the paper run-sheets for the 20-person wristband collection (docs/SOP_THU_20NGUOI.md).

    python tools/make_run_sheets.py                 # docs/run_sheets/S01..S20.md + docs/RUN_SHEETS_20NGUOI.pdf
    python tools/make_run_sheets.py --n 20 --no-pdf
    python tools/make_run_sheets.py --check         # only verify the files on disk (encoding, mark count)

Everything is written as UTF-8.  An earlier generation lost every Vietnamese diacritic ('?' in the file
bytes); --check fails on that.  Sheets carry no personal data: only the code S## / P## and handwritten
fields.  Marks per session = 38 trials x 2 (code + END) + 1 HAND_R = 77 (+ one per VOID_<code>).
"""
import argparse
import html
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "docs" / "run_sheets"
PDF = ROOT / "docs" / "RUN_SHEETS_20NGUOI.pdf"

# (code, description) in the SOP order: 8 falls, 4 near-falls, 7 ADL.
TRIALS = [
    ("F01", "ngã trước (vấp)"),
    ("F02", "ngã sau (trượt)"),
    ("F03", "ngã ngang sang trái"),
    ("F04", "ngã ngang sang phải"),
    ("F05", "ngã khi đang ngồi xuống"),
    ("F06", "ngã từ mép giường/ghế"),
    ("F07", "khuỵu thẳng đứng (choáng)"),
    ("F08", "ngã xoay người"),
    ("NF1", "vấp, bước trở lại"),
    ("NF2", "trượt, vung tay giữ thăng bằng"),
    ("NF3", "ngồi phịch xuống ghế"),
    ("NF4", "chụp đồ rơi (xoay gập cổ tay)"),
    ("D01", "đi bộ thường"),
    ("D02", "lên/xuống cầu thang"),
    ("D03", "ngồi xuống/đứng dậy"),
    ("D04", "nằm xuống/ngồi dậy"),
    ("D05", "cúi nhặt đồ dưới sàn"),
    ("D06", "mở/đóng cửa + xách túi"),
    ("D07", "vỗ tay + vẫy tay (bẫy)"),
]
HANDS = 2
EXPECTED_MARKS = HANDS * len(TRIALS) * 2 + 1  # 38 trials x (code + END) + HAND_R
assert len(TRIALS) == 19 and EXPECTED_MARKS == 77

BOX = "☐"


def header(sid: str, n: int) -> list[str]:
    pid = f"P{int(sid[1:]):02d}"
    return [
        f"# Run-sheet — {sid} (mã người {pid})",
        "",
        "Ngày: ____________  Giờ bắt đầu: ________  Tay thuận: ______  IP vòng tay: ______________",
        "",
        "Đồng thuận, đệm và giám sát do chủ dự án xử lý ngoài tài liệu này (quyết định 2026-12-06).",
        "",
        f"**Kiểm kỹ thuật trước khi đeo:**  {BOX} `/log/info`: state=deleted, free_slots=4161   "
        f"{BOX} Pin đã sạc đầy; lắc 30 s không reset   {BOX} Điện thoại ghi âm bật   "
        f"{BOX} Sàng lọc 3 câu (vai/cổ tay, cột sống, tim mạch/huyết áp) đều \"không\"",
        "",
        f"{BOX} Đã thử `mark.ps1` tối hôm trước (SOP mục 0) và đã xoá log thử   "
        f"{BOX} Bấm nút ngoài 1 lần → OLED `WALK`   {BOX} Clap 3 lần đầu phiên (sau khi đã mở phiên)",
        "",
        "Không gửi mark `TEST` trong phiên thật: mỗi mark là một dòng trong `marks.jsonl` và làm lệch số đếm.",
    ]


def round_rows(label: str, hand: str) -> list[str]:
    rows = [
        "",
        f"## Vòng {label} — tay {hand}",
        "",
        "Mỗi trial: `mark.ps1 <mã>` → thực hiện → `mark.ps1 END` (bắt buộc, kể cả ADL). "
        "Nghỉ ≥ 45 s sau ngã, ≥ 20 s sau ADL/near-fall. Trial hỏng: `mark.ps1 VOID_<mã>` rồi làm lại.",
        "",
        "| # | Mã | Hoạt động | Giờ mark mã | Giờ END | Xong | Ghi chú |",
        "|---|---|---|---|---|---|---|",
    ]
    for i, (code, text) in enumerate(TRIALS, 1):
        rows.append(f"| {i} | {code} | {text} |  |  | {BOX} |  |")
    return rows


def footer() -> list[str]:
    return [
        "",
        "## Đổi tay và cuối phiên",
        "",
        f"- Sau trial 19 vòng 1: `mark.ps1 HAND_R` {BOX}, clap 3 lần {BOX}, tháo board, đeo tay phải, nghỉ 60 s, clap 3 lần {BOX}.",
        f"- Cuối vòng 2: clap 3 lần {BOX} (phiên vẫn mở) → tắt ghi âm {BOX}.",
        "- Giữ nút 3 s → `[MODE] STOP (paused)`; bấm 3 lần nhanh trong 1,2 s → `[MODE] upload requested`, "
        "OLED `WAIT PC`; `/log/info` báo `state=closed`.",
        f"- `.\\tools\\session_end.ps1 -Subject <S##> -Date <ngày>` (pull + SHA + import): {BOX}",
        f"- `marks.jsonl` đủ **{EXPECTED_MARKS}** dòng (38 trial × 2 + `HAND_R`; cộng 2 cho mỗi `VOID_<mã>`): {BOX}  "
        "Số thực tế: ______",
        f"- Bản raw đã chép sang ổ backup (chỉ đọc): {BOX}   Ack + xoá flash (sau khi backup): {BOX}",
        "",
        "**Loại phiên nếu**: SHA sai; mất > 0,5 % slot hoặc có cờ GAP; `jit` > 150 ms lặp lại bất thường; "
        "board reset giữa phiên; số mark lệch run-sheet quá 2; dây lỏng/xoay > 30°; người tham gia đau/chóng mặt (dừng ngay).",
        "",
        "Ghi chú sự cố: ________________________________________________________________",
        "",
        "______________________________________________________________________________",
    ]


def sheet_md(sid: str) -> str:
    lines = header(sid, 0) + round_rows("1", "TRÁI") + [""] + round_rows("2", "PHẢI") + footer()
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- minimal MD -> HTML
def inline(t: str) -> str:
    t = html.escape(t)
    out, i, code, bold = [], 0, False, False
    while i < len(t):
        if t.startswith("`", i):
            out.append("</code>" if code else "<code>")
            code = not code
            i += 1
        elif t.startswith("**", i) and not code:
            out.append("</b>" if bold else "<b>")
            bold = not bold
            i += 2
        else:
            out.append(t[i])
            i += 1
    return "".join(out)


def md_to_html(md: str) -> str:
    out, table = [], []

    def flush():
        nonlocal table
        if not table:
            return
        head, *body = [r for r in table if not set(r.replace("|", "").strip()) <= set("-")]
        cells = lambda r: [c.strip() for c in r.strip().strip("|").split("|")]
        out.append("<table><tr>" + "".join(f"<th>{inline(c)}</th>" for c in cells(head)) + "</tr>")
        for r in body:
            out.append("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in cells(r)) + "</tr>")
        out.append("</table>")
        table = []

    for ln in md.splitlines():
        if ln.startswith("|"):
            table.append(ln)
            continue
        flush()
        if ln.startswith("# "):
            out.append(f"<h1>{inline(ln[2:])}</h1>")
        elif ln.startswith("## "):
            out.append(f"<h2>{inline(ln[3:])}</h2>")
        elif ln.startswith("- "):
            out.append(f"<p class='li'>• {inline(ln[2:])}</p>")
        elif ln.strip():
            out.append(f"<p>{inline(ln)}</p>")
    flush()
    return "\n".join(out)


CSS = """
@page { size: A4; margin: 11mm 12mm; }
html { font-family: "Segoe UI", Calibri, Arial, sans-serif; font-size: 9.6pt; line-height: 1.32; color: #111; }
h1 { font-size: 15pt; margin: 0 0 5pt; color: #0b1f3a; }
h2 { font-size: 11.5pt; margin: 9pt 0 3pt; color: #0b1f3a; border-bottom: 1pt solid #c9d3e0; }
p { margin: 0 0 4pt; } p.li { margin-left: 6pt; }
code { font-family: Consolas, "Courier New", monospace; font-size: 8.8pt; background: #eef2f7; padding: 0 2pt; }
table { width: 100%; border-collapse: collapse; margin: 3pt 0 6pt; font-size: 9.2pt; }
th, td { border: 0.6pt solid #888; padding: 3.2pt 4pt; text-align: left; vertical-align: middle; }
th { background: #eef2f7; }
td:nth-child(1) { width: 4%; } td:nth-child(2) { width: 6%; } td:nth-child(4), td:nth-child(5) { width: 13%; }
td:nth-child(6) { width: 6%; text-align: center; } td:nth-child(7) { width: 20%; }
.sheet { page-break-after: always; } .sheet:last-child { page-break-after: auto; }
.pb { page-break-before: always; }
"""


def sheet_html(sid: str) -> str:
    md = sheet_md(sid)
    # Start round 2 on a new page so every sheet is exactly two printed pages.
    parts = md.split("\n## Vòng 2", 1)
    body = md_to_html(parts[0]) + "<div class='pb'></div>" + md_to_html("## Vòng 2" + parts[1])
    return f"<div class='sheet'>{body}</div>"


def build_pdf(n: int) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from build_paper import find_browser  # noqa: E402

    page = "<!doctype html><meta charset='utf-8'><style>" + CSS + "</style>" + "".join(
        sheet_html(f"S{i:02d}") for i in range(1, n + 1))
    with tempfile.TemporaryDirectory() as tmp:
        h = Path(tmp) / "sheets.html"
        h.write_text(page, encoding="utf-8")
        subprocess.run([find_browser(), "--headless=new", "--disable-gpu", "--no-first-run",
                        f"--user-data-dir={Path(tmp) / 'prof'}", "--no-pdf-header-footer",
                        f"--print-to-pdf={PDF}", h.as_uri()], capture_output=True, text=True, timeout=240)


def check(n: int) -> int:
    bad = 0
    for i in range(1, n + 1):
        p = OUT_DIR / f"S{i:02d}.md"
        t = p.read_text(encoding="utf-8") if p.exists() else ""
        problems = []
        if not t:
            problems.append("missing")
        if "ngã trước" not in t:
            problems.append("diacritics lost")
        if "?" in t.replace("`", ""):
            problems.append("contains '?'")
        if f"**{EXPECTED_MARKS}**" not in t:
            problems.append(f"expected mark count != {EXPECTED_MARKS}")
        if problems:
            bad += 1
            print(f"{p.name}: " + ", ".join(problems))
    if PDF.exists():
        try:
            import pymupdf
            d = pymupdf.open(PDF)
            txt = "".join(pg.get_text() for pg in d)
            if "ngã trước" not in txt or txt.count("?") > 2 * n:
                bad += 1
                print(f"{PDF.name}: diacritics lost or too many '?'")
            if d.page_count != 2 * n:
                print(f"{PDF.name}: {d.page_count} pages (expected {2 * n})")
        except ImportError:
            print("pymupdf missing: PDF text not checked")
    print("OK" if not bad else f"{bad} problem file(s)")
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--no-pdf", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if a.check:
        return check(a.n)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for i in range(1, a.n + 1):
        (OUT_DIR / f"S{i:02d}.md").write_text(sheet_md(f"S{i:02d}"), encoding="utf-8", newline="\n")
    print(f"wrote {a.n} sheets in {OUT_DIR}")
    if not a.no_pdf:
        build_pdf(a.n)
        print(f"wrote {PDF}")
    return check(a.n)


if __name__ == "__main__":
    sys.exit(main())
