"""CLI 与网页使用相同的证据标签、范围提示和复制文本。"""

SECTIONS = (("completed", "已完成"), ("failed", "曾失败"), ("pending", "待验证"))


def refs(row):
    ids = ["#%d" % i for i in row["refs"]]
    if len(ids) > 8:
        ids = ids[:2] + ["…"] + ids[-4:]
    return " → ".join(ids)


def basis(row):
    labels = {"exit_code": "退出码", "heuristic": "输出推断", "diff": "差异回执",
              "receipt": "写入回执", "log": "日志", "scope": "范围待核对", "missing": "证据不足",
              "output": "输出统计", "conflict": "证据冲突", "git_status": "当时的 Git 状态",
              "assistant": "助手陈述", "git": "Git 回执", "blocked": "工具拦截"}
    basis = labels[row["basis"]]
    if row["basis"] == "exit_code":
        basis += " %d" % row.get("exit_code", row.get("execution", {}).get("exit_code"))
    if row.get("link_basis") == "order":
        basis += "，按顺序关联"
    if any(step.get("via") == "session_hint" for step in row.get("execution", {}).get("steps", [])):
        basis += "，进程编号来自脚本提示"
    if row.get("retry_refs"):
        basis += "，同一命令后续通过 " + refs({"refs": row["retry_refs"]})
    return basis


def scope_notes(meta):
    notes = []
    if not meta["tool_results"]:
        notes.append("未见工具返回")
    if meta["parts"] > 1:
        notes.append("共 %d 个分片，仅使用可回查的分片" % meta["parts"])
    if meta["skipped_lines"]:
        notes.append("跳过 %d 行" % meta["skipped_lines"])
    if meta["last_compaction"] is not None:
        notes.append("最近压缩 #%d%s" % (meta["last_compaction"], "，只有标记" if meta["coverage"] == "markers" else ""))
    if sum(meta["omitted"].values()):
        notes.append("省略 %d 条" % sum(meta["omitted"].values()))
    return " · ".join(notes)


def request_refs(meta):
    return [(label, meta[key]) for label, key in (("压缩前", "pre_compaction_user_idx"),
                                                  ("压缩后", "post_compaction_user_idx"))
            if meta.get(key) is not None]


def sheet(data, meta):
    lines = []
    end = "截至 #%d" % meta["last_idx"] if meta["last_idx"] >= 0 else "无消息块"
    name = "虚构会话" if meta.get("demo") else data["sid"]
    lines.append("%s · %s · 历史记录%s" % (data["src"], name, end))
    goal, first = data["goal"], data["next"]
    lines.append("历史目标  " + (goal["text"] + "  " + refs(goal) if goal else "未定位用户请求"))
    lines.append("下一步  %s  %s" % (first["text"], refs(first)))
    for key, title in SECTIONS:
        rows = data[key]
        lines.append(title if rows else title + ("  预算内未列出" if meta["omitted"][key] else "  无明确记录"))
        for row in rows:
            lines.append("  %s  [%s] %s" % (refs(row), basis(row), row["text"]))
    notes = scope_notes(meta)
    if notes:
        lines.append("范围  " + notes)
    requests = request_refs(meta)
    if requests:
        lines.append("用户请求  " + " · ".join("%s #%d" % pair for pair in requests))
    if first["refs"]:
        if meta.get("demo"):
            lines.append("回查  tt demo --block %d" % first["refs"][-1])
        else:
            lines.append("回查  tt around %s %d" % (data["sid"], first["refs"][-1]))
    return "\n".join(lines)
