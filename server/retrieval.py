"""Agent 的消息检索和取数范围。只接收 Store 提供的公开会话。"""
from collections import deque
import os
import re
import time
from urllib.parse import urlencode
from core.text import date_bounds_ms, day_key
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


_UUID_RX = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_EXCLUDE_PREFIXES = ("codex-", "antigravity-", "dsh-", "zcode-", "opencode-")


def _no_match(_sid):
    return False


def exclude_sid_matcher(raw):
    """排除匹配器：完整 SID 精确匹配；裸 UUID 大小写不敏感匹配 WorkBuddy 或已知平台前缀形式（含 dsh-session-<uuid>）。

    裸 UUID 匹配要求 UUID 前为 '-'（如 codex-<uuid>、session-<uuid>），不匹配下划线紧邻的 session_<hex>。
    """
    if not raw:
        return _no_match
    tokens = {x.strip() for x in raw.split(",") if x.strip()}
    if not tokens:
        return _no_match
    uuids = {t.lower() for t in tokens if len(t) == 36 and _UUID_RX.fullmatch(t)}
    if not uuids:
        return tokens.__contains__

    def match(sid):
        if sid in tokens:
            return True
        n = len(sid)
        if n == 36:
            return sid.lower() in uuids
        if n > 37 and sid[-37] == "-" and sid.startswith(_EXCLUDE_PREFIXES):
            return sid[-36:].lower() in uuids
        return False
    return match


def exclusion_meta(host, q, base=None, *, matcher=None):
    """显式传入 exclude_sid 时在 meta 顶层回显实际被排除的公开会话 ID。

    未传 exclude_sid 时直接返回空字典，绝不求值会话列表（保护快照复用与零重扫路径）。
    """
    raw = param(q, "exclude_sid")
    if not raw.strip():
        return {}
    if base is None:
        base = host.STORE.sessions(light_ok=True)
    match = matcher if matcher is not None else exclude_sid_matcher(raw)
    return {"excluded_sids": sorted({s["id"] for s in base if match(s["id"])})}


def selected(host, q, base):
    sid, src = param(q, "sid"), param(q, "src")
    excluded = exclude_sid_matcher(param(q, "exclude_sid"))
    ws = param(q, "ws")
    mode = choice(q, "ws_mode", ("exact", "tree", "contains", "here"))
    if sid and not any(s["id"] == sid for s in base):
        raise KeyError(sid)
    sessions = [s for s in base if (not sid or s["id"] == sid)
                and (not src or src == (s.get("src") or "workbuddy"))]
    if mode == "here":
        if not ws:
            raise BadQuery("ws_mode=here requires ws")
        path = workspace_key(ws)
        keys = [(session_workspace_key(s), s) for s in sessions]
        parent = max((k for k, _ in keys if k and in_dir(path, k)), key=len, default=None)
        sessions = [s for k, s in keys if k == parent]
    elif ws:
        sessions = [s for s in sessions if workspace_matches(s, ws, mode)]
    if excluded is not _no_match:
        sessions = [s for s in sessions if not excluded(s["id"])]
    return sorted(sessions, key=lambda s: -(s.get("mtime") or 0))


def dates(host, q):
    start, end, err = host._parse_date_filter(q)
    if err:
        raise BadQuery(err)
    return start, end


def _always_true(_ts):
    return True


def event_matcher(bounds):
    """编译日期闭区间判断函数：正常 Unix 毫秒整数走 O(1) 整型比较，其余值回退 day_key。"""
    start, end = bounds
    if not start and not end:
        return _always_true
    ms = date_bounds_ms(start, end)
    if ms is None:
        return lambda ts: event_in_range(ts, bounds)
    lo_ms, hi_ms = ms

    def in_range(ts):
        if type(ts) is int and 100_000_000_000 < ts < 32_503_680_000_000:
            return (lo_ms is None or ts >= lo_ms) and (hi_ms is None or ts < hi_ms)
        if not ts:
            return False
        day = day_key(ts)
        return bool(day and (not start or day >= start) and (not end or day <= end))

    return in_range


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
    qenc = urlencode({"q": term})
    sid = s["id"]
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
               "href": "/s/%s/b/%d?part=%d&%s" % (sid, i, parts[0], qenc)}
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


def _messages(host, s, ctx, calls, turns, scope, term, in_range, reverse, size, cap):
    # outputs 可能有不在 ctx 里的分段。相同来源的回答在 all 里只出现一次。
    rows = []
    if scope in ("all", "blocks"):
        rows = _blocks(host, s, ctx, term, reverse,
                       lambda b: in_range(b["ts"]), size, cap, False)
    if scope == "turns":
        for r in host.G.turn_hits(ctx, turns, term, s["id"], s["ws"]):
            idx = r["block_idx"]
            if idx is None:
                continue
            b = ctx[idx]
            if in_range(b["ts"]):
                r.update(ts=b["ts"], snippet=snippet(b["t"], r["pos"], len(term), size))
                rows.append(r)
    if scope in ("all", "outputs"):
        qenc = urlencode({"q": term})
        for c in calls:
            for k, o in enumerate(c["out"]):
                if scope == "all" and o.get("idx") is not None:
                    continue
                ts = c["ts"]
                if not in_range(ts):
                    continue
                pos, _ = host._hit_positions(o["text"], term, 1)
                if pos:
                    part = pos[0] // host.PART_CHARS
                    rows.append({"kind": "output", "seq": c["seq"], "seg": k,
                                 "label": o["label"], "pos": pos[0], "ts": ts, "part": part,
                                 "chars": len(o["text"]), "block_idx": o.get("idx"),
                                 "snippet": snippet(o["text"], pos[0], len(term), size),
                                 "href": "/s/%s/o/%d?seg=%d&part=%d&%s" % (s["id"], c["seq"], k, part, qenc)})
    if reverse:
        rows.sort(key=lambda r: -r["ts"])
    return rows[:cap] if cap else rows


FILTERS = ("ws", "ws_mode", "exclude_sid", "sort", "group", "time_by", "snippet_chars", "kind", "after", "before")


def _list_blocks(host, q, base, *, started, mode, reverse, scope, kinds, limit, off, size,
                 session_bounds, event_bounds, after_idx, before_idx):
    from . import history
    if scope not in ("all", "blocks"):
        raise BadQuery("listing blocks requires scope=blocks or all")
    if choice(q, "group", ("none", "session")) == "session":
        raise BadQuery("group=session is not supported when listing blocks without q")
    targets = selected(host, q, base)
    if mode == "mtime":
        targets = host._filter_sessions_mtime(targets, session_bounds[0], session_bounds[1], sorted_desc=True)
    if not targets:
        return host.env([], total=0, offset=off, limit=limit, has_more=False, truncated=False,
                        mode="list", per_session=0, group=False, capped_sessions=0,
                        scanned=0, sessions=0, time_by=mode,
                        order="session_mtime_desc, " + ("latest_first" if reverse else "source_order"),
                        scan_ms=int((time.monotonic() - started) * 1000), ts_unit="unix_ms",
                        **exclusion_meta(host, q, base))
    s = targets[0]
    sid = s["id"]
    ctx, _, _, _ = content(host, s, keep_outputs=False)
    lo = 0 if after_idx is None else after_idx
    hi = (len(ctx) - 1) if before_idx is None else min(len(ctx) - 1, before_idx)
    indices = range(hi, lo - 1, -1) if reverse else range(lo, hi + 1)
    in_range = event_matcher(event_bounds)
    matched = [i for i in indices
               if (not kinds or ctx[i]["k"] in kinds) and in_range(ctx[i].get("ts"))]
    total = len(matched)
    page = matched[off:off + limit]
    rows = [{"kind": "block", "idx": i, "ts": ctx[i]["ts"], "label": ctx[i]["l"], "btype": ctx[i]["k"],
             "chars": ctx[i]["n"], "snippet": history.excerpt(ctx[i]["t"], size),
             "href": "/s/%s/b/%d" % (sid, i), "sid": sid, "ws": s["ws"], "src": s["src"]}
            for i in page]
    has_more = off + len(rows) < total
    doc = host.paged(rows, total, off, limit, "/api/search", q)
    doc["meta"].update(has_more=has_more, truncated=has_more,
                       mode="list", per_session=0, group=False, capped_sessions=0,
                       scanned=1, sessions=1, time_by=mode,
                       order="session_mtime_desc, " + ("latest_first" if reverse else "source_order"),
                       scan_ms=int((time.monotonic() - started) * 1000), ts_unit="unix_ms",
                       **exclusion_meta(host, q, base))
    return doc


def search(host, q, base, find=False, *, rows_only=False):
    term = param(q, "q")
    sid_arg = param(q, "sid")
    has_after = "after" in q and param(q, "after") != ""
    has_before = "before" in q and param(q, "before") != ""
    after_idx = number(q, "after", 0, 0, 100000000) if has_after else None
    before_idx = number(q, "before", 0, 0, 100000000) if has_before else None
    if (has_after or has_before) and not sid_arg:
        raise BadQuery("after and before require sid")
    if after_idx is not None and before_idx is not None and after_idx > before_idx:
        raise BadQuery("after must not exceed before")
    list_mode = (not find and not term and bool(sid_arg))
    if not list_mode and not 2 <= len(term) <= 200:
        raise BadQuery("q must contain 2..200 characters")
    reverse = choice(q, "sort", ("default", "latest")) == "latest"
    mode = choice(q, "time_by", ("mtime", "event"))
    group = choice(q, "group", ("none",) if find else ("none", "session")) == "session"
    if find:
        req_scope = param(q, "scope")
        if req_scope and req_scope != "blocks":
            raise BadQuery("find only supports scope=blocks")
        scope = "blocks"
    else:
        scope = choice(q, "scope", ("all", "blocks", "turns", "outputs"))
    kinds = {k.strip() for k in param(q, "kind").split(",") if k.strip()}
    if kinds and (not kinds.issubset(host.TYPES) or scope not in ("all", "blocks")):
        raise BadQuery("kind expects block types and scope=blocks or all")
    if kinds:
        scope = "blocks"
    limit = number(q, "limit", host.FIND_MAX_BLOCKS if find else host.SEARCH_MAX, 1, host.API_MAX_LIMIT)
    per = number(q, "per", 0 if sid_arg and not group else host.SEARCH_PER_SESSION, 0, host.API_MAX_LIMIT)
    if group and not per:
        raise BadQuery("group=session requires a positive per-session limit")
    off = number(q, "offset", 0, 0, 10000000)
    if off and not find and not list_mode:
        raise BadQuery("offset is only supported by /api/find")
    size = number(q, "snippet_chars", max(160, len(term)), 1, 4000)
    start, end = dates(host, q)
    bounds = (start, end) if mode == "event" else ("", "")
    started = time.monotonic()
    if list_mode:
        return _list_blocks(host, q, base, started=started, mode=mode, reverse=reverse, scope=scope,
                            kinds=kinds, limit=limit, off=off, size=size,
                            session_bounds=(start, end), event_bounds=bounds,
                            after_idx=after_idx, before_idx=before_idx)
    targets = selected(host, q, base)
    if not sid_arg and param(q, "include_guardian") not in ("1", "true", "yes"):
        targets = [s for s in targets if not host.G.skip_codex_deep(s)]
    if mode == "mtime":
        targets = host._filter_sessions_mtime(targets, start, end, sorted_desc=True)
    use_prefilter = not os.environ.get("TRACE_NO_PREFILTER")
    spec = host._prefilter_needles(term) if use_prefilter else None
    checks = host.bloom_mod.query_checks(term) if use_prefilter else ()
    codex_scan = spec and not (os.environ.get("TRACE_NO_EXTSCAN") or os.environ.get("TRACE_NO_LINESCAN"))
    use_idx_range = after_idx is not None or before_idx is not None
    if use_idx_range and scope not in ("all", "blocks"):
        raise BadQuery("after and before require scope=blocks or all")
    ic_cand = None
    if not sid_arg and not use_idx_range and use_prefilter and host._IC.enabled():
        ic_cand = host._IC.candidate_sids(
            term, host._index_fingerprint(base),
            require_all_scope=(not find and scope in ("all", "outputs")))
    rows, scanned, clipped, capped_sessions = [], 0, False, 0
    in_range = event_matcher(bounds)

    def accept(b):
        return (not kinds or b["k"] in kinds) and in_range(b.get("ts"))

    for s in targets:
        if not find and len(rows) >= limit:
            clipped = True
            break
        scanned += 1
        cap = 0 if find else (per if group else min(per or limit, limit - len(rows)))
        sid = s["id"]
        matches = None
        if not use_idx_range and not host.STORE.is_cached(sid):
            if ic_cand is not None and sid in ic_cand[1] and sid not in ic_cand[0]:
                continue
            # Codex 的 scope=all 还检索非 ctx 的 reasoning 摘要 out 段，而 s["bloom"] 只喂了块文本，
            # 不能用块 bloom 否决整会话（Codex 块快路径自带 _file_may_match 原始字节预筛，不会变慢）。
            if checks and s.get("bloom") and (
                    scope in ("blocks", "turns")
                    or (s.get("bloom_scope") == "all" and s["src"] != "codex")):
                if not host.bloom_mod.may_contain(s["bloom"], checks):
                    continue
            if codex_scan and s["src"] == "codex" and s.get("file") and scope in ("blocks", "all"):
                # Codex 的助手回答文本都有块号；reasoning 可见摘要是无块号的 out 段，scope=all 需额外核对。
                matches = _codex_blocks(host, s, spec, term, reverse, accept, size, cap, find)
                if (matches is not None and scope == "all"
                        and not os.environ.get("TRACE_NO_EXTSCAN")):
                    from sources import codex as _cx
                    if _cx.reasoning_summaries_may_match(s["file"], spec[0], spec[1]):
                        # 可能命中思考摘要：回退到完整加载（带 outputs）统一精确匹配，保证不漏摘要命中
                        matches = None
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
            if use_idx_range:
                lo = 0 if after_idx is None else after_idx
                hi = (len(ctx) - 1) if before_idx is None else min(len(ctx) - 1, before_idx)
                indices = range(hi, lo - 1, -1) if reverse else range(lo, hi + 1)
                matches = _block_hits(host, s, ((i, ctx[i]) for i in indices), term, accept, size, cap, find)
            elif scope == "blocks":
                matches = _blocks(host, s, ctx, term, reverse, accept, size, cap, find)
            else:
                matches = _messages(host, s, ctx, calls, turns, scope, term, in_range, reverse, size, cap)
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
        find_meta = dict(meta, total_hits=sum(r["count"] for r in rows),
                         **exclusion_meta(host, q, base))
        if rows_only:
            return rows, find_meta
        result = host.paged(rows[off:off+limit], len(rows), off, limit, "/api/find", q)
        result["meta"].update(find_meta)
        return result
    return host.env(rows, total=len(rows), limit=limit, per_session=per, group=group,
                    capped_sessions=capped_sessions, truncated=clipped or len(rows) == limit, **meta,
                    **exclusion_meta(host, q, base))
