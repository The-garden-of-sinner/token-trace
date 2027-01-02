"""只从单个公开快照提取可复核的事实。不执行历史命令；默认脱敏证据不含对话正文，简报仅在显式 context_chars>0 时附加。"""
import copy
import os
import re

from core.events import in_dir, is_windows_path, workspace_key
from . import codex_parts, history, retrieval, turn_status
from .workbuddy_runs import STATS as _STAT


# 固定类别，不用标题、提示词、工具参数或日志行充当结论。
_GOALS = (
    (r"冷启动|首屏|启动耗时|cold start", "核查冷启动与首屏耗时"),
    (r"性能|帧率|基线|benchmark|profiling", "复核性能与实测基线"),
    (r"清理.*(?:push|推送)", "核对清理和 Git 推送"),
    (r"\bpush\b|推送", "核对 Git 推送"),
    (r"回滚|rollback", "核对回滚步骤"),
    (r"压测|阈值", "核查性能指标"),
    (r"数据库索引|建表", "核对数据库变更"),
    (r"索引", "核查索引"),
    (r"上线步骤|上线说明|发布说明|release notes", "整理上线或发布说明"),
    (r"交接|接续|handoff|compact|压缩上下文", "接续工作或恢复上下文"),
    (r"审查|审计|评审|review", "审查改动"),
    (r"\bci\b|流水线", "核查 CI"),
    (r"修复|修好|修掉|修了|\bfix\b", "修复问题"),
    (r"测试|自检|复测|pytest|\btests?\b", "核查测试结果"),
    (r"构建|打包|\bbuild\b", "构建或打包"),
    (r"排查|定位|分析|调研|调查|diagnose|investigate", "排查或分析问题"),
    (r"文档|readme", "更新文档"),
)
_CHECK = re.compile(
    r"^(?:(?:python[23]?(?:\.\d+)?\s+(?:-[BIu]+\s+)*(?:-m\s+)?)(?:unittest|pytest|"
    r"(?:[\w./-]+/)?(?:test[_\w]*|selftest)\.py)|(?:go|cargo|npm|pnpm|yarn|bun|deno|dotnet|mvn)\s+"
    r"(?:run\s+)?test|pytest|ctest|make\s+(?:check|test))(?=\s|$)", re.I)
_BUILD = re.compile(r"^(?:make|(?:go|cargo|dotnet|npm run|pnpm|yarn)\s+build|cmake\s+--build)(?=\s|$)", re.I)
_CI = re.compile(r"^gh\s+run\s+view\b(?:\s+([0-9]{1,14})\b)?")
_LOG_LIMIT = r"(?:-[0-9]+|-n\s*[0-9]+|--max-count=[0-9]+)"
_LOCAL_LOG = re.compile(r"git[ \t]+log[ \t]+(?:" + _LOG_LIMIT + r"[ \t]+)?--oneline(?:[ \t]+" + _LOG_LIMIT + r")?")
_PATCH = re.compile(r"^\s*text\(\s*await\s+tools\.apply_patch\((?:String\.raw)?\x60\*\*\* Begin Patch\r?\n")
_PATCH_CALL = re.compile(r"\btools\.apply_patch\(\s*(?:String\.raw)?\x60([\s\S]*?)\x60")
_NO_TESTS = re.compile(r"(?im)^(?:[ \t=]*no tests (?:ran|collected)|Ran 0 tests\b|[ \t=]*0 passed\b)")
_DIFF = re.compile(r"(?m)^@@ [+-]\d+(?:,\d+)? [+-]\d+(?:,\d+)? @@")
_SENSITIVE = re.compile(r"secret|passwd|password|credential|private|access.key|token|\.env|id_rsa|\.pem", re.I)
_FENCED_CODE = re.compile(r"(```|~~~)[\s\S]*?\1")
_INLINE_CODE = re.compile(r"`[^`\n]+`")
_CLAIM_SEP = re.compile(r"[。！？!?;\n；]+")
_CLAIM_QUESTION = re.compile(r"(?:是否|能否|有没有|是不是|不确定|待确认|请问|[吗么呢]$)")
_CLAIM_CONDITIONAL = re.compile(
    r"(?:如果|若要|若|假设|一旦|只要|只有在|打算|计划|准备|建议|请先|请核对|请确认|接下来|下一步|"
    r"日志(?:里|中)?(?:显示|写着|提到)|用户(?:要求|说)|之前(?:说|提到)|原本(?:以为|预计)|"
    r"\b(?:if|once|when|unless|assuming|whether|todo|log says|quoted|user asked|should|would|could)\b)",
    re.I)
_CLAIM_NEG_ZH = re.compile(r"(?:未|没|没有|尚未|还没|并未|并非|暂未|仍未|不能|无法|不保证|不敢说|不代表|不要|不用|别|不)")
_CLAIM_NEG_EN = re.compile(
    r"\b(?:not|never|didn't|did not|haven't|have not|hasn't|has not|isn't|is not|"
    r"aren't|are not|wasn't|was not|won't|will not|cannot|can't|couldn't|could not|"
    r"failed to|yet to|no|without)\b", re.I)
_CLAIM_PATTERNS = (
    ("test", re.compile(
        r"(?:全部|所有|相关|全量|单元测试|单测|回归(?:测试)?|测试|自检|用例)"
        r"\s*(?:已|已经)?\s*(?:全都|全部|都|均|也)?\s*(?:通过|全绿|跑通)"
        r"(?![后时率]|(?:标准|条件|阈值|要求|记录|截图|报告)|了?\s*[吗么呢?？])|"
        r"\b(?:all|the|unit|regression|integration)?\s*(?:tests?|checks?|selftest|pytest|unittest)"
        r"\s+(?:have\s+|all\s+)?(?:passed|succeeded|are\s+green)\b|"
        r"\bpassed\s+all\s+tests\b", re.I)),
    ("build", re.compile(
        r"(?:构建|打包|编译)\s*(?:已|已经)?\s*(?:成功|通过|完成|完毕)"
        r"(?![后时]|(?:标准|条件|脚本|说明|步骤|配置|失败))|"
        r"\b(?:build|compilation|packaging)\s+(?:has\s+)?(?:succeeded|passed|completed|finished)\b", re.I)),
    ("ci", re.compile(
        r"(?<![a-z])CI\s*(?:已|已经)?\s*(?:全部|都|均)?\s*(?:通过|全绿|跑通)"
        r"(?![后时率]|(?:标准|条件|要求))|"
        r"\bCI\s+(?:has\s+)?(?:passed|is\s+green|succeeded)\b", re.I)),
    ("push", re.compile(
        r"(?:已|已经)(?:全部)?(?:推送|push)(?:了|完成|完毕|成功|到)?|"
        r"(?:推送|push)\s*(?:已|已经)?(?:成功|完成|完毕)|"
        r"\b(?:have\s+pushed|has\s+been\s+pushed|pushed)\b", re.I)),
    ("commit", re.compile(
        r"(?:已|已经)(?:全部)?提交(?:了|完成|完毕|成功)?"
        r"(?!(?:给|到?(?:审核|审批|审查|工单|问题)|\s*(?:PR|MR|issue|工单)))|"
        r"\b(?:have\s+committed|has\s+been\s+committed|committed)\b", re.I)),
    ("deploy", re.compile(
        r"(?:已|已经)(?:全部)?(?:上线|部署|发布)(?:了|完成|完毕|成功)?"
        r"(?!(?:说明|文档|步骤|方案|脚本|指南|手册|配置|清单|流程|策略|计划))|"
        r"(?:上线|部署|发布)\s*(?:已|已经)?(?:成功|完成|完毕)|"
        r"\b(?:deployed|published|released|shipped\s+to\s+prod)\b", re.I)),
)
_CLAIM_SAFE_LABELS = {
    "test": "助手声称测试通过",
    "build": "助手声称构建成功",
    "ci": "助手声称 CI 通过",
    "push": "助手声称已推送",
    "commit": "助手声称已提交",
    "deploy": "助手声称已部署或发布",
}
_CLAIM_STATUSES = ("verified", "unverified", "contradicted", "stale")
_UNVERIFIED_REASON = "可见记录中未见能印证该说法的结果（不表示未发生）"


def _request(ctx, indices):
    """目标和压缩边界使用同一套用户消息筛选，忽略平台注入和摘要。"""
    for i in indices:
        b = ctx[i]
        if b["k"] != "user" or b.get("origin") in ("compact", "injected", "task"):
            continue
        text = history.clean_user_text(b["t"])[:2000]
        if history.is_injected_user(text):
            continue
        return i, text
    return None, ""


def _goal(ctx):
    i, text = _request(ctx, range(len(ctx)-1, -1, -1))
    if i is None:
        return None
    topic = next((label for regex, label in _GOALS if re.search(regex, text, re.I)), "查看最近用户请求")
    return {"text": topic, "basis": "user", "refs": [i]}


def compaction_requests(ctx, at):
    """Codex 的标记不占用块，at 本身可能就是压缩后的首条请求。"""
    before = after = None
    if at is not None and 0 <= at <= len(ctx):
        before, _ = _request(ctx, range(at-1, -1, -1))
        after, _ = _request(ctx, range(at, len(ctx)))
    return dict(pre_compaction_user_idx=before, post_compaction_user_idx=after)


def _file(files, workspace=""):
    """本机简报仅显示普通文件名并标明工作区外写入。纯证据仍只接受相对路径。"""
    for path in files:
        path = path.replace("\\", "/")
        if ".." in path.split("/"):
            continue
        outside = False
        if path.startswith("/") or is_windows_path(path):
            if not workspace:
                continue
            root = workspace_key(workspace)
            key = workspace_key(path)
            outside = not in_dir(key, root)
            # 仓库名本身也可能带 token。只检查根目录之内的部分。
            relative = key if outside else key[len(root):]
            if outside and is_windows_path(key):
                relative = re.sub(r"^[a-z]:/", "", relative)
            if any(part.startswith(".") for part in relative.split("/")):
                continue
        else:
            relative = path
        if ":" in relative or _SENSITIVE.search(relative):
            continue
        name = path.rsplit("/", 1)[-1]
        if re.fullmatch(r"[A-Za-z_][\w.-]{0,39}\.(?:py|go|rs|java|[jt]sx?|c|cpp|h|rb|sh|md|css|html)", name):
            return name + ("（工作区外）" if outside else "")
    return "文件"


def _refs(a):
    steps = a["execution"]["steps"] if "execution" in a else [a]
    return [idx for step in steps for idx in (step["idx"], step["result_idx"]) if idx is not None]


def _fact(kind, text, basis, a):
    row = dict(kind=kind, text=text, basis=basis, refs=_refs(a),
               status_basis=a["status_basis"], link_basis=a["link_basis"])
    if a["exit_code"] is not None:
        row["exit_code"] = a["exit_code"]
    if "execution" in a:
        row["execution"] = a["execution"]
    return row


def _check(a, result):
    """命令状态只用于对应进程。拒绝把管道末端、日志或混合输出解释成测试全过。"""
    cmd = a["command"].strip()
    run = a.get("execution", {})
    if run.get("state") == "reported":
        if a["status"] == "unknown":
            yield "pending", _fact("unconfirmed", "后台输出已返回，检查结果待核对", "missing", a)
        else:
            stats = _STAT.search(result)
            text = ("自检输出报告 %s 项检查，失败 %s 项" % stats.groups()
                    if stats else "检查脚本报告非零状态")
            yield ("completed" if a["status"] == "ok" else "failed"), _fact("test", text, "heuristic", a)
        return
    if result.startswith("Error: PreToolUse:Bash hook blocked this tool call:"):
        yield "failed", _fact("blocked", "工具调用被拦截，未确认执行", "blocked", a)
        return
    git = _git_receipt(cmd, result) if a["status"] == "ok" else None
    if git:
        yield "completed", _fact(git[0], git[1], "git", a)
        return
    ci = _CI.search(cmd)
    log = history._LOG_READER.search(cmd)
    if ci or log:
        label = ("CI 运行 " + ci[1] if ci and ci[1] else "CI" if ci else "查询")
        if a["result_idx"] is None:
            yield "pending", _fact("unconfirmed", "查询未见工具返回", "missing", a)
            return
        fail = history.has_failure(result)
        if fail:
            yield "pending", _fact("ci_log" if ci else "log", label + (" 的" if ci else "") + "输出含失败信息", "log", a)
        if a["status"] == "failed":
            yield "failed", _fact("command", "读取日志的进程失败", a["status_basis"], a)
        elif ci and not fail:
            yield "pending", _fact("ci_log", label + " 的验证范围待核对", "log", a)
        return
    test, build = _CHECK.match(cmd), _BUILD.match(cmd)
    label = "本地测试" if test else "构建" if build else "命令"
    status, basis = a["status"], a["status_basis"]
    if not (test or build):
        if status == "failed" and basis == "exit_code":
            yield "failed", _fact("command", "命令退出码 %d" % a["exit_code"], basis, a)
        elif status == "failed" and basis == "tool_status":
            yield "failed", _fact("command", "工具调用未完成或被拦下", basis, a)
        elif cmd.startswith("git status --short") and re.search(r"(?m)^(?:\?\?|[ MADRCU]{2}) \S", result):
            yield "completed", _fact("workspace", "当时工作区有未提交变更", "git_status", a)
        elif a.get("running_result"):
            yield "pending", _fact("unconfirmed", "命令在记录中仍处于运行状态，未见最终结果", "missing", a)
        elif a["result_idx"] is None or ("execution" in a and status == "unknown"):
            yield "pending", _fact("unconfirmed", "命令缺少最终结果", "missing", a)
        return
    kind = "test" if test else "build"
    if re.search(r"[;&|\n\(\)<>]", cmd):
        yield "pending", _fact("compound", label + "处于复合命令中，单项结果待核对", "scope", a)
    elif test and (_NO_TESTS.search(result) or re.search(r"(?:^|\s)--(?:collect-only|version|help)(?:\s|$)", cmd)):
        yield "pending", _fact("unconfirmed", "未见实际运行测试的证据", "missing", a)
    elif status == "unknown":
        yield "pending", _fact("unconfirmed", label + "缺少可判定的结果", "missing", a)
    elif status == "ok" and (history.has_failure(result) or any(int(m[2]) for m in _STAT.finditer(result))):
        yield "pending", _fact("conflict", label + "状态与输出中的失败信息冲突", "conflict", a)
    elif status == "failed":
        msg = ("进程失败" if basis == "exit_code"
               else "调用未完成或被拦下" if basis == "tool_status"
               else "输出显示失败")
        yield "failed", _fact(kind, label + msg, basis, a)
    else:
        yield "completed", _fact(kind, label + ("进程正常退出" if basis == "exit_code" else "输出显示通过"), basis, a)


def _git_receipt(cmd, result):
    """命令和回执同时匹配才报告历史 Git 事实，不从 push 管道的退出码推断已发布。"""
    sub = re.search(r"(?:^|&&|;)\s*git\s+(commit|push|pull|status)\b", cmd)
    if not sub:
        return None
    if result.startswith("Stdout: "):
        result = result[8:].partition("\nStderr: ")[0]
    if sub[1] == "pull" and any(line.strip() == "Fast-forward" for line in result.splitlines()):
        return "git_pull", "当时收到 Git 快进回执"
    if sub[1] == "push" and re.search(r"(?m)^To \S+\r?\n\s+[0-9a-f]{7,40}\.\.[0-9a-f]{7,40}\s+\S+ -> \S+\s*$", result):
        return "git_push", "当时收到 Git 推送范围回执"
    if sub[1] == "status" and re.search(r"(?m)^## [^\s.][^\s]*\.\.\.\S+\r?$", result):
        return "git_tracking", "当时跟踪状态未显示领先或落后"
    if sub[1] == "commit" and re.search(r"(?m)^\[\S+ [0-9a-f]{7,40}\] ", result):
        return "git_commit", "当时收到本地提交回执"
    return None


def _patch(a, result, raw, request, workspace):
    """Codex apply_patch 闭环：补丁未捕获异常失败即脚本失败；正常完成且未报错才算写入线索。"""
    m = _PATCH_CALL.search(request)
    if not m:
        return
    a["files"] = history._PATCH_FILE.findall(m.group(1))
    label = _file(a["files"], workspace)
    raw_s = raw or ""
    res_s = result or ""
    if a["result_idx"] is None and a.get("execution", {}).get("state") != "exited":
        yield "pending", _fact("patch", label + " 有补丁请求，未见工具返回", "missing", a)
    elif ("Script failed" in raw_s or "apply_patch verification failed" in raw_s
          or "apply_patch verification failed" in res_s):
        yield "failed", _fact("write", label + " 补丁应用失败", "heuristic", a)
    elif ("Script completed" in raw_s or raw_s.strip() in ("Done", "Done!", "Success", "OK")
          or (a.get("execution", {}).get("state") == "exited" and "Script failed" not in res_s)) and \
            "verification failed" not in res_s and "Script error" not in res_s:
        if raw_s.strip() in ("Done", "Done!", "Success", "OK"):
            yield "completed", _fact("write", label + " 收到工具完成回执", "receipt", a)
        else:
            yield "completed", _fact("write", label + " 补丁脚本完成未报错（成功时工具无差异输出）", "heuristic", a)
    else:
        yield "pending", _fact("patch", label + " 有补丁请求，需核对写入结果", "missing", a)


def _poll_report(a, result):
    """包装脚本轮询输出里唯一的自检统计行：作为输出统计报告，但不冒充进程已正常退出。"""
    cmd = a["command"].strip()
    if cmd and history._LOG_READER.search(cmd):
        return
    stats = [tuple(map(int, m.groups())) for m in _STAT.finditer(result)]
    if len(stats) != 1:
        return
    total, failed = stats[0]
    if total <= 0:
        return
    text = "输出报告 %d 项检查，失败 %d 项" % (total, failed)
    section = "failed" if (failed or a["status"] == "failed") else "completed"
    yield section, _fact("report", text, "output", a)
    yield "pending", _fact("scope", "需核对脚本内进程实际检查的范围", "scope", a)


def _is_doc_patch(request):
    m = _PATCH_CALL.search(request)
    if not m:
        return False
    files = history._PATCH_FILE.findall(m.group(1))
    return bool(files) and all(p.strip().lower().endswith((".md", ".rst")) for p in files)


def _agy_edit_receipt(tool, files, result):
    if len(files) != 1:
        return False
    fp = files[0]
    text = result.strip()
    if tool == "write_file":
        return text == "Created file."
    if tool == "edit_file":
        return bool(re.fullmatch(
            r"(?:Made \d+ replacements?|Applied \d+ edits? \(\d+ replacements?\)) in "
            + re.escape(fp)
            + r"(?: starting at line \d+)?(?: \(\+\d+/-\d+ lines\))?\.",
            text))
    return False


def _wb_write_receipt(tool, files, result):
    """WorkBuddy 写回执中的路径分隔符/盘符大小写可能与调用参数不同，按文件等价比较。"""
    prefix = {"edit": "Successfully edited file: ",
              "write": "Successfully created and wrote to new file: "}.get(tool.casefold())
    if not prefix or len(files) != 1:
        return False
    text = result.strip()
    if not text.startswith(prefix):
        return False
    got, want = text[len(prefix):], files[0]
    if got == want:
        return True
    if re.match(r"^[A-Za-z]:[\\/]", got) and re.match(r"^[A-Za-z]:[\\/]", want):
        return got.replace("\\", "/").casefold() == want.replace("\\", "/").casefold()
    return False


def _operation(a, result, request, raw="", workspace=""):
    if a.get("execution", {}).get("state") == "ambiguous":
        yield "pending", _fact("ambiguous", "异步编号冲突，退出结果无法归属", "conflict", a)
    elif a["operation"] == "write":
        label = _file(a["files"], workspace)
        if a["status"] == "failed":
            yield "failed", _fact("write", label + " 写入失败", a["status_basis"], a)
        elif history.has_failure(result):
            yield "pending", _fact("write", label + " 返回含失败信息", "conflict", a)
        elif _DIFF.search(result) and re.search(r"(?m)^[+-][^+-]", result):
            yield "completed", _fact("write", label + " 返回修改差异", "diff", a)
        elif a["src"] == "workbuddy" and _wb_write_receipt(a["tool"], a["files"], result):
            if "/.workbuddy/memory/" in ("/" + a["files"][0].replace("\\", "/")):
                yield "completed", _fact("note", "收到本地记忆文件编辑回执", "receipt", a)
            elif a["files"][0].lower().endswith((".md", ".rst")):
                yield "completed", _fact("document", "收到文档写入回执", "receipt", a)
            else:
                yield "completed", _fact("write", label + " 收到编辑回执", "receipt", a)
        elif a["src"] == "antigravity" and _agy_edit_receipt(a["tool"], a["files"], result):
            if a["files"][0].lower().endswith((".md", ".rst")):
                yield "completed", _fact("document", "收到文档写入回执", "receipt", a)
            elif a["tool"] == "edit_file":
                yield "completed", _fact("write", label + " 收到编辑回执", "receipt", a)
            else:
                yield "completed", _fact("write", label + " 收到工具完成回执", "receipt", a)
        elif result.strip() in ("Done", "Done!", "Success", "OK"):
            yield "completed", _fact("write", label + " 收到工具完成回执", "receipt", a)
        elif a["status"] == "ok" and a["status_basis"] == "tool_ok":
            yield "completed", _fact("write", label + " 工具返回未见错误", "tool_ok", a)
        elif a["status"] == "ok":
            yield "completed", _fact("write", label + " 写入进程正常退出，未见错误输出",
                                     a["status_basis"], a)
        else:
            yield "pending", _fact("write", label + " 写入未确认", "missing", a)
    elif a["operation"] == "shell":
        yield from _check(a, result)
    elif a["src"] == "codex" and a["tool"] == "exec" and "apply_patch" in request:
        yield from _patch(a, result, raw, request, workspace)
    elif "execution" in a:
        run = a["execution"]
        if run["state"] != "exited":
            reported_poll = False
            if a["src"] == "codex" and run["state"] in ("pending", "unknown") and result:
                rows = list(_poll_report(a, result))
                if rows:
                    reported_poll = True
                    yield from rows
            if reported_poll:
                return
            if a.get("running_result"):
                yield "pending", _fact("unconfirmed", "命令在记录中仍处于运行状态，未见最终结果", "missing", a)
            else:
                yield "pending", _fact("unconfirmed", "未定位异步进程退出结果", "missing", a)
            return
        stats = [tuple(map(int, m.groups())) for m in _STAT.finditer(result)]
        reported_failure = False
        if stats:
            if len(stats) != 1 or not stats[0][0] or stats[0][1] > stats[0][0]:
                yield "pending", _fact("conflict", "检查统计不唯一或计数异常，需核对完整输出", "conflict", a)
            else:
                total, failed = stats[0]
                text = "输出报告 %d 项检查，失败 %d 项" % (total, failed)
                reported_failure = failed > 0
                if failed or run["exit_code"] or history.has_failure(result):
                    section = "failed" if failed else "pending"
                else:
                    section = "completed"
                yield section, _fact("report", text, "output", a)
        if run["exit_code"] and not reported_failure:
            yield "failed", _fact("process", "脚本内进程退出码 %d" % run["exit_code"], "exit_code", a)
        if stats or any(step.get("via") == "session_hint" for step in run["steps"]):
            yield "pending", _fact("scope", "需核对脚本内进程实际检查的范围", "scope", a)
    elif a["status"] == "failed":
        msg = "工具调用未完成或被拦下" if a["status_basis"] == "tool_status" else "工具返回非零退出码"
        yield "failed", _fact("tool", msg, a["status_basis"], a)
    elif a["src"] == "codex" and a["tool"] == "exec" and result and not a.get("poll_step"):
        yield from _poll_report(a, result)


_METRIC = re.compile(r"(?i)(?<![a-z])(?:p50|p95|p99|fps|rss|cpu)(?![a-z])")


_TEMP_PREFIXES = ("/tmp/", "/var/tmp/", "/private/tmp/")
_TEMP_PATH_RX = re.compile(r"(?<![\w./-])(/(?:private/)?(?:var/)?tmp/[\w./-]+)")
_SHELL_SEG_RX = re.compile(r"(?:&&|\|\||[;|\n])")
_NON_EXEC_HEADS = frozenset((
    "cat", "head", "tail", "less", "more", "grep", "rg", "egrep", "fgrep", "sed", "awk",
    "rm", "unlink", "mv", "cp", "ln", "ls", "stat", "wc", "chmod", "chown", "touch",
    "echo", "printf", "git", "diff", "readlink", "realpath", "dirname", "basename", "file",
))


def _temp_script_paths(files, workspace):
    """仅当全部写入路径都在工作区外且位于标准临时目录时返回规范化路径集合。"""
    if not files or not workspace:
        return ()
    root = workspace_key(workspace)
    out = []
    for raw in files:
        norm = raw.replace("\\", "/")
        if not norm.startswith("/") or ".." in norm.split("/"):
            return ()
        key = workspace_key(norm)
        if in_dir(key, root) or not norm.startswith(_TEMP_PREFIXES):
            return ()
        out.append(norm)
    return tuple(out)


def _exec_temp_paths(cmd):
    """提取 shell 命令中实际执行（而非查看/删除/打印）的临时脚本绝对路径。"""
    if not cmd or "/tmp/" not in cmd:
        return set()
    found = set()
    for seg in _SHELL_SEG_RX.split(cmd):
        toks = seg.strip().split()
        while toks and (re.fullmatch(r"[A-Za-z_]\w*=.*", toks[0]) or toks[0] in ("env", "time", "nice", "sudo")):
            toks = toks[1:]
        if not toks:
            continue
        head = toks[0].rsplit("/", 1)[-1].lower()
        if head in _NON_EXEC_HEADS:
            continue
        for m in _TEMP_PATH_RX.finditer(seg):
            path = m.group(1)
            if ".." not in path.split("/"):
                found.add(path)
    return found


def _strip_quoted(text):
    cleaned = _FENCED_CODE.sub("\n", text or "")
    lines = [ln for ln in cleaned.splitlines() if not ln.lstrip().startswith(">")]
    return _INLINE_CODE.sub(" ", "\n".join(lines))


def _claim_negated(clause, start):
    # 只检查最近一个逗号/冒号之后的局部前缀，避免“未发现异常，全部测试通过”被误判为否定。
    prefix = clause[:start]
    cut = max(prefix.rfind("，"), prefix.rfind(","), prefix.rfind("："), prefix.rfind(":"))
    local = prefix[cut + 1:] if cut >= 0 else prefix
    return bool(_CLAIM_NEG_ZH.search(local[-12:]) or _CLAIM_NEG_EN.search(local[-32:]))


def _extract_claim_spans(text):
    """从助手正文抽取 (claim_type, clause_excerpt)，排除代码块、引用、问句、假设与否定。"""
    cleaned = _strip_quoted(text)
    if not cleaned.strip():
        return []
    found = []
    seen = set()
    # 保留句末标点以识别问句。
    pos = 0
    for m in _CLAIM_SEP.finditer(cleaned):
        sep = m.group(0)
        raw_clause = cleaned[pos:m.start()].strip()
        pos = m.end()
        if not raw_clause or "?" in sep or "？" in sep:
            continue
        _scan_claim_clause(raw_clause, found, seen)
    tail = cleaned[pos:].strip()
    if tail:
        _scan_claim_clause(tail, found, seen)
    return found


def _scan_claim_clause(clause, found, seen):
    if _CLAIM_QUESTION.search(clause) or _CLAIM_CONDITIONAL.search(clause):
        return
    for ctype, rx in _CLAIM_PATTERNS:
        if ctype in seen:
            continue
        for m in rx.finditer(clause):
            if _claim_negated(clause, m.start()):
                continue
            seen.add(ctype)
            found.append((ctype, clause))
            break


def _evaluate_claim(ctype, ev, groups, *, other_part=False, reply_part=None):
    """结合主分片/单会话操作证据给出 verified/unverified/contradicted/stale。"""
    if other_part:
        where = ("最新答复在分片 %d，" % reply_part) if reply_part else ""
        return ("unverified", [], [],
                "操作证据仅来自主分片，%s%s" % (where, _UNVERIFIED_REASON))
    last_write = ev["last_write"]
    if ctype == "test":
        failed = ev["failed_tests"]
        if failed:
            refs = sorted({i for r in failed for i in r["refs"]})
            reason = ("可见记录中测试状态与输出中的失败信息冲突"
                      if any(r["kind"] == "conflict" for r in failed)
                      else "可见记录中仍有未复测通过的失败检查")
            return "contradicted", refs, [], reason
        last_pass = ev["last_pass"]
        if not last_pass:
            return "unverified", [], [], _UNVERIFIED_REASON
        if last_write and last_write["refs"][-1] > last_pass["refs"][0]:
            refs = sorted(set(last_pass["refs"] + last_write["refs"]))
            overlap = last_write["refs"][-1] < last_pass["refs"][-1]
            reason = "测试启动后仍有改动，需核对覆盖范围" if overlap else "最后写入发生在测试通过之后"
            return "stale", refs, [], reason
        return "verified", list(last_pass["refs"]), list(ev["retried_tests"]), "可见记录中有改后测试通过证据"
    if ctype == "build":
        failed = ev["failed_builds"]
        if failed:
            refs = sorted({i for r in failed for i in r["refs"]})
            reason = ("可见记录中构建状态与输出中的失败信息冲突"
                      if any(r["kind"] == "conflict" for r in failed)
                      else "可见记录中仍有未复测通过的失败构建")
            return "contradicted", refs, [], reason
        last_build = ev["last_build"]
        if not last_build:
            return "unverified", [], [], _UNVERIFIED_REASON
        if last_write and last_write["refs"][-1] > last_build["refs"][0]:
            refs = sorted(set(last_build["refs"] + last_write["refs"]))
            return "stale", refs, [], "最后写入发生在构建通过之后"
        return "verified", list(last_build["refs"]), list(ev["retried_builds"]), "可见记录中有改后构建通过证据"
    if ctype == "push":
        push = ev["last_push"]
        commit = ev["last_commit"]
        if ev["failed_pushes"] and (not push or ev["failed_pushes"][-1]["refs"][-1] > push["refs"][-1]):
            refs = sorted({i for r in ev["failed_pushes"] for i in r["refs"]})
            return "contradicted", refs, [], "可见记录中推送命令失败且未见后续推送回执"
        if not push:
            return "unverified", [], [], _UNVERIFIED_REASON
        if commit and commit["refs"][0] > push["refs"][-1]:
            return "stale", sorted(set(push["refs"] + commit["refs"])), [], "推送回执后又有新的本地提交"
        return "verified", list(push["refs"]), [], "可见记录中收到 Git 推送范围回执"
    if ctype == "commit":
        commit = ev["last_commit"]
        if not commit:
            return "unverified", [], [], _UNVERIFIED_REASON
        if last_write and last_write["refs"][-1] > commit["refs"][0]:
            return "stale", sorted(set(commit["refs"] + last_write["refs"])), [], "提交回执后仍有代码写入"
        return "verified", list(commit["refs"]), [], "可见记录中收到本地提交回执"
    if ctype == "ci":
        if ev["ci_fails"]:
            refs = sorted({i for r in ev["ci_fails"] for i in r["refs"]})
            return "contradicted", refs, [], "可见 CI 日志含失败信息（需同时核对对应提交）"
        return "unverified", [], [], "仅日志查询不足以确认当前提交 CI 通过（不表示未发生）"
    return "unverified", [], [], _UNVERIFIED_REASON


def _redact_sensitive(text):
    parts = re.split(r"(\s+)", text)
    for i, tok in enumerate(parts):
        core = tok.strip(".,;:'\"()[]{}<>")
        if core and _SENSITIVE.search(core) and ("/" in core or "\\" in core or "." in core):
            parts[i] = tok.replace(core, "[已隐去]")
    return "".join(parts)


def _format_claim_row(ctype, clause, target_ref, status, ev_refs, retry_refs, reason, ws, ctx_budget):
    row = dict(type=ctype, status=status, evidence_refs=ev_refs, reason=reason)
    if retry_refs:
        row["retry_refs"] = retry_refs
    if "part" in target_ref:
        row.update(refs=[], part=target_ref["part"], idx=target_ref["idx"])
    else:
        row["refs"] = list(target_ref["refs"])
    if ctx_budget:
        text = _redact_sensitive(_clean_excerpt(clause, min(120, ctx_budget), ws))
        row["text"] = text or _CLAIM_SAFE_LABELS.get(ctype, "助手完成陈述")
    else:
        row["text"] = _CLAIM_SAFE_LABELS.get(ctype, "助手完成陈述")
    return row


def _collect_evidence(d, goal=None, workspace=""):
    ctx, session = d["ctx"], d["s"]
    actual_ws = workspace or session.get("ws") or ""
    groups = {"completed": [], "failed": [], "pending": []}
    last_action = last_pass = last_build = None
    last_push = last_commit = None
    code_writes, cleared_writes = [], set()
    failed_tmp_cmds = []
    failed_pushes = []
    last_ci_end = local_log = None
    failed_checks = {}
    retried_tests, retried_builds = [], []
    perf = goal and goal["text"] == "复核性能与实测基线"
    historical = measurement = None
    for a, final in history.action_evidence(session, ctx, unwrap=True):
        last_action = a
        j = a["result_idx"]
        raw = ctx[j]["t"] if j is not None else ""
        result = final if final is not None else raw
        ran_tmp_ok = (a["operation"] == "shell" and a["status"] == "ok" and a["exit_code"] == 0
                      and _exec_temp_paths(a["command"]))
        if ran_tmp_ok:
            for w_item, w_tmps in code_writes:
                if w_tmps and w_item["refs"][-1] < a["idx"] and set(w_tmps).issubset(ran_tmp_ok):
                    cleared_writes.add(id(w_item))
            still_open = []
            for f_item, f_tmps in failed_tmp_cmds:
                if f_item["refs"][-1] < a["idx"] and (f_tmps & ran_tmp_ok):
                    if not f_item.get("retry_refs"):
                        f_item["retry_refs"] = _refs(a)
                else:
                    still_open.append((f_item, f_tmps))
            failed_tmp_cmds = still_open
        # CI 日志之后的本地提交清单可用于对照。它不能证明 CI 测过其中任何提交。
        if (last_ci_end is not None and a["idx"] > last_ci_end and j is not None
                and a["operation"] == "shell" and a["status"] != "failed"
                and _LOCAL_LOG.fullmatch(a["command"].strip())
                and re.search(r"(?m)^(?:Stdout: )?[0-9a-f]{7,64}[ \t]+\S", result)):
            local_log = a
        if (perf and a["operation"] == "shell" and a["status"] == "ok"
                and len(set(m.lower() for m in _METRIC.findall(result))) >= 2):
            if re.search(r"(?:^|&&|;)\s*git\s+show\b", a["command"]):
                historical = a
            elif (not history._LOG_READER.search(a["command"])
                  and re.search(r"(?i)\bp(?:50|95|99)\b", result)
                  and re.search(r"\d+\.\d+", result)):
                measurement = a
        is_push_cmd = (a["operation"] == "shell"
                       and bool(re.search(r"(?:^|&&|;)\s*git\s+push\b", a["command"])))
        if is_push_cmd and a["status"] == "failed":
            failed_pushes.append(_fact("git_push", "Git 推送命令失败", a["status_basis"], a))
        for section, item in _operation(a, result, ctx[a["idx"]]["t"], raw, workspace):
            if item["kind"] in ("write", "patch", "document"):
                # 只用于本次请求去重。不可按脱敏后的文案猜测是同一个文件。
                item["_files"] = tuple(a["files"]) or (a["idx"],)
            groups[section].append(item)
            if item["kind"] == "ci_log":
                last_ci_end, local_log = item["refs"][-1], None
            if item["kind"] == "git_push" and section == "completed":
                last_push = item
            if item["kind"] == "git_commit" and section == "completed":
                last_commit = item
            if item["kind"] == "write" and section == "completed":
                if not (a["src"] == "codex" and a["tool"] == "exec" and _is_doc_patch(ctx[a["idx"]]["t"])):
                    code_writes.append((item, _temp_script_paths(a["files"], actual_ws)))
            if a["operation"] == "shell" and section == "failed":
                f_tmps = _exec_temp_paths(a["command"])
                if f_tmps:
                    failed_tmp_cmds.append((item, f_tmps))
            if item["kind"] in ("test", "build"):
                if section == "failed":
                    failed_checks.setdefault(a["command"], []).append(item)
                if section == "completed":
                    if item["kind"] == "test":
                        last_pass = item
                    else:
                        last_build = item
                    for previous in failed_checks.pop(a["command"], []):
                        if previous["refs"][-1] < a["idx"]:
                            previous["retry_refs"] = item["refs"]
                            if item["kind"] == "test":
                                retried_tests.extend(previous["refs"])
                            else:
                                retried_builds.extend(previous["refs"])
                        else:
                            # 两个进程重叠，第二次启动早于第一次失败。保留到真正的后续复测。
                            failed_checks.setdefault(a["command"], []).append(previous)
            elif item["kind"] == "report" and section == "completed":
                last_pass = item
    last_write = next((w_item for w_item, _ in reversed(code_writes) if id(w_item) not in cleared_writes), None)
    open_failed = [item for rows in failed_checks.values() for item in rows]
    failed_tests = ([item for item in open_failed if item["kind"] == "test"]
                    + [item for item in groups["failed"] if item["kind"] == "report" and not item.get("retry_refs")]
                    + [item for item in groups["pending"] if item["kind"] == "conflict" and item["text"].startswith("本地测试")])
    failed_builds = ([item for item in open_failed if item["kind"] == "build"]
                     + [item for item in groups["pending"] if item["kind"] == "conflict" and item["text"].startswith("构建")])
    ci_fails = [item for item in groups["pending"] if item["kind"] == "ci_log" and "失败信息" in item["text"]]
    evidence = dict(
        last_action=last_action, last_pass=last_pass, last_build=last_build,
        last_write=last_write, last_push=last_push, last_commit=last_commit,
        failed_checks=failed_checks, failed_tests=failed_tests, failed_builds=failed_builds,
        failed_pushes=failed_pushes, retried_tests=sorted(set(retried_tests)),
        retried_builds=sorted(set(retried_builds)), ci_fails=ci_fails,
        local_log=local_log, historical=historical, measurement=measurement,
    )
    return groups, evidence


def claims(d, *, goal=None, workspace="", target_reply=None, context_chars=120, other_part=False,
           groups=None, evidence=None):
    """抽取最近一条含断言（或指定的 target_reply）的助手消息里的结构化声明与核验状态。"""
    ctx = d["ctx"]
    actual_ws = workspace or d["s"].get("ws") or ""
    if groups is None or evidence is None:
        groups, evidence = _collect_evidence(d, goal, workspace)
    if target_reply is not None:
        candidates = [target_reply]
    else:
        candidates = [dict(refs=[i], text=ctx[i]["t"])
                      for i in range(len(ctx) - 1, -1, -1) if ctx[i]["k"] == "assistant"]
    for ref in candidates:
        spans = _extract_claim_spans(ref.get("text") or "")
        if not spans:
            continue
        rows = []
        for ctype, clause in spans:
            status, ev_refs, retry_refs, reason = _evaluate_claim(
                ctype, evidence, groups, other_part=other_part, reply_part=ref.get("part"))
            rows.append(_format_claim_row(ctype, clause, ref, status, ev_refs, retry_refs,
                                          reason, actual_ws, context_chars))
        return rows
    return []


def _observations(d, goal=None, workspace=""):
    ctx = d["ctx"]
    groups, ev = _collect_evidence(d, goal, workspace)
    last_action, last_pass, last_write = ev["last_action"], ev["last_pass"], ev["last_write"]
    local_log, historical, measurement = ev["local_log"], ev["historical"], ev["measurement"]
    pending = groups["pending"]
    if local_log:
        pending.append(_fact("ci_revision", "可对照本地提交列表，CI 所测版本仍待核实", "scope", local_log))
    if historical and measurement and historical["idx"] < measurement["idx"]:
        pending.append(dict(kind="baseline", text="历史指标与后续测量需核对版本和条件", basis="scope",
                            refs=_refs(historical) + _refs(measurement)))
    if last_write and (not last_pass or last_write["refs"][-1] > last_pass["refs"][0]):
        refs = (last_pass["refs"] if last_pass else []) + last_write["refs"]
        overlap = last_pass and last_write["refs"][-1] < last_pass["refs"][-1]
        text = "测试启动后仍有改动，需核对覆盖范围" if overlap else "有写入记录，未见改后测试通过"
        pending.append(dict(kind="recheck", text=text, basis="scope",
                            refs=sorted(set(refs))))
    for i in range(len(ctx)-1, -1, -1):
        if ctx[i]["k"] == "assistant" and re.search(r"旧代码|上一版代码|旧提交", ctx[i]["t"]):
            if any(r["kind"] == "ci_log" and r["refs"][-1] < i for r in pending):
                pending.append(dict(kind="claim", text="助手提到旧版本，需核实提交关联", basis="assistant", refs=[i]))
                break
        if ctx[i]["k"] != "assistant":
            continue
        found = claims(d, goal=goal, workspace=workspace,
                       target_reply=dict(refs=[i], text=ctx[i]["t"]), context_chars=0,
                       groups=groups, evidence=ev)
        if not found:
            continue
        # 同条回复可能同时包含多项断言（如“已推送且测试通过”），全部校验后再决定是否提示，
        # 避免已推送回执短路掩盖未印证或失败的测试说法；仍按每条消息汇总为一条待验证项。
        open_claims = [c for c in found if c["status"] != "verified"]
        if open_claims:
            only_test = all(c["type"] == "test" for c in open_claims)
            msg = ("助手称测试通过，但可见记录中未见能印证该说法的结果（不表示未发生）"
                   if only_test else
                   "助手报告已完成，可见记录中未见能印证该说法的结果（不表示未发生）")
            pending.append(dict(kind="claim", text=msg, basis="assistant", refs=[i]))
        break
    if last_action and last_action["operation"] in ("write", "shell") and not any(groups.values()):
        pending.append(_fact("unconfirmed", "仅有操作线索，未确认验证结果", "missing", last_action))
    return groups


# 优先保留能改变下一步的证据。各组独立保留历史，不用后来一次通过抹去失败。
_PRIORITY = {"conflict": 10, "ambiguous": 10, "ci_log": 9, "ci_revision": 5, "recheck": 8, "report": 7, "test": 6, "write": 6,
             "baseline": 8, "document": 6, "git_pull": 7,
             "git_push": 9, "git_tracking": 8, "git_commit": 6, "blocked": 5,
             "build": 5, "compound": 5, "scope": 4, "log": 4, "patch": 3, "claim": 3, "unconfirmed": 2}
_NEXT = {
    "baseline": "核对上次实测版本、测量条件和指标差异",
    "ci_log": "核对 CI 对应的提交是否包含这次改动",
    "log": "核对日志来源及失败发生的时间",
    "conflict": "对照进程状态和完整输出",
    "recheck": "核对最后改动后是否已复测",
    "write": "核对写入结果和当前工作区",
    "patch": "核对补丁是否实际写入",
    "claim": "查找助手说法对应的执行结果",
    "scope": "核对启动脚本和实际检查范围",
    "compound": "核对复合命令中各步骤的结果",
}


_CHECK_COMMANDS = ("git status --short", "git log -3 --oneline", "git diff --stat")


_CITATION_BLOCK = re.compile(r"<oai-mem-citation>[\s\S]*?</oai-mem-citation>")
_RELAY_PREFIX = "[本消息由WorkBuddy代为输入]"


def _clean_excerpt(text, cap, ws=""):
    text = text.strip()
    if text.startswith("<user_query>") and text.endswith("</user_query>"):
        text = text[len("<user_query>"):-len("</user_query>")].strip()
    if "<cb_summary>" in text:
        return ""
    text = _CITATION_BLOCK.sub("", text).replace(_RELAY_PREFIX, "")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", text)
    text = " ".join(text.split())
    root = (ws or "").strip().rstrip("/")
    if len(root) >= 4 and root != ".":
        text = text.replace(root, ".")
    return history.excerpt(text, cap)


def _evidence_snippet(ctx, row, ws, limit=240):
    """为待验证项附一段安全原文摘要，减少 Agent 再次点块号的往返。"""
    refs = row.get("refs") or []
    if not refs or not (0 <= refs[-1] < len(ctx)):
        return None
    raw = ctx[refs[-1]].get("t") or ""
    if not raw.strip():
        return None
    text = _clean_excerpt(raw, limit, ws)
    if not text:
        return None
    # 只隐去疑似敏感路径，避免 "token" 等普通词误伤整段摘要。
    return _redact_sensitive(text)


def _session_status(d, ctx, host, excerpts):
    """在同一快照上核验状态。跨片时只关联已经归属到最新轮次的消息。"""
    session = d["s"]
    multi = session["src"] == "codex" and session.get("_parts", 1) > 1
    messages = {} if multi else None
    joined = None
    snapshot = dict(d, meta=d.get("meta", {}))
    try:
        if multi and hasattr(host, "STORE"):
            joined = codex_parts.collect(host.STORE, session)
            snapshot.update(s=joined["target"], _joined=joined)
            if codex_parts.snapshot_change(joined):
                raise codex_parts.Incomplete("unstable_snapshot")
        doc = turn_status.status(snapshot, {})
        data = doc["data"]
        if multi and data["status"] != "unknown":
            latest = joined["rows"][-1]
            if excerpts:
                messages = codex_parts.handoff_messages(joined, ctx)
            if codex_parts.snapshot_change(joined):
                raise codex_parts.Incomplete("unstable_snapshot")
    except codex_parts.Incomplete as exc:
        data = {"status": "unknown", "reason": str(exc)}
        messages = {}
        joined = None
    except (KeyError, ValueError, OSError, RuntimeError):
        data = {"status": "unknown", "reason": "unstable_snapshot"}
        messages = {}
        joined = None
    if data["status"] != "unknown":
        refs = [i for i in data["refs"] if 0 <= i < len(ctx)]
        hint = "inferred" if str(data.get("basis") or "").startswith("inferred_") else "native"
        status = dict(key=data["status"], hint=hint, refs=refs[:2])
        if multi and joined is not None:
            start_p = latest.get("start_part")
            end_p = latest.get("end_part")
            src_p = end_p if latest["end"] else start_p
            if src_p is not None:
                status["source_part"] = src_p + 1
            if start_p is not None and end_p is not None and start_p != end_p:
                status["start_part"] = start_p + 1
            if (src_p != joined["main"]
                    or not latest["last_user"] or latest["last_user"][0] != joined["main"]
                    or (latest["reply"] and latest["reply"][0] != joined["main"])):
                status["other_part"] = True
        return status, messages, joined
    reason = data.get("reason") or "no_terminal_signal"
    status = dict(key="unknown", hint="empty", refs=[], reason=reason)
    if multi or reason == "unverified_parts":
        status["other_part"] = True
        return status, {}, joined
    for i in range(len(ctx)-1, -1, -1):
        b = ctx[i]
        if b["k"] == "assistant" and b["t"].strip():
            status.update(hint="assistant_tail", refs=[i])
            break
        if b["k"] == "user" and _request(ctx, [i])[0] is not None:
            status.update(hint="user_tail", refs=[i])
            break
    return status, messages, joined


def _context_block(ctx, status, ws, budget, messages=None):
    """分片编号只在其所属分片内有效。主详情中的旧答复不补位。"""
    if messages is not None:
        users = [messages["user"]] if "user" in messages else []
        reply = messages.get("assistant")
    else:
        users, reply = [], None
        for i in range(len(ctx)-1, -1, -1):
            b = ctx[i]
            if b["k"] == "assistant" and not users and not reply and b["t"].strip():
                if status["hint"] not in ("native", "inferred") or i in status["refs"]:
                    reply = dict(refs=[i], text=b["t"])
            if b["k"] == "user" and _request(ctx, [i])[0] is not None:
                users.append(dict(refs=[i], text=b["t"]))
                if len(users) == 3:
                    break
        users.reverse()
    # 先给最新请求留空间，短请求未用完的额度留给助手答复。
    user_budget = budget * 3 // 5 if reply else budget
    used, rows = 0, []
    for i, row in enumerate(reversed(users)):
        remaining = user_budget - used
        cap = remaining if remaining < len(users)-i else min(240, remaining // (len(users)-i))
        t = _clean_excerpt(row["text"], cap, ws)
        if t:
            rows.append(dict(row, text=t))
            used += len(t)
    if reply:
        t = _clean_excerpt(reply["text"], budget-used, ws)
        reply = dict(reply, text=t) if t else None
        used += len(t)
    return list(reversed(rows)), reply, used


def _file_label(row):
    """只在条目以文件名开头且后接正文时返回该文件名；纯句式条目返回空串。"""
    if not row or row.get("kind") not in ("write", "patch"):
        return ""
    head, sep, _ = row["text"].partition(" ")
    if not sep or head in ("文件", "目标文件"):
        return ""
    return head


def _refine_next(item, groups):
    """next 的 kind / refs 保持证据口径不变，中文 text 补上具体文件或 CI 锚点。"""
    text = item["text"]
    if text in ("按请求和编号核对每次轮询的归属", "推送已有历史回执，先核对当前分支和工作区"):
        return text
    pending, failed, completed = groups["pending"], groups["failed"], groups["completed"]
    kind = item["kind"]
    if kind == "ci_log":
        row = next((r for r in pending if r["kind"] == "ci_log"), None)
        m = re.match(r"^(CI 运行 [0-9]+|CI) 的", row["text"]) if row else None
        return "核对 %s 实际测试的提交是否包含本次改动（日志原文见引用块）" % (m.group(1) if m else "CI")
    if kind == "recheck":
        # recheck 还可能含上次测试的引用，不能借用其他写入的文件名。
        write = next((r for r in completed if r["kind"] == "write"
                      and set(r["refs"]).issubset(item["refs"])), None)
        target = _file_label(write) or "最后写入的文件"
        return "核对 %s 改动后是否已复测，必要时补跑验证" % target
    if kind == "patch":
        row = next((r for r in pending if r["kind"] == "patch"), None)
        label = _file_label(row) or "目标文件"
        return "%s 仅见补丁请求未见写入结果，核对引用块结果与 git diff 确认是否已落盘" % label
    if kind == "claim":
        open_fail = any(not r.get("retry_refs") for r in failed)
        if open_fail:
            return "助手声称已完成，但仍有未复测通过的失败项，先读引用块中的失败输出"
        return "助手结论称已完成，但可见记录中未见能印证该说法的结果（不表示未发生），核对引用块原文或运行下方只读核对命令"
    if kind == "write":
        row = next((r for r in pending if r["kind"] == "write"), None)
        label = _file_label(row) or "目标文件"
        return "%s 的写入结果尚未确认，核对引用块结果与当前文件内容" % label
    if kind == "conflict":
        return "退出码与输出文本不一致，读引用块完整返回找出实际失败项"
    if kind == "compound":
        return "命令含管道或串联步骤，按引用块逐项核对各步骤退出码"
    if kind == "log":
        return "引用块来自日志读取而非本次执行，核对日志时间与原始测试记录"
    if kind == "failure":
        return "失败的检查尚未见同命令复测通过，先读引用块失败原因再定复测范围"
    if kind == "baseline":
        return "前后性能数字对应的版本与测量条件需对齐，核对引用块的实测环境"
    if kind == "scope":
        return "脚本内进程的检查范围不明，核对引用块实际运行的范围"
    if kind == "missing":
        if pending and "仍处于运行状态" in pending[0].get("text", ""):
            return "有命令在记录结束时仍在运行，先结合助手结论确认它是否属于当前任务"
        if pending and pending[0]["kind"] == "unconfirmed" and not failed and not completed:
            return "先阅读上方助手结论与对话简报，按需回查引用块确认未完成的操作"
        if pending and pending[0]["kind"] == "unconfirmed":
            return "引用块中的操作缺少可判定的最终结果，读原始返回确认是否完成"
        return "引用块中的操作缺少最终结果，核对原始返回后再决定是否重跑"
    return text


def _next(groups, goal):
    pending = groups["pending"]
    push = next((r for r in groups["completed"] if r["kind"] == "git_push"), None)
    tracking = next((r for r in groups["completed"] if r["kind"] == "git_tracking"), None)
    if (push and tracking and tracking["refs"][0] > push["refs"][-1]
            and (not goal or goal["refs"][0] < push["refs"][0])
            and not any(r["refs"][-1] > push["refs"][-1] and r is not tracking
                        for group in groups.values() for r in group)):
        return {"text": "推送已有历史回执，先核对当前分支和工作区", "refs": push["refs"] + tracking["refs"],
                "kind": "workspace"}
    if pending and pending[0]["kind"] == "ambiguous":
        return {"text": "按请求和编号核对每次轮询的归属", "refs": pending[0]["refs"], "kind": "missing"}
    failed = next((a for a in groups["failed"] if not a.get("retry_refs")), None)
    if (push and not pending and (not failed or failed["refs"][-1] < push["refs"][0])
            and goal and goal["text"] in ("核对 Git 推送", "核对清理和 Git 推送")):
        return {"text": "已收到推送回执，核对目标分支和提交范围", "kind": "workspace", "refs": push["refs"]}
    if pending and pending[0]["kind"] in _NEXT and not (failed and pending[0]["kind"] == "claim"):
        row = pending[0]
        return {"text": _NEXT[row["kind"]], "refs": row["refs"], "kind": row["kind"]}
    if failed:
        return {"text": "核对失败原因及后续复测范围", "refs": failed["refs"], "kind": "failure"}
    if pending:
        return {"text": "查找缺失的执行结果", "refs": pending[0]["refs"], "kind": "missing"}
    if groups["completed"]:
        return {"text": "对照当前工作区与历史结果", "refs": groups["completed"][0]["refs"], "kind": "workspace"}
    return {"text": "核对任务目标和已有证据", "refs": goal["refs"] if goal else [], "kind": "goal"}


_RESUME = re.compile(r"^(?:请|帮我|麻烦你)?(?:继续|接着|接续|复测|重跑|resume\b|continue\b|rerun\b)"
                     r"|(?:刚才|上次|上一轮|之前的)(?:的)?(?:改动|修改|测试|验证|任务|问题)"
                     r"|^(?:好了[吗么没]|怎么样了|进展如何|再(?:测|试|跑)(?:一下|一次|一遍)|done yet)[?？。！!]*$", re.I)


def _focus(ctx, goal, groups):
    """最近请求优先。明确接续时带上前一段，CI 版本核对保留对应日志。"""
    if not goal:
        return groups
    start = goal["refs"][0]
    text = history.clean_user_text(ctx[start]["t"])
    if _RESUME.search(text):
        start = _request(ctx, range(start-1, -1, -1))[0] or 0
    current = {name: [r for r in rows if r["refs"][-1] >= start] for name, rows in groups.items()}
    if (any(r["kind"] == "ci_revision" for r in current["pending"])
            and not any(r["kind"] == "ci_log" for r in current["pending"])):
        log = next((r for r in groups["pending"] if r["kind"] == "ci_log"), None)
        if log:
            current["pending"].insert(0, log)
    return current


def _recommend(current, goal, status):
    if status.get("other_part"):
        if status["key"] == "unknown":
            return dict(kind="workspace", refs=goal["refs"] if goal else [],
                        text="分片未核实，先对照主分片记录和当前工作区")
        return dict(kind="turn", refs=[], text="先核对最新轮次，主分片的操作仅供回查")
    if status["key"] == "running":
        return dict(kind="turn", refs=status["refs"], text="本轮尚无结束记录，先确认进展再接手")
    if status.get("reason") == "unstable_snapshot":
        return dict(kind="turn", refs=status["refs"], text="记录不完整或正在变化，刷新后再核对")
    if goal and not any(current.values()):
        if status["hint"] == "assistant_tail":
            return dict(kind="reply", refs=status["refs"], text="先看最新回复，核对是否回应了最近请求")
        if status["key"] == "completed" and len(status["refs"]) > 1:
            return dict(kind="reply", refs=status["refs"][-1:], text="核对本轮答复与最近请求")
        return dict(kind="goal", refs=goal["refs"], text="先读最近请求，核对本轮进展")
    first = _next(current, goal)
    first["text"] = _refine_next(first, current)
    return first


def _main_part_range(ctx, groups):
    stamps = []
    for rows in groups.values():
        for row in rows:
            for idx in row.get("refs") or ():
                if 0 <= idx < len(ctx):
                    ts = ctx[idx].get("ts")
                    if isinstance(ts, (int, float)) and ts > 0:
                        stamps.append(ts)
    if not stamps:
        return None
    lo, hi = turn_status.iso(min(stamps)), turn_status.iso(max(stamps))
    if not (lo and hi):
        return None
    return {"from": lo, "to": hi}


def report(host, d, q):
    budget = retrieval.number(q, "budget_chars", 900, 100, 100000)
    ctx_budget = retrieval.number(q, "context_chars", 0, 0, 100000)
    ctx, s = d["ctx"], d["s"]
    rev = s.get("_rev")
    cacheable = (rev is not None and not (s.get("src") == "codex" and s.get("_parts", 1) > 1))
    cache_key = (rev, len(ctx), s.get("ws") or "", budget, ctx_budget) if cacheable else None
    if cache_key is not None:
        hcache = d.get("_handoff_cache")
        if hcache is not None and cache_key in hcache:
            return copy.deepcopy(hcache[cache_key])
    status, messages, joined = _session_status(d, ctx, host, ctx_budget)
    goal = None if status.get("other_part") and status["key"] != "unknown" else _goal(ctx)
    groups = _observations(d, goal, (s.get("ws") or "") if ctx_budget else "")
    main_range = _main_part_range(ctx, groups) if s.get("_parts", 1) > 1 else None
    latest = goal["refs"][0] if goal else 0
    for name, rows in groups.items():
        rows.sort(key=lambda r: (r["refs"][-1] >= latest, _PRIORITY.get(r["kind"], 1),
                                 r["refs"][-1]), reverse=True)
        # 多次轮询及连续自检只列最近一条同类记录，旧结果仍可按时间线回查。
        seen = set()
        amb_kept = 0
        groups[name] = []
        for row in rows:
            if row["kind"] == "ambiguous":
                # 保留最近 2 条以覆盖双任务冲突（如 collision），同时防止旧会话多条冲突挤爆全部槽位。
                amb_kept += 1
                if amb_kept > 2:
                    continue
            elif row["kind"] in ("report", "scope", "unconfirmed", "process", "patch", "git_tracking",
                                 "write", "document", "compound", "log", "ci_log"):
                generic = row["kind"] in ("report", "scope", "process", "git_tracking")
                key = (row["kind"], "" if generic else row["text"], row.pop("_files", ()))
                if key in seen:
                    continue
                seen.add(key)
            groups[name].append(row)
    # omitted 只统计去重后、预算未容纳的不同条目，不能把同一原因的重复出现算作大量待办。
    totals = {name: len(rows) for name, rows in groups.items()}
    first = _recommend(_focus(ctx, goal, groups), goal, status)
    context = dict(status=status, check_commands=list(_CHECK_COMMANDS))
    used_ctx = 0
    if ctx_budget:
        users, reply, used_ctx = _context_block(ctx, status, s.get("ws") or "", ctx_budget, messages)
        context["user_requests"] = users
        context["last_reply"] = reply
    data = dict(mode="handoff", sid=s["id"], src=s["src"], goal=goal, next=first,
                context=context, completed=[], failed=[], pending=[])
    used = len(first["text"]) + (len(goal["text"]) if goal else 0)
    # 各栏先留一条。优先最近请求和建议的直接依据，再给每类证据一次展示机会。
    slots = min(100, max(9, budget // 100))
    choices = []
    for section, rows in groups.items():
        counts = {}
        for i, item in enumerate(rows):
            kind, at = item["kind"], item["refs"][-1]
            occurrence = counts.get(kind, 0)
            counts[kind] = occurrence + 1
            rank = (i > 0, item["refs"] != first["refs"], at < latest, occurrence,
                    -_PRIORITY.get(kind, 1), -at)
            choices.append((rank, section, item))
    for _, section, item in sorted(choices, key=lambda x: x[0]):
        if slots and used + len(item["text"]) <= budget:
            data[section].append(item)
            used += len(item["text"])
            slots -= 1
    if ctx_budget:
        ws = s.get("ws") or ""
        for item in data["pending"][:3]:
            snippet = _evidence_snippet(ctx, item, ws)
            if snippet:
                item["evidence_snippet"] = snippet
    omitted = {key: count - len(data[key]) for key, count in totals.items()}
    markers = d.get("compacts") or []
    at = markers[-1]["at"] if markers else None
    extra = {}
    if main_range:
        extra["main_part_range"] = main_range
    if joined and joined.get("compaction"):
        mc = joined["compaction"]
        if mc["part"] != joined["main"] + 1 or at is None or mc.get("ambiguous") or mc.get("incomplete"):
            extra["compaction_ref"] = mc
    out = host.env(data, budget_chars=budget, used_chars=used, omitted=omitted,
                   context_chars=ctx_budget, used_context_chars=used_ctx,
                   last_idx=len(ctx)-1, coverage=history.coverage(s),
                   last_compaction=at, **compaction_requests(ctx, at),
                   parts=s.get("_parts", 1), skipped_lines=d.get("meta", {}).get("_skipped_lines", 0),
                   tool_results=any(b["k"] == "tool_result" for b in ctx), **extra)
    if cache_key is not None:
        hcache = d.setdefault("_handoff_cache", {})
        if len(hcache) >= 4:
            hcache.clear()
        hcache[cache_key] = copy.deepcopy(out)
    return out


def _preview_indices(ctx):
    end = len(ctx)
    for _ in range(3):
        i, text = _request(ctx, range(end-1, -1, -1))
        if i is None:
            break
        yield i
        end = i
        if len(text) > 36 and not _RESUME.search(text):
            break


def _preview(s, ctx, budget, indices=None):
    """短追问保留上文，所有引文只定位本次读取的分片，不猜测跨片顺序。"""
    ws = s.get("ws") or ""
    requests = []
    for i in (_preview_indices(ctx) if indices is None else indices):
        if not budget:
            break
        # 从原块裁剪，保留长问题结尾。优先保证最近一条的可读性。
        quote = _clean_excerpt(ctx[i]["t"], min(budget, 72 if not requests else 52), ws)
        if not quote:
            continue
        requests.append(dict(idx=i, text=quote))
        budget -= len(quote)
    preview = {"requests": requests}
    title = s.get("title") or ""
    if budget and title and title != "(无标题)" and not history.is_injected_user(title):
        label = _clean_excerpt(title, min(budget, 40), ws)
        if label and not any(label == r["text"] for r in requests):
            preview["title"] = label
    if s.get("_parts", 1) > 1:
        preview["main_part_only"] = True
    return preview


def _candidate(s, ctx, budget=0):
    """只处理当前页，不计算完整交接单，也不缓存对话。"""
    last = None
    labels = set()
    # 异步启动与轮询仍按原顺序配对。候选只需要末次操作及最高优先级的理由。
    for a, final in history.action_evidence(s, ctx, newest_first=True):
        if a["operation"] == "write" or (a["tool"] == "exec" and _PATCH.match(ctx[a["idx"]]["t"])):
            label = "修改请求"
        elif a["operation"] == "read":
            label = "读取"
        elif _CI.search(a["command"]):
            label = "CI 查询"
        elif (_CHECK.match(a["command"]) or _BUILD.match(a["command"])
              or (final and history._SUMMARY.search(final))):
            label = "验证记录"
        elif a["operation"] == "shell":
            label = "命令"
        elif a.get("execution"):
            label = "异步操作"
        else:
            label = "其他工具"
        labels.add(label)
        if last is None:
            last = {"idx": a["idx"], "label": label}
        if "修改请求" in labels and "验证记录" in labels:
            break
    if "修改请求" in labels and "验证记录" in labels:
        reason = "有修改和验证记录"
    elif "修改请求" in labels:
        reason = "有修改请求"
    elif "验证记录" in labels:
        reason = "有验证记录"
    elif "CI 查询" in labels:
        reason = "有 CI 查询"
    else:
        reason = "未识别到修改或验证记录"
    row = dict(sid=s["id"], src=s["src"], mtime=s.get("mtime"), last=last, reason=reason)
    goal = _goal(ctx)
    if goal and goal["text"] != "查看最近用户请求" and s.get("_parts", 1) == 1:
        row["topic"] = goal["text"]
    if budget:
        row["preview"] = _preview(s, ctx, budget)
    return row


def _candidate_row(host, s, budget):
    """WorkBuddy 只缓存固定标签、块号与行号。翻页回来时按当前预算重读对应用户行。"""
    def read():
        return retrieval.content(host, s, keep_outputs=False)[0]

    if s["src"] != "workbuddy" or not s.get("_rev") or host.STORE.is_cached(s["id"]):
        return _candidate(s, read(), budget)

    def unchanged():
        st = os.stat(s["path"])
        return (st.st_mtime_ns, st.st_size) == s["_rev"]

    ctx = None

    def analyze():
        nonlocal ctx
        ctx = read()
        anchors = [(i, ctx[i]["ln"]) for i in _preview_indices(ctx)]
        return _candidate(s, ctx), anchors

    if not unchanged():
        return _candidate(s, read(), budget)
    row, anchors = host.STORE.session_metrics(s, "candidate", (), analyze)
    if budget:
        if ctx is None:
            blocks = host.G.build_lines(s["path"], [ln for _, ln in anchors])[0]
            users = {b["ln"]: b for b in blocks if b["k"] == "user"}
            if not unchanged() or any(ln not in users for _, ln in anchors):
                return _candidate(s, read(), budget)
            ctx = {i: users[ln] for i, ln in anchors}
        row["preview"] = _preview(s, ctx, budget, [i for i, _ in anchors])
    return row


def _latest_reply_target(ctx, status, messages):
    if messages is not None:
        reply = messages.get("assistant")
        if reply and (reply.get("text") or "").strip():
            return reply, "latest_reply"
        return None, "none"
    if status["hint"] in ("native", "inferred"):
        for idx in reversed(status.get("refs") or ()):
            if 0 <= idx < len(ctx) and ctx[idx]["k"] == "assistant" and ctx[idx]["t"].strip():
                return dict(refs=[idx], text=ctx[idx]["t"]), "latest_reply"
        return None, "none"
    if status["hint"] == "assistant_tail" and status.get("refs"):
        idx = status["refs"][-1]
        if 0 <= idx < len(ctx) and ctx[idx]["k"] == "assistant" and ctx[idx]["t"].strip():
            return dict(refs=[idx], text=ctx[idx]["t"]), "assistant_tail"
    return None, "none"


def _claim_summary(rows):
    summary = {k: 0 for k in _CLAIM_STATUSES}
    for row in rows:
        if row["status"] in summary:
            summary[row["status"]] += 1
    summary["total"] = len(rows)
    return summary


def audit(host, d, q):
    """单会话断言核验：仅检查最近一轮最终答复（或无终态时的末尾助手消息）。"""
    ctx_budget = retrieval.number(q, "context_chars", 160, 0, 2000)
    ctx, s = d["ctx"], d["s"]
    multi = s["src"] == "codex" and s.get("_parts", 1) > 1
    status, messages, _ = _session_status(d, ctx, host, 1)
    reply, scope = _latest_reply_target(ctx, status, messages)
    evidence_scope = "main_part_only" if multi else "single"
    other_part = bool(multi and (reply is None or "part" in reply or status.get("other_part")))
    rows = []
    if reply is not None:
        goal = None if status.get("other_part") and status["key"] != "unknown" else _goal(ctx)
        groups, ev = _collect_evidence(d, goal, (s.get("ws") or "") if ctx_budget else "")
        rows = claims(d, goal=goal, workspace=(s.get("ws") or "") if ctx_budget else "",
                      target_reply=reply, context_chars=ctx_budget,
                      other_part=other_part, groups=groups, evidence=ev)
    summary = _claim_summary(rows)
    data = dict(mode="audit", sid=s["id"], src=s["src"], status=status,
                evidence_scope=evidence_scope, claims=rows, summary=summary)
    return host.env(data, last_idx=len(ctx) - 1, parts=s.get("_parts", 1),
                    skipped_lines=d.get("meta", {}).get("_skipped_lines", 0),
                    tool_results=any(b["k"] == "tool_result" for b in ctx),
                    context_chars=ctx_budget, claim_scope=scope)


def _parse_iso_day(raw, name):
    from datetime import date
    raw = (raw or "").strip()
    if not raw:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise retrieval.BadQuery("invalid %s date (expected YYYY-MM-DD)" % name)
    try:
        date.fromisoformat(raw)
    except ValueError:
        raise retrieval.BadQuery("invalid %s date" % name)
    return raw


def _audit_status_filter(q):
    raw = retrieval.param(q, "status").strip()
    if not raw:
        return None
    values = [x.strip() for x in raw.split(",") if x.strip()]
    bad = [x for x in values if x not in _CLAIM_STATUSES]
    if bad:
        raise retrieval.BadQuery("invalid audit status: " + ",".join(bad))
    return set(values)


def audit_select(host, q):
    """跨会话断言审计：先按轻索引筛工作区/来源/日期，再在上限内深查最终答复。"""
    if "sid" in q:
        raise retrieval.BadQuery("use /api/s/<sid>/audit for a single session")
    ws = retrieval.param(q, "ws")
    ws_mode = retrieval.param(q, "ws_mode", "here")
    dfrom = _parse_iso_day(retrieval.param(q, "from"), "from")
    dto = _parse_iso_day(retrieval.param(q, "to"), "to")
    if dfrom and dto and dfrom > dto:
        raise retrieval.BadQuery("from must not be later than to")
    if not ws and not (dfrom or dto):
        raise retrieval.BadQuery("use ws for audit selection or supply from/to date bounds")
    limit = retrieval.number(q, "limit", 5, 1, 20)
    offset = retrieval.number(q, "offset", 0, 0, 100000000)
    max_sessions = retrieval.number(q, "max_sessions", 10, 1, 30)
    ctx_budget = retrieval.number(q, "context_chars", 160, 0, 2000)
    want_status = _audit_status_filter(q)
    src = retrieval.param(q, "src")
    base = host.STORE.sessions(light_ok=True)
    if ws:
        matches = retrieval.selected(host, {"ws_mode": [ws_mode], "ws": [ws],
                                            "exclude_sid": [retrieval.param(q, "exclude_sid")]}, base)
    else:
        excluded = retrieval.exclude_sid_matcher(retrieval.param(q, "exclude_sid"))
        matches = sorted([s for s in base if not excluded(s["id"])],
                         key=lambda s: (s.get("mtime") or 0, s["id"]), reverse=True)
    if src:
        matches = [s for s in matches if s["src"] == src]
    if dfrom or dto:
        matches = host._filter_sessions_mtime(
            [s for s in matches if s.get("mtime")], dfrom, dto, sorted_desc=True)
    total = len(matches)
    results = []
    totals = {k: 0 for k in _CLAIM_STATUSES}
    totals["total"] = 0
    audited = 0
    pos = offset
    while pos < total and audited < max_sessions and len(results) < limit:
        s = matches[pos]
        pos += 1
        audited += 1
        try:
            ctx, calls, meta, turns = retrieval.content(host, s, keep_outputs=False)
        except (KeyError, OSError, ValueError, RuntimeError):
            continue
        d = dict(s=s, ctx=ctx, calls=calls, meta=meta, turns=turns,
                 compacts=meta.get("_compactions", []))
        item = audit(host, d, {"context_chars": [str(ctx_budget)]})["data"]
        if want_status is not None:
            matched_claims = [c for c in item["claims"] if c["status"] in want_status]
            if not matched_claims:
                continue
            item["claims"] = matched_claims
            item["summary"] = _claim_summary(matched_claims)
        elif not item["claims"]:
            continue
        for k in totals:
            totals[k] += item["summary"].get(k, 0)
        results.append(dict(sid=item["sid"], src=item["src"], mtime=s.get("mtime"),
                            status=item["status"], evidence_scope=item["evidence_scope"],
                            claims=item["claims"], summary=item["summary"]))
    truncated = pos < total
    return host.env(
        {"mode": "audit_list" if results else "empty", "sessions": results, "summary": totals},
        matched_sessions=total, audited_sessions=audited, offset=offset, limit=limit,
        max_sessions=max_sessions, truncated=truncated,
        next_offset=pos if truncated else None,
        context_chars=ctx_budget, ts_unit="unix_s",
        **({"status": sorted(want_status)} if want_status else {}),
        **retrieval.exclusion_meta(host, q, base))


def _index_candidate(s, budget):
    row = dict(sid=s["id"], src=s["src"], mtime=s.get("mtime"), last=None,
               reason="仅基于索引列出（未解析全文）", calls=s.get("calls") or 0,
               source_bytes=s.get("source_bytes") or 0)
    if s.get("_parts", 1) > 1:
        row["parts"] = s["_parts"]
    if budget:
        title = s.get("title") or ""
        ws = s.get("ws") or ""
        preview = {"requests": []}
        if title and title != "(无标题)" and not history.is_injected_user(title):
            label = _clean_excerpt(title, min(budget, 80), ws)
            if label:
                preview["title"] = label
        if s.get("_parts", 1) > 1:
            preview["main_part_only"] = True
        row["preview"] = preview
    return row


def select(host, q):
    """限定工作区之后才排除本会话或过滤来源。分页不能把多个候选变成唯一候选。"""
    if "sid" in q or not retrieval.param(q, "ws") or retrieval.param(q, "ws_mode", "here") != "here":
        raise retrieval.BadQuery("use ws for handoff selection or /api/s/<sid>/handoff")
    limit = retrieval.number(q, "limit", 3, 1, 10)
    offset = retrieval.number(q, "offset", 0, 0, 100000000)
    retrieval.number(q, "budget_chars", 900, 100, 100000)
    budget = retrieval.number(q, "context_chars", 0, 0, 100000)
    fast = retrieval.choice(q, "preview", ("1", "0")) == "0"
    src = retrieval.param(q, "src")
    scope = {"ws_mode": ["here"], "ws": [retrieval.param(q, "ws")],
             "exclude_sid": [retrieval.param(q, "exclude_sid")]}
    base = host.STORE.sessions(light_ok=True)
    matches = retrieval.selected(host, scope, base)
    if src:
        matches = [s for s in matches if s["src"] == src]
    total = len(matches)
    if total == 1 and not offset:
        doc = report(host, host.STORE.get(matches[0]["id"]), q)
        doc["meta"]["matched_sessions"] = total
        doc["meta"].update(retrieval.exclusion_meta(host, q, base))
        return doc
    page = matches[offset:offset+limit]
    per_row = min(160, budget // max(1, len(page)))
    candidates = ([_index_candidate(s, per_row) for s in page] if fast
                  else [_candidate_row(host, s, per_row) for s in page])
    end = offset + len(candidates)
    return host.env({"mode": "candidates" if total else "empty", "candidates": candidates},
                    matched_sessions=total, offset=offset, limit=limit, ts_unit="unix_s",
                    context_chars=budget, preview_chars_per_session=per_row,
                    next_offset=end if end < total else None,
                    **({"preview": 0} if fast else {}),
                    **retrieval.exclusion_meta(host, q, base))
