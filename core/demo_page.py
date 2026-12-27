"""自包含的交接练习。入口只接受语言，所有原文均来自内存中的固定示例。"""
from html import escape
import json

from core import demo, handoff_text
from server import analytics, handoff


_STYLE = """
*{box-sizing:border-box}
:root{--ink:#152f38;--soft:#455e64;--edge:#d0ddd9;--green:#03654f;--blue:#1f5378}
body{margin:0;background:#f4f5ef;color:var(--ink);font:16px/1.6 system-ui,"Microsoft Yahei",sans-serif}
main,header>div,footer{margin:auto;max-width:940px;padding:0 clamp(16px,4vw,36px)}
header{background:#113538;color:#fff;padding:20px 0 31px}
.brand,footer{display:flex;justify-content:space-between;align-items:center;gap:6px 14px;flex-wrap:wrap}
.brand{letter-spacing:.05em;font-size:.85rem;border-bottom:1px solid #426164;padding-bottom:14px}
.brand b{font-size:1rem}.brand span{color:#b2ecd6}
h1,h2,p,fieldset{margin:0}h1,h2,legend{text-wrap:balance;line-height:1.3}
h1{font-size:clamp(1.82rem,4.6vw,2.56rem);margin:22px 0 10px}
h2,legend{font-size:1.25rem;font-weight:700}header p{color:#deedeb;max-width:50em}
section{margin:18px 0;background:white;border-radius:14px;border:1px solid var(--edge);padding:clamp(16px,3vw,26px)}
.tag{color:var(--green);font-size:.8rem;font-weight:750;letter-spacing:.09em;margin-bottom:6px}
.trace{margin-top:15px;border:1px solid var(--edge);border-radius:10px;overflow:hidden}
details+details{border-top:1px solid var(--edge)}
summary{cursor:pointer;padding:12px 16px;display:flex;align-items:baseline;gap:12px;list-style:none}
summary::-webkit-details-marker{display:none}
summary:before{content:"+";font-weight:700;color:var(--green)}
details[open] summary:before{content:"−"}
summary:hover,details[open] summary{background:#edf5ef}
summary b{color:var(--blue);white-space:nowrap;font-size:.94rem;min-width:94px;font-variant-numeric:tabular-nums}
summary span{flex:1}pre,code{font: .89rem/1.58 ui-monospace,Consolas,monospace;overflow-wrap:anywhere}
pre{margin:0;background:#142f37;color:#e0f4ec;padding:13px 16px;white-space:pre-wrap}
fieldset,legend{padding:0;border:0;min-width:0}fieldset{margin-top:18px}
.choice{position:absolute;opacity:0;width:1px;height:1px}
label{cursor:pointer;display:inline-block;border-radius:8px;padding:8px 14px;background:#eaf0ef;
      font-weight:600;margin:12px 5px 0 0;font-size:.96rem}
.choice:checked+label{background:var(--green);color:#fff}
.choice:focus-visible+label,summary:focus-visible{outline:3px solid #3d80c2;outline-offset:-3px}
.answer{display:none;margin-top:12px;padding:13px 16px;background:#e6f5ed;border-radius:8px}
.caution{background:#fff1d9;color:#623f0b}
#rerun:checked~.rerun,#inspect:checked~.inspect,#early:checked~.early,#receipt:checked~.receipt,#pause:checked~.pause{display:block}
.answer b{display:block;margin-bottom:3px}
.grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:18px}
.grid section{margin:0}.grid p,.hint{color:var(--soft);margin-top:9px;font-size:.94rem}
.large{font-size:1.42rem;font-weight:750;color:var(--green);margin:9px 0 5px}
meter{display:block;width:100%;height:17px;accent-color:var(--green)}
.start{border-radius:9px;margin-top:12px}footer{font-size:.85rem;color:var(--soft);padding-bottom:22px}
@media(max-width:700px){.grid{grid-template-columns:minmax(0,1fr)}summary{flex-wrap:wrap;gap:1px 10px}
summary span{margin-left:20px;flex:1 0 calc(100% - 20%)}label{font-size:.91rem;padding:8px 10px}}
@media print{.answer{display:block}label,.choice{display:none}section,details{break-inside:avoid}}
"""


def _block(title, numbers, content):
    refs = " → ".join("#%d" % n for n in numbers)
    return (f'<details><summary><b>{refs}</b><span>{escape(title)}</span></summary>'
            f'<pre>{escape(content)}</pre></details>')


def _choices(group, title, rows):
    buttons, panels = [], []
    for key, label, verdict, detail, warn in rows:
        buttons.append(f'<input class="choice" type="radio" name="{group}" id="{key}">'
                       f'<label for="{key}">{escape(label)}</label>')
        cls = " caution" if warn else ""
        panels.append(f'<div class="answer {key}{cls}"><b>{escape(verdict)}</b>{escape(detail)}</div>')
    return (f'<fieldset><legend>{escape(title)}</legend>' + "".join(buttons + panels) + '</fieldset>')


def render(en=False):
    def tr(zh, english):
        return english if en else zh

    d = demo.sample()
    history = demo.walkthrough(d)
    sheet = handoff.report(analytics, d, {})
    sheet["meta"]["demo"] = True
    relay = demo.relay_walkthrough(d)
    ctx = d["ctx"]

    def evidence(i, j, label):
        req = json.loads(ctx[i]["t"])
        action = req.get("file_path") or req["command"]
        return _block(label, [i, j], action + "\n\n" + ctx[j]["t"])

    labels = (tr("并发测试第一次失败", "The original concurrency test failed"),
              tr("缓存代码返回了修改差异", "The cache edit produced a diff"),
              tr("本地全量测试输出显示通过", "The full local test run looks green"),
              tr("CI 日志里还有同名失败", "The CI log still shows the same failure"))
    evidence_rows = "".join(evidence(step["idx"], step["result_idx"], label)
                            for step, label in zip(history["steps"], labels))
    data = sheet["data"]
    workspace = next(row for row in data["completed"] if row["kind"] == "workspace")
    commits = next(row for row in data["pending"] if row["kind"] == "ci_revision")
    git_rows = (evidence(*workspace["refs"], tr("当时的工作区仍有未提交改动", "The working tree still had changes")) +
                evidence(*commits["refs"], tr("本地提交列表，尚未与 CI 对照", "Local commits to compare with CI")))
    challenge = _choices("check", tr("接手后，你先做什么？", "What would you do first?"), [
        ("rerun", tr("重跑本地测试", "Rerun local tests"),
         tr("本地已有一次通过记录", "There is already a local pass"),
         tr("再跑一次仍无法说明 CI 用的是哪个版本。展开最后一组证据，看看日志里有没有提交号。",
            "A new local pass cannot tell you which commit CI tested. Check the last log for a commit ID."), True),
        ("inspect", tr("核对 CI 对应的提交", "Check the CI commit"),
         tr("先核对运行 18427", "Start with run 18427"),
         tr("日志记录了失败，但没有说明是否包含这次修改。核实提交后再决定是否需要重跑。下方有完整交接单。",
            "The log records a failure. It does not show whether this change was included. Check the commit before deciding to rerun."), False),
    ])

    before, after = history["pre_compaction_user_idx"], history["post_compaction_user_idx"]
    def request(index, label):
        original = ctx[index]["t"]
        body = demo.EXAMPLE_NOTES[index] + "\n\n" + original if en else original
        return _block(label, [index], body)

    requests = (request(before, tr("压缩前的要求", "Before compaction")) +
                request(after, tr("压缩后补充的要求", "After compaction")) +
                request(data["goal"]["refs"][0], tr("最新要求", "Latest request")))
    p = history["peak"]
    carried = p["usage_carry_tokens"]
    total = p["tool_usage_carry_tokens"]
    ratio = f"{carried/total:.1%}"
    first = relay["receipt_first"]
    pause = _choices("order", tr("暂停要求什么时候到？", "When does the pause request arrive?"), [
        ("early", tr("投递前", "Before delivery"), relay["before_send"]["reason"],
         tr("原起点已变，停止投递。即使末尾出现重复的 READY，也先复核用户要求。",
            "The original boundary moved. Stop delivery and review the request, even if READY appears again."), True),
        ("receipt", tr("回执之后", "After the receipt"), first["during"] + " → " + first["status"],
         tr("超时后续等原任务。确认回执，再用 next_cursor 读到暂停要求。",
            "Resume the original wait. Verify the receipt and use next_cursor to read the pause request."), False),
        ("pause", tr("已投递，回执之前", "Before the receipt"), relay["user_first"]["reason"],
         tr("验收停在用户插话的那一轮。用 review_cursor 复核，不能跳到后面的回执。",
            "Verification stops on the user’s turn. Use review_cursor to review it before the later receipt."), True),
    ])
    title = tr("本地测试过了，订单服务能上线吗？", "Local tests passed. Can we ship?")
    meta = tr("虚构演示", "Fictional exercise")
    lang = tr("zh-CN", "en")
    content = f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title} · Token Trace</title><style>{_STYLE}</style></head>
<body><header><div>
<div class="brand"><b>Token Trace　/　{meta}</b><span>WorkBuddy → Codex</span></div>
<h1>{title}</h1><p>{tr("WorkBuddy 修了一个并发问题。现在轮到你接手。打开下面的记录，判断哪些结论有证据。", "WorkBuddy fixed a race condition in the checkout service. You’re taking over. Open the records and decide what the evidence supports.")}</p>
</div></header><main>
<section><div class="tag">01　{tr("核对原文", "INSPECT THE EVIDENCE")}</div>
<h2>{tr("四次操作，逐条展开", "Four actions to inspect")}</h2>
<div class="trace">{evidence_rows}</div>{challenge}
<div class="trace">{git_rows}<details><summary><span>{tr("查看 tt handoff 生成的交接单", "Read the actual tt handoff output")}</span></summary>
<pre>{escape(handoff_text.sheet(sheet["data"], sheet["meta"], en=en))}</pre></details></div>
</section>
<div class="grid"><section><div class="tag">02　{tr("找回要求", "RECOVER THE REQUEST")}</div>
<h2>{tr("压缩前后，用户怎么说？", "What changed after compaction?")}</h2>
<p>{tr("上下文在这里压缩，用户原文仍可回查。", "The context was compacted here. Original messages keep their language.")} #{history["last_compaction"]}</p>
<div class="trace">{requests}</div></section>
<section><div class="tag">03　{tr("追踪开销", "TRACE USAGE")}</div>
<h2>{tr("一条日志，被带入多少次？", "How many calls carried this log?")}</h2>
<div class="large">#{p["idx"]}　{p["est"]:,} × {p["usage_uses"]} = {carried:,}</div>
<meter low="0" min="0" max="{total}" value="{carried}" aria-label="{ratio}">{ratio}</meter>
<p>{tr("按有输入用量的调用估算，单位为 token·次。该块占 Bash 返回累计携带量的", "Estimated token × calls with recorded input usage. This block accounts for")} {ratio}{tr("。不能直接折算成费用。", " of carried Bash output. Billing depends on cache use and pricing.")}</p></section></div>
<section><div class="tag">04　{tr("等待与接力", "WAIT FOR A REPLY")}</div>
<h2>{tr("用户又说「暂停上线」", "The user asks to pause deployment")}</h2>
{pause}<p class="hint">{tr("回执只确认收件。这里只回放虚构事件，不会投递任何消息。", "A receipt confirms delivery only. This replay sends no messages.")}</p></section>
<section><h2>{tr("回到自己的项目", "Try your own project")}</h2>
<p class="hint">{tr("装好 tt 后，在项目目录运行。若有多个公开会话，先按来源和最后操作选择。", "With the current CLI installed, run this in your project. If several public sessions match, choose by source and last action.")}</p>
<pre class="start">tt handoff --here{tr("", " --lang en")}</pre></section>
</main><footer><span>{tr("本页只含虚构记录，无外部资源。", "Synthetic records only. No external assets.")}</span><span>HTML @@KB@@ KB</span></footer></body></html>"""
    return content.replace("@@KB@@", "%.1f" % (len(content.encode("utf-8")) / 1024))
