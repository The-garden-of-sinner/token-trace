"""只读 JSON API、分析宽表、分组聚合、排行导出与字段字典模块。"""
from . import retrieval
from core.text import local_midnight

import datetime
import io
import json
import re
import threading
import time
import weakref
from collections import Counter, OrderedDict
from urllib.parse import urlencode

_T = None


def bind(host):
    """绑定宿主 trace_server 模块，确保热替换与单测 monkeypatch 实时可见。"""
    global _T
    _T = host


def env(data, **meta):
    return {"ok": True, "data": data, "meta": meta}


def paged(data, total, offset, limit, base, q):
    m = {"total": total, "offset": offset, "limit": limit}
    if offset + limit < total:
        # 翻页链接自动剥离一次性 refresh 参数，防止脚本顺着 meta.next 每页重扫全库。
        rest = {k: v[0] for k, v in q.items() if k not in ("offset", "limit", "refresh", "fresh", "token") and v}
        rest.update({"offset": offset + limit, "limit": limit})
        m["next"] = base + "?" + urlencode(rest)
    return env(data, **m)


# ------------------------------------------------ 分析宽表（给外部程序取数用）
ANALYTICS_FIELDS = (
    "sid", "seq", "ts", "date", "model", "tool",
    "pin", "hit", "miss", "pout", "credit", "cost", "rate", "turn", "ws",
    "src", "is_sub", "root",
)
ANALYTICS_MAX_LIMIT = 500     # 与 API_MAX_LIMIT 对齐，避免一次序列化过大
ANALYTICS_EXPORT_MAX = 100000 # csv / jsonl 导出的最大行数上限

# /api/analytics/aggregate：分组维度与字段量纲
AGG_DIMS = ("day", "week", "hour", "model", "ws", "tool", "src", "is_sub")
AGG_MAX_LIMIT = 1000
AGG_DEFAULT_LIMIT = 200
AGG_UNITS = {
    "calls": "count",
    "pin": "tokens",
    "hit": "tokens",
    "miss": "tokens",
    "pout": "tokens",
    "credit": "points (WorkBuddy only)",
    "cost": "CNY (list-price estimate)",
    "unpriced": "count (calls whose model cannot be priced; cost=0)",
    "rate": "ratio 0-1 or null when pin=0",
    "avg_pin": "tokens per call or null when calls=0",
}
_AGG_CACHE = OrderedDict()
_AGG_CACHE_MAX = 24


def _parse_bound(raw, end=False):
    """from/to 边界：YYYY-MM-DD（服务器本地时区）或 Unix 秒 / 毫秒数字。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        try:
            t = local_midnight(raw, following=end)
        except (ValueError, OverflowError, OSError):
            raise ValueError("invalid date: " + raw)
        return t * 1000.0 - (1 if end else 0)
    try:
        n = float(raw)
    except ValueError:
        raise ValueError("invalid time bound: " + raw)
    if not (0 < n < 1e14):
        raise ValueError("time bound out of range: " + raw)
    return n if n > 1e11 else n * 1000.0


def _session_may_hit(s, lo, hi):
    """会话级粗筛：[first_ts, mtime] 是保守超集，只会少算不会漏算。

    first_ts 是会话首条记录时间、mtime 是文件最后修改时间；脏 / 越界时间戳
    一律返回 True，交给调用级用 ts 精筛，保证正确性优先于剪枝率。
    """
    if lo is None and hi is None:
        return True
    try:
        a = float(s.get("first_ts") or 0)
        b = float(s.get("mtime") or 0) * 1000.0
    except (TypeError, ValueError, OverflowError):
        return True
    if a <= 0 or b <= 0:
        return True
    if b < a:
        a, b = b, a
    return not ((hi is not None and a > hi) or (lo is not None and b < lo))


def _analytics_calls_env(q, max_limit=ANALYTICS_MAX_LIMIT, default_limit=200,
                         stream_rows=False):
    """跨会话扁平调用宽表的内部实现：返回 (信封, HTTP 状态码)。

    排序模式只收集轻量 (sort_key, tie, s, idx_or_call) 元组并配合 heapq.nsmallest/
    nlargest，仅对最终 [off:off+lim] 页构造 dict；stream_rows=True 且无排序时，
    先做零分配计数，再返回生成器直喂流式 CSV/JSONL 导出。
    """
    try:
        lo = _parse_bound(_T.qstr(q, "from"))
        hi = _parse_bound(_T.qstr(q, "to"), end=True)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, 400
    if lo is not None and hi is not None and lo > hi:
        return {"ok": False, "error": "from must not be later than to"}, 400

    raw = _T.qstr(q, "fields").strip()
    if raw:
        cols = list(dict.fromkeys(x.strip() for x in raw.split(",") if x.strip()))
        bad = [x for x in cols if x not in ANALYTICS_FIELDS]
        if bad:
            return ({"ok": False,
                     "error": "unknown fields: %s (allowed: %s)"
                              % (",".join(bad), ",".join(ANALYTICS_FIELDS))}, 400)
    else:
        cols = list(ANALYTICS_FIELDS)

    raw_sort = _T.qstr(q, "sort").strip()
    if raw_sort and raw_sort not in ANALYTICS_FIELDS:
        return ({"ok": False,
                 "error": "unknown sort: %s (allowed: %s)"
                          % (raw_sort, ",".join(ANALYTICS_FIELDS))}, 400)
    sort_col = raw_sort or None
    order = _T.qstr(q, "order").strip().lower()
    if order not in ("", "asc", "desc"):
        return {"ok": False, "error": "invalid order: %s (allowed: asc, desc)" % order}, 400
    if order and sort_col is None:
        return {"ok": False, "error": "order requires sort"}, 400
    if not order:
        order = "desc"

    lim = min(max_limit, _T.qint(q, "limit", default_limit, 1))
    off = _T.qint(q, "offset", 0, 0)
    mf = _T.G.canon_model(_T.qstr(q, "model").strip())
    wf = _T.qstr(q, "ws").strip().lower()
    tf = _T.qstr(q, "tool").strip().lower()
    src_f = _T.qstr(q, "src").strip()
    sid_f = _T.qstr(q, "sid").strip()          # 精确匹配单个会话 id
    excl_raw = retrieval.param(q, "exclude_sid")
    excl_match = retrieval.exclude_sid_matcher(excl_raw)
    refresh = _T.qstr(q, "refresh") == "1"

    sessions = _T.STORE.sessions(refresh=refresh)
    scope = _T.PUBLIC_VIEW.get()
    if sid_f and scope is not None and any(
            s["id"] == sid_f and scope["rules"].enabled(s) for s in _T.STORE.sessions(all_sessions=True)):
        return {"ok": False, "error": "unknown session: " + sid_f}, 404

    no_row_filter = lo is None and hi is None and not mf and not tf
    mod_cache = {}
    canon_fn = _T.G.canon_model
    disp_fn = _T.display_model
    cols_set = set(cols)
    all_cols = (cols == list(ANALYTICS_FIELDS))

    def _mod_info(raw_m):
        v = mod_cache.get(raw_m)
        if v is None:
            dm = disp_fn(raw_m)
            v = (dm, canon_fn(dm))
            mod_cache[raw_m] = v
        return v

    def _pick_sessions():
        picked = []
        for s in sessions:
            if src_f and (s.get("src") or "workbuddy") != src_f:
                continue
            if sid_f and s["id"] != sid_f:
                continue
            if excl_match is not retrieval._no_match and excl_match(s["id"]):
                continue
            if not _session_may_hit(s, lo, hi):
                continue
            ws = s.get("ws") or ""
            if wf and not _T.G.events.workspace_matches(s, wf, "contains"):
                continue
            picked.append(s)
        return picked

    picked_sessions = _pick_sessions()
    day_fn = _T.G.day_key

    def _build_from_rc_all(s, rc, i):
        pin = rc.pin[i]
        hit = rc.hit[i]
        ts = rc.ts[i]
        return {
            "sid": s["id"], "seq": rc.seq[i], "ts": ts,
            "date": day_fn(ts), "model": _mod_info(rc.model[i])[0],
            "tool": rc.tool[i], "pin": pin, "hit": hit, "miss": pin - hit,
            "pout": rc.pout[i], "credit": rc.credit[i],
            "cost": round(rc.cost[i] or 0.0, 4),
            "rate": (hit / pin) if pin else None,
            "turn": rc.turn[i], "ws": s.get("ws") or "",
            "src": s.get("src") or "workbuddy",
            "is_sub": bool(s.get("is_sub")), "root": s.get("root") or "",
        }

    # 预绑定投影列提取器：避免自定义 fields 导出时每行跑 18 次 cols_set 判断并二次重建字典。
    _rc_getters = {
        "sid": lambda s, rc, i: s["id"],
        "seq": lambda s, rc, i: rc.seq[i],
        "ts": lambda s, rc, i: rc.ts[i],
        "date": lambda s, rc, i: day_fn(rc.ts[i]),
        "model": lambda s, rc, i: _mod_info(rc.model[i])[0],
        "tool": lambda s, rc, i: rc.tool[i],
        "pin": lambda s, rc, i: rc.pin[i],
        "hit": lambda s, rc, i: rc.hit[i],
        "miss": lambda s, rc, i: rc.pin[i] - rc.hit[i],
        "pout": lambda s, rc, i: rc.pout[i],
        "credit": lambda s, rc, i: rc.credit[i],
        "cost": lambda s, rc, i: round(rc.cost[i] or 0.0, 4),
        "rate": lambda s, rc, i: (rc.hit[i] / rc.pin[i]) if rc.pin[i] else None,
        "turn": lambda s, rc, i: rc.turn[i],
        "ws": lambda s, rc, i: s.get("ws") or "",
        "src": lambda s, rc, i: s.get("src") or "workbuddy",
        "is_sub": lambda s, rc, i: bool(s.get("is_sub")),
        "root": lambda s, rc, i: s.get("root") or "",
    }
    _rc_proj = tuple((k, _rc_getters[k]) for k in cols)

    def _build_from_rc(s, rc, i):
        if all_cols:
            return _build_from_rc_all(s, rc, i)
        return {k: fn(s, rc, i) for k, fn in _rc_proj}

    def _build_from_dict(s, c):
        ts = c.get("ts") or 0
        pin = c.get("pin") or 0
        hit = c.get("hit") or 0
        if all_cols:
            return {
                "sid": s["id"], "seq": c.get("seq"), "ts": ts,
                "date": _T.fmt_ts(ts, "%Y-%m-%d", ""),
                "model": _mod_info(c.get("model"))[0],
                "tool": c.get("tool") or "", "pin": pin, "hit": hit, "miss": pin - hit,
                "pout": c.get("pout") or 0, "credit": c.get("credit") or 0,
                "cost": round(_T.call_cost(c), 4),
                "rate": (hit / pin) if pin else None,
                "turn": c.get("turn", 0), "ws": s.get("ws") or "",
                "src": s.get("src") or "workbuddy",
                "is_sub": bool(s.get("is_sub")), "root": s.get("root") or "",
            }
        full = {}
        if "sid" in cols_set:
            full["sid"] = s["id"]
        if "seq" in cols_set:
            full["seq"] = c.get("seq")
        if "ts" in cols_set:
            full["ts"] = ts
        if "date" in cols_set:
            full["date"] = _T.fmt_ts(ts, "%Y-%m-%d", "")
        if "model" in cols_set:
            full["model"] = _mod_info(c.get("model"))[0]
        if "tool" in cols_set:
            full["tool"] = c.get("tool") or ""
        if "pin" in cols_set:
            full["pin"] = pin
        if "hit" in cols_set:
            full["hit"] = hit
        if "miss" in cols_set:
            full["miss"] = pin - hit
        if "pout" in cols_set:
            full["pout"] = c.get("pout") or 0
        if "credit" in cols_set:
            full["credit"] = c.get("credit") or 0
        if "cost" in cols_set:
            full["cost"] = round(_T.call_cost(c), 4)
        if "rate" in cols_set:
            full["rate"] = (hit / pin) if pin else None
        if "turn" in cols_set:
            full["turn"] = c.get("turn", 0)
        if "ws" in cols_set:
            full["ws"] = s.get("ws") or ""
        if "src" in cols_set:
            full["src"] = s.get("src") or "workbuddy"
        if "is_sub" in cols_set:
            full["is_sub"] = bool(s.get("is_sub"))
        if "root" in cols_set:
            full["root"] = s.get("root") or ""
        return {k: full[k] for k in cols}

    _sort_rc_attr = {
        "credit": "credit", "pin": "pin", "hit": "hit", "pout": "pout",
        "ts": "ts", "seq": "seq", "turn": "turn", "tool": "tool",
    }.get(sort_col)

    def _sort_val_rc_fn(s, rc):
        """为当前会话的 CallRows 预绑定单列提取器，消除内层循环 18 路分支判断。"""
        if _sort_rc_attr is not None:
            arr = getattr(rc, _sort_rc_attr)
            return lambda i, _a=arr: _a[i]
        if sort_col == "cost":
            arr = rc.cost
            return lambda i, _a=arr: round(_a[i] or 0.0, 4)
        if sort_col == "miss":
            pa, ha = rc.pin, rc.hit
            return lambda i, _p=pa, _h=ha: _p[i] - _h[i]
        if sort_col == "rate":
            pa, ha = rc.pin, rc.hit
            return lambda i, _p=pa, _h=ha: (_h[i] / _p[i]) if _p[i] else None
        if sort_col == "model":
            arr = rc.model
            return lambda i, _a=arr: _mod_info(_a[i])[0]
        if sort_col == "date":
            arr = rc.ts
            return lambda i, _a=arr: day_fn(_a[i])
        if sort_col == "sid":
            v = s["id"]
        elif sort_col == "ws":
            v = s.get("ws") or ""
        elif sort_col == "src":
            v = s.get("src") or "workbuddy"
        elif sort_col == "is_sub":
            v = bool(s.get("is_sub"))
        else:
            v = s.get("root") or ""
        return lambda i, _v=v: _v

    def _sort_val_dict(s, c):
        if sort_col == "credit":
            return c.get("credit") or 0
        if sort_col == "cost":
            return round(_T.call_cost(c), 4)
        if sort_col == "pin":
            return c.get("pin") or 0
        if sort_col == "hit":
            return c.get("hit") or 0
        if sort_col == "miss":
            return (c.get("pin") or 0) - (c.get("hit") or 0)
        if sort_col == "pout":
            return c.get("pout") or 0
        if sort_col == "ts":
            return c.get("ts") or 0
        if sort_col == "rate":
            pin = c.get("pin") or 0
            return ((c.get("hit") or 0) / pin) if pin else None
        if sort_col == "seq":
            return c.get("seq")
        if sort_col == "turn":
            return c.get("turn", 0)
        if sort_col == "model":
            return _mod_info(c.get("model"))[0]
        if sort_col == "tool":
            return c.get("tool") or ""
        if sort_col == "date":
            return _T.fmt_ts(c.get("ts") or 0, "%Y-%m-%d", "")
        if sort_col == "sid":
            return s["id"]
        if sort_col == "ws":
            return s.get("ws") or ""
        if sort_col == "src":
            return s.get("src") or "workbuddy"
        if sort_col == "is_sub":
            return bool(s.get("is_sub"))
        return s.get("root") or ""

    end_off = off + lim

    if stream_rows and sort_col is None:
        total = 0
        for s in picked_sessions:
            rc = s.get("rows_c")
            if isinstance(rc, _T.G.CallRows):
                n_calls = len(rc)
                if no_row_filter:
                    total += n_calls
                    continue
                c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                for i in range(n_calls):
                    ts = c_ts[i]
                    if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                        continue
                    if mf and _mod_info(c_mod[i])[1] != mf:
                        continue
                    if tf and tf not in c_tool[i].lower():
                        continue
                    total += 1
            else:
                calls = rc if rc is not None else _T.STORE.get(s["id"])["calls"]
                if no_row_filter:
                    total += len(calls)
                    continue
                for c in calls:
                    ts = c.get("ts") or 0
                    if lo is not None or hi is not None:
                        try:
                            tsf = float(ts)
                        except (TypeError, ValueError):
                            tsf = 0.0
                        if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                            continue
                    if mf and _mod_info(c.get("model"))[1] != mf:
                        continue
                    if tf and tf not in (c.get("tool") or "").lower():
                        continue
                    total += 1
        exported = max(0, min(total, end_off) - off)

        def _row_iter():
            seen = 0
            for s in picked_sessions:
                if seen >= end_off:
                    break
                rc = s.get("rows_c")
                if isinstance(rc, _T.G.CallRows):
                    n_calls = len(rc)
                    if no_row_filter and (seen + n_calls <= off):
                        seen += n_calls
                        continue
                    if no_row_filter:
                        lo_i = max(0, off - seen)
                        hi_i = min(n_calls, end_off - seen)
                        for i in range(lo_i, hi_i):
                            yield _build_from_rc(s, rc, i)
                        seen += n_calls
                        continue
                    c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                    for i in range(n_calls):
                        ts = c_ts[i]
                        if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                            continue
                        if mf and _mod_info(c_mod[i])[1] != mf:
                            continue
                        if tf and tf not in c_tool[i].lower():
                            continue
                        if off <= seen < end_off:
                            yield _build_from_rc(s, rc, i)
                        seen += 1
                        if seen >= end_off:
                            break
                else:
                    calls = rc if rc is not None else _T.STORE.get(s["id"])["calls"]
                    n_calls = len(calls)
                    if no_row_filter and (seen + n_calls <= off):
                        seen += n_calls
                        continue
                    for c in calls:
                        if not no_row_filter:
                            ts = c.get("ts") or 0
                            if lo is not None or hi is not None:
                                try:
                                    tsf = float(ts)
                                except (TypeError, ValueError):
                                    tsf = 0.0
                                if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                                    continue
                            if mf and _mod_info(c.get("model"))[1] != mf:
                                continue
                            if tf and tf not in (c.get("tool") or "").lower():
                                continue
                        if off <= seen < end_off:
                            yield _build_from_dict(s, c)
                        seen += 1
                        if seen >= end_off:
                            break

        latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
        resp = {
            "ok": True,
            "data": _row_iter(),
            "meta": {"total": total, "offset": off, "limit": lim, "row_count": exported,
                     "ts_unit": "unix_ms", "date_tz": "server local time",
                     "fields": cols, "sort": None, "order": None, "sort_nulls": None,
                     "model_key": "providerData.model（全库统一展示名）",
                     "indexed_at": round(_T.STORE._index_at, 3),
                     "source_mtime_max": round(latest, 3),
                     "data_as_of": _T.fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
                     "refreshed": refresh,
                     **retrieval.exclusion_meta(_T, q, sessions, matcher=excl_match)},
        }
        return resp, 200

    total = 0
    rows = []
    if sort_col is not None:
        desc = (order == "desc")
        vals = []
        null_refs = []
        for s in picked_sessions:
            rc = s.get("rows_c")
            if isinstance(rc, _T.G.CallRows):
                n_calls = len(rc)
                c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                sort_get = _sort_val_rc_fn(s, rc)
                for i in range(n_calls):
                    if not no_row_filter:
                        ts = c_ts[i]
                        if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                            continue
                        if mf and _mod_info(c_mod[i])[1] != mf:
                            continue
                        if tf and tf not in c_tool[i].lower():
                            continue
                    sv = sort_get(i)
                    if sv is None:
                        null_refs.append((True, s, rc, i))
                    else:
                        vals.append((sv, -total if desc else total, True, s, rc, i))
                    total += 1
            else:
                calls = rc if rc is not None else _T.STORE.get(s["id"])["calls"]
                for c in calls:
                    if not no_row_filter:
                        ts = c.get("ts") or 0
                        if lo is not None or hi is not None:
                            try:
                                tsf = float(ts)
                            except (TypeError, ValueError):
                                tsf = 0.0
                            if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                                continue
                        if mf and _mod_info(c.get("model"))[1] != mf:
                            continue
                        if tf and tf not in (c.get("tool") or "").lower():
                            continue
                    sv = _sort_val_dict(s, c)
                    if sv is None:
                        null_refs.append((False, s, None, c))
                    else:
                        vals.append((sv, -total if desc else total, False, s, None, c))
                    total += 1
        need = end_off
        if need <= len(vals):
            picked_v = _T.heapq.nlargest(need, vals) if desc else _T.heapq.nsmallest(need, vals)
            page_refs = [(t[2], t[3], t[4], t[5]) for t in picked_v[off:end_off]]
        else:
            vals.sort(reverse=desc)
            combined = [(t[2], t[3], t[4], t[5]) for t in vals]
            combined.extend(null_refs)
            page_refs = combined[off:end_off]
        rows = [_build_from_rc(s, rc, obj) if is_rc else _build_from_dict(s, obj)
                for is_rc, s, rc, obj in page_refs]
    else:
        for s in picked_sessions:
            rc = s.get("rows_c")
            if isinstance(rc, _T.G.CallRows):
                n_calls = len(rc)
                if no_row_filter and (total >= end_off or total + n_calls <= off):
                    total += n_calls
                    continue
                if no_row_filter:
                    lo_i = max(0, off - total)
                    hi_i = min(n_calls, end_off - total)
                    for i in range(lo_i, hi_i):
                        rows.append(_build_from_rc(s, rc, i))
                    total += n_calls
                    continue
                c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                for i in range(n_calls):
                    ts = c_ts[i]
                    if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                        continue
                    if mf and _mod_info(c_mod[i])[1] != mf:
                        continue
                    if tf and tf not in c_tool[i].lower():
                        continue
                    if off <= total < end_off:
                        rows.append(_build_from_rc(s, rc, i))
                    total += 1
            else:
                calls = rc if rc is not None else _T.STORE.get(s["id"])["calls"]
                n_calls = len(calls)
                if no_row_filter and (total >= end_off or total + n_calls <= off):
                    total += n_calls
                    continue
                for c in calls:
                    if not no_row_filter:
                        ts = c.get("ts") or 0
                        if lo is not None or hi is not None:
                            try:
                                tsf = float(ts)
                            except (TypeError, ValueError):
                                tsf = 0.0
                            if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                                continue
                        if mf and _mod_info(c.get("model"))[1] != mf:
                            continue
                        if tf and tf not in (c.get("tool") or "").lower():
                            continue
                    if off <= total < end_off:
                        rows.append(_build_from_dict(s, c))
                    total += 1

    resp = paged(rows, total, off, lim, "/api/analytics/calls", q)
    latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
    resp["meta"].update({"ts_unit": "unix_ms", "date_tz": "server local time",
                         "fields": cols,
                         "sort": sort_col,
                         "order": order if sort_col else None,
                         "sort_nulls": "last" if sort_col else None,
                         "model_key": "providerData.model（全库统一展示名）",
                         "indexed_at": round(_T.STORE._index_at, 3),
                         "source_mtime_max": round(latest, 3),
                         "data_as_of": _T.fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
                         "row_count": len(rows),
                         "refreshed": refresh,
                         **retrieval.exclusion_meta(_T, q, sessions, matcher=excl_match)})
    return resp, 200


def analytics_calls(q):
    """跨会话扁平调用宽表，返回 (信封, HTTP 状态码)。

    只读内存索引；过滤下推到会话级，且只物化 [offset, offset+limit) 这一段，
    因此序列化开销随 limit 走而不是随全库调用数走。total 是过滤后的命中数。
    """
    return _analytics_calls_env(q)


_CSV_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")
_CSV_FORMULA_STRIP = ("=", "+", "-", "@")


def _export_cell(v):
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, str) and v:
        if v[0] in _CSV_FORMULA_LEAD or v.lstrip(" \t\r\n")[:1] in _CSV_FORMULA_STRIP:
            return "'" + v
    return v


def _csv_chunks(rows, cols):
    import csv
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    yield ("\ufeff" + buf.getvalue()).encode("utf-8")
    buf.seek(0)
    buf.truncate(0)
    n = 0
    for r in rows:
        w.writerow([_export_cell(r.get(c)) for c in cols])
        n += 1
        if n >= 500:
            yield buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate(0)
            n = 0
    tail = buf.getvalue()
    if tail:
        yield tail.encode("utf-8")


def _jsonl_chunks(rows):
    buf = []
    for r in rows:
        buf.append(json.dumps(r, ensure_ascii=False, default=str,
                              separators=(",", ":")))
        if len(buf) >= 200:
            yield ("\n".join(buf) + "\n").encode("utf-8")
            buf = []
    if buf:
        yield ("\n".join(buf) + "\n").encode("utf-8")


def analytics_export(q, fmt):
    """宽表 csv / jsonl 流式导出，返回 (状态码, ctype, 分块迭代器或错误体, 响应头)。"""
    q2 = dict((k, v) for k, v in q.items() if k != "format")
    resp, st = _analytics_calls_env(q2, max_limit=ANALYTICS_EXPORT_MAX,
                                    default_limit=ANALYTICS_EXPORT_MAX,
                                    stream_rows=True)
    if st != 200:
        return json_bytes(resp, st)
    rows, meta = resp["data"], resp["meta"]
    cols = meta["fields"]
    total = meta["total"]
    exported = meta.get("row_count") if hasattr(rows, "__next__") else len(rows)
    truncated = (meta.get("offset") or 0) + exported < total
    ts = time.strftime("%Y%m%d-%H%M%S")
    headers = (
        ("Content-Disposition",
         'attachment; filename="token-trace-calls-%s.%s"' % (ts, fmt)),
        ("X-Total-Count", str(total)),
        ("X-Export-Count", str(exported)),
        ("X-Export-Truncated", "true" if truncated else "false"),
        ("X-Export-Max", str(ANALYTICS_EXPORT_MAX)),
    )
    if fmt == "csv":
        return 200, "text/csv; charset=utf-8", _csv_chunks(rows, cols), headers
    return (200, "application/x-ndjson; charset=utf-8",
            _jsonl_chunks(rows), headers)


def _agg_week_key(day):
    """YYYY-MM-DD -> 所在周周一日期（周一为一周起点）。"""
    if not day:
        return ""
    try:
        d = datetime.date.fromisoformat(day)
    except ValueError:
        return ""
    return (d - datetime.timedelta(days=d.weekday())).isoformat()


def _agg_hour_key(ts):
    """调用 ts -> 本地小时键 YYYY-MM-DD HH:00；无效值返回空串。"""
    if type(ts) is int and 100_000_000_000 < ts < 32_503_680_000_000:
        try:
            return time.strftime("%Y-%m-%d %H:00", time.localtime(ts / 1000.0))
        except (OverflowError, OSError, ValueError):
            return ""
    return _T.fmt_ts(ts, "%Y-%m-%d %H:00", "")


def _agg_metrics_dict(g):
    calls, pin, hit, pout, cr, cost, unp = g
    return {
        "calls": calls, "pin": pin, "hit": hit, "miss": pin - hit,
        "pout": pout, "credit": round(cr, 6), "cost": round(cost, 6),
        "unpriced": unp,
        "rate": (hit / pin) if pin else None,
        "avg_pin": (pin / calls) if calls else None,
    }


def _agg_slice_env(cached, by_dims, off, lim, refresh):
    ksorted, groups, meta_base = cached
    total_groups = len(ksorted)
    rows = []
    for k in ksorted[off:off + lim]:
        row = dict(zip(by_dims, k))
        row.update(_agg_metrics_dict(groups[k]))
        rows.append(row)
    meta = dict(meta_base)
    meta["offset"] = off
    meta["limit"] = lim
    meta["has_more"] = off + len(rows) < total_groups
    meta["truncated"] = len(rows) < total_groups
    meta["refreshed"] = refresh
    return env(rows, **meta)


def analytics_aggregate(q):
    """服务端分组聚合，返回 (信封, HTTP 状态码)。

    把宽表 /api/analytics/calls 的聚合下推：一次遍历内存行并分组，避免客户端
    翻页拉全量再聚合。from/to 筛的是**调用 ts**（与宽表一致；不同于 /api/stats
    按会话 mtime 筛整段会话）。rows 按分组键字典序升序；limit 只截断 rows，
    meta.totals 始终是过滤后的全量合计，meta.total_groups / truncated 说明截断。
    """
    raw_from = _T.qstr(q, "from").strip()
    raw_to = _T.qstr(q, "to").strip()
    try:
        lo = _parse_bound(raw_from)
        hi = _parse_bound(raw_to, end=True)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, 400
    if lo is not None and hi is not None and lo > hi:
        return {"ok": False, "error": "from must not be later than to"}, 400

    by_raw = _T.qstr(q, "by", "day,model")
    by_dims = []
    for tok in by_raw.split(","):
        d = tok.strip()
        if d not in AGG_DIMS or d in by_dims:
            return ({"ok": False,
                     "error": "invalid by: %s (allowed: %s)"
                              % (by_raw, ",".join(AGG_DIMS))}, 400)
        by_dims.append(d)
    if not by_dims:
        return {"ok": False, "error": "by must not be empty"}, 400

    def _flag(key, allow_none=False):
        raw = _T.qstr(q, key).strip().lower()
        if raw in ("", "any"):
            return (None, "") if allow_none else (False, "")
        if raw in ("1", "true", "yes"):
            return True, ""
        if raw in ("0", "false", "no"):
            return False, ""
        return None, "invalid %s (expected 1/0/true/false)" % key

    is_sub_f, err = _flag("is_sub", allow_none=True)
    if err:
        return {"ok": False, "error": err}, 400
    include_children, err = _flag("include_children")
    if err or (include_children and not _T.qstr(q, "sid").strip()):
        return {"ok": False, "error": err or "include_children requires sid"}, 400
    billed_only, err = _flag("billed_only")
    if err:
        return {"ok": False, "error": err}, 400

    refresh = _T.qstr(q, "refresh") == "1"
    mf = _T.G.canon_model(_T.qstr(q, "model").strip())
    wf = _T.qstr(q, "ws").strip().lower()
    tf = _T.qstr(q, "tool").strip().lower()
    src_f = _T.qstr(q, "src").strip()
    sid_f = _T.qstr(q, "sid").strip()
    excl_raw = retrieval.param(q, "exclude_sid")
    excl_match = retrieval.exclude_sid_matcher(excl_raw)
    lim = min(AGG_MAX_LIMIT, _T.qint(q, "limit", AGG_DEFAULT_LIMIT, 1))
    off = _T.qint(q, "offset", 0, 0)

    # 缓存键不含 (off, lim)：翻页直接复用同一份分组表并切片，避免重算全库。
    ckey = (tuple(by_dims), lo, hi, mf, wf, tf, src_f, sid_f, excl_raw,
            is_sub_f, billed_only, include_children)
    sessions = _T.STORE.sessions(refresh=refresh)
    scope = _T.PUBLIC_VIEW.get()
    if sid_f and scope is not None and any(
            s["id"] == sid_f and scope["rules"].enabled(s)
            for s in _T.STORE.sessions(all_sessions=True)):
        return {"ok": False, "error": "unknown session: " + sid_f}, 404
    if not refresh:
        with _API_CACHE_LOCK:
            ent = _AGG_CACHE.get(ckey)
            if ent is not None and ent[0] is sessions and ent[1] == len(sessions):
                _AGG_CACHE.move_to_end(ckey)
                return _agg_slice_env(ent[2], by_dims, off, lim, False), 200

    selected_ids = {sid_f} if sid_f else None
    inferred_edges = 0
    if include_children:
        from . import actions
        try:
            nodes = actions.family(_T, sessions, sid_f)
        except KeyError:
            return {"ok": False, "error": "unknown session"}, 404
        selected_ids = {s["id"] for s, _, _, _ in nodes}
        inferred_edges = sum(basis == "time_window" for _, _, _, basis in nodes)

    by_set = set(by_dims)
    need_day = "day" in by_set
    need_week = "week" in by_set
    need_hour = "hour" in by_set
    need_model = "model" in by_set
    mod_cache = {}
    unpriced_cache = {}
    week_cache = {}
    hour_cache = {}
    dk_cache = {}
    tool_low_cache = {}
    canon_fn = _T.G.canon_model
    disp_fn = _T.display_model
    cost_fn = _T.pricing.cost_cny
    day_fn = _T.G.day_key
    n_dims = len(by_dims)
    dim_codes = tuple({"day": 0, "week": 1, "hour": 2, "model": 3,
                       "ws": 4, "tool": 5, "src": 6, "is_sub": 7}[d] for d in by_dims)
    is_day_model = (n_dims == 2 and dim_codes == (0, 3))
    d0 = dim_codes[0] if n_dims >= 1 else -1
    d1 = dim_codes[1] if n_dims >= 2 else -1

    def _hour_fast(ts):
        if type(ts) is int and 100_000_000_000 < ts < 32_503_680_000_000:
            bk = ts // 900_000
            hv = hour_cache.get(bk)
            if hv is None:
                hv = hour_cache[bk] = _agg_hour_key(ts)
            return hv
        return _agg_hour_key(ts)

    def _mod_info(raw_m):
        v = mod_cache.get(raw_m)
        if v is None:
            dm = disp_fn(raw_m)
            v = (dm, canon_fn(dm))
            mod_cache[raw_m] = v
        return v

    groups = {}
    # totals 各列：calls / pin / hit / pout / credit / cost / unpriced
    tot = [0, 0, 0, 0, 0.0, 0.0, 0]
    fallback_sessions = 0
    for s in sessions:
        s_src = s.get("src") or "workbuddy"
        if src_f and s_src != src_f:
            continue
        s_id = s["id"]
        if selected_ids is not None and s_id not in selected_ids:
            continue
        if excl_match is not retrieval._no_match and excl_match(s_id):
            continue
        s_sub = bool(s.get("is_sub"))
        if is_sub_f is not None and s_sub != is_sub_f:
            continue
        s_ws = s.get("ws") or ""
        if wf and not _T.G.events.workspace_matches(s, wf, "contains"):
            continue
        if not _session_may_hit(s, lo, hi):
            continue
        rc = s.get("rows_c")
        if isinstance(rc, _T.G.CallRows):
            n_calls = len(rc)
            c_pin, c_hit, c_pout = rc.pin, rc.hit, rc.pout
            c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
            c_cr, c_cost = rc.credit, rc.cost
            for i in range(n_calls):
                ts = c_ts[i]
                if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                    continue
                raw_m = c_mod[i]
                if mf:
                    dm, cm = _mod_info(raw_m)
                    if cm != mf:
                        continue
                else:
                    dm = None
                tool = c_tool[i]
                if tf:
                    tl = tool_low_cache.get(tool)
                    if tl is None:
                        tl = tool_low_cache[tool] = tool.lower()
                    if tf not in tl:
                        continue
                cr = c_cr[i]
                cost = c_cost[i]
                if billed_only and not (cr > 0 or cost > 0):
                    continue
                pin, hit, pout = c_pin[i], c_hit[i], c_pout[i]
                unp = unpriced_cache.get(raw_m)
                if unp is None:
                    unp = cost_fn(raw_m, 0, 0, 0) is None
                    unpriced_cache[raw_m] = unp
                if need_model and dm is None:
                    dm = _mod_info(raw_m)[0]
                if need_day or need_week:
                    if type(ts) is int and 100_000_000_000 < ts < 32_503_680_000_000:
                        bk = ts // 900_000
                        dk = dk_cache.get(bk)
                        if dk is None:
                            dk = dk_cache[bk] = day_fn(ts)
                    else:
                        dk = day_fn(ts)
                else:
                    dk = ""
                if is_day_model:
                    gk = (dk, dm)
                else:
                    wk = ""
                    if need_week:
                        wk = week_cache.get(dk)
                        if wk is None:
                            wk = week_cache[dk] = _agg_week_key(dk)
                    hr = _hour_fast(ts) if need_hour else ""
                    vals = (dk, wk, hr, dm, s_ws, tool, s_src, s_sub)
                    if n_dims == 1:
                        gk = (vals[d0],)
                    elif n_dims == 2:
                        gk = (vals[d0], vals[d1])
                    else:
                        gk = tuple(vals[c] for c in dim_codes)
                g = groups.get(gk)
                if g is None:
                    g = groups[gk] = [0, 0, 0, 0, 0.0, 0.0, 0]
                g[0] += 1
                g[1] += pin
                g[2] += hit
                g[3] += pout
                g[4] += cr
                g[5] += cost
                if unp:
                    g[6] += 1
                tot[0] += 1
                tot[1] += pin
                tot[2] += hit
                tot[3] += pout
                tot[4] += cr
                tot[5] += cost
                if unp:
                    tot[6] += 1
            continue
        if rc is not None:
            calls = rc
        else:
            calls = _T.STORE.get(s_id)["calls"]
            fallback_sessions += 1
        for c in calls:
            ts = c.get("ts") or 0
            if lo is not None or hi is not None:
                try:
                    tsf = float(ts)
                except (TypeError, ValueError):
                    tsf = 0.0
                if ((lo is not None and tsf < lo)
                        or (hi is not None and tsf > hi)):
                    continue
            raw_m = c.get("model") or ""
            if mf:
                dm, cm = _mod_info(raw_m)
                if cm != mf:
                    continue
            else:
                dm = None
            tool = c.get("tool") or ""
            if tf and tf not in tool.lower():
                continue
            pin = int(c.get("pin") or 0)
            hit = int(c.get("hit") or 0)
            pout = int(c.get("pout") or 0)
            cr = float(c.get("credit") or 0)
            cost = cost_fn(raw_m, pin, hit, pout, ts) or 0.0
            if billed_only and not (cr > 0 or cost > 0):
                continue
            unp = unpriced_cache.get(raw_m)
            if unp is None:
                unp = cost_fn(raw_m, 0, 0, 0) is None
                unpriced_cache[raw_m] = unp
            if need_model and dm is None:
                dm = _mod_info(raw_m)[0]
            dk = _T.G.day_key(ts) if (need_day or need_week) else ""
            wk = ""
            if need_week:
                wk = week_cache.get(dk)
                if wk is None:
                    wk = week_cache[dk] = _agg_week_key(dk)
            hr = _hour_fast(ts) if need_hour else ""
            parts = []
            for d in by_dims:
                if d == "day":
                    parts.append(dk)
                elif d == "week":
                    parts.append(wk)
                elif d == "hour":
                    parts.append(hr)
                elif d == "model":
                    parts.append(dm)
                elif d == "ws":
                    parts.append(s_ws)
                elif d == "tool":
                    parts.append(tool)
                elif d == "src":
                    parts.append(s_src)
                else:
                    parts.append(s_sub)
            gk = tuple(parts)
            g = groups.get(gk)
            if g is None:
                g = groups[gk] = [0, 0, 0, 0, 0.0, 0.0, 0]
            g[0] += 1
            g[1] += pin
            g[2] += hit
            g[3] += pout
            g[4] += cr
            g[5] += cost
            if unp:
                g[6] += 1
            tot[0] += 1
            tot[1] += pin
            tot[2] += hit
            tot[3] += pout
            tot[4] += cr
            tot[5] += cost
            if unp:
                tot[6] += 1

    ksorted = sorted(groups)
    total_groups = len(ksorted)
    latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
    meta_base = {
        "by": list(by_dims),
        "total_groups": total_groups,
        "totals": _agg_metrics_dict(tot),
        "units": AGG_UNITS,
        "fields": ["calls", "pin", "hit", "miss", "pout", "credit",
                   "cost", "unpriced", "rate", "avg_pin"],
        "scope": {
            "filters": {"src": src_f, "ws": wf, "model": mf, "tool": tf,
                        "sid": sid_f, "is_sub": is_sub_f,
                        "billed_only": billed_only, "include_children": include_children,
                        "from": raw_from, "to": raw_to},
            "inferred_edges": inferred_edges,
            "time_field": "call ts (server local date, inclusive)",
            "call_time_filtered": True,
            "session_time_filtered": False,
            "note": ("from/to filter individual calls by ts; /api/stats "
                     "from/to filter whole sessions by mtime instead"),
        },
        "ts_unit": "unix_ms",
        "date_tz": "server local time",
        "week_start": "monday",
        "hour_format": "YYYY-MM-DD HH:00 (server local time)",
        "model_key": "providerData.model（全库统一展示名）",
        "fallback_sessions": fallback_sessions,
        "degraded": fallback_sessions > 0,
        "indexed_at": round(_T.STORE._index_at, 3),
        "source_mtime_max": round(latest, 3),
        "data_as_of": _T.fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
        **retrieval.exclusion_meta(_T, q, sessions, matcher=excl_match),
    }
    cached = (ksorted, groups, meta_base)
    with _API_CACHE_LOCK:
        ent = _AGG_CACHE.get(ckey)
        if ent is not None and ent[0] is sessions and ent[1] == len(sessions):
            _AGG_CACHE.move_to_end(ckey)
            return _agg_slice_env(ent[2], by_dims, off, lim, refresh), 200
        _AGG_CACHE[ckey] = (sessions, len(sessions), cached)
        _AGG_CACHE.move_to_end(ckey)
        while len(_AGG_CACHE) > _AGG_CACHE_MAX:
            _AGG_CACHE.popitem(last=False)
    return _agg_slice_env(cached, by_dims, off, lim, refresh), 200


_ANALYTICS_COLUMN_SCHEMA = {
    "sid": ("str", "-", False, "会话 id（jsonl 文件名）"),
    "seq": ("int", "-", False, "会话内调用序号，从 1 起"),
    "ts": ("int", "unix_ms", False, "调用真实时间；异常/缺失为 0"),
    "date": ("str", "YYYY-MM-DD", False, "ts 在服务器本地时区的日期；异常为 \"\""),
    "model": ("str", "-", False, "全库统一展示名；未知模型为空串"),
    "tool": ("str", "-", False, "工具名；模型最终回答为「最终回答」"),
    "pin": ("int", "tokens", False, "输入 token"),
    "hit": ("int", "tokens", False, "缓存命中 token"),
    "miss": ("int", "tokens", False, "未命中 token = pin - hit"),
    "pout": ("int", "tokens", False, "输出 token"),
    "credit": ("float", "points (WorkBuddy only)", False, "本次调用积分（WorkBuddy 口径）"),
    "cost": ("float", "CNY (list-price estimate)", False, "全平台刊例价估算成本"),
    "rate": ("float", "ratio 0-1", True, "hit / pin；pin=0 时为 null"),
    "turn": ("int", "-", False, "所属轮次"),
    "ws": ("str", "-", False, "工作区路径"),
    "src": ("str", "-", False, "数据来源平台"),
    "is_sub": ("bool", "-", False, "是否子代理会话"),
    "root": ("str", "-", False, "父会话 rootRequestId；主会话为空串"),
}
_AGG_DIM_SCHEMA = {
    "day": ("str", "YYYY-MM-DD (server local date)"),
    "week": ("str", "YYYY-MM-DD (Monday of the week)"),
    "hour": ("str", "YYYY-MM-DD HH:00 (server local time)"),
    "model": ("str", "display model name"),
    "ws": ("str", "workspace path"),
    "tool": ("str", "tool name"),
    "src": ("str", "data source platform"),
    "is_sub": ("bool", "subagent flag"),
}
_AGG_METRIC_TYPES = {
    "calls": ("int", False),
    "pin": ("int", False),
    "hit": ("int", False),
    "miss": ("int", False),
    "pout": ("int", False),
    "credit": ("float", False),
    "cost": ("float", False),
    "unpriced": ("int", False),
    "rate": ("float", True),
    "avg_pin": ("float", True),
}
_RANK_BLOCK_SCHEMA = {
    "rank": ("int", "-", False, "筛选排序后的全局名次，从 1 起"),
    "sid": ("str", "-", False, "来源会话 id"),
    "title": ("str", "-", False, "来源会话标题"),
    "idx": ("int", "-", False, "块号（上下文块下标）"),
    "kind": ("str", "-", False, "块种类"),
    "label": ("str", "-", False, "块标签"),
    "ts": ("int", "unix_ms", False, "块写入时间"),
    "day": ("str", "YYYY-MM-DD", False, "块写入本地日期"),
    "est": ("int", "tokens (estimate)", False, "块原文估算 token"),
    "users": ("int", "count", False, "被后续调用携带次数"),
    "product": ("int", "tokens*count", False, "est * users"),
    "metric": ("int", "depends on sort", False, "当前排序键对应的数值"),
    "share": ("float", "ratio 0-1", False, "metric / meta.totals.max_metric"),
    "src": ("str", "-", False, "数据来源平台"),
}
_RANK_CALL_SCHEMA = {
    "rank": ("int", "-", False, "筛选排序后的全局名次，从 1 起"),
    "sid": ("str", "-", False, "来源会话 id"),
    "title": ("str", "-", False, "来源会话标题"),
    "seq": ("int", "-", False, "会话内调用序号"),
    "model": ("str", "-", False, "模型展示名"),
    "model_key": ("str", "-", False, "模型归一键（k= 筛选与分组使用）"),
    "tool": ("str", "-", False, "工具名"),
    "ts": ("int", "unix_ms", False, "调用时间"),
    "day": ("str", "YYYY-MM-DD", False, "调用本地日期"),
    "pin": ("int", "tokens", False, "输入 token"),
    "pout": ("int", "tokens", False, "输出 token"),
    "total": ("int", "tokens", False, "pin + pout"),
    "turn": ("int", "-", False, "所属轮次"),
    "metric": ("int", "tokens", False, "当前排序键对应的数值"),
    "share": ("float", "ratio 0-1", False, "metric / meta.totals.max_metric"),
    "src": ("str", "-", False, "数据来源平台"),
}


def _schema_columns(spec):
    return {
        k: {"type": t, "unit": u, "nullable": nb, "desc": d}
        for k, (t, u, nb, d) in spec.items()
    }


def schema_doc():
    """机器可读字段字典：列 / 维度 / 指标的类型、单位、可空与端点清单。"""
    return {
        "api_version": _T.APP_VERSION,
        "ts_unit": "unix_ms",
        "date_tz": "server local time",
        "fields": {
            "analytics_calls": {
                "columns": _schema_columns(_ANALYTICS_COLUMN_SCHEMA),
                "sortable": list(ANALYTICS_FIELDS),
                "filterable": ["from", "to", "model", "ws", "tool", "sid",
                               "src", "exclude_sid", "refresh", "fields", "sort", "order",
                               "format", "offset", "limit"],
            },
            "analytics_aggregate": {
                "dimensions": {
                    k: {"type": t, "format": f}
                    for k, (t, f) in _AGG_DIM_SCHEMA.items()
                },
                "metrics": {
                    k: {"type": _AGG_METRIC_TYPES[k][0], "unit": AGG_UNITS[k],
                        "nullable": _AGG_METRIC_TYPES[k][1]}
                    for k in AGG_UNITS
                },
                "filterable": ["by", "from", "to", "model", "ws", "tool",
                               "src", "sid", "exclude_sid", "is_sub", "billed_only",
                               "include_children", "offset", "limit", "refresh"],
            },
            "rank": {
                "block": {"row": _schema_columns(_RANK_BLOCK_SCHEMA)},
                "call": {"row": _schema_columns(_RANK_CALL_SCHEMA)},
            },
            "stats": {"units": STATS_UNITS},
        },
        "endpoints": [
            {"route": r["route"], "doc": r["doc"]}
            for r in _T.ROUTE_SPEC if r["kind"] == "api"
        ],
    }


def json_bytes(obj, status=200):
    return status, "application/json; charset=utf-8", json.dumps(
        obj, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8")


_API_SESSIONS_CACHE = OrderedDict()
_API_STATS_CACHE = OrderedDict()
_API_CACHE_LOCK = threading.Lock()
_API_SESSIONS_CACHE_MAX = 16
_API_SESSIONS_CACHE_BYTES = 8 * 1024 * 1024   # 总字节预算；超限按最旧条目逐出
_API_STATS_CACHE_MAX = 24

# /api/stats 的字段量纲字典：机器可读，避免调用方靠字段名猜单位。
# 嵌套字段用 dotted / [] 路径；costly_blocks[].cost 是 token·次估算，不是元。
STATS_UNITS = {
    "sessions": "count",
    "workspaces": "count",
    "calls": "count",
    "turns": "count",
    "blocks": "count",
    "compactions": "count",
    "unpriced": "count",
    "chars": "chars",
    "visible_peak_sum": "chars",
    "pin": "tokens",
    "hit": "tokens",
    "miss": "tokens",
    "pout": "tokens",
    "wb_miss": "tokens (WorkBuddy only)",
    "credit": "points (WorkBuddy only)",
    "rate": "ratio 0-1",
    "unit_miss": "points per 10k miss tokens (WorkBuddy only)",
    "cost": "CNY (list-price estimate)",
    "cost_fresh": "CNY (list-price estimate)",
    "cost_cache": "CNY (list-price estimate)",
    "cost_out": "CNY (list-price estimate)",
    "unit_cost_miss": "CNY per 10k miss tokens (list-price estimate)",
    "compose.*": "chars",
    "tools.*.calls": "count",
    "tools.*.pin": "tokens",
    "tools.*.hit": "tokens",
    "tools.*.pout": "tokens",
    "tools.*.fresh": "tokens",
    "tools.*.cost": "CNY (list-price estimate)",
    "cold[].ts": "unix_ms",
    "cold[].pin": "tokens",
    "cold[].hit": "tokens",
    "cold[].rate": "ratio 0-1",
    "cold[].credit": "points (WorkBuddy only)",
    "cold[].cost": "CNY (list-price estimate)",
    "top_calls[].pin": "tokens",
    "top_calls[].rate": "ratio 0-1",
    "top_calls[].credit": "points (WorkBuddy only)",
    "top_calls[].cost": "CNY (list-price estimate)",
    "top_blocks[].chars": "chars",
    "costly_blocks[].est": "tokens (estimated per call)",
    "costly_blocks[].users": "count (calls carrying the block)",
    "costly_blocks[].usage_uses": "count (calls with pin > 0)",
    "costly_blocks[].usage_carry_tokens": "tokens*count estimate (calls with pin > 0)",
    "costly_blocks[].cost": "tokens*count estimate (NOT CNY)",
    "costly_blocks[].carry_tokens": "same as costly_blocks[].cost",
}


def _public_session_view(s, fields=None, compact=False):
    """公开会话字段视图：去掉内部行表/摘要，可按 fields 投影或 compact 去重字段。"""
    item = {k: v for k, v in s.items() if k not in _T._PUBLIC_SESSION_SKIP}
    if fields is not None:
        return {k: item[k] for k in fields if k in item}
    if compact:
        item.pop("days", None)
        item.pop("day_models", None)
    return item


def _diagnose_new_blocks(d, idx, prev_idx):
    """骤降点新增块估算：当前可见区间减去上次计费调用的可见区间，按块 e 取前 3。

    调用级 miss 是整次调用一个数，无法严格归因到单块；这里只给估算并标明口径。
    """
    import heapq
    ctx = d["ctx"]
    calls = d["calls"]
    n = len(ctx)
    c = calls[idx]
    lo = max(0, min(int(c.get("vf") or 0), n))
    hi = max(lo, min(int(c.get("ctxN") or 0), n))
    plo = phi = 0
    if prev_idx is not None:
        pc = calls[prev_idx]
        plo = max(0, min(int(pc.get("vf") or 0), n))
        phi = max(plo, min(int(pc.get("ctxN") or 0), n))

    def _candidates():
        for i in range(lo, hi):
            if prev_idx is not None and plo <= i < phi:
                continue
            b = ctx[i]
            est = b.get("e") or (b["n"] // 3)
            yield (est, -i, i, b)

    out = []
    for est, _neg, i, b in heapq.nlargest(3, _candidates(),
                                          key=lambda x: (x[0], x[1])):
        out.append({"idx": i, "kind": b["k"], "label": b["l"],
                    "chars": int(b["n"]), "est": int(est),
                    "est_basis": "e" if b.get("e") else "n//3"})
    return out


def _diagnose_drop(d):
    """detail=1：最近一次冷启动骤降（没有则最近一次计费调用）的新增块估算。"""
    calls = d["calls"]
    cold = d.get("cold") or []
    t = None
    is_cold = False
    if cold:
        t = cold[-1]
        is_cold = True
    else:
        for i in range(len(calls) - 1, -1, -1):
            if calls[i].get("pin"):
                t = i
                break
    if t is None:
        return None
    c = calls[t]
    p = None
    for i in range(t - 1, -1, -1):
        if calls[i].get("pin"):
            p = i
            break
    rate = (c["hit"] / c["pin"]) if c.get("pin") else None
    prev_rate = None
    if p is not None and calls[p].get("pin"):
        prev_rate = calls[p]["hit"] / calls[p]["pin"]
    return {
        "seq": int(c.get("seq") or (t + 1)),
        "is_cold": is_cold,
        "rate": rate,
        "prev_rate": prev_rate,
        "delta": (rate - prev_rate)
                 if (rate is not None and prev_rate is not None) else None,
        "new_blocks": _diagnose_new_blocks(d, t, p),
        "estimated": True,
        "method": "按当前可见区间相对上一次计费调用新增的块，以块 e（缺失用 n//3）"
                  "降序取前 3；调用级 miss 无法逐块严格归因",
    }


def session_diagnose(sid, detail=False):
    """GET /api/s/<sid>/diagnose：detail=0 纯内存（0 次 STORE.get），detail=1 才解析全文。"""
    try:
        s = _T.STORE.by_id(sid)
    except (KeyError, ValueError):
        return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
    d = None
    store_get = 0
    if detail:
        try:
            d = _T.STORE.get(sid)
            store_get += 1
        except (KeyError, ValueError):
            return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        s = d["s"]
        dig = _T.G.session_summary(d["ctx"], d["calls"], d["meta"], d["turns"],
                                sid, s.get("ws") or "")
    else:
        dig = s.get("digest") or _T.STORE.digest(sid)

    pin0 = int(s.get("pin") or 0)
    hit0 = int(s.get("hit") or 0)
    calls0 = int(s.get("calls") or 0)
    if dig is not None:
        pin = int(dig.get("pin") or 0)
        hit = int(dig.get("hit") or 0)
        dcalls = int(dig.get("calls") or 0)
        stats = {
            "calls": dcalls,
            "turns": int(dig.get("turns") or 0),
            "blocks": int(dig.get("blocks") or 0),
            "chars": int(dig.get("chars") or 0),
            "pin": pin, "hit": hit,
            "miss": int(dig.get("miss", pin - hit)),
            "pout": int(dig.get("pout") or 0),
            "credit": dig.get("credit") or 0.0,
            "cost": dig.get("cost") or 0.0,
            "rate": (hit / pin) if pin else 0.0,
            "avg_pin": (pin / dcalls) if dcalls else None,
            "unpriced": int(dig.get("unpriced") or 0),
            "visible_peak": int(dig.get("visible_peak") or 0),
            "compactions": int(dig.get("compactions") or 0),
            "cost_fresh": dig.get("cost_fresh") or 0.0,
            "cost_cache": dig.get("cost_cache") or 0.0,
            "cost_out": dig.get("cost_out") or 0.0,
        }
    else:
        stats = {
            "calls": calls0, "turns": int(s.get("turns") or 0),
            "blocks": None, "chars": None,
            "pin": pin0, "hit": hit0,
            "miss": int(s.get("miss", pin0 - hit0)),
            "pout": int(s.get("pout") or 0),
            "credit": s.get("credit") or 0.0,
            "cost": s.get("cost") or 0.0,
            "rate": (hit0 / pin0) if pin0 else 0.0,
            "avg_pin": (pin0 / calls0) if calls0 else None,
            "unpriced": None, "visible_peak": None, "compactions": None,
            "cost_fresh": None, "cost_cache": None, "cost_out": None,
        }

    rc = s.get("rows_c")
    has_rows = isinstance(rc, _T.G.CallRows)
    found = []
    if has_rows:
        for i in range(len(rc.pin) - 1, -1, -1):
            if rc.pin[i]:
                found.append(i)
                if len(found) == 2:
                    break
    elif detail and d is not None:
        for i in range(len(d["calls"]) - 1, -1, -1):
            if d["calls"][i].get("pin"):
                found.append(i)
                if len(found) == 2:
                    break
    last_seq = prev_seq = None
    last_rate = prev_rate = None
    last_model = None
    if found:
        if has_rows:
            i = found[0]
            last_seq = int(rc.seq[i])
            last_rate = rc.hit[i] / rc.pin[i]
            last_model = _T.display_model(rc.model[i]) if rc.model[i] else ""
            if len(found) > 1:
                j = found[1]
                prev_seq = int(rc.seq[j])
                prev_rate = rc.hit[j] / rc.pin[j]
        else:
            i = found[0]
            c = d["calls"][i]
            last_seq = int(c.get("seq") or (i + 1))
            last_rate = c["hit"] / c["pin"]
            last_model = _T.display_model(c.get("model") or "")
            if len(found) > 1:
                j = found[1]
                pc = d["calls"][j]
                prev_seq = int(pc.get("seq") or (j + 1))
                prev_rate = pc["hit"] / pc["pin"]
    delta = (last_rate - prev_rate) if (last_rate is not None
                                       and prev_rate is not None) else None

    cold_all = dig.get("cold") if dig is not None else None
    payload = {
        "session": _public_session_view(s, compact=True),
        "stats": stats,
        "cache": {"last_seq": last_seq, "prev_seq": prev_seq,
                  "last_model": last_model,
                  "last_rate": last_rate, "prev_rate": prev_rate,
                  "delta": delta},
        "cold_calls": (None if cold_all is None else cold_all[-20:]),
        "cold_total": (None if cold_all is None else len(cold_all)),
        "top_calls": (dig.get("top_calls") if dig is not None else None),
        "top_blocks": (dig.get("top_blocks") if dig is not None else None),
        "costly_blocks": (dig.get("costly_blocks") if dig is not None else None),
        "data_quality": {"digest": dig is not None, "rows_c": has_rows,
                         "full": bool(detail), "store_get": store_get,
                         "degraded": bool(dig is None or not has_rows)},
    }
    if detail:
        payload["compaction_view"] = _T.compact_rows(d)
        payload["drop"] = _diagnose_drop(d)
    return json_bytes(env(payload, detail=1 if detail else 0,
                          source="full" if detail else "digest+rows_c"))


def _parse_date_filter(q):
    """解析 from/to 的 YYYY-MM-DD；返回 (dfrom, dto, err)。"""
    raw_from = _T.qstr(q, "from").strip()
    raw_to = _T.qstr(q, "to").strip()
    dfrom = _T._norm_date(raw_from)
    dto = _T._norm_date(raw_to)
    if (raw_from and not dfrom) or (raw_to and not dto):
        return "", "", "invalid date (expected YYYY-MM-DD)"
    if dfrom and dto and dfrom > dto:
        return "", "", "from must not be later than to"
    return dfrom, dto, ""


def stats_scope(sessions, src, ws, dfrom, dto):
    """全局统计的网页和 JSON 按同一批会话汇总，缓存键必须包含全部筛选维度。"""
    tag = (src, ws, dfrom, dto) if ws or dfrom or dto else src
    if src:
        sessions = [s for s in sessions if (s.get("src") or "workbuddy") == src]
    if ws:
        sessions = [s for s in sessions if _T.G.events.workspace_matches(s, ws)]
    return _T._filter_sessions_mtime(sessions, dfrom, dto), tag


_FILTERED_CACHE = OrderedDict()
_FILTERED_FIND_CACHE = OrderedDict()


def _filtered_search(path, q):
    # 仅缓存已序列化的小页，不钉住旧索引。过滤后的公开快照身份也覆盖隐私切换。
    base = _T.STORE.sessions(light_ok=True)
    if path == "/api/find":
        off = retrieval.number(q, "offset", 0, 0, 10000000)
        lim = retrieval.number(q, "limit", _T.FIND_MAX_BLOCKS, 1, _T.API_MAX_LIMIT)
        find_key = tuple(sorted((k, tuple(v)) for k, v in q.items()
                                if k not in ("token", "fresh", "refresh", "offset", "limit")))
        entry = None
        if _T.qstr(q, "refresh") != "1":
            with _API_CACHE_LOCK:
                hit = _FILTERED_FIND_CACHE.get(find_key)
                if hit and hit[0]() is base and time.monotonic() - hit[1] < _T.FIND_CACHE_TTL:
                    _FILTERED_FIND_CACHE.move_to_end(find_key)
                    entry = (hit[2], hit[3])
        if entry is None:
            rows, find_meta = retrieval.search(_T, q, base, find=True, rows_only=True)
            entry = (rows, find_meta)
            if len(rows) <= 2000 and isinstance(base, _T.G.SessionIndex):
                with _API_CACHE_LOCK:
                    _FILTERED_FIND_CACHE[find_key] = weakref.ref(base), time.monotonic(), rows, find_meta
                    _FILTERED_FIND_CACHE.move_to_end(find_key)
                    while len(_FILTERED_FIND_CACHE) > 4:
                        _FILTERED_FIND_CACHE.popitem(last=False)
        rows, find_meta = entry
        result = _T.paged(rows[off:off + lim], len(rows), off, lim, "/api/find", q)
        result["meta"].update(find_meta)
        return json_bytes(result)
    key = (path, tuple(sorted((k, tuple(v)) for k, v in q.items()
                              if k not in ("token", "fresh", "refresh"))))
    if _T.qstr(q, "refresh") != "1":
        with _API_CACHE_LOCK:
            entry = _FILTERED_CACHE.get(key)
            if entry and entry[0]() is base and time.monotonic() - entry[1] < _T.FIND_CACHE_TTL:
                _FILTERED_CACHE.move_to_end(key)
                return entry[2]
    response = json_bytes(retrieval.search(_T, q, base, find=False))
    if len(response[2]) <= 512 * 1024 and isinstance(base, _T.G.SessionIndex):
        with _API_CACHE_LOCK:
            _FILTERED_CACHE[key] = weakref.ref(base), time.monotonic(), response
            _FILTERED_CACHE.move_to_end(key)
            while len(_FILTERED_CACHE) > 8:
                _FILTERED_CACHE.popitem(last=False)
    return response


def api_route(path, q):
    # 鉴权已在 Handler 完成，翻页链接、缓存和客户端输出都不应回显凭据。
    if "token" in q:
        q = {key: value for key, value in q.items() if key != "token"}
    try:
        return _route(path, q)
    except retrieval.BadQuery as e:
        return json_bytes({"ok": False, "error": str(e)}, 400)


def _route(path, q):
    if path == "/api/health":
        # 探活严格非阻塞：既不等全量 deep，也不在冷启动首访时同步跑 4s 轻索引，
        # 避免打爆启动器（如 start.ps1 的 2s 超时）与健康检查探针。
        snap, deep_ready, cached_n, digest_n, cap, plan = _T.STORE.health_snapshot()
        index_ready = snap is not None
        sessions = snap or []
        tree = _T.mem.process_tree_stats()
        return json_bytes(env({
            "status": "ok", "pid": _T.os.getpid(),
            "uptime_s": int(time.time() - _T.START_TS),
            "rss_mb": _T.rss_mb(),
            "tree_pss_mb": tree["tree_pss_mb"],
            "child_count": tree["child_count"],
            "source_digest": _T.SOURCE_DIGEST,
            "index_ready": index_ready,
            "deep_ready": deep_ready,
            "sessions": len(sessions),
            "cached_sessions": cached_n,
            # 摘要覆盖：本地会话的摘要在索引扫描时就随条目带上了（s["digest"]），
            # 外部源由后台预热补进 STORE._digests，两边都算「已热」。
            "digest_sessions": digest_n,
            "cache_cap": cap,
            "cache_auto": _T.STORE.auto,
            "cache_plan": plan,
            "write_files": bool(_T._IC.writes_enabled()),
            "write_files_basis": (
                "已启用可选索引缓存（模式 %s，仅写 %s，不碰源文件与项目目录）；sys.dont_write_bytecode=%s"
                % (_T._IC.options()["mode"], _T._IC.cache_path(), _T.sys.dont_write_bytecode)
                if _T._IC.writes_enabled() else (
                    "已启用只读索引缓存（mode=ro 读 %s，运行期零写盘）；sys.dont_write_bytecode=%s"
                    % (_T._IC.cache_path(), _T.sys.dont_write_bytecode)
                    if _T._IC.enabled() else
                    "只读查询不写盘，隐私开关单独保存配置；sys.dont_write_bytecode=%s"
                    % _T.sys.dont_write_bytecode)),
            "index_cache": _T._IC.status(),
            "python": _T.sys.version.split()[0],
            "version": _T.APP_VERSION,
            "perf_opt": _T.PERF_OPT,
            "update": {"state": _T.UPDATE["state"], "latest": _T.UPDATE["latest"],
                       "auto": _T.UPDATE.get("auto", False) and not _T.UPDATE_OFF,
                       "newer": _T.update_newer(), "checked_at": int(_T.UPDATE["at"])},
            "monitor": ("up" if _T.monitor_url() else "down") if _T.MONITOR_URL else "disabled",
            "monitor_url": _T.MONITOR_URL,
        }))
    if path in ("/api/sessions", "/api/search", "/api/tools") and (
            _T.qstr(q, "fresh") == "1" or _T.qstr(q, "refresh") == "1"):
        _T.STORE.fresh(_T.qstr(q, "sid") or None, light_ok=path != "/api/tools")
    if path == "/api/sessions":
        sessions = _T.STORE.sessions(light_ok=True)
        src = _T.qstr(q, "src").strip()
        dfrom, dto, err = _parse_date_filter(q)
        if err:
            return json_bytes({"ok": False, "error": err}, 400)
        ws_f = _T.qstr(q, "ws").strip()
        model_q = _T.qstr(q, "model").strip()
        compact = _T.qstr(q, "compact").strip() in ("1", "true", "yes")
        raw_fields = _T.qstr(q, "fields").strip()
        fields = None
        if raw_fields:
            req_fields = [x.strip() for x in raw_fields.split(",") if x.strip()]
            bad = [x for x in req_fields if x not in _T._PUBLIC_SESSION_FIELDS]
            if bad:
                return json_bytes({"ok": False,
                                   "error": "unknown fields: %s (allowed: %s)"
                                            % (",".join(bad), ",".join(_T._PUBLIC_SESSION_FIELDS))},
                                  400)
            # id 始终保留，方便调用方做主键关联；其余按请求顺序投影。
            fields = ["id"] + [x for x in req_fields if x != "id"]
        off = _T.qint(q, "offset", 0, 0)
        raw_lim = (q.get("limit") or [""])[0].strip()
        lim = 0
        if raw_lim != "":
            try:
                lim_val = int(raw_lim)
            except ValueError:
                lim_val = -1
            if lim_val < 0:
                # 负数/非数字不能静默夹成 0（0 的语义是「返回全部」），必须显式报错。
                return json_bytes({"ok": False,
                                   "error": "invalid limit (expected non-negative integer)"},
                                  400)
            lim = min(_T.API_MAX_LIMIT, lim_val)
        if _T.qstr(q, "sid"):
            raise retrieval.BadQuery("use /api/s/<sid> for a single session")
        order = retrieval.choice(q, "sort", ("default", "latest"))
        mode = retrieval.choice(q, "ws_mode", ("exact", "tree", "contains", "here"))
        excluded = retrieval.param(q, "exclude_sid")
        ckey = (id(sessions), src, dfrom, dto, ws_f, mode, excluded, order, model_q, bool(compact),
                tuple(fields) if fields is not None else None, off, lim)
        # 按 (索引对象身份 + 全部筛选/分页/投影参数) 缓存已序列化 JSON bytes。
        with _API_CACHE_LOCK:
            hit = _API_SESSIONS_CACHE.get(ckey)
            if hit is not None:
                _API_SESSIONS_CACHE.move_to_end(ckey)
        if (hit is not None and hit[0] is sessions and hit[1] == len(sessions)
                and hit[2] == ckey):
            return hit[3]
        excl_match = retrieval.exclude_sid_matcher(excluded)
        if order == "latest" or mode != "exact":
            shown = retrieval.selected(_T, q, sessions)
            ws_f = ""
        else:
            shown = ([s for s in sessions if not excl_match(s["id"])]
                     if excl_match is not retrieval._no_match else sessions)
            if src:
                shown = [s for s in shown if (s.get("src") or "workbuddy") == src]
        if dfrom or dto:
            # 与 /search、/find 一致：from/to 按会话 mtime 的本地日期闭区间。
            shown = _T._filter_sessions_mtime(shown, dfrom, dto, sorted_desc=(order == "latest"))
        if ws_f:
            shown = [s for s in shown if _T.G.events.workspace_matches(s, ws_f)]
        if model_q:
            mc = _T.G.canon_model(model_q)
            shown = [s for s in shown if _T.G.canon_model(s.get("model") or "") == mc]
        total = len(shown)
        page_items = shown[off:off + lim] if lim else shown[off:]
        has_more = bool(lim) and (off + len(page_items) < total)
        # 剔除索引内挂的内部缓存字段（digest / rows_b / rows_c / uses），避免把几十 MB
        # 块/调用明细吐进 /api/sessions 响应里（保持几百 KB / 毫秒级契约）。
        rows_out = [_public_session_view(s, fields, compact) for s in page_items]
        extra_meta = retrieval.exclusion_meta(_T, q, sessions, matcher=excl_match)
        if has_more:
            rest = {k: v[0] for k, v in q.items()
                    if k not in ("offset", "limit", "refresh", "fresh", "token") and v}
            rest.update({"offset": off + lim, "limit": lim})
            extra_meta["next"] = "/api/sessions?" + urlencode(rest)
        res = json_bytes(env(rows_out, total=total, offset=off, limit=lim,
                             has_more=has_more, sort=order, ws_mode=mode,
                             compact=bool(compact and fields is None),
                             fields=fields, ts_unit="unix_s", **extra_meta))
        if len(res[2]) <= 4 * 1024 * 1024:
            nbytes = len(res[2])
            with _API_CACHE_LOCK:
                old = _API_SESSIONS_CACHE.pop(ckey, None)
                _API_SESSIONS_CACHE[ckey] = (sessions, len(sessions), ckey, res, nbytes)
                total_bytes = sum(v[4] for v in _API_SESSIONS_CACHE.values())
                while (_API_SESSIONS_CACHE
                       and (len(_API_SESSIONS_CACHE) > _API_SESSIONS_CACHE_MAX
                            or total_bytes > _API_SESSIONS_CACHE_BYTES)):
                    _k, _v = _API_SESSIONS_CACHE.popitem(last=False)
                    total_bytes -= _v[4]
        return res
    if path == "/api/stats":
        src = _T.qstr(q, "src").strip()
        ws_f = _T.qstr(q, "ws").strip()
        excluded = retrieval.param(q, "exclude_sid")
        excl_match = retrieval.exclude_sid_matcher(excluded)
        dfrom, dto, err = _parse_date_filter(q)
        if err:
            return json_bytes({"ok": False, "error": err}, 400)
        ss_all = _T.STORE.sessions()
        ss, tag = stats_scope(ss_all, src, ws_f, dfrom, dto)
        if excl_match is not retrieval._no_match:
            ss = [s for s in ss if not excl_match(s["id"])]
            tag = (src, ws_f, dfrom, dto, excluded)
        st = _T.global_stats(ss, tag=tag, base=ss_all)
        key = (id(st), excluded)
        with _API_CACHE_LOCK:
            hit = _API_STATS_CACHE.get(key)
            if hit is not None and hit[0] is st:
                _API_STATS_CACHE.move_to_end(key)
                return hit[1]
        session_filters = {"src": src, "ws": ws_f, "from": dfrom, "to": dto}
        if excluded:
            session_filters["exclude_sid"] = excluded
        res = json_bytes(env(
            st,
            units=STATS_UNITS,
            scope={
                "session_filters": session_filters,
                "time_field": "session mtime (server local date, inclusive)",
                "call_time_filtered": False,
                "note": ("from/to filter sessions by mtime; every call in a "
                         "matched session is aggregated, not only calls "
                         "whose ts falls in the range"),
            },
            **retrieval.exclusion_meta(_T, q, ss_all, matcher=excl_match)))
        with _API_CACHE_LOCK:
            hit = _API_STATS_CACHE.get(key)
            if hit is not None and hit[0] is st:
                _API_STATS_CACHE.move_to_end(key)
                return hit[1]
            _API_STATS_CACHE[key] = (st, res)
            _API_STATS_CACHE.move_to_end(key)
            while len(_API_STATS_CACHE) > _API_STATS_CACHE_MAX:
                _API_STATS_CACHE.popitem(last=False)
        return res
    if path == "/api/schema":
        return json_bytes(env(schema_doc()), 200)
    if path == "/api/rank":
        obj, st = analytics_rank(q)
        return json_bytes(obj, st)
    if path == "/api/analytics/aggregate":
        obj, st = analytics_aggregate(q)
        return json_bytes(obj, st)
    if path == "/api/analytics/calls":
        fmt = _T.qstr(q, "format").strip().lower()
        if fmt in ("csv", "jsonl"):
            return analytics_export(q, fmt)
        if fmt not in ("", "json"):
            return json_bytes({"ok": False,
                               "error": "unknown format: %s (allowed: json,csv,jsonl)" % fmt}, 400)
        obj, st = analytics_calls(q)
        return json_bytes(obj, st)
    if path in ("/api/search", "/api/find"):
        if path == "/api/find":
            req_scope = retrieval.param(q, "scope")
            if req_scope and req_scope != "blocks":
                raise retrieval.BadQuery("find only supports scope=blocks")
            retrieval.dates(_T, q)
        elif _T.qstr(q, "strict") == "1":
            retrieval.dates(_T, q)
        if any(_T.qstr(q, key) for key in retrieval.FILTERS) or (
                path == "/api/search" and (
                    (not _T.qstr(q, "q") and _T.qstr(q, "sid"))
                    or _T.qstr(q, "offset") not in ("", "0"))):
            if path == "/api/find" and (_T.qstr(q, "fresh") == "1" or _T.qstr(q, "refresh") == "1"):
                _T.STORE.fresh(_T.qstr(q, "sid") or None, light_ok=True)
            try:
                return _filtered_search(path, q)
            except KeyError:
                return json_bytes({"ok": False, "error": "unknown session"}, 404)
    if path == "/api/search":
        sid = _T.qstr(q, "sid") or None
        if sid:
            try:
                _T.STORE.by_id(sid)
            except KeyError:
                return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        limit, per, dfrom, dto = _T._parse_search_opts(q, sid=sid)
        src = "" if sid else (_T.qstr(q, "src") or "")
        include_guardian = False if sid else (_T.qstr(q, "include_guardian") in ("1", "true", "yes"))
        st = {}
        hits, warn = _T.search(_T.qstr(q, "q"), sid=sid,
                            scope=_T.qstr(q, "scope", "all"),
                            limit=limit, src=src or None, stats=st,
                            per_session=per, dfrom=dfrom, dto=dto,
                            include_guardian=include_guardian)
        meta = {"total": len(hits), "note": warn, "limit": limit,
                "per_session": per, "scanned": st.get("scanned", 0)}
        if dfrom:
            meta["from"] = dfrom
        if dto:
            meta["to"] = dto
        return json_bytes(env(hits, **meta))

    if path == "/api/find":
        sid = _T.qstr(q, "sid") or None
        if _T.qstr(q, "fresh") == "1" or _T.qstr(q, "refresh") == "1":
            _T.STORE.fresh(sid, light_ok=True)
        if sid:
            try:
                _T.STORE.by_id(sid)
            except KeyError:
                return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        src = "" if sid else (_T.qstr(q, "src") or "")
        dfrom = "" if sid else _T._norm_date(_T.qstr(q, "from", ""))
        dto = "" if sid else _T._norm_date(_T.qstr(q, "to", ""))
        include_guardian = False if sid else (_T.qstr(q, "include_guardian") in ("1", "true", "yes"))
        rows, warn, nsessions, ms = _T.find_blocks(
            _T.qstr(q, "q"), sid=sid, refresh=_T.qstr(q, "refresh") == "1",
            src=src or None, dfrom=dfrom, dto=dto, checked=True,
            include_guardian=include_guardian)
        off = _T.qint(q, "offset")
        lim = min(_T.API_MAX_LIMIT, _T.qint(q, "limit", _T.FIND_MAX_BLOCKS, 1))
        resp = paged(rows[off:off + lim], len(rows), off, lim, "/api/find", q)
        resp["meta"].update({"scan_ms": ms, "sessions": nsessions, "note": warn,
                             "total_hits": sum(r["count"] for r in rows)})
        if dfrom:
            resp["meta"]["from"] = dfrom
        if dto:
            resp["meta"]["to"] = dto
        return json_bytes(resp)

    if path in ("/api/actions", "/api/waste", "/api/handoff", "/api/audit", "/api/compare") or (
            path == "/api/tools" and _T.qstr(q, "view") == "carry"):
        if path != "/api/tools" and _T.qstr(q, "fresh") == "1":
            _T.STORE.fresh(_T.qstr(q, "sid") or None, light_ok=path in ("/api/handoff", "/api/audit"))
        if path == "/api/actions":
            from . import actions
            fn = actions.query
        elif path == "/api/waste":
            from . import actions
            fn = actions.waste
        elif path == "/api/handoff":
            from . import handoff
            fn = handoff.select
        elif path == "/api/audit":
            from . import handoff
            fn = handoff.audit_select
        elif path == "/api/compare":
            from . import comparison
            fn = comparison.query
        else:
            from . import actions
            fn = actions.carry
        try:
            return json_bytes(fn(_T, q))
        except KeyError:
            return json_bytes({"ok": False, "error": "unknown session"}, 404)
    if path == "/api/tools":
        sid = _T.qstr(q, "sid") or None
        if sid:
            try:
                _T.STORE.by_id(sid)
            except KeyError:
                return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        src = "" if sid else _T.qstr(q, "src").strip()
        off = _T.qint(q, "offset")
        lim = min(_T.API_MAX_LIMIT, _T.qint(q, "limit", 50, 1))
        tool = _T.qstr(q, "tool").strip()
        if tool:
            rows, total = _T.tool_calls(sid, tool, off, lim, src=src or None)
            return json_bytes(paged(rows, total, off, lim, "/api/tools", q))
        st = _T.tool_stats_cached(sid=sid, refresh=_T.qstr(q, "refresh") == "1", src=src or None)
        key = "progs" if _T.qstr(q, "view", "tools") == "progs" else "tools"
        data = st[key]
        resp = paged(data[off:off + lim], len(data), off, lim, "/api/tools", q)
        resp["meta"].update({"sessions": st["sessions"],
                             "total_calls": st["total_calls"],
                             "total_credit": st["total_credit"],
                             "shell_runs": st["shell_runs"]})
        return json_bytes(resp)

    m = re.match(r"^/api/s/([0-9A-Za-z_-]+)(/.*)?$", path)
    if not m:
        return json_bytes({"ok": False, "error": "unknown endpoint: " + path}, 404)
    sid, rest = m.group(1), m.group(2) or ""
    if rest == "/turn-status":
        from . import turn_status
        try:
            return json_bytes(turn_status.query(_T.STORE, sid, q))
        except KeyError:
            return json_bytes({"ok": False, "error": "unknown session"}, 404)
    if _T.qstr(q, "fresh") == "1" or _T.qstr(q, "refresh") == "1":
        _T.STORE.fresh(sid, light_ok=rest in ("/handoff", "/audit", "/brief", "/timeline"))
    if rest == "/tree":
        from . import actions
        try:
            return json_bytes(actions.tree(_T, sid))
        except KeyError:
            return json_bytes({"ok": False, "error": "unknown session"}, 404)
    if rest == "/diagnose":
        # 放在 STORE.get() 之前：detail=0 纯内存诊断，不能先触发整份全文解析。
        return session_diagnose(sid, _T.qstr(q, "detail", "0").strip().lower()
                                in ("1", "true", "yes"))
    try:
        d = _T.STORE.get(sid)
    except KeyError:
        return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)

    if rest == "/brief":
        from . import history
        return json_bytes(history.brief(_T, d, q))
    if rest == "/handoff":
        from . import handoff
        return json_bytes(handoff.report(_T, d, q))
    if rest == "/audit":
        from . import handoff
        return json_bytes(handoff.audit(_T, d, q))
    if rest == "/timeline":
        from . import history
        try:
            return json_bytes(history.timeline(_T, d, q))
        except KeyError:
            return json_bytes({"ok": False, "error": "block out of range"}, 404)
    if rest == "/trend":
        g = _T.qstr(q, "g", "call")
        if g not in ("call", "turn"):
            g = "call"
        rows, mx, mxd = _T.trend_rows(d, g)
        off = _T.qint(q, "offset")
        lim = min(_T.API_MAX_LIMIT, _T.qint(q, "limit", _T.PAGE_CALLS, 1))
        resp = paged(rows[off:off + lim], len(rows), off, lim,
                     "/api/s/%s/trend" % sid, q)
        resp["meta"].update({"granularity": g, "max_chars": mx,
                             "max_delta": mxd, "cold": d["cold"]})
        return json_bytes(resp)

    if rest == "/compact":
        from . import history
        rows = _T.compact_rows(d)
        coverage = history.coverage(d["s"])
        return json_bytes(env(
            {"events": rows, "stats": {k: d["stats"][k] for k in
             ("chars", "visible_peak", "visible_last", "retired_chars",
              "compactions", "pin", "hit", "credit")},
             "consistent": sum(1 for r in rows if r.get("consistent"))},
            total=len(rows), coverage=coverage,
            note="可见字数是字符数、pin 是 token，只比方向不比幅度；旧块未删除，仅不计入后续调用"))

    if rest == "":
        return json_bytes(env({
            "session": {k: v for k, v in d["s"].items()
                        if k not in _T._PUBLIC_SESSION_SKIP},
            "source": d["s"]["path"], "stats": d["stats"],
            "turns": [_T.turn_brief(d, t) for t in d["turns"]],
            "cold_calls": [d["calls"][i]["seq"] for i in d["cold"]],
        }))
    if rest == "/calls":
        off = _T.qint(q, "offset")
        lim = min(_T.API_MAX_LIMIT, _T.qint(q, "limit", 50, 1))
        turn = _T.qstr(q, "turn")
        after_seq = retrieval.number(q, "after_seq", 0, 0, 100000000)
        cs = [(i, c) for i, c in enumerate(d["calls"]) if c["seq"] > after_seq
              and (not turn or str(c["turn"]) == turn)]
        return json_bytes(paged([_T.call_brief(c) for _, c in cs[off:off + lim]],
                                len(cs), off, lim, "/api/s/%s/calls" % sid, q))
    mm = re.match(r"^/calls/(\d+)(/context)?$", rest)
    if mm:
        seq = int(mm.group(1))
        if seq < 1 or seq > len(d["calls"]):
            return json_bytes({"ok": False, "error": "call out of range"}, 404)
        c = d["calls"][seq - 1]
        o = _T.call_outline(d, seq - 1)
        if mm.group(2):
            off = _T.qint(q, "offset")
            lim = min(_T.API_MAX_LIMIT, _T.qint(q, "limit", 50, 1))
            state = _T.qstr(q, "state", "all")
            if state not in ("all", "hit", "miss", "part"):
                if _T.qstr(q, "strict") == "1":
                    raise retrieval.BadQuery("invalid state")
                state = "all"
            lo_b, hit_end, miss_start, hi_b, has_pin = _T.call_state_bounds(d, seq - 1)
            idxs = _T.call_state_range(d, seq - 1, state)
            rows = []
            for j in idxs[off:off + lim]:
                b = d["ctx"][j]
                st = ("none" if not has_pin else
                      ("hit" if j < hit_end else ("part" if j < miss_start else "miss")))
                rows.append({"idx": j, "state": st,
                             "kind": b["k"], "label": b["l"], "chars": b["n"],
                             "cmd": b["c"], "text_url": "/api/s/%s/blocks/%d" % (sid, j)})
            return json_bytes(paged(rows, len(idxs), off, lim,
                                    "/api/s/%s/calls/%d/context" % (sid, seq), q))
        return json_bytes(env({
            "call": _T.call_brief(c), "model": _T.display_model(c["model"]),
            "tool": c["tool"],
            "context": {"blocks": o["n"], "chars": o["chars"], "cache_ratio": o["ratio"],
                        "visible_from": o["lo"], "visible_to": o["hi"],
                        "compacted": o["compacted"],
                        "cut_chars": o["cut"], "boundary_block": o["boundary"],
                        "hit_blocks": o["hit_blocks"], "miss_blocks": o["miss_blocks"],
                        "list_url": "/api/s/%s/calls/%d/context" % (sid, seq)},
            "outputs": [{"seg": k, "kind": x["kind"], "label": x["label"],
                         "chars": len(x["text"]),
                         "url": "/api/s/%s/outputs/%d?seg=%d" % (sid, seq, k)}
                        for k, x in enumerate(c["out"])],
            "prev_call": ("/api/s/%s/calls/%d" % (sid, seq - 1)) if seq > 1 else None,
            "next_call": ("/api/s/%s/calls/%d" % (sid, seq + 1)) if seq < len(d["calls"]) else None,
        }))
    def _block_payload(idx, b, *, allow_around_pos=False):
        text = b["t"]
        full = _T.qstr(q, "full") == "1"
        off = _T.qint(q, "offset", 0, 0, _T.MAX_CHARS)
        lim = (max(0, len(text) - off) if full
               else _T.qint(q, "limit", _T.PART_CHARS, 1, _T.MAX_CHARS))
        if allow_around_pos and "around_pos" in q:
            if full or "offset" in q:
                raise retrieval.BadQuery("around_pos cannot be combined with full or offset")
            pos = retrieval.number(q, "around_pos", 0, 0, len(text))
            off = max(0, min(len(text) - lim, pos - lim // 2))
        payload = {
            "idx": idx, "kind": b["k"], "label": b["l"], "cmd": b["c"], "ts": b.get("ts"),
            "total_chars": len(text), "offset": off, "limit": lim,
            "text": text[off:off + lim], "eof": off + lim >= len(text),
            "html_url": "/s/%s/b/%d" % (sid, idx),
        }
        if _T.qstr(q, "decode") == "1" and b.get("k") == "tool_call":
            if full or len(text) <= max(lim, _T.PART_CHARS):
                stripped = text.lstrip()
                if stripped.startswith("{"):
                    try:
                        parsed = json.loads(stripped)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict):
                        payload["decoded"] = parsed
            else:
                payload["decoded_skipped"] = "use full=1 to decode large tool_call"
        return payload

    if rest == "/blocks":
        raw_idxs = _T.qstr(q, "idxs").strip()
        if not raw_idxs:
            raise retrieval.BadQuery("idxs is required (comma-separated block indices)")
        idxs = []
        seen = set()
        for tok in raw_idxs.split(","):
            tok = tok.strip()
            if not (tok.isascii() and tok.isdigit()):
                raise retrieval.BadQuery("invalid block index in idxs: " + tok)
            val = int(tok)
            if val not in seen:
                seen.add(val)
                idxs.append(val)
        if not 1 <= len(idxs) <= 50:
            raise retrieval.BadQuery("idxs must contain 1..50 block indices")
        if "around_pos" in q:
            raise retrieval.BadQuery("around_pos is only supported on single block endpoint")
        for idx in idxs:
            if idx >= len(d["ctx"]):
                return json_bytes({"ok": False, "error": "block out of range: %d" % idx}, 404)
        items = [_block_payload(idx, d["ctx"][idx]) for idx in idxs]
        return json_bytes(env(items, total=len(items), sid=sid, ts_unit="unix_ms"))
    mm = re.match(r"^/blocks/(\d+)/images$", rest)
    if mm:
        from . import images
        return images.block_images(_T, sid, d, int(mm.group(1)), q)
    mm = re.match(r"^/blocks/(\d+)/find$", rest)
    if mm:
        idx = int(mm.group(1))
        if idx < 0 or idx >= len(d["ctx"]):
            return json_bytes({"ok": False, "error": "block out of range"}, 404)
        term = _T.qstr(q, "q").strip()
        # 与 /api/search、/api/find 保持一致：短词/超长词是 200 + note，不是错误
        if len(term) < 2 or len(term) > 200:
            return json_bytes(env([], total=0, term=term, idx=idx,
                                  note=("关键词至少 2 个字" if len(term) < 2 else "关键词过长")))
        text = d["ctx"][idx]["t"]
        pos, parts = _T.block_hits(text, term)
        off = _T.qint(q, "offset")
        lim = min(_T.API_MAX_LIMIT, _T.qint(q, "limit", 100, 1))
        hits = [{"pos": p, "part": p // _T.PART_CHARS,
                 "html_url": "/s/%s/b/%d?%s" %
                             (sid, idx, urlencode({"part": p // _T.PART_CHARS, "q": term}))}
                for p in pos[off:off + lim]]
        resp = paged(hits, len(pos), off, lim,
                     "/api/s/%s/blocks/%d/find" % (sid, idx), q)
        resp["meta"].update({"term": term, "idx": idx, "total_chars": len(text),
                             "parts": parts, "capped": len(pos) >= _T.FIND_MAX_HITS})
        return json_bytes(resp)
    mm = re.match(r"^/blocks/(\d+)(/users)?$", rest)
    if mm:
        idx = int(mm.group(1))
        if idx < 0 or idx >= len(d["ctx"]):
            return json_bytes({"ok": False, "error": "block out of range"}, 404)
        b = d["ctx"][idx]
        if mm.group(2):
            off = _T.qint(q, "offset")
            lim = min(_T.API_MAX_LIMIT, _T.qint(q, "limit", 50, 1))
            users = _T.block_users(d, idx)
            resp = paged([_T.call_brief(d["calls"][k]) for k in users[off:off + lim]],
                         len(users), off, lim, "/api/s/%s/blocks/%d/users" % (sid, idx), q)
            resp["meta"].update(uses=len(users), usage_uses=sum(d["calls"][k]["pin"] > 0 for k in users))
            return json_bytes(resp)
        return json_bytes(env(_block_payload(idx, b, allow_around_pos=True), ts_unit="unix_ms"))
    mm = re.match(r"^/outputs/(\d+)$", rest)
    if mm:
        seq = int(mm.group(1))
        if seq < 1 or seq > len(d["calls"]):
            return json_bytes({"ok": False, "error": "call out of range"}, 404)
        seg = retrieval.number(q, "seg", 0, 0, 1000000)
        outs = d["calls"][seq - 1]["out"]
        if not outs and "seg" not in q:
            return json_bytes(env({"seq": seq, "segments": [], "text": ""}))
        if seg >= len(outs):
            return json_bytes({"ok": False, "error": "output segment out of range"}, 404)
        text = outs[seg]["text"]
        off = _T.qint(q, "offset", 0, 0, _T.MAX_CHARS)
        lim = (max(0, len(text) - off) if _T.qstr(q, "full") == "1"
               else _T.qint(q, "limit", _T.PART_CHARS, 1, _T.MAX_CHARS))
        return json_bytes(env({
            "seq": seq, "seg": seg, "kind": outs[seg]["kind"], "label": outs[seg]["label"],
            "segments": [{"seg": k, "kind": x["kind"], "label": x["label"],
                          "chars": len(x["text"])} for k, x in enumerate(outs)],
            "total_chars": len(text), "offset": off, "limit": lim,
            "text": text[off:off + lim], "eof": off + lim >= len(text),
        }))
    mm = re.match(r"^/turns/(\d+)$", rest)
    if mm:
        n = int(mm.group(1))
        if not 0 < n <= len(d["turns"]):
            return json_bytes({"ok": False, "error": "turn out of range"}, 404)
        return json_bytes(env({
            "turn": _T.turn_brief(d, d["turns"][n - 1]),
            "calls": [_T.call_brief(d["calls"][k]) for k in d["by_turn"].get(n, [])],
        }))
    return json_bytes({"ok": False, "error": "unknown endpoint: " + path}, 404)


RANK_DEFAULT_LIMIT = 100
RANK_MAX_LIMIT = 500
RANK_UNITS = {
    "block": {
        "ts": "unix_ms",
        "est": "tokens (estimate)",
        "users": "count",
        "product": "tokens*count (est * users)",
        "metric": "tokens / count / tokens*count depending on sort",
        "share": "ratio 0-1 (metric / max_metric)",
    },
    "call": {
        "ts": "unix_ms",
        "pin": "tokens",
        "pout": "tokens",
        "total": "tokens",
        "metric": "tokens (total / pin / pout depending on sort)",
        "share": "ratio 0-1 (metric / max_metric)",
    },
}


def _rank_norm_date(raw, field):
    raw = (raw or "").strip()
    if not raw:
        return ""
    norm = _T._norm_date(raw)
    if not norm:
        raise ValueError("invalid %s (expected YYYY-MM-DD): %s" % (field, raw))
    return norm


def analytics_rank(q):
    """逐块 / 逐调用排行的 JSON 导出，复用 /rank 的筛选、排序与缓存。

    冷请求首次需要构建全库排行行（rank_rows）并对当前 (what, sort, order)
    排序（rank_sorted），真实大库约百毫秒到数百毫秒；之后翻页、换筛选或
    切回同参数均命中缓存。JSON 行由独立格式化层生成，不改 HTML 渲染。
    """
    what = _T.qstr(q, "what", "block").strip()
    if what not in _T.RANK_WHAT:
        return ({"ok": False,
                 "error": "invalid what: %s (allowed: %s)"
                          % (what, ",".join(_T.RANK_WHAT))}, 400)
    sorts = _T.RANK_SORT[what]
    sort = _T.qstr(q, "sort", sorts[0]).strip()
    if sort not in sorts:
        return ({"ok": False,
                 "error": "invalid sort for %s: %s (allowed: %s)"
                          % (what, sort, ",".join(sorts))}, 400)
    order = _T.qstr(q, "order", "desc").strip().lower() or "desc"
    if order not in ("asc", "desc"):
        return {"ok": False, "error": "invalid order: %s (allowed: asc, desc)" % order}, 400
    try:
        dfrom = _rank_norm_date(_T.qstr(q, "from"), "from")
        dto = _rank_norm_date(_T.qstr(q, "to"), "to")
    except ValueError as e:
        return {"ok": False, "error": str(e)}, 400
    if dfrom and dto and dfrom > dto:
        return {"ok": False, "error": "from must not be later than to"}, 400
    cx_raw = _T.qstr(q, "cx", "").strip().lower()
    if cx_raw not in ("", "0", "1"):
        return {"ok": False, "error": "invalid cx: %s (allowed: 0, 1)" % cx_raw}, 400
    show_compact = cx_raw == "1"

    src = _T.qstr(q, "src", "").strip()
    valid_kinds = (list(_T.ORDER) if what == "block"
                   else sorted(_T.model_display_map()))
    raw_k = _T.qstr(q, "k", "").strip()
    toks = [x.strip() for x in raw_k.split(",") if x.strip()]
    bad_k = [x for x in toks if x not in valid_kinds]
    if bad_k:
        return ({"ok": False,
                 "error": "unknown k: %s (allowed: %s)"
                          % (",".join(bad_k), ",".join(valid_kinds))}, 400)
    picked = set(toks)
    kinds = [x for x in valid_kinds if x in picked]
    kind = ",".join(kinds)

    off = _T.qint(q, "offset", 0, 0)
    lim = min(RANK_MAX_LIMIT, _T.qint(q, "limit", RANK_DEFAULT_LIMIT, 1))
    refresh = _T.qstr(q, "refresh") == "1"
    sessions = _T.STORE.sessions(refresh=refresh)
    shown, total, zero_rows, agg = _T.rank_page(
        what, sort, order, kind, dfrom, dto,
        (what == "block" and not show_compact), src, off, lim)
    mx = agg["mx"] or 1
    out = []
    if what == "block":
        for n, r in enumerate(shown, off + 1):
            sid, title, idx, b = r[0], r[1], r[2], r[3]
            est, users = r[4], r[5]
            day_v = r[6] if len(r) > 6 else ""
            src_v = r[7] if len(r) > 7 else ""
            metric = _T.rank_metric(what, sort, r)
            out.append({
                "rank": n, "sid": sid, "title": title, "idx": idx,
                "kind": b.get("k") or "", "label": b.get("l") or "",
                "ts": b.get("ts") or 0, "day": day_v,
                "est": est, "users": users, "product": est * users,
                "metric": metric, "share": round(metric / mx, 6),
                "src": src_v,
            })
        totals = {"blocks": total, "archived_tokens": agg["a"],
                  "carried_tokens": agg["b"], "carried": agg["c"],
                  "max_metric": mx}
    else:
        for n, r in enumerate(shown, off + 1):
            sid, title, c = r[0], r[1], r[2]
            day_v = r[3] if len(r) > 3 else ""
            cm = r[4] if len(r) > 4 else ""
            src_v = r[5] if len(r) > 5 else ""
            pin = c.get("pin") or 0
            pout = c.get("pout") or 0
            metric = _T.rank_metric(what, sort, r)
            out.append({
                "rank": n, "sid": sid, "title": title,
                "seq": c.get("seq"),
                "model": _T.display_model(c.get("model") or ""),
                "model_key": cm, "tool": c.get("tool") or "",
                "ts": c.get("ts") or 0, "day": day_v,
                "pin": pin, "pout": pout, "total": pin + pout,
                "turn": c.get("turn", 0),
                "metric": metric, "share": round(metric / mx, 6),
                "src": src_v,
            })
        totals = {"calls": total, "tokens": agg["a"], "pin": agg["b"],
                  "pout": agg["c"], "max_metric": mx}
    resp = paged(out, total, off, lim, "/api/rank", q)
    latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
    resp["meta"].update({
        "what": what, "sort": sort, "order": order,
        "k": kinds, "from": dfrom, "to": dto,
        "cx": bool(show_compact and what == "block"), "src": src,
        "zero_rows": zero_rows, "totals": totals, "units": RANK_UNITS[what],
        "ts_unit": "unix_ms", "date_tz": "server local time",
        "model_key": ("canon_model key" if what == "call" else ""),
        "indexed_at": round(_T.STORE._index_at, 3),
        "source_mtime_max": round(latest, 3),
        "data_as_of": _T.fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
        "refreshed": refresh,
    })
    return resp, 200
