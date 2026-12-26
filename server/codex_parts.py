"""Codex 同一公开 SID 的分片证据。只合并原生轮次，不拼接各文件的块列表。"""
from collections import defaultdict
import os
import re

from core.events import session_workspace_key, workspace_key


class Incomplete(Exception):
    """无法确定分片边界时，不返回部分答案或内部路径。"""


def members(s):
    # gen_trace._assemble_codex 按 session_meta.sid 分组，文件名可以完全不同。
    rev = s.get("_rev") or ()
    group = rev[3] if len(rev) >= 4 and rev[0] == "codex" else None
    if not group or len(group) != s["_parts"] or s["file"] not in dict(group):
        raise Incomplete("unverified_parts")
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


def _verify(s, r):
    meta = r["meta"]
    if ("codex-" + meta.get("sid", "") != s["id"] or not r["cwd"]
            or workspace_key(r["cwd"], "codex") != session_workspace_key(s)
            or (meta.get("parent") or "") != (s.get("root") or "")):
        raise Incomplete("unverified_parts")


def _index(store, s, stamp):
    from sources import codex
    key = (s["id"], session_workspace_key(s), s.get("root"), stamp)
    with store.lock:
        cache = store._wait_parts
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
    r = codex.parse(stamp[0], turn_index=True)
    _verify(s, r)
    result = r["meta"].get("_turn_events", ()), bool(r["bad"])
    with store.lock:
        if not store.privacy.enabled(s):
            cache[key] = result
            while len(cache) > 128:
                cache.popitem(last=False)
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
    users, answers, activity = {}, defaultdict(list), defaultdict(int)
    prompts, unbound = {}, defaultdict(list)
    sequences, orphan, suffixes = [], [], []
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
                    if active not in seen_users:
                        seen_users.add(active)
                        if prompts.setdefault(active, e["digest"]) != e["digest"]:
                            invalid.add(active)
                    if part == main:
                        users.setdefault(active, e["at"])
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
                orphan.append(ts)
                continue
            if kind == "start":
                orphan.extend(u["ts"] for u in prefix)
                prefix.clear()
                active, detached = tid, None
                seq.append(tid)
                if tid in starts and starts[tid]["ts"] != ts:
                    invalid.add(tid)
                starts.setdefault(tid, e)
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
            if (prior["kind"] != kind or prior.get("reply_digest") != e.get("reply_digest")
                    or (prior.get("completed_at") or prior["ts"]) != (e.get("completed_at") or ts)):
                invalid.add(tid)
        suffixes.append((part, None, prefix))

    if not starts:
        raise Incomplete("no_turn")
    order = _order(starts, sequences)
    # 新文件可能从追加要求开始。只在同片后续终态能核验原生起点时绑定；
    # 没有终态时允许继续等已开始的轮次，不拿片内文字推断完成。
    latest = order[-1]
    for part, tid, pending in suffixes:
        for user in pending:
            ts = user["ts"]
            if tid in starts and starts[tid]["ts"] <= ts <= ends[tid]["ts"]:
                if part == main:
                    users.setdefault(tid, user["at"])
            elif tid is None and latest not in ends and ts >= starts[latest]["ts"]:
                activity[latest] = max(activity[latest], ts)
            else:
                orphan.append(ts)
    orphan.extend(e["ts"] for tid, e in ends.items() if tid not in starts)
    if any(not ts or ts >= starts[order[-1]]["ts"] for ts in orphan):
        raise Incomplete("unverified_parts")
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
                         user_idx=users.get(tid), reply=reply, activity=activity[tid]))
    return rows


def collect(store, s):
    group = members(s)
    before = stamps(group, initial=True)
    main = next(i for i, (p, _) in enumerate(group) if p == s["file"])
    pieces = [_index(store, s, stamp) for stamp in before]
    dirty = any(piece[1] for piece in pieces)
    rows = merge([piece[0] for piece in pieces], main)
    return dict(rows=rows, group=group, stamps=before, main=main, dirty=dirty)


def unchanged(joined):
    try:
        return not joined["dirty"] and stamps(joined["group"]) == joined["stamps"]
    except (Incomplete, OSError):
        return False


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
