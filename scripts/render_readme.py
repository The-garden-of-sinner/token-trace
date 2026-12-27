"""Render the README trace from the fixed checkout example, without reading local sessions."""
from html import escape
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import demo
from scripts.readme_overview import overview


def diagram(en=False):
    d = demo.sample()
    steps = demo.walkthrough(d)["steps"]
    local, ci = steps[-2:]
    if local["status"] != "ok" or not ci["result_has_failure"] or steps[0]["status"] != "failed":
        raise ValueError("Review the demo outcomes before updating the diagram")

    def tr(zh, english):
        return english if en else zh

    def line(idx, match):
        return next(row.strip() for row in d["ctx"][idx]["t"].splitlines() if match in row)

    def command(i):
        return json.loads(d["ctx"][i]["t"])["command"]

    path = json.loads(d["ctx"][57]["t"])["file_path"]
    rows = [
        (command(54).split(" -count")[0] + " …", line(55, "expected single"),
         tr("曾失败", "FAILED"), "#ff9e9d", "#432838"),
        ("Edit  " + path, line(58, "group.Do"),
         tr("有差异", "DIFF"), "#9bcaff", "#213853"),
        (command(62), "  ".join(line(63, "internal/cache").split()[:3]),
         tr("本地通过", "LOCAL PASS"), "#78e7c5", "#103e3b"),
        (command(72), line(73, "--- FAIL"),
         tr("待核对", "CHECK CI"), "#ffd293", "#493723"),
    ]
    title = tr("本地测试通过，CI 仍有失败记录", "Local tests passed. The CI log still shows a failure.")
    out = [f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 514" width="960" height="514" role="img" aria-labelledby="title">
<title id="title">{title}</title>
<style>
text{{fill:#e6edf5;font:500 20px "DejaVu Sans",sans-serif}}
.mono{{font:17px "DejaVu Sans Mono",monospace}}
.cmd{{font:bold 19px "DejaVu Sans Mono",monospace}}
.label{{font:600 16px "DejaVu Sans",sans-serif}}
</style>
<rect width="960" height="514" rx="18" fill="#101a29"/>
<path d="M0 74H960M0 434H960" stroke="#344454"/>
<g transform="translate(31 28)" stroke="#73e1c3" stroke-width="3.4" stroke-linecap="round" fill="none">
<path d="m0 1 9 9-9 9M15 19h12"/></g>
<text x="76" y="45" class="cmd">tt handoff</text>
<text x="231" y="45" style="fill:#6e889e">/</text>
<text x="259" y="45">WorkBuddy</text>
<path d="M395 37h55l-7-6m7 6-7 6" stroke="#73e1c3" stroke-width="2" fill="none"/>
<text x="467" y="45">Codex</text>
<text x="927" y="44" text-anchor="end" class="label" style="fill:#a3b7ca">{tr("订单服务 · 虚构样本", "Checkout service · fictional")}</text>
<path d="M41 113V380" stroke="#3c5069" stroke-width="2"/>"""]
    for i, (step, (request, output, label, color, bg)) in enumerate(zip(steps, rows)):
        yy = 116 + i*88
        refs = f'#{step["idx"]} → #{step["result_idx"]}'
        out.append(f"""<g transform="translate(0 {yy})">
<circle cx="41" r="10" fill="#101a29" stroke="{color}" stroke-width="2"/><circle cx="41" r="4" fill="{color}"/>
<text x="66" y="6" class="mono" style="fill:{color}">{refs}</text>
<text x="199" y="6" class="cmd">{escape(request)}</text>
<path d="M201 22v12h14" fill="none" stroke="#60778d" stroke-width="2"/>
<text x="227" y="40" class="mono" style="fill:#b4c7db">{escape(output)}</text>
<rect x="797" y="-17" width="132" height="34" rx="7" fill="{bg}"/>
<text x="863" y="6" class="label" text-anchor="middle" style="fill:{color}">{label}</text>
</g>""")
    out.append(f"""<text x="32" y="481" class="label" style="fill:#78e7c5">{tr("下一步", "NEXT")}</text>
<text x="118" y="482">{tr("对照 #79 → #80 的本地提交，核实 CI 运行 18427 测了哪个版本。", "Compare local commits (#79 → #80) with the revision tested in CI run 18427.")}</text>
</svg>
""")
    return "\n".join(out)


if __name__ == "__main__":
    for name, draw in (("overview", overview), ("demo-trace", diagram)):
        for en, suffix in ((False, ".svg"), (True, ".en.svg")):
            (ROOT/"docs"/"figure"/(name + suffix)).write_bytes(draw(en).encode("utf-8"))
