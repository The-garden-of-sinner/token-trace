"""Bilingual product overview. Reuse the web app's marks without starting the service."""
import ast
from html import escape
from pathlib import Path


def _platforms():
    # Both declarations are literals. Importing the server would load the user's settings.
    source = (Path(__file__).resolve().parents[1] / "trace_server.py").read_text(encoding="utf-8")
    values = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            name = getattr(node.targets[0], "id", None)
            if name in ("PLATFORMS", "PLAT_DEFS_SVG"):
                values[name] = ast.literal_eval(node.value)
    names = {key: full for key, full, _, _ in values["PLATFORMS"]}
    symbols = values["PLAT_DEFS_SVG"].split("<defs>")[1].split("</defs>")[0]
    return names, symbols


def overview(en=False):
    def tr(zh, english):
        return english if en else zh

    def variant(regular, compact):
        return (f'<tspan class="wide">{escape(regular)}</tspan>'
                f'<tspan class="small">{escape(compact)}</tspan>')

    names, symbols = _platforms()
    # Source ports share their color with the corresponding trace into the index.
    sources = [
        ("workbuddy", "#5ae1c4", "M284 89H306C363 89 350 155 426 155"),
        ("codex", "#b0dfff", "M284 145H312C362 145 353 177 420 177"),
        ("dsh", "#86adff", "M284 201H422"),
        ("antigravity", "#c2a3ff", "M284 257H308C359 257 357 222 436 222"),
        ("zcode", "#ffc27c", "M284 313H306C367 313 359 244 463 244"),
    ]
    if names.keys() != {key for key, _, _ in sources}:
        raise ValueError("Review the overview layout after changing PLATFORMS")

    title = tr("Token Trace · 跨平台工作接续与会话审计",
               "Token Trace · Cross-agent handoffs and session review")
    desc = tr("本机五个平台的会话由 tt 只读索引。Codex 和 WorkBuddy 可相互核对改动和测试，开发者可查阅原文与用量。",
              "A read-only index of five local session sources. Agents can review each other's changes and test results. Developers can inspect the same records and usage.")
    out = [f"""<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
    width="1080" height="380" viewBox="0 0 1080 380" role="img" aria-labelledby="title desc">
<title id="title">{title}</title>
<desc id="desc">{desc}</desc>
<defs>
{symbols}
<linearGradient id="bg" x2="1" y2=".55">
  <stop stop-color="#101f31"/><stop offset="1" stop-color="#0b1627"/>
</linearGradient>
<radialGradient id="halo">
  <stop stop-color="#157d90" stop-opacity=".42"/><stop offset="1" stop-color="#157d90" stop-opacity="0"/>
</radialGradient>
<pattern id="grid" width="23" height="23" patternUnits="userSpaceOnUse">
  <circle cx="2" cy="2" r="1" fill="#639bb7" opacity=".24"/>
</pattern>
<linearGradient id="glass" x2=".9" y2="1">
  <stop stop-color="#18736f"/><stop offset=".5" stop-color="#145763"/><stop offset="1" stop-color="#13344c"/>
</linearGradient>
<linearGradient id="side">
  <stop stop-color="#166768"/><stop offset=".49" stop-color="#113d50"/>
  <stop offset=".51" stop-color="#102e47"/><stop offset="1" stop-color="#125367"/>
</linearGradient>
<linearGradient id="top" x2=".9" y2=".8">
  <stop stop-color="#248eab"/><stop offset=".5" stop-color="#1967ae"/><stop offset="1" stop-color="#224e90"/>
</linearGradient>
<linearGradient id="panel">
  <stop stop-color="#182e45"/><stop offset="1" stop-color="#102135"/>
</linearGradient>
<path id="lid" d="M-108 -8 -15 -55Q0 -63 15 -55L108 -8Q123 0 108 8L15 55Q0 63 -15 55L-108 8Q-123 0 -108 -8Z"/>
<g id="base" stroke="#529caa" stroke-width="1.5">
  <path d="M-115.5 0V18Q-115.5 23 -108 27L-15 74Q0 82 15 74L108 27Q115.5 23 115.5 18V0Z" fill="url(#side)"/>
  <use xlink:href="#lid" fill="url(#glass)" stroke="#78d5d1"/>
  <path d="M-94 25l23 12m7 3 12 6" stroke="#81dfce" stroke-width="4" stroke-linecap="round"/>
  <path d="M61 42l2 -1m9 -5 2 -1m9 -5 2 -1" stroke="#ffcc87" stroke-width="5" stroke-linecap="round"/>
</g>
</defs>
<style>
text{{font-family:Inter, "Segoe UI", Arial, "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;fill:#eff8ff}}
.source{{font-size:19px;font-weight:600}}
.heading{{font-size:23px;font-weight:700}}
.note{{font-size:18px;fill:#c4d5e6}}
.hint{{font-size:17px;fill:#b0c9d9}}
.small{{display:none}}
@media (max-width:680px){{
  .wide{{display:none}}
  .small{{display:inline}}
  .source{{font-size:30px}}
  .heading{{font-size:34px}}
  .brand{{font-size:39px}}
  .hint{{font-size:30px}}
  .note{{font-size:30px}}
}}
</style>
<rect width="1080" height="380" rx="20" fill="url(#bg)"/>
<rect width="1080" height="380" rx="20" fill="url(#grid)"/>
<ellipse cx="490" cy="182" rx="270" ry="195" fill="url(#halo)"/>
<text class="heading" x="35" y="48">{variant(tr("本机会话记录", "Local sessions"), tr("本机会话", "Sessions"))}</text>"""]
    for i, (key, color, path) in enumerate(sources):
        y = 89 + 56 * i
        label = variant(names[key], "DSH") if key == "dsh" else escape(names[key])
        out.append(f"""<g color="{color}">
  <use xlink:href="#tt-p-{key}" x="35" y="{y-17}" width="34" height="34"/>
  <text class="source" x="84" y="{y+7}">{label}</text>
  <path d="{path}" stroke="{color}" opacity=".8" stroke-width="2.4" fill="none"/>
  <circle cx="284" cy="{y}" r="4" fill="{color}"/>
</g>""")
    out.append(f"""<g fill="none" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">
  <path d="M560 154H596C643 154 624 101 670 101H690m-9 -8 9 8-9 8" stroke="#64dfc5"/>
  <path d="M570 213H596C643 213 624 279 670 279H690m-9 -8 9 8-9 8" stroke="#ffbf79"/>
</g>
<g transform="translate(490 123)">
  <use xlink:href="#base" y="78"/>
  <use xlink:href="#base" y="39"/>
  <use xlink:href="#base"/>
  <use xlink:href="#lid" fill="url(#top)" stroke="#86d3ff" stroke-width="2"/>
  <use xlink:href="#lid" fill="none" stroke="#bfedff" opacity=".23" transform="scale(.88)"/>
  <g stroke="#f6fcff" stroke-width="6" stroke-linecap="round" stroke-linejoin="round" fill="#f6fcff">
    <path d="M-62 9l39 -25 30 21 30 -23 27 14" fill="none"/>
    <circle cx="-62" cy="9" r="3"/><circle cx="-23" cy="-16" r="3"/>
    <circle cx="7" cy="5" r="3"/><circle cx="37" cy="-18" r="3"/>
    <circle cx="64" cy="-4" r="8" stroke="none" fill="#ffbe65"/>
  </g>
  <path d="M-35 20h29m-19 9h27m-16 9h28" fill="none" stroke="#bbe8ff" stroke-width="3.5" stroke-linecap="round"/>
</g>
<text class="brand" x="490" y="316" font-size="32" font-weight="700" text-anchor="middle">Token Trace</text>
<g class="wide" transform="translate({406 if en else 427} 335)" stroke="#9fcadb" fill="none" stroke-width="2">
  <rect x="0" y="0" width="14" height="11" rx="2"/><path d="M3 0v-4a4 4 0 0 1 8 0V0"/>
</g>
<text x="490" y="357" class="small hint" text-anchor="middle">{tr("只读索引", "Read only")}</text>
<text x="{430 if en else 452}" y="347" class="wide hint">{tr("本地只读索引", "Read-only index")}</text>
<g transform="translate(705 27)">
  <rect width="348" height="148" rx="17" fill="url(#panel)" stroke="#356270" stroke-width="1.5"/>
  <g transform="translate(22 20)" stroke="#6de5c8" fill="none" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round">
    <rect x="0" y="1" width="32" height="27" rx="5"/><path d="m7 9 5 5-5 5m10 0h7"/>
  </g>
  <text class="heading" x="69" y="43" style="fill:#7fe9cf">{variant(tr("Agent 跨平台接续", "Agent handoffs"), tr("Agent 接续", "Agents"))}</text>
  <g class="small">
    <text class="note" x="22" y="87">{tr("跨平台核对改动", "Review edits")}</text>
    <text class="note" x="22" y="126">{tr("复查测试结果", "Verify test results")}</text>
  </g>
  <g class="wide">
  <use xlink:href="#tt-p-codex" x="22" y="64" width="25" height="25" color="#b0dfff"/>
  <text class="note" x="56" y="83">{tr("Codex 复查 WorkBuddy 的改动", "Codex checks WorkBuddy edits")}</text>
  <use xlink:href="#tt-p-workbuddy" x="23" y="102" width="22" height="22" color="#5ae1c4"/>
  <text class="note" x="56" y="120">{tr("WorkBuddy 核对 Codex 测试结果", "WorkBuddy checks Codex tests")}</text>
  </g>
</g>
<g transform="translate(705 205)">
  <rect width="348" height="148" rx="17" fill="url(#panel)" stroke="#645444" stroke-width="1.5"/>
  <g transform="translate(23 20)" stroke="#ffc27c" fill="none" stroke-width="2.6" stroke-linecap="round">
    <circle cx="15" cy="7" r="7"/><path d="M1 29c0-15 28-15 28 0"/>
  </g>
  <text class="heading" x="69" y="43" style="fill:#ffcd93">{variant(tr("开发者查阅与审计", "Developer review"), tr("开发者审计", "Developers"))}</text>
  <g class="small">
    <text class="note" x="22" y="87">{tr("查看命令与输出", "Inspect commands")}</text>
    <text class="note" x="22" y="126">{tr("分析 Token 用量", "Track token usage")}</text>
  </g>
  <g class="wide">
  <g fill="none" stroke="#abc6dc" stroke-width="2.3" stroke-linecap="round">
    <circle cx="32" cy="74" r="7.5"/><path d="M38 80l6 6"/>
    <path d="M26 121v-8m8 8v-17m8 17v-12" stroke-width="4"/>
  </g>
  <text class="note" x="56" y="83">{tr("回看命令、补丁与原始输出", "Inspect commands and output")}</text>
  <text class="note" x="56" y="120">{tr("分析 Token 用量与缓存命中率", "Trace token use and cache hits")}</text>
  </g>
</g>
</svg>
""")
    return "\n".join(out)
