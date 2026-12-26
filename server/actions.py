"""只读操作记录及重复携带分析。所有字数及次数均来自选中的可见会话。"""
import bisect
import hashlib
from collections import Counter
from core.events import is_windows_path, session_workspace_key, workspace_key
from . import history
from .retrieval import (BadQuery, choice, content, dates, event_in_range,
                        number, param, selected)


def _scope(host, q):
    bounds = dates(host, q)
    targets = selected(host, q, host.STORE.sessions())
    # 时间过滤以块事件为准，不能用最后一次 usage 时间剪掉尾部工具结果。
    if any(bounds):
        targets = [s for s in targets if s.get("rows_b") is None or
                   any(event_in_range(host, ts, bounds) for ts in s["rows_b"].ts)]
    cap = number(q, "max_sessions", 12, 0, 100000)
    subset = targets[:cap] if cap else targets
    return subset, bounds, {"matched_sessions": len(targets), "selected_sessions": len(subset),
                            "max_sessions": cap, "partial": len(subset) < len(targets),
                            "selection": "session mtime desc", "time_by": "event",
                            "from": bounds[0], "to": bounds[1]}


def _page(host, path, q, rows, **meta):
    lim = number(q, "limit", 30, 1, host.API_MAX_LIMIT)
    off = number(q, "offset", 0, 0, 10000000)
    doc = host.paged(rows[off:off+lim], len(rows), off, lim, path, q)
    doc["meta"].update(meta, ts_unit="unix_ms")
    return doc


def _target(s, path):
    if not path.startswith(("/", "file:///")) and not is_windows_path(path):
        root = session_workspace_key(s)
        path = root.rstrip("/") + "/" + path
    return workspace_key(path)


def _matches_file(target, wanted, suffix):
    if target == wanted:
        return True
    return bool(suffix) and target.endswith(suffix.casefold() if is_windows_path(target) else suffix)


def query(host, q):
    targets, bounds, scope = _scope(host, q)
    name, term = param(q, "tool").casefold(), param(q, "q").casefold()
    file = workspace_key(param(q, "file").replace("\\", "/"))
    # 只有相对路径允许按完整路径段匹配后缀。绝对路径必须完整命中。
    suffix = "/" + file if file and not file.startswith("/") and not is_windows_path(file) else ""
    status = choice(q, "status", ("all", "ok", "failed", "unknown"))
    op = choice(q, "operation", ("all", "read", "write", "shell", "other"))
    size = number(q, "snippet_chars", 180, 0, 4000)
    rows = []
    for s in targets:
        rb = s.get("rows_b")
        if rb is not None and "tool_call" not in rb.k:
            continue
        wanted = _target(s, file) if file else ""
        ctx = content(host, s)[0]
        for a, final in history.action_evidence(s, ctx):
            if (not event_in_range(host, a["ts"], bounds) or (name and a["tool"].casefold() != name)
                    or (op != "all" and a["operation"] != op)
                    or (status != "all" and a["status"] != status)):
                continue
            if file and not any(_matches_file(_target(s, p), wanted, suffix) for p in a["files"]):
                continue
            i, j = a["idx"], a["result_idx"]
            text = ctx[j]["t"] if j is not None else ""
            if term and not any(term in value.casefold() for value in (a["tool"], ctx[i]["t"], text, final or "")):
                continue
            if final is not None:
                run = a["execution"]
                run["final_snippet"] = history.evidence(final, size, tail=True) if size else ""
                run["final_url"] = "/api/s/%s/blocks/%d" % (a["sid"], run["final_idx"])
            a["command_truncated"] = len(a["command"]) > 800
            a["command"] = history.excerpt(a["command"], 800)
            a["result_snippet"] = history.evidence(text, size) if size else ""
            a["url"] = "/api/s/%s/blocks/%d" % (a["sid"], i)
            a["result_url"] = "/api/s/%s/blocks/%d" % (a["sid"], j) if j is not None else None
            rows.append(a)
    rows.sort(key=lambda a: (a["ts"] or 0, a["idx"]), reverse=True)
    return _page(host, "/api/actions", q, rows, scope=scope,
                 missing_results=sum(r["result_idx"] is None for r in rows))


def carry(host, q):
    sessions = selected(host, q, host.STORE.sessions())
    totals = {}
    for s in sessions:
        dig = s.get("digest") or host.STORE.digest_of(s["id"])
        slots = dig.get("tool_carry")
        if slots is None:
            d = host.STORE.get(s["id"])
            slots = host.G.tool_carry(d["ctx"], d["calls"], host.block_use_counts(d))
        for tool, metrics in slots.items():
            rec = totals.setdefault((s["src"], tool), {
                "src": s["src"], "tool": tool, "sessions": 0, "coverage": history.coverage(s)})
            rec["sessions"] += 1
            for key in ("results", "est", "uses", "usage_uses", "carry_tokens", "usage_carry_tokens"):
                rec[key] = rec.get(key, 0) + metrics[key]
            if metrics["max_est"] > rec.get("max_est", -1):
                rec.update(max_est=metrics["max_est"], sid=s["id"], idx=metrics["idx"])
    rows = sorted(totals.values(), key=lambda r: -r["usage_carry_tokens"])
    return _page(host, "/api/tools", q, rows, sessions=len(sessions), estimated=True,
                 basis="tool_result est × visible calls; usage_uses requires pin > 0",
                 units="estimated tokens, not a bill", missing_results_by_src=dict(Counter(
                     s["src"] for s in sessions if s.get("rows_b") is not None and
                     "tool_call" in s["rows_b"].k and "tool_result" not in s["rows_b"].k)))


def _fingerprint(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).digest()


def _candidates(host, s, ctx, calls, meta, bounds, threshold):
    """仅匹配同会话内的相同请求与完整结果。压缩后读取作为单独观察项。"""
    n = len(ctx)
    uses = host.G._block_uses(calls, n)
    counted = host.G._block_uses((c for c in calls if c["pin"]), n)
    boundaries = [cp["at"] for cp in meta.get("_compactions", ())]
    seen, edits, injected = {}, {}, {}
    previous = None

    def record(reason, i, prev=None, a=None):
        b = ctx[i]
        est = b["e"]
        after = prev is not None and bisect.bisect_right(boundaries, prev) < bisect.bisect_right(boundaries, i)
        return {"reason": reason, "sid": s["id"], "src": s["src"], "idx": i,
                "previous_idx": prev, "after_compaction": after, "ts": b.get("ts"),
                "tool": a["tool"] if a else None, "request_idx": a["idx"] if a else None,
                "target": history.excerpt((a["command"] or ", ".join(a["files"])), 160) if a else "",
                "est": est, "uses": uses[i], "usage_uses": counted[i],
                "usage_carry_tokens": est * counted[i], "coverage": history.coverage(s)}

    for a in history.actions(s, ctx):
        i, j = a["idx"], a["result_idx"]
        targets = tuple(_target(s, p) for p in a["files"])
        if a["operation"] == "write":
            for p in targets:
                edits[p] = i
        if j is None or not ctx[j]["n"] or not event_in_range(host, a["ts"], bounds):
            previous = None
            continue
        if ctx[j]["e"] >= threshold:
            yield record("large_result", j, a=a)
        sig = (a["tool"], _fingerprint(ctx[i]["t"]), _fingerprint(ctx[j]["t"]))
        failed = a["status"] == "failed"
        if failed and previous and sig == previous[0]:
            yield record("repeated_failure", j, previous[1], a)
        elif a["operation"] in ("read", "shell") and (targets or a["command"]):
            prev = seen.get(sig)
            if prev is not None and prev < i and not any(edits.get(p, -1) > prev for p in targets):
                yield record("repeated_" + a["operation"], j, prev, a)
            seen[sig] = j
        previous = (sig, j) if failed else None

    for i, b in enumerate(ctx):
        if b["k"] == "injected" and b["n"] and event_in_range(host, b["ts"], bounds):
            key = _fingerprint(b["t"])
            if key in injected:
                yield record("repeated_injection", i, injected[key])
            injected[key] = i


def waste(host, q):
    targets, bounds, scope = _scope(host, q)
    threshold = number(q, "min_tokens", 2000, 1, 100000000)
    rows = []
    for s in targets:
        if host.STORE.is_cached(s["id"]):
            d = host.STORE.get(s["id"])
            ctx, calls, meta = d["ctx"], d["calls"], d["meta"]
        else:
            ctx, calls, meta, _ = host.G.build(s["path"], full=True, file_hint=s.get("file"))
        rows.extend(_candidates(host, s, ctx, calls, meta, bounds, threshold))
    rows.sort(key=lambda r: (r["after_compaction"], -r["usage_carry_tokens"]))
    return _page(host, "/api/waste", q, rows, scope=scope, min_tokens=threshold,
                 candidates=sum(not r["after_compaction"] for r in rows),
                 after_compaction=sum(r["after_compaction"] for r in rows),
                 estimated=True, note="观察项可能重叠。压缩后重读单列，累计携带量不可当作可节省费用。")


def family(host, sessions, sid):
    """沿公开快照的父子边遍历，不穿过隐藏会话，不按标题或工作区猜测归属。"""
    root = next((s for s in sessions if s["id"] == sid), None)
    if root is None:
        raise KeyError(sid)
    relations, _ = host._subagent_relations_cached(sessions)
    nodes, seen = [], set()
    pending = [(root, None, 0, "root")]
    while pending:
        s, parent, depth, basis = pending.pop()
        if s["id"] in seen:
            continue
        seen.add(s["id"])
        nodes.append((s, parent, depth, basis))
        for child in reversed(relations.get(s["id"], [])):
            kind = "id" if child.get("root") else "time_window"
            pending.append((child, s["id"], depth+1, kind))
    return nodes


def tree(host, sid):
    nodes = family(host, host.STORE.sessions(), sid)
    rows, totals = [], Counter()
    for s, parent, depth, basis in nodes:
        rc = s.get("rows_c")
        if rc is None:
            rc = host.STORE.get(s["id"])["calls"]
        metrics = {key: sum(c.get(key) or 0 for c in rc)
                   for key in ("pin", "hit", "pout", "credit")}
        metrics.update(calls=len(rc), miss=metrics["pin"]-metrics["hit"],
                       cost=sum(c["cost"] if c.get("cost") is not None else host.call_cost(c) for c in rc))
        totals.update(metrics)
        rows.append(dict(metrics, sid=s["id"], src=s["src"], title=s["title"],
                         parent=parent, depth=depth, basis=basis))
    src = rows[0]["src"]
    return host.env(rows, totals=dict(totals), units=host.AGG_UNITS,
                    inferred_edges=sum(r["basis"] == "time_window" for r in rows),
                    coverage={"antigravity": "unknown", "codex": "explicit_parent_only",
                              "workbuddy": "request_id_or_time_window"}.get(src, "explicit_parent"))
