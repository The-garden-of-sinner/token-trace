#!/usr/bin/env python3
"""ZCode（Z.ai / GLM）数据源，只读。

主源：~/.zcode/cli/db/db.sqlite
  session        会话元数据（title / directory / parent_id）
  model_usage    逐次模型调用（token / 模型 / 时间 / 状态），是 calls 的唯一来源
  message + part 消息与内容块（text / tool / reasoning / file），用于还原 ctx
  tool_usage     工具执行记录（按 session_id + tool_call_id 补充退出码与错误元数据）
补充源：~/.zcode/cli/rollout/model-io-*.jsonl
  请求级快照，只补 db 没有的 system prompt 与工具 schema；
  覆盖不全（本机 170/1287 ≈ 13%），**不参与逐调用统计**，避免重复计数。

设计约束：
- 只读（sqlite URI mode=ro），不写任何数据目录；
- 产出字段与 gen_trace.scan_file() / build() 对齐，接入时不用改下游；
- 零输入调用（status=error/cancelled）保留，但按内核口径不计入 rate/miss 分母。
"""
import glob
import json
import os
from pathlib import Path
import sqlite3
import time

try:
    from core.text import add_day_usage, _ms, est_tokens as _est, day_key
except ImportError:
    try:
        from ..core.text import add_day_usage, _ms, est_tokens as _est, day_key
    except ImportError:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from core.text import add_day_usage, _ms, est_tokens as _est, day_key

ZCODE_HOME = os.environ.get("ZCODE_HOME", os.path.expanduser("~/.zcode"))


def db_path(home=None):
    return os.path.join(home or ZCODE_HOME, "cli", "db", "db.sqlite")


def _ro_uri(p):
    """跨平台只读 SQLite URI（修复 Windows 盘符/反斜杠/空格路径下 mode=ro 打开失败）。"""
    return Path(p).resolve().as_uri() + "?mode=ro"


def connect(home=None):
    p = db_path(home)
    con = sqlite3.connect(_ro_uri(p), uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    return con


def _day(ms):
    return day_key(ms)


def _tool_name(tools):
    """一次调用可能并行发多个工具，压成 'Bash' 或 'Bash×2'。"""
    names = [t for t in (tools or "").split(",") if t]
    if not names:
        return ""
    first = names[0]
    return first if len(names) == 1 else "%s×%d" % (first, len(names))


def calls(con, sid=None):
    """逐次模型调用。tool 通过 assistant_message_id ↔ part.message_id 批量映射（消除相关子查询 N×M 扫描）。"""
    tools_by_msg = {}
    if sid:
        p_rows = con.execute(
            "select message_id, json_extract(data,'$.tool') from part "
            "where session_id = ? and json_extract(data,'$.type') = 'tool' "
            "order by rowid", (sid,))
    else:
        p_rows = con.execute(
            "select message_id, json_extract(data,'$.tool') from part "
            "where json_extract(data,'$.type') = 'tool' order by rowid")
    for mid, tname in p_rows:
        if tname:
            tools_by_msg.setdefault(mid, []).append(str(tname))
    sql = ("select * from model_usage %s order by started_at, attempt_index"
           % ("where session_id = ?" if sid else ""))
    out = []
    for r in con.execute(sql, (sid,) if sid else ()):
        tlist = tools_by_msg.get(r["assistant_message_id"])
        out.append({
            "seq": len(out) + 1,
            "ts": _ms(r["started_at"]),
            "model": r["model_id"] or "?",
            "tool": _tool_name(",".join(tlist) if tlist else ""),
            "pin": r["input_tokens"] or 0,
            "pout": r["output_tokens"] or 0,
            "hit": r["cache_read_input_tokens"] or 0,
            "ctxN": 0, "vf": 0, "out": [],
            "credit": 0,
            "turn": r["turn_id"] or 0,
            # 以下为 ZCode 独有、供前端按需展示，不参与内核计算
            "src": "zcode",
            "message_id": r["assistant_message_id"], "status": r["status"],
            "trace": r["trace_id"] or "",
            "ttft": r["time_to_first_token_ms"] or 0,
            "dur": r["duration_ms"] or 0,
            "n_tool": r["tool_call_count"] or 0,
        })
    return out


def blocks(con, sid, tokens=True, lean=False, bloom=None):
    """按 message.sequence / part.sequence 还原 ctx 块。
    text 按角色分 user/assistant（<task-notification> 归为 injected）；
    tool 拆成 tool_call + tool_result，并从 tool_usage 补齐退出码、状态与错误码；
    reasoning 不入 ctx（与 WorkBuddy 口径一致：多数实现不回传思考内容）。"""
    tool_meta = {}
    try:
        for r_tu in con.execute(
            "select tool_call_id, status, exit_code, error_code, error_message, cancelled_by_user "
            "from tool_usage where session_id = ?", (sid,)):
            tcid = r_tu["tool_call_id"]
            if tcid:
                tool_meta[tcid] = r_tu
    except sqlite3.OperationalError:
        pass
    rows = con.execute("""
      select p.id, p.message_id, p.time_created, p.sequence as pseq, p.data as pdata,
             m.data as mdata, m.sequence as mseq, m.time_created as mts
      from part p join message m on m.id = p.message_id
      where p.session_id = ?
      order by m.sequence, p.sequence, p.rowid
    """, (sid,))
    ctx, msg_role = [], {}
    last_ts = 0
    for r in rows:
        try:
            p = json.loads(r["pdata"])
        except Exception:
            continue
        if r["message_id"] not in msg_role:
            try:
                msg_role[r["message_id"]] = json.loads(r["mdata"]).get("role") or ""
            except Exception:
                msg_role[r["message_id"]] = ""
        role = msg_role[r["message_id"]]
        t = p.get("type")
        raw_ts = _ms(r["time_created"]) or _ms(r["mts"])
        if raw_ts > 0:
            ts = raw_ts
            last_ts = raw_ts
        else:
            ts = last_ts
        if t == "text":
            txt = p.get("text") or ""
            if txt:
                if bloom is not None:
                    bloom.add(txt)
                is_inj = role == "user" and txt.lstrip().startswith("<task-notification")
                ctx.append({"k": "injected" if is_inj else ("user" if role == "user" else "assistant"),
                            "mid": r["message_id"],
                            "l": "系统提示" if is_inj else ("用户输入" if role == "user" else "助手回复"),
                            "n": len(txt), "t": "" if lean else txt, "c": "", "ts": ts,
                            "e": _est(txt) if tokens else 0, "src": "zcode"})
                if role not in ("user", "assistant"):
                    ctx[-1]["_wait_unsafe"] = True
        elif t == "tool":
            name = p.get("tool") or ""
            st = p.get("state")
            if not isinstance(st, dict):
                st = {}
            call_id = p.get("callID") or p.get("callId")
            tu = tool_meta.get(call_id) if call_id else None
            tu_ec = tu["exit_code"] if (tu is not None and type(tu["exit_code"]) is int) else None
            tu_st = tu["status"] if tu is not None else None
            tu_cancelled = bool(tu["cancelled_by_user"]) if tu is not None else False
            tu_err_code = tu["error_code"] if tu is not None else None
            tu_err_msg = tu["error_message"] if tu is not None else None
            inp = st.get("input")
            if not isinstance(inp, dict):
                inp = {} if inp is None else {"value": inp}
            args = json.dumps(inp, ensure_ascii=False, separators=(",", ":"))
            if bloom is not None:
                bloom.add(args)
            cmd = inp.get("command") or inp.get("file_path") or ""
            cmd_s = cmd if isinstance(cmd, str) else str(cmd)
            ctx.append({"k": "tool_call", "tool": name, "cid": r["id"], "mid": r["message_id"], "l": "工具参数 · %s" % name, "n": len(args),
                        "t": "" if lean else args, "c": cmd_s[:120] if lean else cmd_s, "ts": ts,
                        "e": _est(args) if tokens else 0,
                        "src": "zcode"})
            if (st.get("status") not in (None, "completed", "success", "ok")
                    or tu_st not in (None, "completed", "success", "ok")):
                ctx[-1]["_wait_unsafe"] = True
            raw_status = st.get("status")
            fail_states = ("error", "failed", "cancelled", "canceled")
            failed_status = raw_status in fail_states or tu_st in fail_states or tu_cancelled
            out = st.get("output")
            if not out and st.get("error"):
                out = st.get("error")
            if not out and tu_err_msg:
                out = tu_err_msg
            if out or failed_status or (tu_ec is not None and tu_ec != 0):
                out_s = "" if out is None else (out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))
                if bloom is not None and out_s:
                    bloom.add(out_s)
                from core.events import exit_code
                ec = tu_ec if tu_ec is not None else exit_code(st)
                rblk = {"k": "tool_result", "tool": name, "cid": r["id"], "exit_code": ec,
                        "l": "工具返回 · %s" % name,
                        "n": len(out_s), "t": "" if lean else out_s, "c": cmd_s[:120] if lean else cmd_s, "ts": ts,
                        "e": _est(out_s) if tokens else 0, "src": "zcode"}
                if lean and cmd_s:
                    from core.events import is_shell
                    if is_shell(rblk["l"]):
                        from gen_trace import prog_of
                        _p = prog_of(cmd_s)
                        if _p:
                            rblk["p"] = _p
                if failed_status:
                    rblk["tool_status"] = (raw_status if raw_status in fail_states
                                           else "canceled" if tu_cancelled else tu_st)
                if tu_err_code:
                    rblk["tool_error_code"] = str(tu_err_code)
                ctx.append(rblk)
        elif t == "file":
            fn = p.get("filename") or p.get("mime") or "附件"
            if bloom is not None:
                bloom.add(fn)
            ctx.append({"k": "injected", "l": "附件 · %s" % fn, "n": len(fn), "t": "" if lean else fn,
                        "c": "", "ts": ts, "e": _est(fn) if tokens else 0, "src": "zcode"})
    return ctx


def system_prompts(modelio_files, limit=None):
    """从 model-io 补 system prompt（db 的 message 表没有 system 角色）。
    按文本 hash 去重，返回 [{chars, text, requests}]。limit 限制扫描行数。"""
    import hashlib
    seen, out = {}, []
    for fp in modelio_files:
        with open(fp, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if limit and i >= limit:
                    break
                try:
                    body = (json.loads(line).get("request") or {}).get("body") or {}
                except Exception:
                    continue
                txt = "\n".join(s.get("text", "") for s in (body.get("system") or [])
                                if isinstance(s, dict))
                if not txt:
                    continue
                h = hashlib.sha1(txt.encode("utf-8", "replace")).hexdigest()
                if h in seen:
                    seen[h]["requests"] += 1
                    continue
                rec = {"chars": len(txt), "text": txt, "requests": 1,
                       "tools": len(body.get("tools") or []),
                       "tools_chars": len(json.dumps(body.get("tools") or [],
                                                     ensure_ascii=False))}
                seen[h] = rec
                out.append(rec)
    return out


def modelio_files(home=None):
    return sorted(glob.glob(os.path.join(home or ZCODE_HOME, "cli", "rollout",
                                         "model-io-*.jsonl")))


def build(con, sid, tokens=True, lean=False, bloom=None):
    """伪路径 zcode://<sid> → (ctx, calls, meta, turns)。

    ctxN（本次请求带上的块数）按时间戳推进：model_usage 没有块序列号；
    part.sequence 与 message.sequence 已在 blocks() 中用于保证同毫秒块序。
    用 <= 而不是 <，才能把「工具刚跑完、同一毫秒发起下一次调用」的那条结果算进去。
    """
    ctx = blocks(con, sid, tokens=tokens, lean=lean, bloom=bloom)
    cs = calls(con, sid)
    j = 0
    for c in cs:
        ts = c["ts"]
        while j < len(ctx):
            bts = ctx[j]["ts"] or 0
            if bts > 0:
                if bts > ts:
                    break
            elif ts <= 0:
                break
            j += 1
        c["ctxN"] = j
    # 仅当消息能唯一对应到一条 usage 时才关联，保留无 usage 的助手正文。
    by_message = {}
    for c in cs:
        mid = c.pop("message_id", None)
        if mid:
            by_message[mid] = c if mid not in by_message else None
    blocked = []
    for idx, b in enumerate(ctx):
        mid = b.pop("mid", None)
        c = by_message.get(mid)
        if b.pop("_wait_unsafe", False) or (b["k"] == "assistant" and mid in by_message
                                           and (not c or c.get("status") != "ok" or c.get("n_tool"))):
            blocked.append(idx)
        if c:
            b["seq"] = c["seq"]
            if b["k"] == "assistant" and not lean:
                c["out"].append({"kind": "assistant", "label": "回答", "text": b["t"], "idx": idx})
    row = con.execute("select title from session where id = ?", (sid,)).fetchone()
    title = (row["title"] if row else "") or sid[:8]
    meta = {"aiTitle": title, "_compactions": [], "_skipped_lines": 0}
    if blocked:
        meta["_wait_blocked"] = blocked
    return ctx, cs, meta, sorted({c["turn"] for c in cs if c["turn"]})


_SCAN_CACHE = {}  # (db_file, sid) -> (cache_sig, summary_dict)


def _db_cache_key(con):
    try:
        for _seq, name, path in con.execute("PRAGMA database_list"):
            if name == "main" and path:
                return os.path.realpath(path)
    except sqlite3.Error:
        pass
    return ""


def scan(con, home=None):
    """与 gen_trace.scan_file() 同构的会话摘要列表（冷启动单遍扫描 + 热刷新会话级增量缓存）。"""
    db_key = _db_cache_key(con)
    has_warm = bool(db_key and any(k[0] == db_key for k in _SCAN_CACHE))
    usage_ver = {}
    if has_warm:
        for sid, cnt, max_rid, max_st in con.execute(
                "select session_id, count(*), coalesce(max(rowid), 0), "
                "coalesce(max(started_at), 0) from model_usage group by session_id"):
            usage_ver[sid] = (cnt, max_rid, max_st)
    part_ver = {}
    try:
        for sid, cnt, max_rid, max_upd in con.execute(
                "select session_id, count(*), coalesce(max(rowid), 0), "
                "coalesce(max(time_updated), 0) from part group by session_id"):
            part_ver[sid] = (cnt, max_rid, max_upd)
    except sqlite3.OperationalError:
        try:
            for sid, cnt, max_rid in con.execute(
                    "select session_id, count(*), coalesce(max(rowid), 0) from part group by session_id"):
                part_ver[sid] = (cnt, max_rid)
        except sqlite3.Error:
            part_ver = None
    except sqlite3.Error:
        part_ver = None
    try:
        fallback_mtime = os.path.getmtime(db_path(home))
    except OSError:
        fallback_mtime = 0
    sess_rows = list(con.execute(
        "select * from session where time_deleted is null order by time_created"))
    out = [None] * len(sess_rows)
    dirty_slots = []
    dirty_sids = []
    live_sids = set()
    for idx_s, s in enumerate(sess_rows):
        sid = s["id"]
        live_sids.add(sid)
        pv = part_ver.get(sid, (0, 0)) if part_ver is not None else None
        if has_warm:
            uv = usage_ver.get(sid)
            csig = (s["title"], s["parent_id"], s["directory"], uv, pv,
                    0 if uv else fallback_mtime)
            hit = _SCAN_CACHE.get((db_key, sid))
            if hit is not None and hit[0] == csig:
                out[idx_s] = dict(hit[1])
                continue
        else:
            csig = None
        dirty_slots.append((idx_s, s, pv, csig))
        dirty_sids.append(sid)

    if db_key:
        for k in [k for k in _SCAN_CACHE if k[0] == db_key and k[1] not in live_sids]:
            _SCAN_CACHE.pop(k, None)

    by_sid = {}
    if dirty_sids:
        def _consume_usage(rows_iter, track_ver=False):
            for row in rows_iter:
                if track_ver:
                    sid, rid, started_at, model_id, pin_v, pout_v, hit_v, turn_id = row
                    prev = usage_ver.get(sid)
                    st_raw = started_at or 0
                    rid_v = rid or 0
                    if prev is None:
                        usage_ver[sid] = [1, rid_v, st_raw]
                    else:
                        prev[0] += 1
                        if rid_v > prev[1]:
                            prev[1] = rid_v
                        if st_raw > prev[2]:
                            prev[2] = st_raw
                else:
                    sid, started_at, model_id, pin_v, pout_v, hit_v, turn_id = row
                by_sid.setdefault(sid, []).append((
                    _ms(started_at), model_id or "?", pin_v or 0, pout_v or 0, hit_v or 0, turn_id or 0
                ))

        if len(dirty_sids) == len(sess_rows):
            if has_warm:
                _consume_usage(con.execute(
                    "select session_id, started_at, model_id, input_tokens, output_tokens, "
                    "cache_read_input_tokens, turn_id from model_usage "
                    "order by session_id, started_at, attempt_index"))
            else:
                _consume_usage(con.execute(
                    "select session_id, rowid, started_at, model_id, input_tokens, output_tokens, "
                    "cache_read_input_tokens, turn_id from model_usage "
                    "order by session_id, started_at, attempt_index"), track_ver=True)
        else:
            for off in range(0, len(dirty_sids), 400):
                chunk = dirty_sids[off:off + 400]
                ph = ",".join("?" * len(chunk))
                _consume_usage(con.execute(
                    "select session_id, started_at, model_id, input_tokens, output_tokens, "
                    "cache_read_input_tokens, turn_id from model_usage "
                    "where session_id in (%s) order by session_id, started_at, attempt_index" % ph,
                    chunk))

    for idx_s, s, pv, csig in dirty_slots:
        sid = s["id"]
        if csig is None and db_key:
            uv_raw = usage_ver.get(sid)
            uv = tuple(uv_raw) if isinstance(uv_raw, list) else uv_raw
            csig = (s["title"], s["parent_id"], s["directory"], uv, pv,
                    0 if uv else fallback_mtime)
        cs = by_sid.get(sid) or ()
        pin = hit = pout = billed_cnt = max_ts = 0
        models, days, day_models, daily, turns = {}, {}, {}, {}, set()
        for ts, m, c_pin, c_pout, c_hit, turn in cs:
            if ts > max_ts:
                max_ts = ts
            if not c_pin:
                continue          # days 与 calls/pin 同口径：零输入调用不落桶
            billed_cnt += 1
            pin += c_pin
            hit += c_hit
            pout += c_pout
            if m:
                models[m] = models.get(m, 0) + c_pin
            add_day_usage(days, day_models, daily, _day(ts), m, c_pin, c_hit, c_pout)
            if turn:
                turns.add(turn)
        rec = {
            "path": "zcode://" + sid, "id": "zcode-" + sid, "ai": s["title"] or "",
            "turns": len(turns), "calls": billed_cnt,
            "credit": 0, "pin": pin, "pout": pout, "hit": hit,
            "miss": pin - hit, "rate": (hit / pin) if pin else 0,
            "models": models, "votes": {k: {k: v} for k, v in models.items()},
            "days": days, "day_models": day_models, "_day_usage": daily, "agent": "zcode",
            "is_sub": 1 if s["parent_id"] else 0, "root": s["parent_id"] or "",
            "first_ts": cs[0][0] if cs else 0,
            "agent_calls": [], "agent_reqs": [sid] if sid else [], "skipped": 0, "meta_ok": True,
            "ws": s["directory"] or "", "src": "zcode",
            "raw_calls": len(cs),  # 含零输入调用，便于核对索引/会话页差异
            "mtime": (max_ts / 1000.0) if max_ts else fallback_mtime,
        }
        if part_ver is not None:
            rec["_ver"] = pv
        if db_key:
            _SCAN_CACHE[(db_key, sid)] = (csig, rec)
            out[idx_s] = dict(rec)
        else:
            out[idx_s] = rec
    return out


if __name__ == "__main__":
    con = connect()
    ss = scan(con)
    print(f"会话 {len(ss)}  调用 {sum(s['calls'] for s in ss)}  "
          f"pin {sum(s['pin'] for s in ss):,}  hit {sum(s['hit'] for s in ss):,}  "
          f"pout {sum(s['pout'] for s in ss):,}")
    for s in ss[:4]:
        print(f"  {s['id'][:26]:26s} calls={s['calls']:4d}/{s['raw_calls']:4d} "
              f"pin={s['pin']:>11,d} model={list(s['models'])[:2]} {s['ai'][:24]}")
    first = ss[0]["id"].split("-", 1)[1]
    ctx = blocks(con, first)
    kinds = {}
    for b in ctx:
        kinds[b["k"]] = kinds.get(b["k"], 0) + 1
    print(f"\n块类型 {kinds}  总字数 {sum(b['n'] for b in ctx):,}")
    for b in ctx[:3]:
        print(f"  [{b['k']}] {b['l'][:24]} {b['n']} 字 {b['t'][:60]!r}")
    sp = system_prompts(modelio_files(), limit=20)
    print(f"\nmodel-io system prompt 去重后 {len(sp)} 种，"
          f"平均 {sum(x['chars'] for x in sp) // max(1, len(sp)):,} 字，"
          f"工具 {[x['tools'] for x in sp]}")
