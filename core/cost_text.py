"""开销诊断的共享显示文本。只使用规则名称、统计量和覆盖信息。"""

REASONS = {"large_result": "大返回", "repeated_read": "重复读取",
           "repeated_shell": "重复命令", "repeated_failure": "连续失败",
           "repeated_injection": "重复注入"}
READ_TOOLS = frozenset(("read", "read_file", "view_file", "open_file"))
INJECTION_KINDS = {
    "skills_instructions": "技能目录",
    "recommended_plugins": "插件推荐",
    "attachment": "附件",
    "command_sessions": "命令会话状态",
    "time_context": "客户端时间上下文",
    "turn_aborted": "轮次中断通知",
    "instructions": "系统指令",
    "environment_context": "环境上下文",
    "collaboration_mode": "协作模式",
    "unknown": "其他注入",
}


def reason_summary(meta):
    by_r = meta.get("by_reason") or {}
    parts = []
    for k in ("repeated_failure", "repeated_read", "repeated_shell", "repeated_injection", "large_result"):
        info = by_r.get(k)
        if info and info.get("count"):
            parts.append("%s %d" % (REASONS[k], info["count"]))
    return " · ".join(parts)


def top_summary(meta, group):
    items = meta.get("top_" + group) or []
    if not items or (group == "sessions" and len(items) == 1):
        return ""
    parts = []
    for row in items[:3]:
        if group == "sessions":
            name = row["sid"]
        else:
            name = row.get("tool") or "注入"
        parts.append("%s %d 块 / %s" % (name, row["count"], format(row["usage_carry_tokens"], ",")))
    return " · ".join(parts)


def injection_summary(meta):
    groups = meta.get("injection_groups") or []
    return " · ".join("%s ×%d" % (INJECTION_KINDS.get(g["kind"], g["kind"]), g["count"]) for g in groups[:5])


def other_large_summary(meta):
    other = meta.get("other_large_blocks") or {}
    parts = []
    for key, name in (("injected", "系统注入"), ("tool_call", "工具参数")):
        info = other.get(key)
        if info and info.get("count"):
            parts.append("%s %d 块（≈%s token·次）" % (name, info["count"], format(info["usage_carry_tokens"], ",")))
    return "、".join(parts)


def label(row):
    reasons = " · ".join(REASONS[k] for k in row["reasons"])
    if row["after_compaction"]:
        reasons += " · 跨压缩"
    if not row["usage_uses"]:
        reasons += " · 未观察到正输入用量"
    return reasons


def limits(meta):
    gaps = []
    for key, unit in (("missing_results", "次请求未配到返回"), ("skipped_lines", "行未能解析"),
                      ("multipart_sessions", "个会话有多个分片")):
        if meta[key]:
            gaps.append("%d %s" % (meta[key], unit))
    return ("，".join(gaps) + "。" if gaps else "") + meta["note"]


def comparison_rows(data):
    """终端和网页共用显示口径。没有正输入时不能将缺失量解释为节省。"""
    def fmt(key, value, change=False):
        if value is None:
            return "—"
        sign = "+" if change else ""
        if key == "miss_rate":
            return format(value * 100, sign + ".1f") + (" 个百分点" if change else "%")
        if key.endswith("_per_call"):
            return format(value, sign + ",.1f")
        return format(value, sign + ",d")

    for key, title in (("calls", "调用数"), ("usage_calls", "有输入用量的调用"), ("pin", "输入 token"),
                       ("miss", "未命中 token"), ("miss_rate", "未命中率"),
                       ("pin_per_call", "每次输入 token"), ("miss_per_call", "每次未命中 token"),
                       ("retries", "同命令失败后重试")):
        values = []
        for period in (data["before"], data["after"]):
            value = period[key]
            if key in ("pin", "miss") and not period["usage_calls"]:
                value = None
            if key == "retries" and not period["commands"]:
                value = None
            values.append(fmt(key, value))
        yield title, values[0], values[1], fmt(key, data["delta"][key], True)


def comparison_notes(data, meta):
    notes = []
    for name, p in (("前期", data["before"]), ("观察期", data["after"])):
        if not p["usage_calls"]:
            notes.append(name + "没有正输入记录")
        if p["unknown_status"]:
            notes.append("%s %d 条命令状态未知" % (name, p["unknown_status"]))
        if p["heuristic_retries"]:
            notes.append("%s %d 次重试依据输出推断" % (name, p["heuristic_retries"]))
    scope = meta["scope"]
    for key, label in (("skipped_lines", "行记录跳过"), ("unreadable_sessions", "个会话无法读取"),
                       ("undated_calls", "次调用无日期"), ("undated_tool_calls", "条操作无日期")):
        if scope[key]:
            notes.append("%d %s" % (scope[key], label))
    return ("，".join(notes) + "。" if notes else "") + "— 表示缺少可比记录。" + meta["note"]
