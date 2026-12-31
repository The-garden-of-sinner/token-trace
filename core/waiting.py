"""只读等待。服务端判定单份快照，客户端固定目标并用单调时钟控制轮询。"""
import http.client
import json
import math
import re
import time


_TERMINAL = ("completed", "failed", "aborted")
_EXIT = {"completed": 0, "failed": 1, "aborted": 3, "timeout": 4, "idle": 5, "unknown": 6}
CURSOR_PATTERN = r"(turn|after):([0-9a-f]{32})"


def check_cursor(value):
    if not isinstance(value, str) or not re.fullmatch(CURSOR_PATTERN, value):
        raise ValueError("需要完整的 meta.wait_cursor 或 meta.next_cursor")
    return value


def _snapshot(doc, sid):
    """旧服务或错误路由返回的内容不能当作轮次证据，也不能带进报错。"""
    error = RuntimeError("轮次状态响应不兼容，请检查本机服务版本")
    if not isinstance(doc, dict) or doc.get("ok") is not True:
        raise error
    data, meta = doc.get("data"), doc.get("meta")
    if not isinstance(data, dict) or not isinstance(meta, dict) or data.get("sid") != sid:
        raise error
    status = data.get("status")
    if status not in _TERMINAL + ("running", "waiting", "unknown"):
        raise error
    for value in (data.get("turn_id"), meta.get("anchor"), meta.get("activity"),
                  data.get("final_reply"), data.get("candidate_reply")):
        if value is not None and not isinstance(value, str):
            raise error
    if status in _TERMINAL + ("running",) and not (data.get("turn_id") and meta.get("anchor")):
        raise error
    for key in ("idle_eligible", "retryable", "reply_pending", "growing"):
        if key in meta and not isinstance(meta[key], bool):
            raise error
    return data, meta


def wait(sid, fetch, *, timeout=1800, allow_idle=None, reply=False, next_turn=False,
         cursor=None, clock=time.monotonic, sleep=time.sleep):
    """fetch(path, params, remaining_seconds) 只做一次读取，须自行限制网络耗时。"""
    if not re.fullmatch(r"[0-9A-Za-z_-]+", sid):
        raise ValueError("会话 ID 格式不正确")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("--timeout 需要正数秒")
    if allow_idle is not None and (not math.isfinite(allow_idle) or allow_idle <= 0):
        raise ValueError("--allow-idle 需要正数秒")

    path = "/api/s/%s/turn-status" % sid
    started = clock()
    deadline = started + timeout
    after = initial_anchor = initial_id = None
    anchor = turn_id = None
    if cursor is not None:
        if next_turn:
            raise ValueError("--cursor 与 --next 不能同时使用")
        kind, token = check_cursor(cursor).split(":")
        if kind == "turn":
            anchor = token
        else:
            after = initial_anchor = token
    previous = quiet_until = None
    delay = polls = errors = 0
    pending_status = pending_limit = None
    already_finished = False

    def finish(status, data=None, *, basis=None, reason=None):
        # 仅从这一次还可访问的快照取证据。超时或目标不符时不带回任何快照内容。
        data = data or {}
        terminal = status in _TERMINAL
        out = dict(sid=sid, turn_id=turn_id, status=status,
                   basis=basis or data.get("basis"), reason=reason or data.get("reason"),
                   already_finished=terminal and already_finished,
                   ended_at=data.get("ended_at") if terminal else None,
                   observed_at=data.get("observed_at"), last_activity_at=data.get("last_activity_at"),
                   reply_idx=data.get("reply_idx") if terminal or status == "idle" else None,
                   refs=data.get("refs", []), truncated=False)
        if reply and (terminal or status == "idle"):
            key = "final_reply" if terminal else "candidate_reply"
            out[key] = data.get(key)
            out["truncated"] = bool(data.get("truncated"))
        details = dict(elapsed_seconds=round(clock() - started, 3), polls=polls)
        # 游标仅定位起点。重新等待要重新鉴权、重新计时，不延续静默观察窗口。
        if terminal and re.fullmatch("[0-9a-f]{32}", anchor or ""):
            # 用本次已确认的目标作边界。meta.cursor 可能已指向后来完成的任务，
            # 从那里重新 --next 会漏掉两次接收之间的消息。
            details["next_cursor"] = "after:" + anchor
        elif status == "timeout" and re.fullmatch("[0-9a-f]{32}", anchor or after or ""):
            details["wait_cursor"] = "turn:" + anchor if anchor else "after:" + after
        if terminal and isinstance(data.get("reply_ref"), dict):
            ref = data["reply_ref"]
            if (type(ref.get("part")) is int and type(ref.get("idx")) is int
                    and ref.get("turn") == anchor and re.fullmatch("[0-9a-f]{32}", anchor or "")):
                out["reply_ref"] = dict(part=ref["part"], idx=ref["idx"], turn=anchor)
        for field in ("parts", "thread_parts"):
            if data and type(meta.get(field)) is int:
                details[field] = meta[field]
        if data and meta.get("part_issue") in ("membership", "session", "workspace", "parent",
                                                "target_missing", "unbound_user", "unbound_end",
                                                "incomplete_event"):
            details["part_issue"] = meta["part_issue"]
        if terminal and meta.get("time_basis") in ("completed_at", "event"):
            details["time_basis"] = meta["time_basis"]
        return dict(ok=True, data=out, meta=details)

    def expired():
        return finish("timeout", basis="monotonic", reason="deadline_exceeded")

    while True:
        # 丢弃上一份快照，补读正文也只能从原目标重新获取。
        data = meta = None
        remaining = deadline - clock()
        if delay > 0 and remaining > 0:
            sleep(min(delay, remaining))
        now = clock()
        if now >= deadline:
            return expired()

        baseline = next_turn and after is None
        params = {}
        if anchor:
            params["turn"] = anchor
        elif after is not None:
            params["after"] = after
        if reply and not baseline:
            params["reply"] = 1
        # 确认请求必须在静默期满后才发出，不能把慢请求本身算作确认。
        confirming = quiet_until is not None and now >= quiet_until
        if confirming and reply:
            params["candidate"] = 1
        polls += 1
        try:
            data, meta = _snapshot(fetch(path, params, deadline - now), sid)
        except (OSError, http.client.HTTPException):
            if clock() >= deadline:
                return expired()
            errors += 1
            if errors > 2 or (pending_limit and polls >= pending_limit):
                raise RuntimeError("连续无法读取轮次状态，请检查本机服务") from None
            previous = quiet_until = None
            delay = 0.5
            continue
        now = clock()
        if now >= deadline:
            return expired()
        status = data["status"]

        # 文件归属与起点链均已核实，尾部请求先于可定位的原生起点可见。
        # 首次只固定边界。后续查询和超时续等都用同一个 after，不能重选最新轮。
        if (not anchor and after is None and status == "unknown"
                and data.get("reason") == "pending_start" and data.get("src") == "codex"
                and (baseline or meta.get("part_issue") == "unbound_user")
                and meta.get("retryable") and not (data.get("turn_id") or meta.get("anchor"))
                and type(meta.get("parts")) is int and meta["parts"] > 1
                and isinstance(meta.get("cursor"), str) and re.fullmatch("[0-9a-f]{32}", meta["cursor"])):
            after = initial_anchor = meta["cursor"]
            errors = 0
            delay = 2
            continue

        # --next 只取启动快照的游标。等待中即使游标推进，也不改变查询边界。
        if baseline:
            pinned = bool(data.get("turn_id") and meta.get("anchor") == meta.get("cursor")
                          and meta.get("anchor"))
            if (meta.get("retryable") and not pinned) or data.get("reason") in (
                    "multiple_parts", "ambiguous_turn", "unverified_parts"):
                return finish("unknown", data)
            after = meta.get("cursor")
            if not isinstance(after, str) or not after:
                raise RuntimeError("缺少可用的轮次游标，请检查本机服务版本")
            initial_anchor, initial_id = meta.get("anchor"), data.get("turn_id")
            errors = 0
            delay = 2
            continue
        current, ident = meta.get("anchor"), data.get("turn_id")
        if anchor:
            if ((current and current != anchor) or (turn_id and ident and ident != turn_id)
                    or status == "waiting"):
                return finish("unknown", reason="turn_changed")
            if current == anchor and ident:
                turn_id = ident
        elif status == "waiting":
            if after is None:
                raise RuntimeError("当前服务未返回可识别的轮次状态")
        elif current and ident:
            if current == initial_anchor or ident == initial_id:
                return finish("unknown", reason="cursor_not_advanced")
            anchor, turn_id = current, ident

        if status == "unknown":
            if meta.get("retryable"):
                # 持续追加并且每次都能核对原游标时，保留退避和总时限。
                # 不把断线、残行、历史被替换或补取已结束轮次正文纳入此分支。
                if (meta.get("growing") and data.get("src") == "codex"
                        and data.get("reason") == "unstable_snapshot"
                        and (anchor or after) and not pending_limit):
                    errors = 0
                    previous = quiet_until = None
                    delay = min(10, max(2, delay * 2))
                    continue
                errors += 1
                # 首次残行若连目标或起点都无法固定，重查最新轮次可能误选新任务。
                if (anchor or after) and errors <= 2 and (not pending_limit or polls < pending_limit):
                    previous = quiet_until = None
                    delay = 0.5
                    continue
                return finish("unknown", data)
            if data.get("reason") != "no_terminal_signal" or allow_idle is None or not (current and ident):
                return finish("unknown", data)
        errors = 0
        if pending_status and status != pending_status:
            return finish("unknown", reason="terminal_changed")
        if status in _TERMINAL:
            if polls == 1 and not next_turn:
                already_finished = True
            if reply and meta.get("reply_pending"):
                if not pending_status:
                    pending_status, pending_limit = status, polls + 2
                if polls < pending_limit and deadline - now > 0.5:
                    previous = quiet_until = None
                    delay = 0.5
                    continue
                data = dict(data, final_reply=None, truncated=False)
            return finish(status, data)

        eligible = (allow_idle is not None and status != "waiting"
                    and meta.get("idle_eligible") and bool(meta.get("activity")))
        marker = (anchor, meta.get("activity"), eligible)
        if marker != previous:
            quiet_until = now + allow_idle if eligible else None
            delay = 2
        elif confirming:
            return finish("idle", data, basis="idle", reason="quiet_period")
        else:
            delay = min(10, delay * 2)
        previous = marker
        if quiet_until is not None:
            delay = min(delay, max(0, quiet_until - now))


def exit_code(doc):
    return _EXIT[doc["data"]["status"]]


def render(doc):
    data, meta = doc["data"], doc["meta"]
    status = data["status"]
    labels = {"completed": "本轮已结束", "failed": "本轮失败", "aborted": "本轮已中断",
              "idle": "持续静默，未确认结束", "timeout": "等待超时，任务状态未确认",
              "unknown": "证据不足，无法判断本轮状态"}
    if status == "completed" and str(data.get("basis") or "").startswith("inferred_"):
        labels["completed"] = "本轮推断已结束（无原生终态）"
    print("%s [%s] · %s · 等待 %g 秒" % (labels[status], status, data["sid"], meta["elapsed_seconds"]))
    if data["turn_id"]:
        print("轮次  %s%s" % (data["turn_id"], "（开始等待时已结束）" if data["already_finished"] else ""))
    if "wait_cursor" in meta:
        print("继续等待  tt wait %s --cursor %s" % (data["sid"], meta["wait_cursor"]))
    for label, key in (("结束时间", "ended_at"), ("观察时间", "observed_at"),
                       ("最近活动", "last_activity_at"), ("依据", "basis"), ("原因", "reason")):
        if data.get(key):
            print("%s  %s" % (label, data[key]))
    if data["refs"]:
        print("证据  " + json.dumps(data["refs"], ensure_ascii=False))
    if data["reply_idx"] is not None:
        print("答复块  #%s" % data["reply_idx"])
    elif data.get("reply_ref"):
        ref = data["reply_ref"]
        print("答复位于当前快照的分片 %d · 片内 #%d，不能用详情页块号回查" % (ref["part"], ref["idx"]))
    for label, key in (("最终答复", "final_reply"), ("候选答复（未确认结束）", "candidate_reply")):
        if key in data:
            print(label + ("（已截断）" if data["truncated"] else ""))
            print(data[key] or "未取得答复正文")
