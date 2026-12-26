"""Codex 同一公开 SID 的分片证据。只合并原生轮次，不拼接各文件的块列表。"""
from collections import defaultdict
import hashlib
import os
import re

from core.events import session_workspace_key, workspace_key
from sources import codex


class Incomplete(Exception):
    """无法确定分片边界时，不返回部分答案或内部路径。"""


def members(s):
    # gen_trace._assemble_codex 按 session_meta.sid 分组，文件名可以完全不同。
    rev = s.get("_rev") or ()
    group = rev[3] if len(rev) >= 4 and rev[0] == "codex" else None
    if not group or len(group) != s["_parts"] or s["file"] not in dict(group):
        raise Incomplete("unverified_parts")
    return group


def stamps(group):
    out = []
    for path, expected in group:
        st = os.stat(path)
        if (st.st_mtime_ns, st.st_size) != expected:
            raise Incomplete("unstable_snapshot")
        out.append((path, expected, st.st_dev, st.st_ino, st.st_ctime_ns))
    return out


def _verify(s, r):
    meta = r["meta"]
    if ("codex-" + meta.get("sid", "") != s["id"] or not r["cwd"]
            or workspace_key(r["cwd"], "codex") != session_workspace_key(s)
            or (meta.get("parent") or "") != (s.get("root") or "")):
        raise Incomplete("unverified_parts")
    if r["bad"]:
        raise Incomplete("unstable_snapshot")


def _index(store, s, stamp):
    key = (s["id"], session_workspace_key(s), s.get("root"), stamp)
    with store.lock:
        cache = store._wait_parts
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
    r = codex.parse(stamp[0], turn_index=True)
    _verify(s, r)
    events = r["meta"].get("_turn_events", ())
    with store.lock:
        if not store.privacy.enabled(s):
            cache[key] = events
            while len(cache) > 128:
                cache.popitem(last=False)
    return events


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
    sequences, orphan = [], []
    for part, ledger in enumerate(parts):
        active, detached, seq = None, None, []
        sequences.append(seq)
        for e in ledger:
            kind, tid, ts = e["kind"], e.get("turn_id"), e["ts"]
            if kind == "user":
                detached = None
                if not active:
                    orphan.append(ts)
                else:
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
                continue
            if not tid or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", tid) or not ts:
                orphan.append(ts)
                continue
            if kind == "start":
                active, detached = tid, None
                seq.append(tid)
                if tid in starts and starts[tid]["ts"] != ts:
                    invalid.add(tid)
                starts.setdefault(tid, e)
                activity[tid] = max(activity[tid], ts)
                continue
            if active and active != tid:
                invalid.update((active, tid))
            if detached and detached["digest"] == e.get("reply_digest"):
                answers[tid].append((part, detached))
            active, detached = None, None
            prior = ends.setdefault(tid, e)
            if (prior["kind"] != kind or prior.get("reply_digest") != e.get("reply_digest")
                    or (prior.get("completed_at") or prior["ts"]) != (e.get("completed_at") or ts)):
                invalid.add(tid)

    if not starts:
        raise Incomplete("no_turn")
    order = _order(starts, sequences)
    orphan.extend(e["ts"] for tid, e in ends.items() if tid not in starts)
    if any(not ts or ts >= starts[order[-1]]["ts"] for ts in orphan):
        raise Incomplete("unverified_parts")
    rows = []
    for tid in order:
        start, end = starts[tid], ends.get(tid)
        if end and end["ts"] < start["ts"]:
            invalid.add(tid)
        matches = [(p, m) for p, m in answers[tid] if m["ts"] >= start["ts"]]
        reply = _answer(matches, end, main) if end else None
        rows.append(dict(start=start, end=end, tid=tid, invalid=tid in invalid,
                         user_idx=users.get(tid), reply=reply, activity=activity[tid]))
    return rows


def collect(store, s):
    group = members(s)
    before = stamps(group)
    main = next(i for i, (p, _) in enumerate(group) if p == s["file"])
    rows = merge([_index(store, s, stamp) for stamp in before], main)
    return dict(rows=rows, group=group, stamps=before, main=main)


def read_reply(s, joined, reply):
    """仅在 --reply 时取一次对应分片的同一块，复核角色、内容与来源。"""
    part, msg = reply
    path = joined["group"][part][0]
    r = codex.parse(path, tokens=False)
    _verify(s, r)
    idx = msg["at"]
    if idx < len(r["ctx"]):
        block = r["ctx"][idx]
        if (block["k"] == "assistant"
                and hashlib.sha256(block["t"].encode("utf8", "replace")).hexdigest() == msg["digest"]):
            return block["t"]
    raise Incomplete("unstable_snapshot")
