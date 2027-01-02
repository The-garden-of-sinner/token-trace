"""在明确指定的公开范围内比较两个等长自然日区间。只返回计数和块号。"""
from datetime import date, timedelta
import sqlite3

from core.events import command
from core.text import day_key, local_midnight
from . import history, retrieval, scans


_EVIDENCE_LIMIT = 20


_COMMAND_FIELDS = ("commands", "failed_commands", "unknown_status", "first_commands",
                   "unidentified_commands", "unknown_previous", "retries", "heuristic_retries")


def _command_counts(start, end):
    return {"from": start, "to": end, "retry_evidence": [], **dict.fromkeys(_COMMAND_FIELDS, 0)}


def _period(start, end):
    return dict(_command_counts(start.isoformat(), end.isoformat()), sessions=set(),
                calls=0, usage_calls=0, pin=0, hit=0)


def _periods(q):
    start, end = retrieval.param(q, "from"), retrieval.param(q, "to")
    try:
        lo, hi = date.fromisoformat(start), date.fromisoformat(end)
        if lo.isoformat() != start or hi.isoformat() != end:
            raise ValueError
    except ValueError:
        raise retrieval.BadQuery("compare requires from and to (YYYY-MM-DD)")
    if lo > hi:
        raise retrieval.BadQuery("from must not be later than to")
    try:
        prior = lo - timedelta(days=(hi - lo).days + 1)
    except OverflowError:
        raise retrieval.BadQuery("comparison period is out of range")
    return _period(prior, lo - timedelta(days=1)), _period(lo, hi)


def _selected(host, q):
    sid, ws = retrieval.param(q, "sid"), retrieval.param(q, "ws")
    if not ws and not sid:
        raise retrieval.BadQuery("compare requires ws or sid")
    mode = retrieval.choice(q, "ws_mode", ("exact", "tree", "contains", "here"))
    if mode == "here" and not ws:
        raise retrieval.BadQuery("ws_mode=here requires ws")
    src = retrieval.param(q, "src")
    if src and src not in host.PLAT_NAME:
        raise retrieval.BadQuery("invalid src")
    base = host.STORE.sessions()
    if mode != "here" or not (src or sid):
        return retrieval.selected(host, q, base), base
    # 先锁定最近工作区，避免该来源匹配不到时悄悄改查上级目录。
    if sid and not any(s["id"] == sid for s in base):
        raise KeyError(sid)
    here = {key: value for key, value in q.items() if key not in ("src", "sid")}
    return [s for s in retrieval.selected(host, here, base)
            if (not src or s["src"] == src) and (not sid or s["id"] == sid)], base


def _ms_windows(before, after):
    """两相邻自然日区间的本地零时毫秒边界 (lo_ms, mid_ms, hi_ms)，越界返回 None。"""
    try:
        return (int(local_midnight(before["from"]) * 1000),
                int(local_midnight(after["from"]) * 1000),
                int(local_midnight(after["to"], following=True) * 1000))
    except (ValueError, OverflowError, OSError):
        return None


def _in_window(host, stamps, bounds, scope, undated, ms_bounds=None):
    found = False
    missing = 0
    if ms_bounds is not None:
        lo_ms, hi_ms = ms_bounds
        for ts in stamps:
            if type(ts) is int:
                if 100_000_000_000 < ts < 32_503_680_000_000:
                    if lo_ms <= ts < hi_ms:
                        found = True
                    continue
                if ts <= 0 or ts >= 32_503_680_000_000:
                    missing += 1
                    continue
            day = host.G.day_key(ts)
            if not day:
                missing += 1
            elif bounds[0] <= day <= bounds[1]:
                found = True
    else:
        for ts in stamps:
            day = host.G.day_key(ts)
            if not day:
                missing += 1
            elif bounds[0] <= day <= bounds[1]:
                found = True
    if missing:
        scope[undated] += missing
    return found


def _candidates(host, q, bounds, ms_bounds=None):
    # 工具请求和 usage 可以在不同日期。按两类事件的并集取候选，再限制会话数。
    # 缺索引行时保留候选，只对入选的会话解析一次正文。
    # 两期共用一个候选集。默认按最近修改时间截断会系统性排除前期。
    cap = retrieval.number(q, "max_sessions", 0, 0, 100000)
    scope = dict(max_sessions=cap, selection="session mtime desc", time_by="event",
                 matched_sessions=0, fallback_sessions=0, skipped_lines=0,
                 unreadable_sessions=0, undated_calls=0, undated_tool_calls=0)
    targets = []
    chosen, base = _selected(host, q)
    for s in chosen:
        rc, rb = s.get("rows_c"), s.get("rows_b")
        has_calls = rc is None or _in_window(host, rc.ts, bounds, scope, "undated_calls", ms_bounds)
        need_tools = True
        if rb is not None:
            stamps = (ts for kind, ts in zip(rb.k, rb.ts) if kind == "tool_call")
            need_tools = _in_window(host, stamps, bounds, scope, "undated_tool_calls", ms_bounds)
        if has_calls or need_tools:
            scope["matched_sessions"] += 1
            if not cap or len(targets) < cap:
                targets.append((s, need_tools))
    scope.update(selected_sessions=len(targets), partial=len(targets) < scope["matched_sessions"])
    return targets, scope, base


def _bucket(periods, day):
    before, after = periods
    if before["from"] <= day <= after["to"]:
        return before if day < after["from"] else after


def _result(a):
    # 异步启动回执尚未给出执行结果，等最终退出块出现后才能认定失败。
    return a["execution"]["final_idx"] if "execution" in a else a["result_idx"]


def _commands(s, ctx, periods):
    previous = {}
    for a in history.actions(s, ctx):
        if a["operation"] != "shell":
            continue
        # 部分来源的 c 只保留 120 字，长命令要取工具参数中的原值。
        cmd = command(ctx[a["idx"]]["t"]) or a["command"].strip()
        last = previous.get(cmd)
        if cmd:
            previous[cmd] = a
        # 以重试发起日归期。此前同一会话中的失败可以落在另一个日期区间。
        p = _bucket(periods, day_key(a["ts"]))
        if p is None:
            continue
        p["commands"] += 1
        p["failed_commands"] += a["status"] == "failed"
        p["unknown_status"] += a["status"] == "unknown"
        result_idx = _result(last) if last else None
        if not cmd:
            p["unidentified_commands"] += 1
        elif last is None:
            p["first_commands"] += 1
        elif last["status"] == "unknown" or result_idx is None or result_idx >= a["idx"]:
            p["unknown_previous"] += 1
        elif last["status"] == "failed":
            p["retries"] += 1
            p["heuristic_retries"] += last["status_basis"] == "heuristic"
            if len(p["retry_evidence"]) < _EVIDENCE_LIMIT:
                p["retry_evidence"].append(dict(
                    sid=s["id"], failed_idx=last["idx"], failed_result_idx=result_idx,
                    failed_basis=last["status_basis"], retry_idx=a["idx"],
                    retry_result_idx=_result(a), retry_status=a["status"], retry_basis=a["status_basis"]))


def _command_totals(s, values, windows):
    ctx, _, meta, _ = values
    counts = [_command_counts(start, end) for start, end in windows]
    _commands(s, ctx, counts)
    return counts, meta.get("_skipped_lines", 0)


def _session(host, s, need_tools, periods, scope, windows, resolve, ms_win=None):
    calls, rb = s.get("rows_c"), s.get("rows_b")
    skipped = s.get("skipped") or 0
    fallback = calls is None or rb is None
    if fallback:
        scope["fallback_sessions"] += 1

    def measure():
        nonlocal calls
        ctx, rows, meta, _ = retrieval.content(host, s, keep_outputs=False)
        if calls is None:
            calls = rows
            scope["undated_calls"] += sum(not host.G.day_key(c["ts"]) for c in rows)
        if rb is None:
            scope["undated_tool_calls"] += sum(
                b["k"] == "tool_call" and not host.G.day_key(b["ts"]) for b in ctx)
        if need_tools:
            return _command_totals(s, (ctx, rows, meta, None), windows)
        return [], meta.get("_skipped_lines", 0)

    if need_tools or calls is None:
        try:
            # 缺少索引时还要从正文取调用记录。完整索引只需复用两期命令计数与引用。
            counts, bad = measure() if fallback else host.STORE.session_metrics(
                s, "compare", windows, lambda: resolve(s, measure))
        except (OSError, sqlite3.Error):
            scope["unreadable_sessions"] += 1
        else:
            skipped = max(skipped, bad)
            for p, item in zip(periods, counts):
                if item["commands"]:
                    p["sessions"].add(s["id"])
                for key in _COMMAND_FIELDS:
                    p[key] += item[key]
                left = _EVIDENCE_LIMIT - len(p["retry_evidence"])
                p["retry_evidence"].extend(item["retry_evidence"][:left])
    scope["skipped_lines"] += skipped
    if not calls:
        return
    sid = s["id"]
    b_per, a_per = periods
    b_calls = b_ucalls = b_pin = b_hit = 0
    a_calls = a_ucalls = a_pin = a_hit = 0
    if isinstance(calls, host.G.CallRows):
        c_ts, c_pin, c_hit = calls.ts, calls.pin, calls.hit
        if ms_win is not None:
            lo_ms, mid_ms, hi_ms = ms_win
            for i in range(len(c_ts)):
                ts = c_ts[i]
                if 100_000_000_000 < ts < 32_503_680_000_000:
                    if ts < lo_ms or ts >= hi_ms:
                        continue
                    is_before = ts < mid_ms
                else:
                    p = _bucket(periods, host.G.day_key(ts))
                    if p is None:
                        continue
                    is_before = p is b_per
                pin = c_pin[i]
                if is_before:
                    b_calls += 1
                    if pin > 0:
                        b_ucalls += 1
                        b_pin += pin
                        b_hit += c_hit[i]
                else:
                    a_calls += 1
                    if pin > 0:
                        a_ucalls += 1
                        a_pin += pin
                        a_hit += c_hit[i]
        else:
            for i in range(len(c_ts)):
                p = _bucket(periods, host.G.day_key(c_ts[i]))
                if p is None:
                    continue
                pin = c_pin[i]
                if p is b_per:
                    b_calls += 1
                    if pin > 0:
                        b_ucalls += 1
                        b_pin += pin
                        b_hit += c_hit[i]
                else:
                    a_calls += 1
                    if pin > 0:
                        a_ucalls += 1
                        a_pin += pin
                        a_hit += c_hit[i]
    else:
        for c in calls:
            ts = c["ts"]
            if ms_win is not None and type(ts) is int and 100_000_000_000 < ts < 32_503_680_000_000:
                if ts < ms_win[0] or ts >= ms_win[2]:
                    continue
                is_before = ts < ms_win[1]
            else:
                p = _bucket(periods, host.G.day_key(ts))
                if p is None:
                    continue
                is_before = p is b_per
            pin = c["pin"]
            if is_before:
                b_calls += 1
                if pin > 0:
                    b_ucalls += 1
                    b_pin += pin
                    b_hit += c["hit"]
            else:
                a_calls += 1
                if pin > 0:
                    a_ucalls += 1
                    a_pin += pin
                    a_hit += c["hit"]
    if b_calls:
        b_per["sessions"].add(sid)
        b_per["calls"] += b_calls
        b_per["usage_calls"] += b_ucalls
        b_per["pin"] += b_pin
        b_per["hit"] += b_hit
    if a_calls:
        a_per["sessions"].add(sid)
        a_per["calls"] += a_calls
        a_per["usage_calls"] += a_ucalls
        a_per["pin"] += a_pin
        a_per["hit"] += a_hit


def _finish(p):
    n = p["usage_calls"]
    miss = p["pin"] - p["hit"]
    p.update(sessions=len(p["sessions"]), missing_usage=p["calls"] - n, miss=miss,
             pin_per_call=p["pin"] / n if n else None, miss_per_call=miss / n if n else None,
             miss_rate=miss / p["pin"] if p["pin"] else None,
             retry_evidence_truncated=len(p["retry_evidence"]) < p["retries"])


def _delta(before, after):
    calls = bool(before["calls"] and after["calls"])
    usage = bool(before["usage_calls"] and after["usage_calls"])

    def has_status(p):
        # 重复命令看前一次的结果。只有首发命令时，至少要观察到一次明确状态。
        known_repeats = p["commands"] - p["first_commands"] - p["unidentified_commands"] - p["unknown_previous"]
        return known_repeats > 0 or (p["first_commands"] > 0 and p["commands"] > p["unknown_status"])

    commands = has_status(before) and has_status(after)
    out = {}
    for valid, names in ((calls, ("calls", "usage_calls")),
                         (usage, ("pin", "hit", "miss", "miss_rate", "pin_per_call", "miss_per_call")),
                         (commands, ("retries",))):
        for name in names:
            out[name] = after[name] - before[name] if valid else None
    return out


def query(host, q):
    before, after = _periods(q)
    ms_win = _ms_windows(before, after)
    ms_bounds = (ms_win[0], ms_win[2]) if ms_win is not None else None
    targets, scope, base = _candidates(host, q, (before["from"], after["to"]), ms_bounds)
    windows = tuple((p["from"], p["to"]) for p in (before, after))
    cold = [s for s, tools in targets
            if tools and s.get("rows_b") is not None and s.get("rows_c") is not None]
    with scans.prefetch(host, cold, _command_totals, windows, cache="compare") as resolve:
        for s, tools in scans.tracked(targets):
            _session(host, s, tools, (before, after), scope, windows, resolve, ms_win)
    _finish(before)
    _finish(after)
    return host.env(dict(before=before, after=after, delta=_delta(before, after)),
                    scope=scope, retry_evidence_limit=_EVIDENCE_LIMIT,
                    **retrieval.exclusion_meta(host, q, base),
                    note="差值为观察期减去前一期，每次调用的均值只计 pin > 0 的调用。"
                         "任务量、模型和记录完整性均可能变化，不能据此认定优化节省了多少。")
