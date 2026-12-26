"""在内存中回放虚构的订单服务排查过程，不走服务探活、索引或本机数据源。"""
import json
from pathlib import Path

import gen_trace as trace
from core.share import carry_svg
from scripts import make_demo
from server import analytics, handoff, history


def sample():
    session = make_demo.MAIN
    rows, _ = make_demo.session_rows(session, 0, 1)
    ctx, calls, meta, _ = trace.build("demo", full=True, rows=enumerate(rows, 1))
    return {"s": {"id": session["sid"], "title": session["title"],
                  "src": "workbuddy", "ws": make_demo.CWD},
            "ctx": ctx, "calls": calls, "compacts": meta.get("_compactions", [])}


def walkthrough(d):
    """从实际 brief 中取有结果线索的操作，再关联完整的命令和文件名。"""
    brief = history.brief(analytics, d, {"budget_chars": ["900"]})
    actions = {a["idx"]: a for a in history.actions(d["s"], d["ctx"])}
    steps = []
    for row in brief["data"]["actions"]:
        a = actions[row["idx"]]
        if a["operation"] == "write" or a["status"] != "unknown" or row["result_has_failure"]:
            steps.append(dict(a, result_has_failure=row["result_has_failure"]))
    peak = trace.peak_tool_result(d["ctx"], d["calls"])
    at = brief["meta"]["last_compaction"]
    return {"steps": steps, "last_compaction": at, **handoff.compaction_requests(d["ctx"], at),
            "peak": peak, "tool": d["ctx"][peak["idx"]]["tool"]}


def render(report, en):
    print("Token Trace  /  Synthetic session  ·  WorkBuddy → Codex" if en else
          "Token 轨迹  /  虚构会话  ·  WorkBuddy → Codex")
    print("\nCan we ship the checkout fix?" if en else "\n本地测试通过了，订单服务能上线了吗？")
    for a in report["steps"]:
        if a["operation"] == "write":
            label = "Edit" if en else "修改文件"
        elif a["status"] == "unknown":
            label = "Failure in log" if en else "日志含失败"
        elif a["status"] == "failed":
            label = "Test failed" if en else "测试失败"
        else:
            label = "Test passed" if en else "测试通过"
        print(f'  #{a["idx"]} → #{a["result_idx"]}  {label}  {a["command"] or ", ".join(a["files"])}')
    print("Test status inferred from output. Check which commit CI tested before shipping." if en else
          "测试状态由输出推断。先核对 CI 测的是哪个提交，再判断能否上线。")
    before, after = report["pre_compaction_user_idx"], report["post_compaction_user_idx"]
    if before is not None and after is not None:
        print(f'\nWhat did the user ask for before and after compaction at #{report["last_compaction"]}?'
              if en else f'\n第 {report["last_compaction"]} 块压缩前后，用户分别要求了什么？')
        print(f'  tt demo --block {before}\n  tt demo --block {after}')
    p = report["peak"]
    share = p["usage_carry_tokens"] / p["tool_usage_carry_tokens"]
    print("\nWhich result took up the most context?" if en else "\n哪条工具返回累计占用的上下文最多？")
    print(f'  #{p["idx"]}  {p["est"]:,} tokens × {p["usage_uses"]} = {p["usage_carry_tokens"]:,} '
          + ("token × calls" if en else "token·次"))
    print((f'  {share:.1%} of carried {report["tool"]} results. Estimated from calls with input usage.'
           if en else f'  占 {report["tool"]} 返回累计携带量的 {share:.1%}。只计有输入用量的调用，按原文估算。'))
    print((f'\nTo read the original output from before compaction at #{report["last_compaction"]}, add'
           if en else f'\n查看第 {report["last_compaction"]} 块压缩前的原始返回，请在演示命令后加上')
          + f' --block {p["idx"]}')


def run(args):
    d = sample()
    if args.handoff:
        from core.cli import print_handoff
        doc = handoff.report(analytics, d, {})
        doc["meta"]["demo"] = True
        if args.json:
            print(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
        else:
            print_handoff(doc["data"], doc["meta"])
        return 0
    if args.block is not None:
        if not 0 <= args.block < len(d["ctx"]):
            raise ValueError("demo block index must be in 0..%d" % (len(d["ctx"]) - 1))
        b = d["ctx"][args.block]
        data = {"idx": args.block, "kind": b["k"], "text": b["t"]}
    else:
        data = walkthrough(d)
    if args.svg:
        p = data["peak"]
        svg = carry_svg(p["est"], p["usage_uses"], p["tool_usage_carry_tokens"],
                        demo=True, lang=args.lang)
        with Path(args.svg).open("x", encoding="utf-8", newline="\n") as out:
            out.write(svg)
        print(args.svg)
    elif args.json:
        print(json.dumps({"ok": True, "data": data, "meta": {"demo": True}}, ensure_ascii=False))
    elif args.block is not None:
        print(data["text"])
    else:
        render(data, args.lang == "en")
    return 0
