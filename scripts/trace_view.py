"""把 console exporter 抓到的 span JSON 渲染成一张自包含的瀑布图 HTML。

为什么不是直接接 Jaeger/Phoenix：那些要起容器。这张 HTML 是「零依赖验收」——
双击就能看到一次上传 + 一次问答的完整链路，卡在哪一段一眼就看得出来。
数据格式仍是 OTLP，切到 Phoenix 时这份渲染直接丢掉，不用改埋点。

用法：python scripts/trace_view.py <spans.json> [out.html]
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime

KIND_COLOR = {
    "CHAIN": "#3b82f6",
    "RETRIEVER": "#10b981",
    "RERANKER": "#f59e0b",
    "EMBEDDING": "#8b5cf6",
    "LLM": "#ef4444",
    "TOOL": "#06b6d4",
    "AGENT": "#ec4899",
}

SKIP_ATTR = {
    "openinference.span.kind",
    "retrieval.documents.0.document.content",
}


def load_spans(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    dec = json.JSONDecoder()
    spans, i = [], 0
    while i < len(raw):
        j = raw.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(raw, j)
        except ValueError:
            i = j + 1
            continue
        if isinstance(obj, dict) and "name" in obj and "context" in obj:
            spans.append(obj)
            i = end
        else:
            i = j + 1
    return spans


def ms(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000


def build_traces(spans: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for s in spans:
        groups.setdefault(s["context"]["trace_id"], []).append(s)

    traces = []
    for tid, group in groups.items():
        start = min(ms(s["start_time"]) for s in group)
        end = max(ms(s["end_time"]) for s in group)
        children: dict[str, list] = {}
        for s in group:
            children.setdefault(s.get("parent_id") or "", []).append(s)
        for v in children.values():
            v.sort(key=lambda x: ms(x["start_time"]))

        rows: list[dict] = []

        def walk(span, depth: int, _rows=rows, _kids=children, _start=start):
            attrs = span.get("attributes") or {}
            _rows.append(
                {
                    "name": span["name"],
                    "depth": depth,
                    "kind": attrs.get("openinference.span.kind", ""),
                    "offset": ms(span["start_time"]) - _start,
                    "dur": ms(span["end_time"]) - ms(span["start_time"]),
                    "attrs": {k: v for k, v in attrs.items() if k not in SKIP_ATTR},
                }
            )
            for c in _kids.get(span["context"]["span_id"], []):
                walk(c, depth + 1)

        for root in children.get("", []):
            walk(root, 0)

        root = rows[0]["name"] if rows else "?"
        traces.append(
            {
                "id": tid,
                "total": end - start,
                "rows": rows,
                "root": root,
                "title": {"chat": "一次问答", "ingest.document": "一次建库"}.get(root, root),
            }
        )
    traces.sort(key=lambda t: t["total"], reverse=True)
    return traces


def render(traces: list[dict]) -> str:
    data = json.dumps(traces, ensure_ascii=False)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>矿脉 · 调用链</title>
<style>
  :root {{ --ink:#1a2438; --muted:#5a6472; --line:#e3e9f2; --bg:#f7f9fc; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:28px 32px; background:var(--bg); color:var(--ink);
         font:14px/1.55 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  h1 {{ font-size:19px; margin:0 0 4px; }}
  .sub {{ color:var(--muted); font-size:12.5px; margin-bottom:22px; }}
  .trace {{ background:#fff; border:1px solid var(--line); border-radius:10px;
            margin-bottom:18px; overflow:hidden; }}
  .thead {{ display:flex; align-items:center; gap:12px; padding:12px 16px;
            border-bottom:1px solid var(--line); background:#fbfcfe; }}
  .thead b {{ font-size:14.5px; }}
  .tid {{ font-family:ui-monospace,Consolas,monospace; font-size:11.5px;
          color:var(--muted); background:#eef2f8; padding:2px 7px; border-radius:5px; }}
  .tot {{ margin-left:auto; font-weight:600; font-variant-numeric:tabular-nums; }}
  .grid {{ padding:10px 16px 16px; }}
  .row {{ display:grid; grid-template-columns:minmax(180px,300px) 84px 1fr;
          align-items:center; gap:10px; height:30px; }}
  .row:hover {{ background:#f3f7ff; }}
  .nm {{ font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
         padding-left:calc(var(--d,0) * 20px); }}
  .k {{ display:inline-block; font-size:10px; padding:1px 0; border-radius:4px; width:80px;
        text-align:center; color:#fff; margin-right:8px; vertical-align:1px; }}
  .dur {{ font-family:ui-monospace,Consolas,monospace; font-size:12px;
          color:var(--muted); text-align:right; font-variant-numeric:tabular-nums; }}
  .bar {{ position:relative; height:16px; }}
  .bar i {{ position:absolute; top:0; height:16px; border-radius:3px; opacity:.85; }}
  .bar i:hover {{ opacity:1; }}
  .meta {{ padding:2px 0 10px 26px; font-size:11.5px; color:var(--muted);
           font-family:ui-monospace,Consolas,monospace; display:none; }}
  .row.open + .meta {{ display:block; }}
  .row {{ cursor:pointer; }}
</style></head><body>
<h1>矿脉 · 一次上传 / 一次问答的完整调用链</h1>
<div class="sub">数据来自 OpenTelemetry span（console exporter）· 点击任意行看属性 · 条形长度 = 耗时占整条 trace 的比例</div>
<div id="app"></div>
<script>
const DATA = {data};
const COLOR = {json.dumps(KIND_COLOR)};
const app = document.getElementById('app');
DATA.forEach(t => {{
  const box = document.createElement('div'); box.className = 'trace';
  const head = document.createElement('div'); head.className = 'thead';
  head.innerHTML = `<b>${{t.title}}</b><span class="tid">${{t.root}} · ${{t.id.slice(2,10)}}</span>
    <span class="tot">${{t.total.toFixed(1)}} ms · ${{t.rows.length}} spans</span>`;
  box.appendChild(head);
  const grid = document.createElement('div'); grid.className = 'grid';
  t.rows.forEach(r => {{
    const row = document.createElement('div'); row.className = 'row';
    row.style.setProperty('--d', r.depth);
    const c = COLOR[r.kind] || '#94a3b8';
    const nm = document.createElement('div'); nm.className = 'nm';
    nm.title = r.name;
    nm.innerHTML = (r.kind ? `<span class="k" style="background:${{c}}">${{r.kind}}</span>` : '')
      + r.name;
    const dur = document.createElement('div'); dur.className = 'dur';
    dur.textContent = r.dur < 0.05 ? '<0.1 ms' : r.dur.toFixed(1) + ' ms';
    const bar = document.createElement('div'); bar.className = 'bar';
    const i = document.createElement('i');
    const total = t.total || 1;
    i.style.left = (r.offset / total * 100) + '%';
    i.style.width = Math.max(r.dur / total * 100, 0.35) + '%';
    i.style.background = c;
    bar.appendChild(i);
    row.append(nm, dur, bar);
    const meta = document.createElement('div'); meta.className = 'meta';
    meta.textContent = Object.keys(r.attrs).length
      ? Object.entries(r.attrs).map(([k, v]) =>
          k + ' = ' + (typeof v === 'number' ? v : String(v).slice(0, 120))).join('\\n')
      : '(无属性)';
    meta.style.whiteSpace = 'pre';
    row.onclick = () => row.classList.toggle('open');
    grid.append(row, meta);
  }});
  box.appendChild(grid); app.appendChild(box);
}});
</script></body></html>"""


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    src = sys.argv[1]
    out = (
        sys.argv[2]
        if len(sys.argv) > 2
        else os.path.join(os.path.dirname(os.path.abspath(src)), "trace-view.html")
    )
    traces = build_traces(load_spans(src))
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(render(traces))
    print(f"已生成 {out}（{len(traces)} 条 trace）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
