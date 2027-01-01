"""English CLI wording for public handoff labels. Never translate or fetch raw messages."""
import re


GOALS = {
    "核查冷启动与首屏耗时": "Check cold start and first render",
    "核查索引": "Review indexing",
    "复核性能与实测基线": "Review performance against the measured baseline",
    "核对清理和 Git 推送": "Check cleanup and the Git push",
    "核对 Git 推送": "Check the Git push",
    "核对回滚步骤": "Review rollback steps",
    "核查性能指标": "Check performance metrics",
    "核对数据库变更": "Check database changes",
    "整理上线或发布说明": "Prepare deployment or release notes",
    "接续工作或恢复上下文": "Resume work or recover context",
    "审查改动": "Review changes",
    "核查 CI": "Check CI",
    "修复问题": "Fix a bug",
    "核查测试结果": "Check test results",
    "构建或打包": "Build or package the project",
    "排查或分析问题": "Investigate a problem",
    "更新文档": "Update documentation",
    "查看最近用户请求": "Read the latest user request",
}

NEXT = {
    "baseline": "Compare versions, measurement conditions and results",
    "ci_log": "Check whether the commit tested by CI includes this change",
    "log": "Check the source of the log and when the failure occurred",
    "conflict": "Compare process status with the full output",
    "recheck": "Check for a test run after the last edit",
    "write": "Check the write result against the working tree",
    "patch": "Check whether the patch was applied",
    "claim": "Look for execution evidence supporting the assistant’s claim",
    "scope": "Check which parts of the script actually ran",
    "compound": "Verify each step in the compound command",
    "failure": "Check the failure and what was retested",
    "missing": "Locate the missing execution result",
    "workspace": "Compare the current working tree with the earlier results",
    "goal": "Review the request and the available evidence",
    "turn": "Check the latest turn before resuming",
    "reply": "Compare the latest reply with the latest request",
}

BASIS = {"exit_code": "exit code", "heuristic": "inferred from output", "diff": "diff output",
         "receipt": "tool confirmation", "log": "log", "scope": "scope unclear", "missing": "insufficient evidence",
         "output": "script output summary", "conflict": "conflicting evidence", "git_status": "earlier Git status",
         "assistant": "assistant claim", "git": "Git output", "blocked": "blocked",
         "tool_status": "tool incomplete or blocked", "tool_ok": "tool returned without error"}

ACTIONS = {"修改请求": "edit request", "读取": "read", "CI 查询": "CI query", "验证记录": "check",
           "命令": "command", "异步操作": "background task", "其他工具": "other tool"}
REASONS = {"有修改和验证记录": "Edits and checks", "有修改请求": "Edit requests",
           "有验证记录": "Checks", "有 CI 查询": "CI queries",
           "未识别到修改或验证记录": "No edits or checks identified",
           "仅基于索引列出（未解析全文）": "Listed from index (not parsed)"}

# All prose comes from a controlled vocabulary. Preserve only file labels, run IDs and counts.
_FACTS = {
    "可对照本地提交列表，CI 所测版本仍待核实": "Compare the local commit list with the revision CI actually tested",
    "后台输出已返回，检查结果待核对": "Background output arrived. Check the outcome",
    "检查脚本报告非零状态": "The check script reported a nonzero status",
    "工具调用被拦截，未确认执行": "A hook blocked the tool call. Execution is unconfirmed",
    "查询未见工具返回": "No result for the query",
    "查询输出含失败信息": "The query output contains a failure",
    "读取日志的进程失败": "The log reader failed",
    "当时工作区有未提交变更": "The working tree had uncommitted changes",
    "命令缺少最终结果": "No final result for the command",
    "命令在记录中仍处于运行状态，未见最终结果": "Command was still running in the record; no final result",
    "未见实际运行测试的证据": "No evidence that tests ran",
    "当时收到 Git 快进回执": "Git reported a fast-forward",
    "当时收到 Git 推送范围回执": "Git reported a push",
    "当时跟踪状态未显示领先或落后": "Git reported no divergence from the tracking branch",
    "当时收到本地提交回执": "Git reported a local commit",
    "异步编号冲突，退出结果无法归属": "Duplicate process IDs make the exit result ambiguous",
    "收到本地记忆文件编辑回执": "The tool confirmed a local memory edit",
    "收到文档写入回执": "The tool confirmed a documentation write",
    "未定位异步进程退出结果": "No exit result for the background process",
    "检查统计不唯一或计数异常，需核对完整输出": "Check inconsistent or repeated counts against the full output",
    "需核对脚本内进程实际检查的范围": "Check what the process inside the script verified",
    "工具返回非零退出码": "The tool returned a nonzero exit code",
    "历史指标与后续测量需核对版本和条件": "Check the versions and conditions of the two measurements",
    "测试启动后仍有改动，需核对覆盖范围": "Edits continued after testing began. Check coverage",
    "有写入记录，未见改后测试通过": "Edit recorded. No passing test found afterwards",
    "助手提到旧版本，需核实提交关联": "The assistant mentioned an older version. Verify the commit",
    "助手声称已完成，需另查执行证据": "The assistant claimed success. Check execution evidence",
    "助手报告已完成，可见记录中未见能印证该说法的结果（不表示未发生）": "Assistant reported completion; no supporting result visible in the record (does not prove it did not happen)",
    "助手称测试通过，但可见记录中未见能印证该说法的结果（不表示未发生）": "Assistant reported tests passing; no supporting result visible in the record (does not prove it did not happen)",
    "仅有操作线索，未确认验证结果": "Activity recorded. Verification remains open",
}

_CHECKS = {"处于复合命令中，单项结果待核对": "occurs in a compound command. Check its result",
           "缺少可判定的结果": "has no conclusive result",
           "状态与输出中的失败信息冲突": "status conflicts with a failure in the output",
           "进程失败": "process failed", "进程正常退出": "process exited normally",
           "输出显示失败": "output indicates failure", "输出显示通过": "output indicates a pass"}
_WRITES = {"写入失败": "write failed", "返回含失败信息": "result contains a failure",
           "返回修改差异": "edit produced a diff", "收到编辑回执": "edit acknowledged",
           "收到工具完成回执": "tool reported completion",
           "写入进程正常退出，未见错误输出": "write process exited normally; no error output",
           "工具返回未见错误": "tool returned without error",
           "写入未确认": "write unconfirmed",
           "有补丁请求，需核对写入结果": "patch requested, application unconfirmed",
           "有补丁请求，未见工具返回": "patch requested, no tool result returned",
           "补丁应用失败": "patch application failed",
           "补丁脚本完成未报错（成功时工具无差异输出）": "patch script completed without reported error (no diff output when successful)"}


def next_step(row):
    if row["text"] == "按请求和编号核对每次轮询的归属":
        return "Match each poll to its request and process ID"
    if row["text"] == "推送已有历史回执，先核对当前分支和工作区":
        return "Git reported an earlier push. Check the current branch and working tree"
    return NEXT.get(row["kind"], "Review the cited evidence")


def fact(row):
    text = row["text"]
    if text in _FACTS:
        return _FACTS[text]
    for prefix, label in (("本地测试", "Local test"), ("构建", "Build")):
        if text.startswith(prefix) and text[len(prefix):] in _CHECKS:
            return label + " " + _CHECKS[text[len(prefix):]]
    match = re.fullmatch(r"(文件|[A-Za-z_][\w.-]{0,39}\.\w+)(（工作区外）)? (.+)", text)
    if row["kind"] in ("write", "patch") and match and match[3] in _WRITES:
        label = "File" if match[1] == "文件" else match[1]
        return label + (" (outside workspace)" if match[2] else "") + " · " + _WRITES[match[3]]
    match = re.fullmatch(r"CI(?: 运行 ([0-9]{1,14}))? 的(输出含失败信息|验证范围待核对)", text)
    if match:
        label = "CI run " + match[1] if match[1] else "CI"
        return (label + " log contains a failure" if match[2] == "输出含失败信息"
                else "Check what " + label + " tested")
    match = re.fullmatch(r"(?:自检)?输出报告 ([0-9]+) 项检查，失败 ([0-9]+) 项", text)
    if match:
        return "Output reports %s checks, %s failures" % match.groups()
    if re.fullmatch(r"(?:命令|脚本内进程)退出码 -?[0-9]+", text):
        return "Process inside the script failed" if row["kind"] == "process" else "Command failed"
    return "Review the cited evidence"
