"""在内存中回放虚构的订单服务排查过程，不走服务探活、索引或本机数据源。"""
import json
from pathlib import Path

import gen_trace as trace
from core.share import carry_svg
from scripts import make_demo
from server import analytics, handoff, history


# 仅为固定样本准备的英文释义。真实会话和 --block 原文都不改写。
EXAMPLE_NOTES = {
    53: "Coalesce concurrent misses with singleflight and fix the race.",
    61: "Add unit tests for the change, then run the full suite.",
    75: "Prepare the root cause and rollout steps for the on-call team.",
}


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


def _codex_snapshot(sid, turns):
    """构造虚拟 Codex 详情，按原生开始事件、正式消息和终态生成可核对的轮次。"""
    from sources.codex import _turn_event

    ctx, events, messages = [], [], {}
    for i, (tid, prompt, answer) in enumerate(turns):
        ts = 1700000000000 + i * 10000
        events.append(_turn_event(dict(type="task_started", turn_id=tid), ts, len(ctx)))
        ctx.append(dict(k="user", t=prompt, ts=ts+1))
        if answer is not None:
            messages[len(ctx)] = ("final_answer", tid)
            ctx.append(dict(k="assistant", t=answer, ts=ts+1000))
            end = dict(type="task_complete", turn_id=tid, last_agent_message=answer)
            events.append(_turn_event(end, ts+1001, len(ctx)))
    return dict(s=dict(id=sid, src="codex", ws="/demo"), ctx=ctx, calls=[],
                meta=dict(_turn_events=events, _turn_messages=messages))


def relay_walkthrough(d):
    """回放投递前后用户插话的三个时机。用内存记录和虚拟时钟运行实际判定逻辑。"""
    from functools import partial
    from core import relay, waiting
    from server import turn_status

    hand = handoff.report(analytics, d, {})["data"]
    local = next((item for item in hand["completed"] if item["kind"] == "test"), None)
    pending = hand["next"]
    if not local or not pending or pending["kind"] != "ci_log":
        raise ValueError("演示未找到本地测试和待核对的 CI 日志")
    sid, nonce = "codex-demo", "0"*24
    ready = ("ready", pending["text"], "TT-READY/1 " + nonce)
    receipt = ("receipt", "WorkBuddy 已交接 CI 日志", "日志已收到，提交关联仍待核实。\nTT-ACK/1 " + nonce)
    update = ("user-update", "暂停上线，先核对 CI 提交。", "已暂停上线。")
    snapshot = _codex_snapshot(sid, [ready])
    now = 0

    def sleep(seconds):
        nonlocal now
        now += seconds

    def fetch(path, params, remaining):
        return turn_status.status(snapshot, {k: [str(v)] for k, v in params.items()})

    wait = partial(waiting.wait, clock=lambda: now, sleep=sleep)

    def check(expected, cursor=None, *, from_ready=None):
        _, result = relay.check(sid, nonce, fetch, wait=wait, timeout=1, cursor=cursor,
                                from_ready=from_ready)
        if result["status"] != expected:
            raise ValueError("接力演示未得到预期状态 " + expected)
        return result

    def read_update(cursor):
        data = wait(sid, fetch, cursor=cursor, timeout=1)["data"]
        if data["status"] != "completed" or data["turn_id"] != update[0]:
            raise ValueError("接力演示未能定位用户插话")
        return data["turn_id"]

    start = wait(sid, fetch, reply=True, timeout=1)["meta"]["next_cursor"]
    armed = check("ready", from_ready=start)
    boundary = armed["wait_cursor"]

    # 先看到一轮正在执行。处理方回来时，原回执与用户的下一轮都已落盘。
    snapshot = _codex_snapshot(sid, [ready, (receipt[0], receipt[1], None)])
    active = check("timeout", boundary)
    snapshot = _codex_snapshot(sid, [ready, receipt, update])
    confirmed = check("confirmed", active["wait_cursor"])
    later = read_update(confirmed["next_cursor"])

    # 反例：用户先插话。即使历史末尾也有完全匹配的 ACK，必须先停下核查。
    snapshot = _codex_snapshot(sid, [ready, update, receipt])
    stopped = check("stopped", boundary)
    review = read_update(stopped["review_cursor"])

    # 还没有投递，用户已经发话。更晚的同编号 READY 不能替换原起点。
    snapshot = _codex_snapshot(sid, [ready, update, ("repeat", "重复提示", ready[2])])
    blocked = check("stopped", from_ready=start)
    return dict(workbuddy=dict(local_test=local["refs"], pending=pending["refs"],
                               next_kind=pending["kind"]),
                boundary=armed["status"],
                receipt_first=dict(during=active["status"], status=confirmed["status"],
                                   turn=confirmed["turn_id"], following=later),
                user_first=dict(status=stopped["status"], reason=stopped["reason"],
                                review=review),
                before_send=dict(status=blocked["status"], reason=blocked["reason"],
                                 review=read_update(blocked["review_cursor"])))


def render_relay(data, en):
    def refs(key):
        return " → ".join("#%d" % i for i in data["workbuddy"][key])

    first, other = data["receipt_first"], data["user_first"]
    print("WorkBuddy → Codex  /  Offline replay with fictional records" if en else
          "WorkBuddy → Codex  /  离线回放 · 虚构记录")
    print("  %s  %s" % (refs("local_test"), "Local test output shows a pass." if en else "本地测试输出显示通过。"))
    print("  %s  %s" % (refs("pending"), "CI log shows a failure. Which commit ran?" if en else
                        "CI 日志仍有失败。它测的是哪个提交？"))
    print("\n1. User intervenes before delivery" if en else "\n1. 投递前用户已插话")
    print("  [%s] %s" % (data["before_send"]["status"],
          "Do not send. A later READY cannot replace the original one." if en else
          "先不投递。即使后来又出现同编号 READY，也要先看暂停要求。"))
    print("\n[%s] %s" % (data["boundary"], "If the original turn is still current, watch the first new turn." if en
                      else "原起点没变时，锁定投递后出现的第一轮。"))
    print("\n2. Receipt arrives first" if en else "\n2. 投递后回执先到")
    print("  [%s → %s] %s" % (first["during"], first["status"],
          "Resume the original turn. Receipt verified." if en else "短等超时，续等原目标后核实了回执。"))
    print("  [next_cursor] " + ("The user asked to pause deployment." if en else
                               "接着读到用户的新要求「暂停上线」。"))
    print("\n3. User intervenes before the receipt" if en else "\n3. 投递后用户先插话")
    print("  [%s] %s" % (other["status"], "The first reply lacks the receipt. Stop here." if en else
                        "首轮没有对应回执，验收停止。"))
    print("  [review_cursor] " + ("Review the pause request before the later receipt." if en else
                                 "先核对暂停要求，不能跳到后来的回执。"))
    tip = "An ACK confirms delivery. Check CI separately." if en else "回执只确认收件。CI 仍待核对，查看原文"
    print("\n%s  tt demo --block %d" % (tip, data["workbuddy"]["pending"][-1]))


def run(args):
    if args.html:
        from core import demo_page
        page = demo_page.render(en=args.lang == "en")
        with Path(args.html).open("x", encoding="utf-8", newline="\n") as out:
            out.write(page)
        print(args.html)
        return 0
    d = sample()
    if args.relay:
        data = relay_walkthrough(d)
        if args.json:
            print(json.dumps(dict(ok=True, data=data, meta=dict(demo=True, offline=True)),
                             ensure_ascii=False, separators=(",", ":")))
        else:
            render_relay(data, args.lang == "en")
        return 0
    if args.handoff:
        from core.cli import print_handoff
        doc = handoff.report(analytics, d, {})
        doc["meta"]["demo"] = True
        if args.json:
            print(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
        else:
            print_handoff(doc["data"], doc["meta"], args.lang)
            if args.lang == "en":
                print("\nExample requests in English")
                for index, note in EXAMPLE_NOTES.items():
                    print("  #%d  %s" % (index, note))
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
