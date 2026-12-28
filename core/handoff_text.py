"""CLI 与网页使用相同的证据标签、范围提示和复制文本。"""

SECTIONS = (("completed", "已完成"), ("failed", "曾失败"), ("pending", "待验证"))

_STATUS_LABELS = {
    ("completed", "native"): ("最近一轮已正常结束", "Last turn ended normally"),
    ("failed", "native"): ("最近一轮以失败结束", "Last turn ended with failure"),
    ("aborted", "native"): ("最近一轮被中断", "Last turn was aborted"),
    ("running", "native"): ("最近一轮仍在执行中", "Last turn is still running"),
    ("waiting", "native"): ("正在等待新的用户请求", "Waiting for a new user request"),
    ("unknown", "assistant_tail"): ("轮次终态未核实，最后一条是助手回复",
                                  "Turn end unconfirmed; last block is an assistant reply"),
    ("unknown", "user_tail"): ("轮次终态未核实，最后一条是用户请求且尚无助手回复",
                             "Turn end unconfirmed; last block is a user request without a reply"),
    ("unknown", "empty"): ("轮次终态未核实，暂无可引用消息",
                         "Turn end unconfirmed; no message to cite"),
}
_FALLBACK_COMMANDS = ("git status --short", "git log -3 --oneline", "git diff --stat")


def _status_label(st, en=False):
    pair = _STATUS_LABELS.get((st.get("key"), st.get("hint")), _STATUS_LABELS[("unknown", "empty")])
    return pair[1 if en else 0]


def refs(row):
    ids = ["#%d" % i for i in row["refs"]]
    if len(ids) > 8:
        ids = ids[:2] + ["…"] + ids[-4:]
    return " → ".join(ids)


def basis(row, en=False):
    labels = {"exit_code": "退出码", "heuristic": "输出推断", "diff": "差异输出",
              "receipt": "工具确认回执", "log": "日志", "scope": "范围待核对", "missing": "证据不足",
              "output": "脚本统计输出", "conflict": "证据冲突", "git_status": "当时的 Git 状态",
              "assistant": "助手陈述", "git": "Git 回执", "blocked": "工具拦截"}
    if en:
        from core.handoff_en import BASIS
        labels = BASIS
    basis = labels[row["basis"]]
    if row["basis"] == "exit_code":
        basis += " %d" % row.get("exit_code", row.get("execution", {}).get("exit_code"))
    if row.get("link_basis") == "order":
        basis += ", linked by order" if en else "，按顺序关联"
    if any(step.get("via") == "session_hint" for step in row.get("execution", {}).get("steps", [])):
        basis += ", ID inferred from script output" if en else "，进程编号来自脚本提示"
    if row.get("retry_refs"):
        basis += (", same command later passed " if en else "，同一命令后续通过 ") + refs({"refs": row["retry_refs"]})
    return basis


def scope_notes(meta, en=False):
    notes = []
    if not meta["tool_results"]:
        notes.append("No tool results" if en else "未见工具返回")
    if meta["parts"] > 1:
        notes.append(("%d parts, only traceable evidence shown" if en else "共 %d 个分片，仅使用可回查的分片") % meta["parts"])
    if meta["skipped_lines"]:
        notes.append(("Skipped lines %d" if en else "跳过 %d 行") % meta["skipped_lines"])
    if meta["last_compaction"] is not None:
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
    if en:
        from core import handoff_en as wording
        end = "Through #%d" % meta["last_idx"] if meta["last_idx"] >= 0 else "No messages"
        name = "Fictional session" if meta.get("demo") else data["sid"]
        description = wording.GOALS.get(goal["text"], "Review the user request") if goal else None
        lines.append("%s · %s · %s" % (data["src"], name, end))
        lines.append("Earlier goal  " + (description + "  " + refs(goal) if goal else "No user request found"))
        sections = (("completed", "Completed"), ("failed", "Past failures"), ("pending", "Needs verification"))
    else:
        end = "截至 #%d" % meta["last_idx"] if meta["last_idx"] >= 0 else "无消息块"
        name = "虚构会话" if meta.get("demo") else data["sid"]
        lines.append("%s · %s · 历史记录%s" % (data["src"], name, end))
        lines.append("历史目标  " + (goal["text"] + "  " + refs(goal) if goal else "未定位用户请求"))
        sections = SECTIONS

    ctx_info = data.get("context") or {}
    st = ctx_info.get("status") or {"key": "unknown", "hint": "empty", "refs": []}
    st_line = ("Current status  " if en else "当前状态  ") + _status_label(st, en)
    if st.get("refs"):
        st_line += "  " + refs(st)
    lines.append(st_line)
    user_rows = [r for r in (ctx_info.get("user_requests") or ()) if r.get("text")]
    if user_rows:
        lines.append("Recent user requests" if en else "最近用户要求")
        for r in user_rows:
            detail = "see original user request" if en else r["text"]
            lines.append("  %s  %s" % (refs(r), detail))
    last_reply = ctx_info.get("last_reply")
    if last_reply and last_reply.get("text"):
        lines.append("Last assistant reply  %s  see original assistant reply" % refs(last_reply) if en else
                     "助手最近结论  %s  %s" % (refs(last_reply), last_reply["text"]))

    if en:
        lines.append("Next  %s  %s" % (wording.next_step(first), refs(first)))
    else:
        lines.append("下一步  %s  %s" % (first["text"], refs(first)))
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
