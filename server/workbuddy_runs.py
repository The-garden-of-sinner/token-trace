"""WorkBuddy 的 Bash 回执和 TaskOutput 关联，只解释已知封装，不执行历史命令。"""
import re

from core.events import arguments


_START = re.compile(r"^Status: Running in background with task_id: ([A-Za-z0-9_-]{1,96})\r?\n")
_END = re.compile(r"\nExit Code: (-?[0-9]{1,10})\r?\nSignal: \(none\)\s*\Z")
_STDOUT = re.compile(r"Stdout \((delta|full snapshot); chars=0-\d+; caught_up=true; more_expected=false\):\n")
_TEST_EXIT = re.compile(
    r"(?:^|&&|;|\n)\s*(?:\w+=[^\s;&|]+\s+)*(?:timeout\s+\d+\s+)?"
    r"(?:python[0-9.]*\s+(?:-[BuI]+\s+)*(?:[\w./-]*/)?selftest\.py|pytest|go\s+test)"
    r'(?=\s|;)(?:[^\n;&|]|2>&1)*;\s*echo\s+("?)EXIT=\$\?\1(?=\s|;|$)')
STATS = re.compile(r"(?m)^[ \t]*共\s*([0-9]{1,7})\s*项检查[，,]\s*失败\s*([0-9]{1,7})\s*项\s*$")


def foreground(text):
    """要求 Stdout、Stderr 与整段末尾的退出字段都在，不把正文中的退出码当成回执。"""
    if text.startswith("Stdout: "):
        end = _END.search(text, max(0, len(text)-100))
        if end and text.find("\nStderr: ", 0, end.start()) >= 0:
            return int(end[1])
    return None


def _report(cmd, body):
    # EXIT 是历史脚本打印的提示。仅当它紧跟检查命令且输出不矛盾时，按文本推断。
    if not _TEST_EXIT.search(cmd):
        return "unknown", None
    codes = re.findall(r"(?m)^EXIT=(-?[0-9]{1,10})[ \t]*$", body)
    stats = [tuple(map(int, m.groups())) for m in STATS.finditer(body)]
    if len(codes) != 1 or len(stats) > 1:
        return "unknown", None
    code = int(codes[0])
    if stats:
        total, failed = stats[0]
        if not total or failed > total or bool(failed) != bool(code):
            return "unknown", code
    if code:
        return "failed", code
    if not stats or re.search(r"(?m)^\s*(?:FAIL(?:ED)?\b|Traceback\b|ERROR\b)", body):
        return "unknown", code
    return "ok", code


def _poll(text, task, command):
    # 命令本身允许换行。整段精确对应后才检查状态和增量输出。
    prefix = "Shell ID: %s\nCommand: %s\nStatus: " % (task, command.replace("\r\n", "\n"))
    text = text.replace("\r\n", "\n")
    if not command or not text.startswith(prefix):
        return "unknown", None
    state, _, rest = text[len(prefix):].partition("\n")
    if state == "running":
        return "pending", None
    header, _, delta = rest.partition("\n\n")
    envelope = _STDOUT.match(delta)
    if state != "completed" or not header.startswith("Duration: ") or not envelope:
        return "unknown", None
    body, sep, _ = delta.partition("\nStderr (%s;" % envelope[1])
    if not sep:
        return "unknown", None
    return "reported", body.split("\n", 1)[1]


def executions(ctx):
    """按会话内唯一的任务 ID 匹配启动与轮询，result_idx 保留工具的直接回执。"""
    active, runs = {}, {}
    for i, b in enumerate(ctx):
        if b["k"] != "tool_call" or b.get("tool") not in ("Bash", "TaskOutput"):
            continue
        j = b.get("result_idx")
        result = ctx[j] if j is not None else {}
        text = result.get("t", "")
        step = dict(idx=i, result_idx=j, link_basis=result.get("link_basis"))
        if b["tool"] == "Bash":
            start = _START.match(text)
            if not start:
                continue
            task = start[1]
            run = dict(steps=[step], state="pending", final_idx=None, exit_code=None)
            if task in active:
                previous = active[task]
                if previous is not None:
                    runs[previous][0]["state"] = "ambiguous"
                run["state"] = "ambiguous"
                active[task] = None
            else:
                active[task] = i
            runs[i] = run, None
            continue
        task = arguments(b["t"]).get("task_id")
        root = active.get(task) if isinstance(task, str) else None
        if root is None:
            continue
        run = runs[root][0]
        if i <= run["steps"][-1]["result_idx"]:
            run["state"] = "ambiguous"
            active[task] = None
            continue
        run["steps"].append(dict(step, via="task_id"))
        cmd = ctx[root].get("c", "")
        run["state"], body = _poll(text, task, cmd)
        if run["state"] != "pending":
            del active[task]
        if body is not None:
            run["final_idx"] = j
            run["reported_status"], run["reported_exit"] = _report(cmd, body)
            runs[root] = run, body
    return runs
