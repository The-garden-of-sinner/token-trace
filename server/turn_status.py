"""单次只读轮次状态。等待和退避均在客户端，不跨 HTTP 请求持锁。"""
from datetime import datetime
import hashlib
import os
import re
import time

from core.events import session_workspace_key
from . import codex_parts, codex_runs, retrieval, workbuddy_runs


TERMINAL = ("completed", "failed", "aborted")
REPLY_LIMIT = 4000


def iso(ms):
    try:
        if 0 < ms < 32503680000000:
            return datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="milliseconds")
    except (TypeError, OSError, ValueError, OverflowError):
        pass
    return None


def _key(*parts):
    return hashlib.sha256(repr(parts).encode("utf8", "replace")).hexdigest()[:32]


def _request(b):
    if b["k"] != "user" or b.get("origin") in ("compact", "task", "injected"):
        return False
    t = b["t"].strip()
    return bool(t) and not t.startswith("# AGENTS.md instructions") and (
        not t.startswith("<") or (t.startswith("<user_query>") and t.endswith("</user_query>")))


def _turns(d, seed):
    """原生轮次内的追加要求不拆轮。通过起点链识别替换和乱序。"""
    ctx, events = d["ctx"], d["meta"].get("_turn_events", ())
    rows, ids = [], {}
    joined = d.get("_joined")

    def begin(event):
        tid, at = event["turn_id"], event["at"]
        valid = bool(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", tid))
        row = dict(start=event, tid=tid if valid else None,
                   invalid=not valid, end=None, limit=len(ctx))
        if rows:
            rows[-1]["limit"] = at
        if tid in ids:
            ids[tid]["invalid"] = row["invalid"] = True
        rows.append(row)
        ids[tid] = row

    for event in events:
        if event["kind"] == "start":
            begin(event)
            continue
        row = ids.get(event["turn_id"])
        if row and row is rows[-1] and not row["end"]:
            row["end"] = event
        elif rows:
            (row or rows[-1])["invalid"] = True
    # 旧版来源或刚写入的新请求。没有原生事件时只能标记为候选。
    if not joined and d["s"]["src"] != "dsh" and (not events or (rows and rows[-1]["end"])):
        at = rows[-1]["end"]["at"] if rows else 0
        for i in range(at, len(ctx)):
            b = ctx[i]
            if _request(b):
                tid = "request-" + _key(i, b.get("ts"), b["t"])
                begin(dict(kind="request", turn_id=tid, basis="user_request", at=i, ts=b.get("ts")))
    if joined:
        rows = joined["rows"]
    previous = seed
    for row in rows:
        event = row["start"]
        if d["s"]["src"] == "codex" and event["kind"] == "start":
            # 跨文件重放会改变文件名、inode、块偏移，不能用这些作为原生轮次身份。
            previous = _key(previous, row["tid"], event["ts"])
        else:
            previous = _key(previous, event["at"], row["tid"], event["ts"], event["basis"])
        row["anchor"] = previous
    return rows


def _reply(d, row):
    """仅返回同轮公开的助手块。终态可能先于正文落盘。"""
    end, ctx = row["end"], d["ctx"]
    lo, hi = row["start"]["at"], row["limit"]
    if d["s"]["src"] != "codex":
        idx = end.get("reply_idx")
        if type(idx) is int and lo <= idx < min(hi, end["at"]) and ctx[idx]["k"] == "assistant":
            return idx
        return None
    messages = d["meta"].get("_turn_messages", {})
    digest = end.get("reply_digest")
    for i in range(hi - 1, lo - 1, -1):
        b = ctx[i]
        if _request(b):
            break
        if i not in messages or not b["t"].strip():
            continue
        phase, tid = messages[i]
        if (tid and tid != row["tid"]) or phase not in ("final_answer", None):
            continue
        if digest:
            if hashlib.sha256(b["t"].encode("utf8", "replace")).hexdigest() == digest:
                return i
        elif phase == "final_answer":
            return i
    return None


def _candidate(d, row):
    ctx, start, src = d["ctx"], row["start"], d["s"]["src"]
    i = len(ctx) - 1
    if start.get("idle_disabled") or i < start["at"] or ctx[i]["k"] != "assistant" or not ctx[i]["t"].strip():
        return None
    if src not in ("codex", "workbuddy", "zcode", "dsh", "antigravity"):
        return None
    blocked = d["meta"].get("_wait_blocked", ())
    if i in blocked or d["s"].get("is_sub"):
        return None
    if src == "codex":
        phase, tid = d["meta"].get("_turn_messages", {}).get(i, ("other", ""))
        if phase not in (None, "final_answer") or (tid and tid != row["tid"]):
            return None
    for j in range(start["at"], i):
        b = ctx[j]
        if b["k"] == "tool_call" and (b.get("result_idx") is None or j in blocked):
            return None
    adapter = {"codex": codex_runs, "workbuddy": workbuddy_runs}.get(src)
    if adapter:
        for j, (run, _) in adapter.executions(ctx).items():
            if j >= start["at"] and run["state"] not in ("exited", "reported"):
                return None
    return i


def status(d, q, lineage="", unstable=False, growing=False):
    s, ctx = d["s"], d["ctx"]
    sid, src = s["id"], s["src"]
    joined = d.get("_joined")
    other_thread = src == "codex" and d["meta"].get("_turn_other_thread")
    if src == "codex":
        lineage = (session_workspace_key(s), s.get("root") or "")
    seed = _key(sid, src, lineage)
    # Store 的详情按版本整体替换或淘汰。仅在该快照上复用编号索引，不缓存答复或权限。
    cached = d.get("_wait_index") if lineage and not unstable else None
    if cached and cached[0] == seed:
        _, rows, positions = cached
    else:
        rows = [] if other_thread else _turns(d, seed)
        positions = {seed: 0, **{row["anchor"]: i+1 for i, row in enumerate(rows)}}
        if lineage and not unstable:
            d["_wait_index"] = seed, rows, positions
    cursor = rows[-1]["anchor"] if rows else seed
    data = dict(sid=sid, src=src, turn_id=None, status="unknown", basis=None, reason=None,
                ended_at=None, observed_at=iso(time.time() * 1000), last_activity_at=None,
                refs=[], reply_idx=None, truncated=False)
    meta = dict(anchor=None, cursor=cursor, activity=None, idle_eligible=False, reply_pending=False,
                retryable=False)
    doc = dict(ok=True, data=data, meta=meta)
    turn, after = retrieval.param(q, "turn"), retrieval.param(q, "after")
    if other_thread:
        data["reason"] = "unverified_parts"
        meta["part_issue"] = "target_missing"
        return doc
    if joined:
        meta["parts"] = len(joined["group"])
        meta["thread_parts"] = joined["thread_parts"]
        if joined["tail"]:
            meta["part_issue"] = joined["tail"]
    if unstable or d["meta"].get("_skipped_lines"):
        meta["retryable"] = True
        data["reason"] = "unstable_snapshot"
        # 读到部分尾行时，只能固定已有原生起点。下一次必须仍命中该轮。
        # 不把尚未核准的终态、时间或答复交给客户端。
        if not turn and not after and rows:
            last = rows[-1]
            if (src == "codex" and last["start"]["kind"] == "start"
                    and not last["invalid"] and last["end"] is None):
                data["turn_id"] = last["tid"]
                meta["anchor"] = last["anchor"]
        if growing and (turn or after or meta["anchor"]) in positions and turn != seed:
            meta["growing"] = True
        return doc
    if s.get("_parts", 1) > 1 and not joined:
        data["reason"] = d.get("_reason", "unverified_parts")
        if d.get("_issue"):
            meta["part_issue"] = d["_issue"]
        return doc
    if turn or after:
        if (turn or after) not in positions or turn == seed:
            data["reason"] = "history_changed"
            return doc
        index = positions[turn or after] - (1 if turn else 0)
    else:
        index = len(rows) - 1
    if index == len(rows):
        data.update(status="waiting", reason="awaiting_start")
        return doc
    if index < 0:
        data["reason"] = "no_turn"
        return doc
    row = rows[index]
    start, end = row["start"], row["end"]
    if joined and joined["tail"] and end and not (turn or after or row["invalid"]):
        # 已核实的最后一个起点可作 after 边界，不把旧终态或正文冒充最新。
        # 指定 turn/after 时仍按原生起点核对，不能因后续残缺记录丢掉目标。
        data["reason"] = "pending_start"
        meta["retryable"] = True
        return doc
    meta["anchor"], data["turn_id"] = row["anchor"], row["tid"]
    if row["invalid"]:
        data["reason"] = "ambiguous_turn"
        return doc
    if joined:
        first, ts = row["user_idx"], row["activity"]
        hi = None
    else:
        lo, hi = start["at"], row["limit"]
        first = (start.get("user_idx") if src == "dsh" else
                 next((i for i in range(lo, hi) if _request(ctx[i])), None))
        ts = ctx[hi-1].get("ts") if hi > lo else start["ts"]
    if first is not None:
        data["refs"].append(first)
    data["last_activity_at"] = iso(max(ts or 0, (end or start)["ts"] or 0))
    data["basis"] = (end or start)["basis"]
    meta["activity"] = _key(s.get("_rev"), s.get("mtime"), hi, ts, end, len(d["calls"]))
    key, idx = None, None
    if end is not None:
        if end["kind"] not in TERMINAL:
            data["reason"] = "unconfirmed_end"
            return doc
        data["status"] = end["kind"]
        if "seq" in end:
            meta["event_seq"] = end["seq"]
        native = iso(end.get("completed_at"))
        data["ended_at"] = native or iso(end["ts"])
        meta["time_basis"] = "completed_at" if native else ("event" if data["ended_at"] else None)
        if joined:
            reply = row["reply"]
            if reply:
                part, msg = reply
                if part == joined["main"]:
                    idx = msg["at"]
                else:
                    data["reply_ref"] = dict(part=part+1, idx=msg["at"], turn=row["anchor"])
        else:
            idx = _reply(d, row)
        meta["reply_pending"] = (src == "codex" and end["kind"] == "completed"
                                 and idx is None and "reply_ref" not in data and index == len(rows)-1)
        if retrieval.param(q, "reply") == "1":
            key = "final_reply"
    elif index != len(rows) - 1:
        data["reason"] = "superseded"
    else:
        if start["kind"] == "start":
            data["status"] = "running"
        else:
            data["reason"] = "no_terminal_signal"
        if joined:
            # 未决工具可能分散在不同文件，不能据单片静默推断整轮完成。
            return doc
        if "candidate" not in row:
            row["candidate"] = _candidate(d, row)
        candidate = row["candidate"]
        meta["idle_eligible"] = candidate is not None
        if retrieval.param(q, "candidate") == "1":
            key, idx = "candidate_reply", candidate
    if idx is not None:
        data["reply_idx"] = idx
        data["refs"].append(idx)
    if key:
        if joined:
            text = codex_parts.read_reply(s, joined, row["reply"]) if row["reply"] else None
        else:
            text = ctx[idx]["t"] if idx is not None else None
        data[key] = text[:REPLY_LIMIT] if text else None
        data["truncated"] = bool(text and len(text) > REPLY_LIMIT)
    return doc


def _stamp(s):
    """文件被替换或边读边追加时，不能把旧详情当作本轮终态。"""
    src = s["src"]
    if src not in ("workbuddy", "codex", "dsh"):
        return (src, s["id"]), None
    path = s["path"] if src == "workbuddy" else s["file"]
    stat = os.stat(path)
    return (path, stat.st_dev, stat.st_ino), (stat.st_mtime_ns, stat.st_size)


def _multipart(store, s, q):
    d = dict(s=s, ctx=(), calls=(), meta={})
    try:
        joined = codex_parts.collect(store, s)
        snapshot = dict(d, s=joined["target"], _joined=joined)
        change = codex_parts.snapshot_change(joined)
        if not change:
            doc = status(snapshot, q)
            change = codex_parts.snapshot_change(joined)
            if not change:
                return doc
        return status(snapshot, q, unstable=True, growing=change == "growing")
    except codex_parts.Incomplete as exc:
        reason = str(exc)
        d["_issue"] = exc.issue
    except (OSError, ValueError, UnicodeError, RuntimeError):
        reason = "unstable_snapshot"
    return status(dict(d, _reason=reason), q, unstable=reason == "unstable_snapshot")


def query(store, sid, q):
    allowed = {"reply", "candidate", "turn", "after", "fresh", "refresh"}
    if set(q) - allowed or any(len(v) != 1 for v in q.values()) or ("turn" in q and "after" in q):
        raise retrieval.BadQuery("invalid turn-status parameters")
    for key in ("turn", "after"):
        if key in q and not re.fullmatch("[0-9a-f]{32}", retrieval.param(q, key)):
            raise retrieval.BadQuery("invalid turn cursor")
    for key in allowed - {"turn", "after"}:
        retrieval.choice(q, key, ("0", "1"))
    if retrieval.param(q, "candidate") == "1" and retrieval.param(q, "reply") != "1":
        raise retrieval.BadQuery("candidate requires reply=1")
    # 文件名可能完全不含 SID。固定轮次后也要发现新文件，不能只 stat 原详情文件。
    # 若文件集合未增减、且目标会话自身分片签名均未变化，无关会话的追加无需触发全库 scan_all。
    catalog = None
    sigs_map = None
    if sid.startswith("codex-"):
        from sources import codex
        sigs = codex.session_file_sigs()
        catalog = _key(sigs)
        sigs_map = dict(sigs)
    pinned = bool({"turn", "after"} & q.keys()) and not ({"fresh", "refresh"} & q.keys())
    need_fresh = True
    if catalog and pinned:
        cur_s = store.peek_by_id(sid)
        if cur_s is not None:
            if store._wait_catalog == catalog:
                need_fresh = False
            else:
                old_map = getattr(store, "_wait_catalog_map", None)
                rev = cur_s.get("_rev") or ()
                if (old_map is not None and sigs_map is not None
                        and store._wait_catalog is not None
                        and sigs_map.keys() == old_map.keys()
                        and len(rev) >= 3 and rev[0] == "codex"):
                    own = rev[3] if (len(rev) >= 4 and rev[3]) else ((cur_s.get("file"), rev[2]),)
                    if all(sigs_map.get(p) == exp for p, exp in own):
                        need_fresh = False
                        store._wait_catalog = catalog
                        store._wait_catalog_map = sigs_map
    if need_fresh:
        store.fresh(sid)
        if catalog:
            store._wait_catalog = catalog
            store._wait_catalog_map = sigs_map
    s = store.by_id(sid)
    if store.current_privacy().enabled(s):
        raise KeyError(sid)
    if s["src"] == "codex" and s.get("_parts", 1) > 1:
        doc = _multipart(store, s, q)
    else:
        doc = _single(store, s, q)
    # 请求入口的 PUBLIC_VIEW 可能早于解析过程中发生的权限变更。
    current = store.peek_by_id(sid)
    rules = store.current_privacy()
    if not current or rules.enabled(s) or rules.enabled(current):
        raise KeyError(sid)
    if s.get("_rev") != current.get("_rev"):
        return status(dict(s=s, ctx=(), calls=(), meta={}), q, unstable=True)
    if catalog and doc["meta"]["retryable"]:
        store._wait_catalog = None
    return doc


def _single(store, s, q):
    sid = s["id"]
    try:
        before = _stamp(s)
        d = store.get(sid)
        after = _stamp(d["s"])
    except OSError:
        raise KeyError(sid) from None
    rev = d["s"].get("_rev")
    mismatch = before != after or s.get("_rev") != rev
    if rev and after[1]:
        mismatch |= after[1] != (rev if s["src"] == "workbuddy" else rev[2])
    return status(d, q, lineage=after[0], unstable=mismatch)
