"""开销诊断的共享显示文本。只使用规则名称、统计量和覆盖信息。"""

REASONS = {"large_result": "大返回", "repeated_read": "重复读取",
           "repeated_shell": "重复命令", "repeated_failure": "连续失败",
           "repeated_injection": "重复注入"}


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
