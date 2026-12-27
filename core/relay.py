"""只读验收一次 Codex 接力。观察者不发送消息，游标由调用方保管。"""
import re
import time

from core import waiting


def matches(data, sid, marker):
    """只认原生终态、完整正式回复及独立一行的唯一标记，不匹配引用或工具输出。"""
    if (data.get("sid") != sid or not data.get("turn_id") or data.get("status") != "completed"
            or data.get("basis") not in ("task_complete", "turn_complete")
            or not data.get("ended_at") or data.get("truncated") is not False):
        return False
    lines = (data.get("final_reply") or "").rstrip("\r\n").splitlines()
    return (lines[-1:] == [marker] and
            sum(line.startswith(("TT-READY/1 ", "TT-ACK/1 ")) for line in lines) == 1)


def _arm(sid, nonce, fetch, token, timeout):
    """同一份新快照既核对 READY 原文，又确认这是否仍是最新轮次。"""
    if not waiting.check_cursor(token).startswith("after:"):
        raise ValueError("expected next_cursor")
    anchor = token[6:]
    path = "/api/s/%s/turn-status" % sid
    deadline = time.monotonic() + timeout
    doc = fetch(path, {"turn": anchor, "reply": 1, "fresh": 1}, timeout)
    d, m = waiting._snapshot(doc, sid)
    stopped = dict(status="stopped", reason="ready_not_current")
    if (d.get("src") != "codex" or m.get("anchor") != anchor or m.get("part_issue")
            or m.get("retryable") or not matches(d, sid, "TT-READY/1 " + nonce)):
        return 6, stopped
    if m.get("cursor") == anchor:
        return 0, dict(status="ready", wait_cursor=token, turn_id=d["turn_id"])

    # 两轮以上可能已经到达。只核对原起点之后的第一轮，不能直接拿最新游标。
    remaining = deadline - time.monotonic()
    if remaining > 0 and m.get("cursor"):
        first, meta = waiting._snapshot(fetch(path, {"after": anchor}, remaining), sid)
        target = meta.get("anchor")
        if (first.get("src") == "codex" and first["status"] in ("running", "completed", "failed", "aborted")
                and first.get("turn_id") != d["turn_id"] and target != anchor and not meta.get("retryable")
                and re.fullmatch("[0-9a-f]{32}", target or "")):
            stopped.update(review_cursor="turn:" + target, turn_status=first["status"])
    return 6, stopped


def check(sid, nonce, fetch, *, cursor=None, from_ready=None, timeout, wait=waiting.wait):
    if not re.fullmatch(r"codex-[A-Za-z0-9_-]+", sid) or not re.fullmatch(r"[a-f0-9]{24}", nonce):
        raise ValueError("invalid target")
    if not 0 < timeout <= 600:
        raise ValueError("invalid timeout")
    if from_ready is not None:
        if cursor is not None:
            raise ValueError("incompatible cursors")
        return _arm(sid, nonce, fetch, from_ready, timeout)
    if cursor is None:
        # 与 tt wait --next 使用同一等待器。若观察期间已有新轮次，不能继续投递。
        result = wait(sid, fetch, next_turn=True, timeout=timeout)
        token = result["meta"].get("wait_cursor", "")
        if result["data"]["status"] != "timeout" or not token.startswith("after:"):
            return 6, dict(status="stopped", reason="no_waiting_boundary")
        return _arm(sid, nonce, fetch, token, 20)

    # 续等从不退回最新轮次。任何失败都不能用作自动重发的依据。
    result = wait(sid, fetch, cursor=cursor, reply=True, timeout=timeout)
    d = result["data"]
    if d["status"] == "timeout":
        return 4, dict(status="timeout", wait_cursor=result["meta"]["wait_cursor"])
    if not matches(d, sid, "TT-ACK/1 " + nonce):
        stopped = dict(status="stopped", reason="ack_unconfirmed", turn_status=d["status"])
        # 排队期间可能有用户插话。只给出本次目标的复核入口，不能自动跳到下一轮找 ACK。
        boundary = result["meta"].get("next_cursor")
        if boundary:
            stopped["review_cursor"] = "turn:" + boundary.split(":", 1)[1]
        return 6, stopped
    return 0, dict(status="confirmed", turn_id=d["turn_id"], ended_at=d["ended_at"],
                   reply_idx=d.get("reply_idx"), reply_ref=d.get("reply_ref"),
                   next_cursor=result["meta"]["next_cursor"])


def render(result):
    label = {"ready": "已核实 READY，尚未投递", "confirmed": "第一轮正式回复已确认 ACK",
             "timeout": "等待超时，请用原游标续等，不要重发",
             "stopped": "验收已停止，不要重发"}[result["status"]]
    print("%s [%s]" % (label, result["status"]))
    for key in ("reason", "turn_status", "turn_id", "ended_at", "reply_idx",
                "reply_ref", "wait_cursor", "review_cursor", "next_cursor"):
        if result.get(key) is not None:
            print("%s  %s" % (key, result[key]))
