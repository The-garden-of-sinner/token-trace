#!/usr/bin/env python3
"""OpenCode 数据源，只读。

主源（V2，OpenCode 2.0+）：$XDG_DATA_HOME/opencode/opencode.db（默认 ~/.local/share/opencode/opencode.db）
  session_v2       会话元数据（title / directory / parent_id / model / idle_outcome）
  session_message  按 seq 排序的消息流（user / assistant / compaction / synthetic / idle）
  session_part     消息内容块（text / reasoning / tool），旧版 V2 回退读取 session_message.data.content
  project          工作区 worktree 回退表

兼容回退（V1，OpenCode 1.2–1.19）：session / message / part 表。

安全与统计口径：
- 严格只读（sqlite URI mode=ro），绝不查询 account / credential / env_secret 等敏感表；
- `pin = input + cache.read + cache.write`，`hit = cache.read`，`pout = output`（不含 reasoning，与 DSH 一致）；
- 逐调用取自 assistant / compaction 消息；`session_v2` 汇总还包含标题生成等隐藏调用，不凭空捏造伪调用；
- `compaction` 摘要块推进可见起点 `vf` 并记录 `_compactions`（覆盖口径 `visible_range`）；
- `idle` 消息记录原生轮次终态（`succeeded` / `failed` / `interrupted`），供交接与 `tt wait` 使用。
"""
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

try:
    from core.events import exit_code, is_shell
    from core.text import add_day_usage, _ms, est_tokens as _est, day_key
except ImportError:
    try:
        from ..core.events import exit_code, is_shell
        from ..core.text import add_day_usage, _ms, est_tokens as _est, day_key
    except ImportError:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from core.events import exit_code, is_shell
        from core.text import add_day_usage, _ms, est_tokens as _est, day_key


def _default_home():
    env = (os.environ.get("OPENCODE_HOME") or "").strip()
    if env:
        return os.path.expanduser(env)
    if sys.platform == "win32":
        for key in ("LOCALAPPDATA", "APPDATA"):
            base = (os.environ.get(key) or "").strip()
            if base:
                cand = os.path.join(base, "opencode")
                if os.path.isdir(cand):
                    return cand
        base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or "").strip()
        if base:
            return os.path.join(base, "opencode")
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return os.path.join(os.path.expanduser(xdg), "opencode")
    return os.path.expanduser("~/.local/share/opencode")


_INITIAL_HOME = _default_home()
OPENCODE_HOME = _INITIAL_HOME

_WHITELIST_TABLES = ("session_v2", "session_message", "session_part", "project",
                     "session", "message", "part")
_FAIL_STATES = frozenset(("error", "failed", "cancelled", "canceled"))
_IDLE_KINDS = {"succeeded": "completed", "completed": "completed",
               "failed": "failed", "error": "failed",
               "interrupted": "aborted", "cancelled": "aborted", "canceled": "aborted"}


def db_path(home=None):
    base = home if home is not None else OPENCODE_HOME
    if base.lower().endswith(".db"):
        return base
    db_name = (os.environ.get("OPENCODE_DB") or "").strip() or "opencode.db"
    if os.path.isabs(db_name):
        if home is None and OPENCODE_HOME == _INITIAL_HOME:
            return db_name
        db_name = os.path.basename(db_name)
    return os.path.join(base, db_name)


def _ro_uri(p):
    return Path(p).resolve().as_uri() + "?mode=ro"


def connect(home=None):
    p = db_path(home)
    con = sqlite3.connect(_ro_uri(p), uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    return con


def _tables(con):
    qmarks = ",".join("?" * len(_WHITELIST_TABLES))
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (" + qmarks + ")",
        _WHITELIST_TABLES,
    ).fetchall()
    return {r[0] for r in rows}


def _loads(raw):
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _model_id(raw, fallback=""):
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{"):
            raw = _loads(s)
        elif s:
            return s
    if isinstance(raw, dict):
        for key in ("id", "modelID", "modelId", "model", "name"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return fallback or "?"


def _tokens(obj):
    """提取 (pin, hit, pout, reasoning)。input 为未命中输入，与 DSH 同口径。"""
    tk = obj.get("tokens") if isinstance(obj, dict) else None
    if not isinstance(tk, dict):
        return 0, 0, 0, 0
    inp = tk.get("input") or 0
    out = tk.get("output") or 0
    reas = tk.get("reasoning") or 0
    cache = tk.get("cache")
    if isinstance(cache, dict):
        cr = cache.get("read") or 0
        cw = cache.get("write") or 0
    else:
        cr = tk.get("cache_read") or tk.get("cacheRead") or 0
        cw = tk.get("cache_write") or tk.get("cacheWrite") or 0
    try:
        inp, cr, cw, out, reas = int(inp), int(cr), int(cw), int(out), int(reas)
    except (TypeError, ValueError):
        return 0, 0, 0, 0
    pin = max(0, inp) + max(0, cr) + max(0, cw)
    return pin, max(0, cr), max(0, out), max(0, reas)


def _tool_name(names):
    clean = [t for t in names if t]
    if not clean:
        return ""
    return clean[0] if len(clean) == 1 else "%s×%d" % (clean[0], len(clean))


def _tool_cmd(inp):
    if not isinstance(inp, dict):
        return ""
    for key in ("command", "cmd", "path", "file_path", "filePath", "pattern"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    code = inp.get("code")
    if isinstance(code, str) and code.strip():
        for line in code.splitlines():
            line = line.strip()
            if line:
                return line[:160]
    return ""


def _tool_result_text(st, md):
    content = st.get("content")
    if isinstance(content, str):
        if content:
            return content
    elif isinstance(content, list):
        chunks = []
        for item in content:
            if isinstance(item, str):
                if item:
                    chunks.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt:
                    chunks.append(txt)
                elif item.get("type") == "image":
                    chunks.append("[图片]")
        if chunks:
            return "\n".join(chunks)
    for val in (st.get("output"), st.get("error"), md.get("error") if isinstance(md.get("error"), str) else None):
        if val:
            return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    return ""


def _append_tool(ctx, name, cid, st, ts, seq, *, tokens, lean, bloom, blocked):
    if not isinstance(st, dict):
        st = {}
    md = st.get("metadata")
    if not isinstance(md, dict):
        md = {}
    inp = st.get("input")
    if not isinstance(inp, dict):
        inp = {} if inp is None else {"value": inp}
    args = json.dumps(inp, ensure_ascii=False, separators=(",", ":"))
    if bloom is not None and args:
        bloom.add(args)
    cmd_s = _tool_cmd(inp)
    tc_idx = len(ctx)
    tc = {
        "k": "tool_call", "tool": name, "cid": cid,
        "l": "工具参数 · %s" % (name or "tool"),
        "n": len(args), "t": "" if lean else args,
        "c": cmd_s[:120] if lean else cmd_s,
        "ts": ts, "e": _est(args) if tokens else 0, "src": "opencode",
    }
    if seq:
        tc["seq"] = seq
    ctx.append(tc)

    raw_status = st.get("status")
    md_err = md.get("error")
    is_err = (raw_status in _FAIL_STATES) or bool(md_err)
    if raw_status not in (None, "completed", "success", "ok") or is_err:
        blocked.append(tc_idx)

    ec = md.get("exit") if type(md.get("exit")) is int else exit_code(st)
    out_s = _tool_result_text(st, md)
    if out_s or is_err or ec is not None or raw_status == "completed":
        if bloom is not None and out_s:
            bloom.add(out_s)
        rblk = {
            "k": "tool_result", "tool": name, "cid": cid, "exit_code": ec,
            "l": "工具返回 · %s" % (name or "tool"),
            "n": len(out_s), "t": "" if lean else out_s,
            "c": cmd_s[:120] if lean else cmd_s,
            "ts": ts, "e": _est(out_s) if tokens else 0, "src": "opencode",
        }
        if lean and cmd_s and is_shell(rblk["l"]):
            from gen_trace import prog_of
            prog = prog_of(cmd_s)
            if prog:
                rblk["p"] = prog
        if is_err:
            rblk["tool_status"] = raw_status if raw_status in _FAIL_STATES else "error"
        elif ec is None and raw_status == "completed" and not is_shell(name):
            rblk["tool_ok"] = True
        ctx.append(rblk)


def _parts_for_message(part_rows, msg_data):
    """优先使用 session_part 行，缺失时回退到 session_message.data.content。"""
    if part_rows:
        out = []
        for r in part_rows:
            pd = _loads(r["data"])
            out.append((r["type"] or pd.get("type") or "", r["call_id"] or "", _ms(r["time_created"]), pd))
        return out
    content = msg_data.get("content")
    if isinstance(content, list):
        out = []
        for item in content:
            if isinstance(item, dict):
                out.append((item.get("type") or "", item.get("callID") or item.get("id") or "", 0, item))
        return out
    return []


def _build_v2(con, sid, tables, *, tokens=True, lean=False, bloom=None):
    srow = con.execute(
        "SELECT id, project_id, parent_id, title, directory, model, time_created "
        "FROM session_v2 WHERE id = ?", (sid,),
    ).fetchone()
    if srow is None:
        raise KeyError(sid)
    default_model = _model_id(srow["model"], "?")
    parts_by_msg = {}
    if "session_part" in tables:
        for pr in con.execute(
            "SELECT message_id, ordinal, type, call_id, time_created, data "
            "FROM session_part WHERE session_id = ? ORDER BY message_id, ordinal, rowid",
            (sid,),
        ):
            parts_by_msg.setdefault(pr["message_id"], []).append(pr)

    ctx, cs, compactions, turn_events, blocked = [], [], [], [], []
    current_vf = prev_call_vf = 0
    turn_num = 0
    active_turn = None
    last_reply_idx = None
    last_ts = _ms(srow["time_created"])

    for mr in con.execute(
        "SELECT id, type, seq, time_created, data FROM session_message "
        "WHERE session_id = ? ORDER BY seq, rowid", (sid,),
    ):
        mid = mr["id"] or ""
        mtype = (mr["type"] or "").strip()
        mdata = _loads(mr["data"])
        tinfo = mdata.get("time") if isinstance(mdata.get("time"), dict) else {}
        raw_ts = _ms(tinfo.get("created")) or _ms(mr["time_created"])
        if raw_ts > 0:
            ts = raw_ts
            last_ts = raw_ts
        else:
            ts = last_ts

        if mtype == "user":
            txt = mdata.get("text")
            if not isinstance(txt, str) or not txt:
                p_texts = [pd.get("text") or "" for pt, _, _, pd in _parts_for_message(parts_by_msg.get(mid), mdata)
                           if pt == "text" and isinstance(pd.get("text"), str) and pd.get("text")]
                txt = "\n".join(p_texts)
            user_idx = len(ctx)
            if txt:
                if bloom is not None:
                    bloom.add(txt)
                ctx.append({
                    "k": "user", "l": "用户输入", "n": len(txt),
                    "t": "" if lean else txt, "c": "", "ts": ts,
                    "e": _est(txt) if tokens else 0, "src": "opencode",
                })
            for fitem in (mdata.get("files") or ()):
                if isinstance(fitem, dict):
                    fn = fitem.get("filename") or fitem.get("path") or fitem.get("mime") or "附件"
                elif isinstance(fitem, str) and fitem:
                    fn = fitem
                else:
                    continue
                if bloom is not None:
                    bloom.add(fn)
                ctx.append({
                    "k": "injected", "l": "附件 · %s" % fn, "n": len(fn),
                    "t": "" if lean else fn, "c": "", "ts": ts,
                    "e": _est(fn) if tokens else 0, "src": "opencode",
                })
            turn_num += 1
            if txt:
                raw_tid = re.sub(r"[^a-zA-Z0-9_.:-]", "_", mid or str(mr["seq"] or user_idx))[:120]
                tid = "oc-%d-%s" % (turn_num, raw_tid or str(user_idx))
                active_turn = {"kind": "start", "turn_id": tid, "basis": "user_message",
                               "at": user_idx, "ts": ts}
                turn_events.append(active_turn)
                last_reply_idx = None

        elif mtype in ("synthetic", "system", "skill", "shell"):
            txt = mdata.get("text") or mdata.get("description") or ""
            if not isinstance(txt, str):
                txt = json.dumps(txt, ensure_ascii=False)
            if txt:
                if bloom is not None:
                    bloom.add(txt)
                md = mdata.get("metadata") if isinstance(mdata.get("metadata"), dict) else {}
                src_tag = md.get("source") if isinstance(md.get("source"), str) else ""
                label = "系统提示 · %s" % src_tag if src_tag else "系统提示"
                ctx.append({
                    "k": "injected", "origin": "injected", "l": label, "n": len(txt),
                    "t": "" if lean else txt, "c": "", "ts": ts,
                    "e": _est(txt) if tokens else 0, "src": "opencode",
                })

        elif mtype == "compaction":
            pin, hit, pout, reas = _tokens(mdata)
            if pin or pout or reas:
                cs.append({
                    "seq": len(cs) + 1, "ts": ts,
                    "model": _model_id(mdata.get("model"), default_model),
                    "tool": "压缩摘要", "pin": pin, "pout": pout, "hit": hit,
                    "ctxN": len(ctx), "vf": current_vf, "compact": current_vf > prev_call_vf,
                    "out": [], "credit": 0, "turn": turn_num or 1,
                    "src": "opencode", "reasoning_tokens": reas,
                })
                prev_call_vf = current_vf
            summary = mdata.get("summary")
            if isinstance(summary, str) and summary:
                if bloom is not None:
                    bloom.add(summary)
                at = len(ctx)
                ctx.append({
                    "k": "user", "origin": "compact", "l": "压缩摘要",
                    "n": len(summary), "t": "" if lean else summary,
                    "c": "", "ts": ts, "e": _est(summary) if tokens else 0,
                    "src": "opencode",
                })
                current_vf = at
                compactions.append({
                    "at": at, "kind": str(mdata.get("reason") or "compaction"),
                    "ts": ts, "chars": len(summary),
                    "is_summary": True, "before_seq": len(cs),
                })

        elif mtype == "assistant":
            pin, hit, pout, reas = _tokens(mdata)
            ctx_n = len(ctx)
            seq = len(cs) + 1
            parts = _parts_for_message(parts_by_msg.get(mid), mdata)
            outs, tool_names = [], []
            for ptype, cid, pts, pd in parts:
                eff_ts = pts if pts > 0 else ts
                if ptype == "reasoning":
                    rtxt = pd.get("text")
                    if isinstance(rtxt, str) and rtxt:
                        if bloom is not None:
                            bloom.add(rtxt)
                        if not lean:
                            outs.append({"kind": "thinking", "label": "思考摘要", "text": rtxt})
                elif ptype == "text":
                    txt = pd.get("text")
                    if isinstance(txt, str) and txt:
                        if bloom is not None:
                            bloom.add(txt)
                        idx = len(ctx)
                        ctx.append({
                            "k": "assistant", "l": "助手回复", "seq": seq,
                            "n": len(txt), "t": "" if lean else txt, "c": "",
                            "ts": eff_ts, "e": _est(txt) if tokens else 0, "src": "opencode",
                        })
                        last_reply_idx = idx
                        if not lean:
                            outs.append({"kind": "assistant", "label": "回答", "text": txt, "idx": idx})
                elif ptype == "tool":
                    tname = pd.get("name") or pd.get("tool") or ""
                    if isinstance(tname, str) and tname:
                        tool_names.append(tname)
                    _append_tool(ctx, str(tname or ""), cid or str(pd.get("id") or pd.get("callID") or ""),
                                 pd.get("state"), eff_ts, seq,
                                 tokens=tokens, lean=lean, bloom=bloom, blocked=blocked)
                elif ptype == "file":
                    fn = pd.get("filename") or pd.get("mime") or "附件"
                    if bloom is not None:
                        bloom.add(fn)
                    ctx.append({
                        "k": "injected", "l": "附件 · %s" % fn, "n": len(fn),
                        "t": "" if lean else fn, "c": "", "ts": eff_ts,
                        "e": _est(fn) if tokens else 0, "src": "opencode",
                    })
            finish = str(mdata.get("finish") or "")
            if finish in ("error", "cancelled", "canceled") and last_reply_idx is not None:
                blocked.append(last_reply_idx)
            call_rec = {
                "seq": seq, "ts": ts,
                "model": _model_id(mdata.get("model"), default_model),
                "tool": _tool_name(tool_names),
                "pin": pin, "pout": pout, "hit": hit,
                "ctxN": ctx_n, "vf": current_vf, "compact": current_vf > prev_call_vf,
                "out": outs, "credit": 0, "turn": turn_num or 1,
                "src": "opencode", "reasoning_tokens": reas,
            }
            if len(tool_names) > 1:
                call_rec["tools"] = tool_names
            cs.append(call_rec)
            prev_call_vf = current_vf

        elif mtype == "idle":
            outcome = str(mdata.get("outcome") or "")
            if active_turn is not None:
                kind = _IDLE_KINDS.get(outcome, "unknown")
                end_ev = {
                    "kind": kind, "turn_id": active_turn["turn_id"],
                    "basis": "idle_" + (outcome or "unknown"),
                    "at": len(ctx), "ts": ts,
                }
                if kind == "completed" and last_reply_idx is not None:
                    end_ev["reply_idx"] = last_reply_idx
                turn_events.append(end_ev)
                active_turn = None
                last_reply_idx = None

    title = (srow["title"] or "").strip() or sid[:8]
    meta = {"aiTitle": title, "_compactions": compactions, "_skipped_lines": 0}
    if turn_events:
        meta["_turn_events"] = turn_events
    if blocked:
        meta["_wait_blocked"] = blocked
    return ctx, cs, meta, sorted({c["turn"] for c in cs if c["turn"]})


_SCAN_V2_CACHE = {}  # (db_file, sid) -> (cache_sig, summary_dict)
_SCAN_V1_CACHE = {}  # (db_file, sid) -> (cache_sig, summary_dict)


def _db_cache_key(con):
    try:
        for _seq, name, path in con.execute("PRAGMA database_list"):
            if name == "main" and path:
                return os.path.realpath(path)
    except sqlite3.Error:
        pass
    return ""


def _scan_v2(con, tables, home=None):
    projects = {}
    if "project" in tables:
        try:
            for pid, wt in con.execute("SELECT id, worktree FROM project"):
                if pid and wt:
                    projects[pid] = wt
        except sqlite3.Error:
            pass

    msg_ver = {}
    msg_bytes = {}
    user_counts = {}
    for sid, cnt, max_rid, max_up, blen, ucnt in con.execute(
        "SELECT session_id, count(*), coalesce(max(rowid), 0), "
        "coalesce(max(time_updated), 0), coalesce(sum(length(data)), 0), "
        "sum(case when type = 'user' then 1 else 0 end) "
        "FROM session_message GROUP BY session_id"
    ):
        msg_ver[sid] = (cnt, max_rid or 0, max_up or 0)
        msg_bytes[sid] = blen or 0
        user_counts[sid] = ucnt or 0

    part_ver = {}
    part_bytes = {}
    if "session_part" in tables:
        try:
            for sid, cnt, max_rid, max_up, blen in con.execute(
                "SELECT session_id, count(*), coalesce(max(rowid), 0), "
                "coalesce(max(time_updated), 0), coalesce(sum(length(data)), 0) "
                "FROM session_part GROUP BY session_id"
            ):
                part_ver[sid] = (cnt, max_rid, max_up)
                part_bytes[sid] = blen or 0
        except sqlite3.Error:
            pass

    try:
        fallback_mtime = os.path.getmtime(db_path(home))
    except OSError:
        fallback_mtime = 0

    db_key = _db_cache_key(con)
    sess_rows = [
        s for s in con.execute(
            "SELECT id, project_id, parent_id, directory, title, agent, model, "
            "time_created, time_updated FROM session_v2 ORDER BY time_created"
        )
        if s["id"]
    ]
    out = [None] * len(sess_rows)
    dirty_slots = []
    dirty_sids = []
    live_sids = set()
    for idx_s, s in enumerate(sess_rows):
        sid = s["id"]
        live_sids.add(sid)
        ws = s["directory"] or projects.get(s["project_id"]) or ""
        mv = msg_ver.get(sid) or (0, 0, 0)
        pv = part_ver.get(sid) or (0, 0, 0)
        sb = msg_bytes.get(sid, 0) + part_bytes.get(sid, 0)
        csig = (s["parent_id"], ws, s["title"], s["agent"], s["model"],
                s["time_created"], s["time_updated"], mv, pv, sb,
                0 if (mv[0] or s["time_updated"] or s["time_created"]) else fallback_mtime)
        if db_key:
            hit = _SCAN_V2_CACHE.get((db_key, sid))
            if hit is not None and hit[0] == csig:
                out[idx_s] = dict(hit[1])
                continue
        dirty_slots.append((idx_s, s, ws, mv, pv, sb, csig))
        dirty_sids.append(sid)

    if db_key:
        for k in [k for k in _SCAN_V2_CACHE if k[0] == db_key and k[1] not in live_sids]:
            _SCAN_V2_CACHE.pop(k, None)

    by_sid = {}
    turn_counters = {}
    if dirty_sids:
        # 仅在 SQL 侧取出 assistant/compaction 的 data 正文，user 行只保留类型用于推进 turn 计数，
        # 避免把全表 user/tool 大字段拉进 Python；增量刷新时进一步缩到变更会话。
        def _consume_msg_rows(rows_iter):
            for sid, mtype, t_cr, raw in rows_iter:
                if mtype == "user":
                    turn_counters[sid] = turn_counters.get(sid, 0) + 1
                    continue
                d = _loads(raw)
                pin, hit, pout, reas = _tokens(d)
                tinfo = d.get("time") if isinstance(d.get("time"), dict) else {}
                ts = _ms(tinfo.get("created")) or _ms(t_cr)
                model = _model_id(d.get("model"), "")
                by_sid.setdefault(sid, []).append(
                    (ts, model, pin, pout, hit, reas, turn_counters.get(sid, 0) or 1)
                )

        if len(dirty_sids) == len(sess_rows):
            _consume_msg_rows(con.execute(
                "SELECT session_id, type, time_created, "
                "CASE WHEN type IN ('assistant', 'compaction') THEN data ELSE NULL END "
                "FROM session_message "
                "WHERE type IN ('user', 'assistant', 'compaction') "
                "ORDER BY session_id, seq, rowid"
            ))
        else:
            for off in range(0, len(dirty_sids), 400):
                chunk = dirty_sids[off:off + 400]
                ph = ",".join("?" * len(chunk))
                _consume_msg_rows(con.execute(
                    "SELECT session_id, type, time_created, "
                    "CASE WHEN type IN ('assistant', 'compaction') THEN data ELSE NULL END "
                    "FROM session_message "
                    "WHERE session_id IN (%s) AND type IN ('user', 'assistant', 'compaction') "
                    "ORDER BY session_id, seq, rowid" % ph,
                    chunk,
                ))

    for idx_s, s, ws, mv, pv, sb, csig in dirty_slots:
        sid = s["id"]
        default_model = _model_id(s["model"], "?")
        cs = by_sid.get(sid) or ()
        pin = hit = pout = reas = billed_cnt = max_ts = 0
        models, days, day_models, daily, turns = {}, {}, {}, {}, set()
        for ts, m, c_pin, c_pout, c_hit, c_reas, turn in cs:
            if ts > max_ts:
                max_ts = ts
            if not c_pin:
                continue
            billed_cnt += 1
            pin += c_pin
            hit += c_hit
            pout += c_pout
            reas += c_reas
            eff_m = m or default_model
            if eff_m:
                models[eff_m] = models.get(eff_m, 0) + c_pin
            add_day_usage(days, day_models, daily, day_key(ts), eff_m, c_pin, c_hit, c_pout)
            if turn:
                turns.add(turn)
        s_cr = _ms(s["time_created"])
        s_up = _ms(s["time_updated"])
        best_ms = max(max_ts, s_up, s_cr)
        rec = {
            "path": "opencode://" + sid, "id": "opencode-" + sid,
            "ai": s["title"] or "",
            "turns": len(turns) or user_counts.get(sid, 0),
            "calls": billed_cnt, "credit": 0,
            "pin": pin, "pout": pout, "hit": hit,
            "miss": pin - hit, "rate": (hit / pin) if pin else 0,
            "models": models, "votes": {k: {k: v} for k, v in models.items()},
            "days": days, "day_models": day_models, "_day_usage": daily,
            "agent": s["agent"] or "opencode",
            "is_sub": 1 if s["parent_id"] else 0,
            "root": s["parent_id"] or "",
            "first_ts": cs[0][0] if cs else s_cr,
            "agent_calls": [], "agent_reqs": [sid],
            "skipped": 0, "meta_ok": True,
            "ws": ws, "src": "opencode",
            "raw_calls": len(cs),
            "reasoning_tokens": reas,
            "source_bytes": sb,
            "mtime": (best_ms / 1000.0) if best_ms else fallback_mtime,
            "_ver": (mv[0], mv[1], mv[2], pv[0], pv[1], pv[2]),
        }
        if db_key:
            _SCAN_V2_CACHE[(db_key, sid)] = (csig, rec)
            out[idx_s] = dict(rec)
        else:
            out[idx_s] = rec
    return out


# ------------------------------------------------ V1 兼容回退（OpenCode 1.2–1.19）

def _build_v1(con, sid, *, tokens=True, lean=False, bloom=None):
    srow = con.execute("SELECT id, title, directory, time_created FROM session WHERE id = ?", (sid,)).fetchone()
    if srow is None:
        raise KeyError(sid)
    parts_by_msg = {}
    for pr in con.execute(
        "SELECT id, message_id, time_created, data FROM part WHERE session_id = ? ORDER BY time_created, rowid",
        (sid,),
    ):
        parts_by_msg.setdefault(pr["message_id"], []).append(pr)

    ctx, cs, blocked = [], [], []
    turn_num = 0
    last_ts = _ms(srow["time_created"])
    for mr in con.execute(
        "SELECT id, time_created, data FROM message WHERE session_id = ? ORDER BY time_created, rowid",
        (sid,),
    ):
        mid = mr["id"] or ""
        mdata = _loads(mr["data"])
        role = mdata.get("role") or ""
        raw_ts = _ms((mdata.get("time") or {}).get("created") if isinstance(mdata.get("time"), dict) else 0) or _ms(mr["time_created"])
        ts = raw_ts if raw_ts > 0 else last_ts
        if raw_ts > 0:
            last_ts = raw_ts
        prows = parts_by_msg.get(mid) or ()
        if role == "user":
            turn_num += 1
            for pr in prows:
                pd = _loads(pr["data"])
                pt = pd.get("type")
                pts = _ms(pr["time_created"]) or ts
                if pt == "text" and pd.get("text"):
                    txt = pd["text"]
                    if bloom is not None:
                        bloom.add(txt)
                    ctx.append({"k": "user", "l": "用户输入", "n": len(txt),
                                "t": "" if lean else txt, "c": "", "ts": pts,
                                "e": _est(txt) if tokens else 0, "src": "opencode"})
                elif pt == "file":
                    fn = pd.get("filename") or pd.get("mime") or "附件"
                    if bloom is not None:
                        bloom.add(fn)
                    ctx.append({"k": "injected", "l": "附件 · %s" % fn, "n": len(fn),
                                "t": "" if lean else fn, "c": "", "ts": pts,
                                "e": _est(fn) if tokens else 0, "src": "opencode"})
        elif role == "assistant":
            pin, hit, pout, reas = _tokens(mdata)
            ctx_n = len(ctx)
            seq = len(cs) + 1
            outs, tool_names = [], []
            for pr in prows:
                pd = _loads(pr["data"])
                pt = pd.get("type")
                pts = _ms(pr["time_created"]) or ts
                if pt == "reasoning" and pd.get("text"):
                    if bloom is not None:
                        bloom.add(pd["text"])
                    if not lean:
                        outs.append({"kind": "thinking", "label": "思考摘要", "text": pd["text"]})
                elif pt == "text" and pd.get("text"):
                    txt = pd["text"]
                    if bloom is not None:
                        bloom.add(txt)
                    idx = len(ctx)
                    ctx.append({"k": "assistant", "l": "助手回复", "seq": seq, "n": len(txt),
                                "t": "" if lean else txt, "c": "", "ts": pts,
                                "e": _est(txt) if tokens else 0, "src": "opencode"})
                    if not lean:
                        outs.append({"kind": "assistant", "label": "回答", "text": txt, "idx": idx})
                elif pt == "tool":
                    tname = pd.get("tool") or pd.get("name") or ""
                    if tname:
                        tool_names.append(str(tname))
                    _append_tool(ctx, str(tname or ""), str(pd.get("callID") or pr["id"] or ""),
                                 pd.get("state"), pts, seq,
                                 tokens=tokens, lean=lean, bloom=bloom, blocked=blocked)
            call_rec = {
                "seq": seq, "ts": ts,
                "model": _model_id(mdata.get("modelID") or mdata.get("model"), "?"),
                "tool": _tool_name(tool_names),
                "pin": pin, "pout": pout, "hit": hit,
                "ctxN": ctx_n, "vf": 0, "out": outs, "credit": 0,
                "turn": turn_num or 1, "src": "opencode", "reasoning_tokens": reas,
            }
            if len(tool_names) > 1:
                call_rec["tools"] = tool_names
            cs.append(call_rec)
    title = (srow["title"] or "").strip() or sid[:8]
    meta = {"aiTitle": title, "_compactions": [], "_skipped_lines": 0}
    if blocked:
        meta["_wait_blocked"] = blocked
    return ctx, cs, meta, sorted({c["turn"] for c in cs if c["turn"]})


def _scan_v1(con, home=None):
    ver_map = {}
    for sid, cnt, max_rid in con.execute(
        "SELECT session_id, count(*), coalesce(max(rowid), 0) FROM message GROUP BY session_id"
    ):
        ver_map[sid] = (cnt, max_rid or 0)
    try:
        fallback_mtime = os.path.getmtime(db_path(home))
    except OSError:
        fallback_mtime = 0
    db_key = _db_cache_key(con)
    cols = {r[1] for r in con.execute("PRAGMA table_info(session)")}
    parent_sel = "parent_id" if "parent_id" in cols else "NULL AS parent_id"
    upd_sel = "time_updated" if "time_updated" in cols else "time_created AS time_updated"
    del_where = " WHERE time_deleted IS NULL" if "time_deleted" in cols else ""
    sess_rows = [
        s for s in con.execute(
            "SELECT id, %s, directory, title, time_created, %s FROM session%s ORDER BY time_created"
            % (parent_sel, upd_sel, del_where)
        )
        if s["id"]
    ]
    out = [None] * len(sess_rows)
    dirty_slots = []
    dirty_sids = []
    live_sids = set()
    for idx_s, s in enumerate(sess_rows):
        sid = s["id"]
        live_sids.add(sid)
        mv = ver_map.get(sid) or (0, 0)
        csig = (s["parent_id"], s["directory"], s["title"], s["time_created"], s["time_updated"], mv,
                0 if (mv[0] or s["time_updated"] or s["time_created"]) else fallback_mtime)
        if db_key:
            hit = _SCAN_V1_CACHE.get((db_key, sid))
            if hit is not None and hit[0] == csig:
                out[idx_s] = dict(hit[1])
                continue
        dirty_slots.append((idx_s, s, mv, csig))
        dirty_sids.append(sid)

    if db_key:
        for k in [k for k in _SCAN_V1_CACHE if k[0] == db_key and k[1] not in live_sids]:
            _SCAN_V1_CACHE.pop(k, None)

    by_sid = {}
    turn_counters = {}
    if dirty_sids:
        def _consume_v1(rows_iter):
            for sid, t_cr, raw in rows_iter:
                d = _loads(raw)
                role = d.get("role") or ""
                if role == "user":
                    turn_counters[sid] = turn_counters.get(sid, 0) + 1
                elif role == "assistant":
                    pin, hit, pout, reas = _tokens(d)
                    ts = _ms((d.get("time") or {}).get("created") if isinstance(d.get("time"), dict) else 0) or _ms(t_cr)
                    model = _model_id(d.get("modelID") or d.get("model"), "?")
                    by_sid.setdefault(sid, []).append((ts, model, pin, pout, hit, reas, turn_counters.get(sid, 0) or 1))

        if len(dirty_sids) == len(sess_rows):
            _consume_v1(con.execute(
                "SELECT session_id, time_created, data FROM message ORDER BY session_id, time_created, rowid"
            ))
        else:
            for off in range(0, len(dirty_sids), 400):
                chunk = dirty_sids[off:off + 400]
                ph = ",".join("?" * len(chunk))
                _consume_v1(con.execute(
                    "SELECT session_id, time_created, data FROM message "
                    "WHERE session_id IN (%s) ORDER BY session_id, time_created, rowid" % ph,
                    chunk,
                ))

    for idx_s, s, mv, csig in dirty_slots:
        sid = s["id"]
        cs = by_sid.get(sid) or ()
        pin = hit = pout = reas = billed_cnt = max_ts = 0
        models, days, day_models, daily, turns = {}, {}, {}, {}, set()
        for ts, m, c_pin, c_pout, c_hit, c_reas, turn in cs:
            if ts > max_ts:
                max_ts = ts
            if not c_pin:
                continue
            billed_cnt += 1
            pin += c_pin
            hit += c_hit
            pout += c_pout
            reas += c_reas
            if m:
                models[m] = models.get(m, 0) + c_pin
            add_day_usage(days, day_models, daily, day_key(ts), m, c_pin, c_hit, c_pout)
            if turn:
                turns.add(turn)
        best_ms = max(max_ts, _ms(s["time_updated"]), _ms(s["time_created"]))
        rec = {
            "path": "opencode://" + sid, "id": "opencode-" + sid,
            "ai": s["title"] or "",
            "turns": len(turns) or turn_counters.get(sid, 0),
            "calls": billed_cnt, "credit": 0,
            "pin": pin, "pout": pout, "hit": hit,
            "miss": pin - hit, "rate": (hit / pin) if pin else 0,
            "models": models, "votes": {k: {k: v} for k, v in models.items()},
            "days": days, "day_models": day_models, "_day_usage": daily,
            "agent": "opencode",
            "is_sub": 1 if s["parent_id"] else 0,
            "root": s["parent_id"] or "",
            "first_ts": cs[0][0] if cs else _ms(s["time_created"]),
            "agent_calls": [], "agent_reqs": [sid],
            "skipped": 0, "meta_ok": True,
            "ws": s["directory"] or "", "src": "opencode",
            "raw_calls": len(cs), "reasoning_tokens": reas,
            "mtime": (best_ms / 1000.0) if best_ms else fallback_mtime,
            "_ver": (mv[0], mv[1]),
        }
        if db_key:
            _SCAN_V1_CACHE[(db_key, sid)] = (csig, rec)
            out[idx_s] = dict(rec)
        else:
            out[idx_s] = rec
    return out


def scan(con, home=None):
    tables = _tables(con)
    if "session_v2" in tables and "session_message" in tables:
        return _scan_v2(con, tables, home=home)
    if {"session", "message", "part"} <= tables:
        return _scan_v1(con, home=home)
    return []


def build(con, sid, tokens=True, lean=False, bloom=None):
    tables = _tables(con)
    if "session_v2" in tables and "session_message" in tables:
        return _build_v2(con, sid, tables, tokens=tokens, lean=lean, bloom=bloom)
    if {"session", "message", "part"} <= tables:
        return _build_v1(con, sid, tokens=tokens, lean=lean, bloom=bloom)
    raise KeyError(sid)


if __name__ == "__main__":
    con = connect()
    try:
        ss = scan(con)
        print("会话 %d  调用 %d  pin %s  hit %s  pout %s"
              % (len(ss), sum(s["calls"] for s in ss),
                 format(sum(s["pin"] for s in ss), ","),
                 format(sum(s["hit"] for s in ss), ","),
                 format(sum(s["pout"] for s in ss), ",")))
        for s in ss:
            print("  %-36s calls=%3d/%3d pin=%10s hit=%10s %s"
                  % (s["id"][:36], s["calls"], s["raw_calls"],
                     format(s["pin"], ","), format(s["hit"], ","), s["ai"][:24]))
    finally:
        con.close()
