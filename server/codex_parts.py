"""Codex 同一公开 SID 的分片证据。只合并原生轮次，不拼接各文件的块列表。"""
from collections import defaultdict
import os
import re

from core.events import session_workspace_key, workspace_key


class Incomplete(Exception):
    """无法确定分片边界时，不返回部分答案或内部路径。"""

    def __init__(self, reason, issue=None):
        super().__init__(reason)
        self.issue = issue


def members(s):
    # gen_trace._assemble_codex 按 session_meta.sid 分组，文件名可以完全不同。
    rev = s.get("_rev") or ()
    group = rev[3] if len(rev) >= 4 and rev[0] == "codex" else None
    if not group or len(group) != s["_parts"] or s["file"] not in dict(group):
        raise Incomplete("unverified_parts", "membership")
    return group


def stamps(group, *, initial=False):
    out = []
    for path, expected in group:
        st = os.stat(path)
        actual = (st.st_mtime_ns, st.st_size)
        # 索引扫描和请求之间可能又追加了事件。只允许暂时用它定位起点，
        # 码表未追上、文件截短或读完后签名再次变化时绝不报告完成。
        if actual != expected and not (initial and st.st_size > expected[1]):
            raise Incomplete("unstable_snapshot")
        out.append((path, actual, st.st_dev, st.st_ino, st.st_ctime_ns))
    return out


def _verify(s, r, *, selecting=False):
    meta = r["meta"]
    if meta.get("sid") != s["id"][len("codex-"):]:
        raise Incomplete("unverified_parts", "session")
    if meta.get("_turn_other_thread"):
        if selecting:
            return False
        raise Incomplete("unverified_parts", "target_missing")
    if not r["cwd"] or workspace_key(r["cwd"], "codex") != session_workspace_key(s):
        raise Incomplete("unverified_parts", "workspace")
    if (meta.get("parent") or "") != (s.get("root") or ""):
        raise Incomplete("unverified_parts", "parent")
    return True


_WAIT_PARTS_MAX = 1024


def _index(store, s, stamp):
    from sources import codex
    key = (s["id"], session_workspace_key(s), s.get("root"), stamp)
    with store.lock:
        cache = store._wait_parts
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        allow_cache = not store.privacy.enabled(s)
    r = codex.parse_turns(stamp[0], cache=allow_cache)
    result = None
    if _verify(s, r, selecting=True):
        result = (r["meta"].get("_turn_events", ()), bool(r["bad"]),
                  tuple(r["meta"].get("_compactions", ())))
    with store.lock:
        if not store.privacy.enabled(s):
            cache[key] = result
            while len(cache) > _WAIT_PARTS_MAX:
                cache.popitem(last=False)
        elif allow_cache:
            codex.drop_turn_ckpt(stamp[0])
    return result


def _order(starts, sequences):
    """原始事件时间决定顺序。时间相同则只认文件内顺序能唯一确定的先后。"""
    groups, prior = defaultdict(set), defaultdict(set)
    for tid, event in starts.items():
        groups[event["ts"]].add(tid)
    for seq in sequences:
        for a, b in zip(seq, seq[1:]):
            if starts[a]["ts"] > starts[b]["ts"]:
                raise Incomplete("ambiguous_turn")
            if a != b:
                prior[b].add(a)
    ordered = []
    for ts, ids in sorted(groups.items()):
        while ids:
            first = [k for k in ids if not (prior[k] & ids)]
            if len(first) != 1:
                raise Incomplete("ambiguous_turn")
            ordered.append(first[0])
            ids.remove(first[0])
    return ordered


def _answer(options, end, main):
    """优先定位到详情分片。无终态指纹时必须有无歧义的正式消息。"""
    digest = end.get("reply_digest")
    matches = [(part, msg) for part, msg in options
               if (msg["digest"] == digest if digest else msg["final"])]
    if not matches or len({msg["digest"] for _, msg in matches}) != 1:
        return None
    return max(matches, key=lambda pair: (pair[0] == main, pair[1]["ts"], pair[1]["at"]))


def merge(parts, main):
    """返回按原生轮次排序的轻量证据，part 和 at 始终是各自快照内的编号。"""
    starts, ends, invalid = {}, {}, set()
    start_parts, end_parts = {}, {}
    users, answers, activity = {}, defaultdict(list), defaultdict(int)
    prompts, unbound = {}, defaultdict(list)
    last_users = {}

    def remember_user(tid, part, user):
        if part == main:
            users.setdefault(tid, user["at"])
        previous = last_users.get(tid)
        if previous is None or (user["ts"], part == main, user["at"]) > (
                previous[1]["ts"], previous[0] == main, previous[1]["at"]):
            last_users[tid] = (part, user)

    sequences, orphan, suffixes = [], [], []
    observed_users = set()
    for part, ledger in enumerate(parts):
        active, detached, seq = None, None, []
        prefix = []
        seen_users = set()
        sequences.append(seq)
        for e in ledger:
            kind, tid, ts = e["kind"], e.get("turn_id"), e["ts"]
            if kind == "user":
                detached = None
                if not active:
                    prefix.append(e)
                else:
                    observed_users.add((ts, e["digest"]))
                    if active not in seen_users:
                        seen_users.add(active)
                        if prompts.setdefault(active, e["digest"]) != e["digest"]:
                            invalid.add(active)
                    remember_user(active, part, e)
                    activity[active] = max(activity[active], ts)
                continue
            if kind == "assistant":
                if tid and active and active != tid:
                    continue
                owner = tid or active
                if owner:
                    answers[owner].append((part, e))
                    activity[owner] = max(activity[owner], ts)
                else:
                    detached = e
                    if e["final"]:
                        unbound[e["digest"]].append((part, e))
                continue
            if not tid or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", tid) or not ts:
                orphan.append((ts, "incomplete_event"))
                continue
            if kind == "start":
                suffixes.append((part, None, prefix))
                prefix = []
                active, detached = tid, None
                seq.append(tid)
                if tid in starts and starts[tid]["ts"] != ts:
                    invalid.add(tid)
                elif tid not in starts or (part == main and start_parts[tid] != main):
                    starts[tid] = e
                    start_parts[tid] = part
                activity[tid] = max(activity[tid], ts)
                continue
            if active and active != tid:
                invalid.update((active, tid))
            if prefix:
                suffixes.append((part, tid, prefix))
                prefix = []
            if detached and detached["digest"] == e.get("reply_digest"):
                answers[tid].append((part, detached))
            active, detached = None, None
            prior = ends.setdefault(tid, e)
            if tid not in end_parts:
                end_parts[tid] = part
            if (prior["kind"] != kind or prior.get("reply_digest") != e.get("reply_digest")
                    or (prior.get("completed_at") or prior["ts"]) != (e.get("completed_at") or ts)):
                invalid.add(tid)
            elif part == main and end_parts[tid] != main:
                ends[tid] = e
                end_parts[tid] = part
        suffixes.append((part, None, prefix))

    if not starts:
        raise Incomplete("no_turn")
    order = _order(starts, sequences)
    # 只在同片后续终态能核验原生起点时绑定块号。单独重放的请求以及
    # 落在已知轮次内的补充要求不等于下一轮，也不能凭文字生成终态。
    latest = order[-1]
    lower = starts[latest]["ts"]
    upper = ends[latest]["ts"] if latest in ends else None
    for part, tid, pending in suffixes:
        for user in pending:
            ts = user["ts"]
            if tid in starts and starts[tid]["ts"] <= ts <= ends[tid]["ts"]:
                remember_user(tid, part, user)
            elif ts and (ts, user["digest"]) in observed_users:
                continue
            elif tid is None and ts >= lower and (upper is None or ts < upper):
                activity[latest] = max(activity[latest], ts)
            else:
                orphan.append((ts, "unbound_user"))
    orphan.extend((e["ts"], "unbound_end") for tid, e in ends.items() if tid not in starts)
    # 归属核验已通过。未配对的尾部只能阻止把上一轮当最新结果，
    # 不能抹掉已有的起点链，否则 --next 和已经锁定的 turn 都无法恢复。
    # 同时看见未配对请求和终态，不能按「请求先到」去等另一轮。
    # 取决于全部证据，不能由分片遍历先后决定。缺时间也不能推断新请求。
    issues = {issue if ts else "incomplete_event" for ts, issue in orphan if not ts or ts >= lower}
    tail = next((issue for issue in ("incomplete_event", "unbound_end", "unbound_user")
                 if issue in issues), None)
    rows = []
    for i, tid in enumerate(order):
        start, end = starts[tid], ends.get(tid)
        if end and end["ts"] < start["ts"]:
            invalid.add(tid)
        matches = [(p, m) for p, m in answers[tid] if m["ts"] >= start["ts"]]
        if end and end.get("reply_digest") and not matches:
            # 起点、正文和终态可能分别在三个文件。只认唯一时间窗内指纹吻合的正式答复。
            upper = starts[order[i+1]]["ts"] if i+1 < len(order) else float("inf")
            matches = [(p, m) for p, m in unbound[end["reply_digest"]]
                       if start["ts"] <= m["ts"] < upper]
        reply = _answer(matches, end, main) if end else None
        rows.append(dict(start=start, end=end, tid=tid, invalid=tid in invalid,
                         start_part=start_parts[tid], end_part=end_parts.get(tid),
                         user_idx=users.get(tid), last_user=last_users.get(tid),
                         reply=reply, activity=activity[tid]))
    return rows, tail


def collect(store, s):
    group = members(s)
    before = stamps(group, initial=True)
    main = next(i for i, (p, _) in enumerate(group) if p == s["file"])
    # 详情按调用量选片，可能选中子线程。仍保留其位置供引用判定，
    # 但不能用它的父线程或块号代表根线程，也不能因此改变已签发的游标。
    pieces = [None] * len(before)
    pieces[main] = _index(store, s, before[main])
    if pieces[main] is None:
        s = dict(s, root="")
    for i, stamp in enumerate(before):
        if i != main:
            pieces[i] = _index(store, s, stamp)
    count = sum(piece is not None for piece in pieces)
    if not count:
        raise Incomplete("unverified_parts", "target_missing")
    dirty = any(piece[1] for piece in pieces if piece is not None)
    rows, tail = merge([piece[0] if piece is not None else () for piece in pieces], main)
    all_compacts = [(i, m) for i, piece in enumerate(pieces) if piece is not None
                    for m in (piece[2] if len(piece) > 2 else ())]
    compaction = None
    if all_compacts:
        has_missing_ts = (any(not m.get("ts") for _, m in all_compacts)
                          and len({i for i, _ in all_compacts}) > 1)
        best_part, best_m = max(
            all_compacts,
            key=lambda pair: (pair[1].get("ts") or 0, pair[0] == main, pair[1].get("at", -1)))
        compaction = dict(part=best_part + 1, idx=best_m["at"], ts=best_m.get("ts"),
                          kind=best_m.get("kind") or "compacted",
                          marker_only=bool(best_m.get("marker_only", True)))
        if has_missing_ts:
            compaction["ambiguous"] = True
        if dirty:
            compaction["incomplete"] = True
    return dict(rows=rows, tail=tail, group=group, stamps=before, main=main, dirty=dirty,
                target=s, thread_parts=count, compaction=compaction)


def snapshot_change(joined):
    """增长只决定能否继续等。任何变化都不能作为确认终态的证据。"""
    if joined["dirty"]:
        return "unstable"
    try:
        after = stamps(joined["group"], initial=True)
    except (Incomplete, OSError):
        return "unstable"
    change = None
    for (_, expected), before, current in zip(joined["group"], joined["stamps"], after):
        if before != current:
            if before[2:4] != current[2:4] or current[1][1] <= before[1][1]:
                return "unstable"
        if current[1] != expected:
            change = "growing"
    return change


def handoff_messages(joined, ctx):
    """最新轮的请求和正式回复。跨片只读取指纹匹配的公开消息，不缓存正文。"""
    from sources import codex
    latest = joined["rows"][-1]
    messages, by_part = {}, defaultdict(dict)
    for role, source in (("user", latest["last_user"]), ("assistant", latest["reply"])):
        if not source:
            continue
        part, event = source
        idx = event["at"]
        if part == joined["main"]:
            if idx >= len(ctx) or ctx[idx]["k"] != role:
                raise Incomplete("unstable_snapshot")
            messages[role] = dict(refs=[idx], text=ctx[idx]["t"])
        else:
            by_part[part][(role, idx, event["digest"])] = role
    for part, keys in by_part.items():
        result = codex.parse(joined["group"][part][0], turn_index=True, message_keys=keys)
        _verify(joined["target"], result)
        if result["bad"] or result["messages"].keys() != keys.keys():
            raise Incomplete("unstable_snapshot")
        for key, role in keys.items():
            messages[role] = dict(refs=[], part=part+1, idx=key[1], text=result["messages"][key])
    return messages


def read_reply(s, joined, reply):
    """仅在 --reply 时取一次对应分片的同一块，复核角色、内容与来源。"""
    from sources import codex
    part, msg = reply
    path = joined["group"][part][0]
    r = codex.parse(path, turn_index=True, reply_key=(msg["at"], msg["digest"]))
    _verify(s, r)
    if r["bad"]:
        raise Incomplete("unstable_snapshot")
    if r["reply"] is None:
        raise Incomplete("unstable_snapshot")
    return r["reply"]
