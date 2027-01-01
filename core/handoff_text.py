"""CLI 与网页使用相同的证据标签、范围提示和复制文本。"""

SECTIONS = (("completed", "已完成"), ("failed", "曾失败"), ("pending", "待验证"))

_STATUS_LABELS = {
    ("completed", "native"): ("最近一轮已正常结束", "Last turn ended normally"),
    ("completed", "inferred"): ("最近一轮据最终答复推断已结束（无原生终态）",
                               "Last turn inferred from final reply (no native terminal record)"),
    ("failed", "native"): ("最近一轮以失败结束", "Last turn ended with failure"),
    ("aborted", "native"): ("最近一轮被中断", "Last turn was aborted"),
    ("running", "native"): ("最近一轮仍在执行中", "Last turn is still running"),
    ("waiting", "native"): ("正在等待新的用户请求", "Waiting for a new user request"),
    ("unknown", "assistant_tail"): ("未见轮次结束信号，最近的助手消息见",
                                  "No end signal. Latest assistant message"),
    ("unknown", "user_tail"): ("未见轮次结束信号，最近请求后尚无助手回复",
                             "No end signal or reply after the latest request"),
    ("unknown", "empty"): ("轮次终态未核实，暂无可引用消息",
                         "Turn end unconfirmed; no message to cite"),
}
_FALLBACK_COMMANDS = ("git status --short", "git log -3 --oneline", "git diff --stat")


def _status_label(st, en=False):
    if st.get("reason") == "unstable_snapshot":
        return "Incomplete or changing record" if en else "记录不完整或正在变化，终态未核实"
    if st.get("other_part") and st.get("key") == "unknown":
        return "Latest turn unverified across parts" if en else "各分片尚未核实到同一轮，终态未知"
    pair = _STATUS_LABELS.get((st.get("key"), st.get("hint")), _STATUS_LABELS[("unknown", "empty")])
    return pair[1 if en else 0]


def refs(row, en=False):
    if "part" in row:
        return ("Part %d #%d" if en else "分片 %d #%d") % (row["part"], row["idx"])
    ids = ["#%d" % i for i in row["refs"]]
    if len(ids) > 8:
        ids = ids[:2] + ["…"] + ids[-4:]
    return " → ".join(ids)


def basis(row, en=False):
    labels = {"exit_code": "退出码", "heuristic": "输出推断", "diff": "差异输出",
              "receipt": "工具确认回执", "log": "日志", "scope": "范围待核对", "missing": "证据不足",
              "output": "脚本统计输出", "conflict": "证据冲突", "git_status": "当时的 Git 状态",
              "assistant": "助手陈述", "git": "Git 回执", "blocked": "工具拦截",
              "tool_status": "工具未完成或被拦", "tool_ok": "工具无错返回"}
    if en:
        from core.handoff_en import BASIS
        labels = BASIS
    basis = labels.get(row["basis"], row["basis"])
    if row["basis"] == "exit_code":
        basis += " %d" % row.get("exit_code", row.get("execution", {}).get("exit_code"))
    if row.get("link_basis") == "order":
        basis += ", linked by order" if en else "，按顺序关联"
    if any(step.get("via") == "session_hint" for step in row.get("execution", {}).get("steps", [])):
        basis += ", ID inferred from script output" if en else "，进程编号来自脚本提示"
    if row.get("retry_refs"):
        basis += (", same command later passed " if en else "，同一命令后续通过 ") + refs({"refs": row["retry_refs"]})
    return basis


def status_source(st, en=False):
    part = st.get("source_part")
    if not part or st.get("key") == "unknown" or not (st.get("other_part") or not st.get("refs")):
        return ""
    start_part = st.get("start_part")
    if start_part and start_part != part:
        return ("(start part %d, status part %d)" if en else "（起始分片 %d，状态来自分片 %d）") % (start_part, part)
    return ("(status from part %d)" if en else "（状态来自分片 %d）") % part


def _fmt_range(bounds, en=False):
    if not isinstance(bounds, dict):
        return ""
    lo, hi = bounds.get("from") or "", bounds.get("to") or ""
    if not (lo and hi):
        return ""
    lo_s = lo[:16].replace("T", " ")
    hi_s = hi[:16].replace("T", " ")
    if lo_s[:4] == hi_s[:4]:
        lo_s = lo_s[5:]
        hi_s = hi_s[5:]
    if lo_s == hi_s:
        return lo_s
    return ("%s to %s" if en else "%s 至 %s") % (lo_s, hi_s)


def scope_notes(meta, en=False):
    notes = []
    if not meta["tool_results"]:
        notes.append("No tool results" if en else "未见工具返回")
    if meta["parts"] > 1:
        span = _fmt_range(meta.get("main_part_range"), en)
        if span:
            notes.append(("%d parts, actions from the main part (%s)" if en else
                          "共 %d 个分片，操作证据仅来自主分片（%s）") % (meta["parts"], span))
        else:
            notes.append(("%d parts, actions from the main part" if en else "共 %d 个分片，操作证据仅来自主分片") % meta["parts"])
    if meta["skipped_lines"]:
        notes.append(("Skipped lines %d" if en else "跳过 %d 行") % meta["skipped_lines"])
    comp_ref = meta.get("compaction_ref")
    if isinstance(comp_ref, dict) and "part" in comp_ref and "idx" in comp_ref:
        flags = []
        if comp_ref.get("marker_only", True) or meta["coverage"] == "markers":
            flags.append("marker only" if en else "只有标记")
        if comp_ref.get("ambiguous"):
            flags.append("order unverified" if en else "顺序待核实")
        if comp_ref.get("incomplete"):
            flags.append("partial parts" if en else "部分分片读取残缺")
        if meta["last_compaction"] is not None:
            flags.append(("main part #%d" if en else "主分片最近 #%d") % meta["last_compaction"])
        suffix = ((", " if en else "，") + (", " if en else "，").join(flags)) if flags else ""
        notes.append(("Last compaction part %d #%d%s" if en else "最近压缩 分片 %d #%d%s")
                     % (comp_ref["part"], comp_ref["idx"], suffix))
    elif meta["last_compaction"] is not None:
        marker = (", marker only" if en else "，只有标记") if meta["coverage"] == "markers" else ""
        notes.append(("Last compaction #%d%s" if en else "最近压缩 #%d%s") % (meta["last_compaction"], marker))
    if sum(meta["omitted"].values()):
        notes.append(("Omitted items %d" if en else "省略 %d 条") % sum(meta["omitted"].values()))
    return " · ".join(notes)


def request_refs(meta, en=False):
    labels = ("before", "after") if en else ("压缩前", "压缩后")
    keys = ("pre_compaction_user_idx", "post_compaction_user_idx")
    return [(label, meta[key]) for label, key in zip(labels, keys) if meta.get(key) is not None]


def sheet(data, meta, en=False):
    lines = []
    goal, first = data["goal"], data["next"]
    ctx_info = data.get("context") or {}
    st = ctx_info.get("status") or {"key": "unknown", "hint": "empty", "refs": []}
    if en:
        from core import handoff_en as wording
        end = "Through #%d" % meta["last_idx"] if meta["last_idx"] >= 0 else "No messages"
        name = "Fictional session" if meta.get("demo") else data["sid"]
        description = wording.GOALS.get(goal["text"], "Review the user request") if goal else None
        lines.append("%s · %s · %s" % (data["src"], name, end))
        if goal:
            lines.append(("Main part request  " if st.get("other_part") else "Latest request  ")
                         + description + "  " + refs(goal))
        sections = (("completed", "Completed"), ("failed", "Past failures"), ("pending", "Needs verification"))
    else:
        end = "截至 #%d" % meta["last_idx"] if meta["last_idx"] >= 0 else "无消息块"
        name = "虚构会话" if meta.get("demo") else data["sid"]
        lines.append("%s · %s · 历史记录%s" % (data["src"], name, end))
        if goal:
            lines.append(("主分片请求主题  " if st.get("other_part") else "最近请求主题  ")
                         + goal["text"] + "  " + refs(goal))
        sections = SECTIONS

    st_line = ("Current status  " if en else "当前状态  ") + _status_label(st, en)
    if st.get("refs"):
        st_line += "  " + refs(st)
    src_note = status_source(st, en)
    if src_note:
        st_line += " " + src_note
    lines.append(st_line)
    user_rows = [r for r in (ctx_info.get("user_requests") or ()) if r.get("text")]
    if user_rows:
        lines.append("Recent user requests" if en else "最近用户要求")
        for r in user_rows:
            detail = "see original user request" if en else r["text"]
            lines.append("  %s  %s" % (refs(r, en), detail))
    last_reply = ctx_info.get("last_reply")
    if last_reply and last_reply.get("text"):
        lines.append("Last assistant reply  %s  see original assistant reply" % refs(last_reply, en) if en else
                     "最近助手回复  %s  %s" % (refs(last_reply), last_reply["text"]))

    if en:
        lines.append("Next  %s  %s" % (wording.next_step(first), refs(first)))
    else:
        lines.append("下一步  %s  %s" % (first["text"], refs(first)))
    if st.get("other_part"):
        lines.append("Historical evidence from the main part only" if en else "以下为主分片历史证据，可能与最新轮次不同")
    for key, title in sections:
        rows = data[key]
        empty = ("  Omitted for length" if en else "  预算内未列出") if meta["omitted"][key] else (
            "  No clear evidence" if en else "  无明确记录")
        lines.append(title if rows else title + empty)
        for row in rows:
            lines.append("  %s  [%s] %s" % (refs(row), basis(row, en), wording.fact(row) if en else row["text"]))
    notes = scope_notes(meta, en)
    if notes:
        lines.append(("Scope  " if en else "范围  ") + notes)
    requests = request_refs(meta, en)
    if requests:
        lines.append(("Requests  " if en else "用户请求  ") + " · ".join("%s #%d" % pair for pair in requests))
    commands = " · ".join(ctx_info.get("check_commands") or _FALLBACK_COMMANDS)
    lines.append(("Check current tree  %s (read-only checks on the current working tree)" % commands) if en else
                 ("核对现状  当前目录只读核对：%s（历史快照不代表当前状态）" % commands))
    if first["refs"]:
        label = "Inspect  " if en else "回查  "
        if meta.get("demo"):
            lines.append(label + "tt demo --block %d" % first["refs"][-1])
        else:
            lines.append(label + "tt around %s %d" % (data["sid"], first["refs"][-1]))
    return "\n".join(lines)
