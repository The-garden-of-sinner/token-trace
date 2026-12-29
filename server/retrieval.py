"""Agent 的消息检索和取数范围。只接收 Store 提供的公开会话。"""
from collections import deque
import os
import time
from urllib.parse import urlencode
from core.text import day_key
from core.events import in_dir, session_workspace_key, snippet, workspace_key, workspace_matches


class BadQuery(ValueError):
    pass


def param(q, name, default=""):
    return (q.get(name) or [default])[0].strip()


def number(q, name, default, low, high):
    try:
        value = int(param(q, name, str(default)))
        if low <= value <= high:
            return value
    except ValueError:
        pass
    raise BadQuery("%s must be an integer in %d..%d" % (name, low, high))


def choice(q, name, options):
    value = param(q, name) or options[0]
    if value not in options:
        raise BadQuery("invalid %s (allowed: %s)" % (name, ",".join(options)))
    return value


def selected(host, q, base):
    sid, src = param(q, "sid"), param(q, "src")
    exclude = {item.strip() for item in param(q, "exclude_sid").split(",")}
    ws = param(q, "ws")
    mode = choice(q, "ws_mode", ("exact", "tree", "contains", "here"))
    if sid and not any(s["id"] == sid for s in base):
        raise KeyError(sid)
    sessions = [s for s in base if (not sid or s["id"] == sid)
                and (not src or src == s["src"])]
    if mode == "here":
        if not ws:
            raise BadQuery("ws_mode=here requires ws")
        path = workspace_key(ws)
        keys = [(session_workspace_key(s), s) for s in sessions]
        parent = max((k for k, _ in keys if k and in_dir(path, k)), key=len, default=None)
        sessions = [s for k, s in keys if k == parent]
    elif ws:
        sessions = [s for s in sessions if workspace_matches(s, ws, mode)]
    return sorted((s for s in sessions if s["id"] not in exclude),
                  key=lambda s: -(s.get("mtime") or 0))


def dates(host, q):
    start, end, err = host._parse_date_filter(q)
    if err:
        raise BadQuery(err)
    return start, end


def event_in_range(ts, dates):
    start, end = dates
    if not start and not end:
        return True
    day = day_key(ts) if ts else ""
    return bool(day and (not start or day >= start) and (not end or day <= end))


def content(host, s, *, keep_outputs=True, tokens=False):
    """未缓存的跨会话查询只读一次，不把全库正文装入 LRU。"""
    if host.STORE.is_cached(s["id"]):
        d = host.STORE.get(s["id"])
        return d["ctx"], d["calls"], d["meta"], d["turns"]
    return host.G.build(s["path"], full=True, tokens=tokens, file_hint=s.get("file"),
                        keep_outputs=keep_outputs)


def _blocks(host, s, ctx, term, reverse, accept, size, cap, find):
    order = range(len(ctx) - 1, -1, -1) if reverse else range(len(ctx))
    return _block_hits(host, s, ((i, ctx[i]) for i in order), term, accept, size, cap, find)


def _block_hits(host, s, blocks, term, accept, size, cap, find, keep_last=False):
    rows = deque(maxlen=cap or None) if keep_last else []
    for i, b in blocks:
        if not accept(b):
            continue
        pos, capped = host._hit_positions(b["t"], term, host.FIND_MAX_HITS if find else 1)
        if not pos:
            continue
        parts = sorted({p // host.PART_CHARS for p in pos})
        row = {"kind": "block", "idx": i, "ts": b["ts"], "label": b["l"], "btype": b["k"],
               "chars": b["n"], "pos": pos[0], "parts": parts[:host.FIND_MAX_PARTS],
               "parts_total": len(parts), "count": len(pos), "capped": capped,
               "positions": pos[:5], "snippet": snippet(b["t"], pos[0], len(term), size),
               "href": "/s/%s/b/%d?%s" % (s["id"], i, urlencode({"part": parts[0], "q": term}))}
        rows.append(row)
        if not keep_last and cap and len(rows) >= cap:
            break
    return list(reversed(rows)) if keep_last else rows


def _codex_blocks(host, s, spec, term, reverse, accept, size, cap, find):
    """普通文件用已校验的块数倒读。压缩文件及轻索引顺读，只保留本页末 N 条。"""
    from sources import codex
    path = s["file"]
    rev = s.get("_rev") or ()
    if len(rev) < 3 or rev[:2] != ("codex", path) or s.get("skipped"):
        return None

    def unchanged():
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size) == rev[2]

    try:
        if not unchanged():
            return None
        rows = s.get("rows_b")
        backward = reverse and rows is not None and not path.endswith((".zst", ".zstd"))
        blocks = codex.candidate_blocks(path, *spec, rows=rows, reverse=backward)
        result = _block_hits(host, s, blocks, term, accept, size, cap, find,
                             keep_last=reverse and not backward)
        return result if unchanged() else None
    except (OSError, ValueError, RuntimeError):
        return None


def _messages(host, s, ctx, calls, turns, scope, term, bounds, reverse, size, cap):
    # outputs 可能有不在 ctx 里的分段。相同来源的回答在 all 里只出现一次。
    rows = []
    if scope in ("all", "blocks"):
        rows = _blocks(host, s, ctx, term, reverse,
                       lambda b: event_in_range(b["ts"], bounds), size, cap, False)
    if scope == "turns":
        for r in host.G.turn_hits(ctx, turns, term, s["id"], s["ws"]):
            idx = r["block_idx"]
            if idx is None:
                continue
            b = ctx[idx]
            if event_in_range(b["ts"], bounds):
                r.update(ts=b["ts"], snippet=snippet(b["t"], r["pos"], len(term), size))
                rows.append(r)
    if scope in ("all", "outputs"):
        for c in calls:
            for k, o in enumerate(c["out"]):
                if scope == "all" and o.get("idx") is not None:
                    continue
                ts = c["ts"]
                if not event_in_range(ts, bounds):
                    continue
                pos, _ = host._hit_positions(o["text"], term, 1)
                if pos:
                    part = pos[0] // host.PART_CHARS
                    rows.append({"kind": "output", "seq": c["seq"], "seg": k,
                                 "label": o["label"], "pos": pos[0], "ts": ts, "part": part,
                                 "chars": len(o["text"]), "block_idx": o.get("idx"),
                                 "snippet": snippet(o["text"], pos[0], len(term), size),
                                 "href": "/s/%s/o/%d?%s" % (s["id"], c["seq"],
                                    urlencode({"seg": k, "part": part, "q": term}))})
    if reverse:
        rows.sort(key=lambda r: -r["ts"])
    return rows[:cap] if cap else rows


FILTERS = ("ws", "ws_mode", "exclude_sid", "sort", "group", "time_by", "snippet_chars", "kind")


def search(host, q, base, find=False):
    term = param(q, "q")
    if not 2 <= len(term) <= 200:
        raise BadQuery("q must contain 2..200 characters")
    reverse = choice(q, "sort", ("default", "latest")) == "latest"
    mode = choice(q, "time_by", ("mtime", "event"))
    group = choice(q, "group", ("none",) if find else ("none", "session")) == "session"
    scope = "blocks" if find else choice(q, "scope", ("all", "blocks", "turns", "outputs"))
    kinds = {k.strip() for k in param(q, "kind").split(",") if k.strip()}
    if kinds and (not kinds.issubset(host.TYPES) or scope not in ("all", "blocks")):
        raise BadQuery("kind expects block types and scope=blocks or all")
    if kinds:
        scope = "blocks"
    limit = number(q, "limit", host.FIND_MAX_BLOCKS if find else host.SEARCH_MAX, 1, host.API_MAX_LIMIT)
    per = number(q, "per", 0 if param(q, "sid") and not group else host.SEARCH_PER_SESSION, 0, host.API_MAX_LIMIT)
    if group and not per:
        raise BadQuery("group=session requires a positive per-session limit")
    off = number(q, "offset", 0, 0, 10000000)
    if off and not find:
        raise BadQuery("offset is only supported by /api/find")
    size = number(q, "snippet_chars", max(160, len(term)), 1, 4000)
    start, end = dates(host, q)
    bounds = (start, end) if mode == "event" else ("", "")
    targets = selected(host, q, base)
    if mode == "mtime":
        targets = host._filter_sessions_mtime(targets, start, end, sorted_desc=True)
    use_prefilter = not os.environ.get("TRACE_NO_PREFILTER")
    spec = host._prefilter_needles(term) if use_prefilter else None
    checks = host.bloom_mod.query_checks(term) if use_prefilter else ()
    codex_scan = spec and not (os.environ.get("TRACE_NO_EXTSCAN") or os.environ.get("TRACE_NO_LINESCAN"))
    started = time.monotonic()
    rows, scanned, clipped, capped_sessions = [], 0, False, 0

    def accept(b):
        return (not kinds or b["k"] in kinds) and event_in_range(b.get("ts"), bounds)

    for s in targets:
        if not find and len(rows) >= limit:
            clipped = True
            break
        scanned += 1
        cap = 0 if find else (per if group else min(per or limit, limit - len(rows)))
        sid = s["id"]
        matches = None
        if not host.STORE.is_cached(sid):
            if checks and s.get("bloom") and (scope in ("blocks", "turns") or s.get("bloom_scope") == "all"):
                if not host.bloom_mod.may_contain(s["bloom"], checks):
                    continue
            if codex_scan and s["src"] == "codex" and s.get("file") and scope in ("blocks", "all"):
                # Codex 的所有助手输出都有块号。保留 all 模式先限额再按时间排序的语义。
                matches = _codex_blocks(host, s, spec, term, reverse, accept, size, cap, find)
                if matches and scope == "all" and reverse:
                    matches.sort(key=lambda r: -r["ts"])
            elif spec and s["src"] == "workbuddy":
                # 有有效行前缀时直接从尾部扫，避免先从头读完整份文件。
                if scope != "blocks" or (reverse and s["path"] not in host.LINE_CACHE):
                    if not host._file_may_contain(s["path"], *spec):
                        continue
                if scope == "blocks":
                    status, matches = host._line_search_blocks_early(
                        s, term, *spec, max_rows=cap, hit_cap=host.FIND_MAX_HITS if find else 1,
                        reverse=reverse, accept=accept, snippet_chars=size)
                    if status == "fallback":
                        matches = None
        if matches is None:
            ctx, calls, _, turns = content(host, s)
            if scope == "blocks":
                matches = _blocks(host, s, ctx, term, reverse, accept, size, cap, find)
            else:
                matches = _messages(host, s, ctx, calls, turns, scope, term, bounds, reverse, size, cap)
        if not matches:
            continue
        for r in matches:
            if r["kind"] == "block" and not find:
                r["part"] = r["parts"][0]
                for key in ("parts", "parts_total", "count", "capped", "positions"):
                    del r[key]
            r.update(sid=sid, ws=s["ws"], src=s["src"])
        if not find and cap and len(matches) == cap:
            capped_sessions += 1
        if group:
            rows.append({"sid": sid, "title": s["title"], "src": s["src"], "ws": s["ws"],
                         "mtime": s["mtime"], "matches": matches})
        else:
            rows.extend(matches)
    meta = dict(scanned=scanned, sessions=len(targets), time_by=mode,
                order="session_mtime_desc, " + ("latest_first" if reverse else "source_order"),
                scan_ms=int((time.monotonic() - started) * 1000))
    if find:
        result = host.paged(rows[off:off+limit], len(rows), off, limit, "/api/find", q)
        result["meta"].update(meta, total_hits=sum(r["count"] for r in rows))
        return result
    return host.env(rows, total=len(rows), limit=limit, per_session=per, group=group,
                    capped_sessions=capped_sessions, truncated=clipped or len(rows) == limit, **meta)
