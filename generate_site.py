"""Generate static HTML site under docs/ from the scansion CSVs."""
import csv
import html
from pathlib import Path

ROOT = Path(__file__).parent
MASTER_CSV = ROOT / "tables" / "table_master_play_metrics_basic.csv"
OUTPUT_DIR = ROOT / "output"
DOCS = ROOT / "docs"
PLAYS_DIR = DOCS / "plays"

DATATABLES_HEAD = """\
<link rel="stylesheet" href="https://cdn.datatables.net/2.1.8/css/dataTables.dataTables.min.css">
<script src="https://code.jquery.com/jquery-3.7.1.min.js"></script>
<script src="https://cdn.datatables.net/2.1.8/js/dataTables.min.js"></script>
"""

CENTER_LINK = '<a class="dhec-home" href="https://www.digihumeng.org/">Digital Humanities Engineering Center<span aria-hidden="true">↗</span></a>'

PAGE_CSS = """\
<style>
  :root { --fg:#222; --muted:#666; --link:#0b5fff; --border:#e3e3e3; --bg:#fafafa; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
         margin: 0; color: var(--fg); background: var(--bg); line-height: 1.5; }
  .dhec-home {
      display: flex; align-items: center; gap: 6px; box-sizing: border-box;
      min-height: 36px; padding: 7px max(clamp(16px, 4vw, 2rem), (100% - 1400px) / 2);
      background: #852c32; color: #fff; text-decoration: none;
      font: 600 14px/1.4 system-ui, sans-serif;
  }
  .dhec-home:hover, .dhec-home:focus-visible { text-decoration: underline; text-underline-offset: 3px; }
  .dhec-home:focus-visible { outline: 2px solid white; outline-offset: -4px; }
  @media (max-width: 600px) { .dhec-home { font-size: 13px; } }
  .wrap { max-width: 1400px; margin: 0 auto; padding: clamp(16px, 4vw, 2rem); }
  .dt-container { overflow-x: auto; }
  footer { overflow-wrap: anywhere; }
  h1 { margin: 0 0 .25rem; font-size: 1.6rem; }
  .sub { color: var(--muted); margin-bottom: 1.5rem; }
  a { color: var(--link); text-decoration: none; }
  a:hover { text-decoration: underline; }
  table.dataTable { background: white; border: 1px solid var(--border); }
  table.dataTable thead th { background: #f1f3f5; font-weight: 600; }
  table.dataTable tbody td { vertical-align: top; }
  .nowrap { white-space: nowrap; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.85em; }
  .back { display: inline-block; margin-bottom: 1rem; }
  footer { margin-top: 2rem; color: var(--muted); font-size: .85rem; }
</style>
"""


def esc(value: str) -> str:
    return html.escape("" if value is None else str(value))


def render_index(rows: list[dict]) -> str:
    headers = [
        ("Play", False), ("TCP", False), ("N lines", True),
        ("% iambic pentameter", True), ("% iambic pentameter (feminine)", True),
        ("% other meter", True), ("% syllables = 10 (with contraction)", True),
        ("% syllables = 11 (with contraction)", True),
        ("% syllables ≤ 9 (with contraction)", True),
        ("% syllables ≥ 12 (with contraction)", True),
        ("Mean syllables (with contraction)", True), ("Feminine ending %", True),
    ]
    body_rows = []
    for r in rows:
        tcp = r["TCP"]
        play_link = f'<a href="plays/{esc(tcp)}.html">{esc(r["Play"])}</a>'
        cells = [play_link, esc(tcp)]
        for col, _numeric in headers[2:]:
            cells.append(esc(r[col]))
        body_rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")

    thead = "<tr>" + "".join(f"<th>{esc(h)}</th>" for h, _ in headers) + "</tr>"
    table = (
        '<table id="plays" class="display compact" style="width:100%">'
        f'<thead>{thead}</thead><tbody>{"".join(body_rows)}</tbody></table>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Shakespeare Computational Scansion</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
{DATATABLES_HEAD}{PAGE_CSS}
</head>
<body>
{CENTER_LINK}
<div class="wrap">
  <h1>Shakespeare Computational Scansion</h1>
  <p class="sub">Per-play prosodic metrics across the Shakespeare First Folio. Click a play to see line-by-line scansion.</p>
  {table}
  <footer>Source: <a href="https://github.com/hkim1596/Shakespeare-Computational-Scansion">github.com/hkim1596/Shakespeare-Computational-Scansion</a></footer>
</div>
<script>
$(function () {{
  $('#plays').DataTable({{
    pageLength: 25,
    order: [[0, 'asc']],
    columnDefs: [{{ targets: [2,3,4,5,6,7,8,9,10,11], className: 'dt-right' }}]
  }});
}});
</script>
</body>
</html>
"""


def render_play(tcp: str, play_title: str, rows: list[dict], columns: list[str]) -> str:
    body_rows = []
    for r in rows:
        cells = []
        for col in columns:
            v = esc(r.get(col, ""))
            if col == "Stress pattern (0/1)":
                cells.append(f'<td class="mono nowrap">{v}</td>')
            elif col in ("Act", "Scene", "Total syllables (no contraction)",
                         "Total syllables (with contraction)", "Caesura position"):
                cells.append(f'<td class="nowrap">{v}</td>')
            else:
                cells.append(f"<td>{v}</td>")
        body_rows.append("<tr>" + "".join(cells) + "</tr>")

    thead = "<tr>" + "".join(f"<th>{esc(c)}</th>" for c in columns) + "</tr>"
    table = (
        '<table id="lines" class="display compact" style="width:100%">'
        f'<thead>{thead}</thead><tbody>{"".join(body_rows)}</tbody></table>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{esc(play_title)} — Scansion</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
{DATATABLES_HEAD}{PAGE_CSS}
</head>
<body>
{CENTER_LINK}
<div class="wrap">
  <a class="back" href="../index.html">← All plays</a>
  <h1>{esc(play_title)}</h1>
  <p class="sub">{esc(tcp)} · {len(rows)} lines</p>
  {table}
  <footer>Source: <a href="https://github.com/hkim1596/Shakespeare-Computational-Scansion">github.com/hkim1596/Shakespeare-Computational-Scansion</a></footer>
</div>
<script>
$(function () {{
  $('#lines').DataTable({{
    pageLength: 25,
    order: [],
    deferRender: true,
    columnDefs: [{{ targets: '_all', defaultContent: '' }}]
  }});
}});
</script>
</body>
</html>
"""


def main() -> None:
    DOCS.mkdir(exist_ok=True)
    PLAYS_DIR.mkdir(exist_ok=True)

    with MASTER_CSV.open(newline="", encoding="utf-8") as fh:
        master_rows = list(csv.DictReader(fh))
    master_rows = [r for r in master_rows if r.get("TCP")]
    master_rows.sort(key=lambda r: r["Play"].lstrip("0123456789 ").lower())

    (DOCS / "index.html").write_text(render_index(master_rows), encoding="utf-8")
    print(f"wrote docs/index.html  ({len(master_rows)} plays)")

    for r in master_rows:
        tcp = r["TCP"]
        csv_path = OUTPUT_DIR / f"{tcp}.csv"
        if not csv_path.exists():
            print(f"  skip {tcp}: {csv_path.name} not found")
            continue
        with csv_path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            columns = reader.fieldnames or []
            rows = list(reader)
        out_path = PLAYS_DIR / f"{tcp}.html"
        out_path.write_text(render_play(tcp, r["Play"], rows, columns), encoding="utf-8")
        print(f"  wrote {out_path.relative_to(ROOT)}  ({len(rows)} lines)")


if __name__ == "__main__":
    main()
