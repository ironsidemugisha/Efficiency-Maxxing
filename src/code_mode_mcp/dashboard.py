"""Usage dashboard: a single static HTML page built from the run log.

  maxx dashboard            # writes ~/.config/maxx/dashboard.html and opens it
"""
from __future__ import annotations

import html
import time
import webbrowser
from collections import defaultdict
from pathlib import Path

from . import approvals, runlog, scheduler
from .config import HOME_DIR


def _money(x: float) -> str:
    if x == 0:
        return "$0"
    return f"${x:,.4f}" if x < 1 else f"${x:,.2f}"


def _dur(s: float) -> str:
    if s < 60:
        return f"{s:.1f}s"
    if s < 3600:
        return f"{s / 60:.1f}m"
    return f"{s / 3600:.1f}h"


def summarize(runs: list[dict]) -> dict:
    n = len(runs)
    return {
        "runs": n,
        "ok": sum(r.get("ok", False) for r in runs),
        "cost": sum(r.get("cost_usd", 0) for r in runs),
        "baseline": sum(r.get("baseline_cost_usd", 0) for r in runs),
        "saved": sum(r.get("saved_usd", 0) for r in runs),
        "saved_s": sum(r.get("saved_seconds", 0) for r in runs),
        "tool_calls": sum(r.get("tool_calls", 0) for r in runs),
        "cache_hits": sum(r.get("cache_hit", False) for r in runs),
        "scheduled": sum(r.get("source") == "schedule" for r in runs),
        "held": sum(r.get("held_writes", 0) for r in runs),
    }


def _bars(runs: list[dict], days: int = 14) -> str:
    """Inline SVG: per day, actual cost vs estimated normal-loop cost."""
    today = time.localtime()
    start = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1)) - (days - 1) * 86400
    cost, base = defaultdict(float), defaultdict(float)
    for r in runs:
        d = int((r["ts"] - start) // 86400)
        if 0 <= d < days:
            cost[d] += r.get("cost_usd", 0)
            base[d] += r.get("baseline_cost_usd", 0)
    top = max([*base.values(), *cost.values(), 1e-9])
    w, h, pad, bw = 640, 160, 24, 640 / days
    parts = [f'<svg viewBox="0 0 {w} {h + pad}" role="img" aria-label="Daily cost vs normal tool loop" class="chart">']
    for d in range(days):
        x = d * bw
        bh = base[d] / top * h
        ch = cost[d] / top * h
        day = time.strftime("%b %d", time.localtime(start + d * 86400))
        parts.append(f'<rect x="{x + bw * .12:.1f}" y="{h - bh:.1f}" width="{bw * .36:.1f}" height="{bh:.1f}" '
                     f'class="b-base"><title>{day}: normal loop est. {_money(base[d])}</title></rect>')
        parts.append(f'<rect x="{x + bw * .52:.1f}" y="{h - ch:.1f}" width="{bw * .36:.1f}" height="{max(ch, 0):.1f}" '
                     f'class="b-cost"><title>{day}: maxx {_money(cost[d])}</title></rect>')
        if d % 2 == 0:
            parts.append(f'<text x="{x + bw / 2:.1f}" y="{h + 16}" class="axis">{day}</text>')
    parts.append(f'<line x1="0" y1="{h}" x2="{w}" y2="{h}" class="base-line"/></svg>')
    return "".join(parts)


def render(runs: list[dict] | None = None) -> str:
    runs = runlog.read_runs() if runs is None else runs
    s = summarize(runs)
    pct = (1 - s["cost"] / s["baseline"]) * 100 if s["baseline"] else 0
    e = html.escape
    tiles = [
        ("Runs", f"{s['runs']:,}", f"{s['ok']:,} succeeded" + (f", {s['scheduled']} scheduled" if s["scheduled"] else "")),
        ("Spent", _money(s["cost"]), f"{s['tool_calls']:,} tool calls"),
        ("Saved (est.)", _money(s["saved"]), f"{pct:.0f}% less than the normal tool loop" if s["baseline"] else "no runs yet"),
        ("Time saved (est.)", _dur(s["saved_s"]), f"{s['cache_hits']} runs from the script cache"),
    ]
    rows = []
    for r in reversed(runs[-60:]):
        status = "ok" if r.get("ok") else "failed"
        note = r.get("error") or (f"{r['held_writes']} write(s) held" if r.get("held_writes") else "")
        rows.append(
            f"<tr><td>{time.strftime('%b %d %H:%M', time.localtime(r['ts']))}</td>"
            f"<td>{e(r.get('name') or '-')}</td><td>{e(r.get('source', ''))}</td>"
            f"<td><span class='pill {status}'>{status}</span></td>"
            f"<td class='num'>{r.get('seconds', 0):.1f}s</td><td class='num'>{r.get('tool_calls', 0)}</td>"
            f"<td class='num'>{_money(r.get('cost_usd', 0))}</td><td class='num'>{_money(r.get('saved_usd', 0))}</td>"
            f"<td class='note'>{e(note or '')}</td></tr>")
    scheds = scheduler.list_schedules()
    sched_html = "".join(f"<li><b>{e(n)}</b> · {e(v['spec'])} <span class='muted'>({e(v['backend'])})</span></li>"
                         for n, v in scheds.items()) or "<li class='muted'>None. Add one: <code>maxx schedule NAME daily 8am</code></li>"
    pend = approvals.load_pending()
    pend_html = "".join(f"<li><code>{e(p['id'])}</code> {e(p['tool'])} <span class='muted'>from {e(p.get('source') or '?')}</span></li>"
                        for p in pend[-20:]) or "<li class='muted'>Nothing waiting.</li>"
    tile_html = "".join(f"<div class='tile'><div class='k'>{e(k)}</div><div class='v'>{e(v)}</div>"
                        f"<div class='s'>{e(sub)}</div></div>" for k, v, sub in tiles)
    empty = "" if runs else "<p class='muted'>No runs logged yet. Run something with <code>maxx run NAME</code> or say “maxx it” in Claude.</p>"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>maxx dashboard</title>
<style>
:root{{--bg:#f7f7f5;--card:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e4e4df;--accent:#2f6fde;--base:#c9c9c2;--ok:#1f8a4c;--bad:#c2410c}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151514;--card:#1f1f1d;--ink:#ecece8;--muted:#9a9a93;--line:#30302d;--accent:#6ea0ff;--base:#4a4a45;--ok:#4cc27e;--bad:#ff8a5c}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}}
main{{max-width:1080px;margin:0 auto;padding:28px 16px 48px}}h1{{font-size:22px;margin:0 0 4px}}h2{{font-size:15px;margin:28px 0 10px}}
.muted{{color:var(--muted)}}.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-top:18px}}
.tile,.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}}
.k{{color:var(--muted);font-size:13px}}.v{{font-size:26px;font-weight:650;margin:2px 0}}.s{{color:var(--muted);font-size:12.5px}}
.chart{{width:100%;height:auto}}.b-base{{fill:var(--base)}}.b-cost{{fill:var(--accent)}}.axis{{fill:var(--muted);font-size:10px;text-anchor:middle}}.base-line{{stroke:var(--line)}}
.legend span{{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 6px 0 14px;vertical-align:-1px}}
.cols{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}@media (max-width:720px){{.cols{{grid-template-columns:1fr}}}}
ul{{margin:0;padding-left:18px}}code{{font-size:12.5px}}
.tablewrap{{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}th,td{{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}}
th{{color:var(--muted);font-weight:500}}.num{{text-align:right;font-variant-numeric:tabular-nums}}.note{{white-space:normal;color:var(--muted);max-width:280px}}
.pill{{padding:1px 8px;border-radius:99px;font-size:12px}}.pill.ok{{color:var(--ok);border:1px solid var(--ok)}}.pill.failed{{color:var(--bad);border:1px solid var(--bad)}}
footer{{margin-top:24px;font-size:12px;color:var(--muted)}}
</style></head><body><main>
<h1>maxx dashboard</h1><div class="muted">Updated {time.strftime('%a %b %d, %H:%M')} · {s['runs']:,} runs logged</div>
{empty}<div class="tiles">{tile_html}</div>
<h2>Daily cost, last 14 days</h2><div class="card">{_bars(runs)}
<div class="legend muted"><span style="background:var(--base)"></span>normal tool loop (est.)<span style="background:var(--accent)"></span>maxx</div></div>
<div class="cols"><div><h2>Schedules</h2><div class="card"><ul>{sched_html}</ul></div></div>
<div><h2>Waiting for your approval</h2><div class="card"><ul>{pend_html}</ul>
<div class="muted" style="margin-top:8px">Approve with <code>maxx approve all</code> or reject with <code>maxx reject all</code>.</div></div></div></div>
<h2>Recent runs</h2><div class="tablewrap"><table><thead><tr><th>When</th><th>Workflow</th><th>Source</th><th>Status</th>
<th class="num">Time</th><th class="num">Tool calls</th><th class="num">Cost</th><th class="num">Saved (est.)</th><th>Note</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<footer>“Saved” compares each run with an estimate of the normal tool-calling loop for the same number of tool calls
(calibrated on benchmark v2: about $0.0034 + $0.0012 per call and 2.6 s + 0.37 s per call on Sonnet 5.5). It is an estimate, not a measurement.</footer>
</main></body></html>"""


def build(open_browser: bool = True) -> Path:
    path = HOME_DIR / "dashboard.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render())
    if open_browser:
        webbrowser.open(path.as_uri())
    return path
