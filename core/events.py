"""会话事件的公共字段。保持原始工作区、块号与来源计费记录不变。"""
import json
import ntpath
import posixpath
import re
import shlex
from urllib.parse import unquote


def is_windows_path(path):
    return path.startswith(("\\\\", "//")) or bool(re.match(r"^/?[A-Za-z]:[\\/]", path))


def _workspace_path(path, src):
    path = path or ""
    if path.startswith("file:///"):
        path = unquote(path[7:])
    elif src == "antigravity":
        # 老版索引已经去掉 file://，保留了百分号编码。只解码一次。
        path = unquote(path)
    if is_windows_path(path):
        # file:///C:/... 解码后多一个 /，UNC 的 //server/share 则必须保留。
        if path.startswith("/") and not path.startswith("//"):
            path = path[1:]
        path = ntpath.normpath(path)
        if path[1:2] == ":":
            path = path[0].upper() + path[1:]
    return path


def windows_workspace(path, src=""):
    """返回 Windows 展示路径，保留目录名大小写。其他工作区沿用来源的原值。"""
    path = _workspace_path(path, src)
    return path if is_windows_path(path) else ""


def workspace_key(path, src=""):
    path = _workspace_path(path, src)
    if is_windows_path(path):
        return path.replace("\\", "/").casefold()
    return posixpath.normpath(path) if path else ""


def raw_workspace(s):
    return s.get("_raw_ws", s.get("ws", ""))


def session_workspace_key(s):
    return workspace_key(raw_workspace(s), s.get("src"))


def in_dir(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def workspace_matches(s, ws, mode="exact"):
    if not ws:
        return True
    path = session_workspace_key(s)
    if mode == "contains":
        # 片段如 Projects\Repo 没有盘符，以被筛选会话的路径判定分隔符。
        if is_windows_path(path):
            ws = ws.replace("\\", "/")
        key = workspace_key(ws)
        return key.casefold() in path.casefold()
    key = workspace_key(ws)
    if mode == "tree":
        return in_dir(path, key)
    return path == key or raw_workspace(s) == ws


SHELL_TOOLS = frozenset(("bash", "shell", "execute_command", "exec_command",
                         "run_command", "shell_command", "powershell", "run_terminal_cmd"))


def is_shell(name):
    return (name or "").rsplit(" · ", 1)[-1].casefold() in SHELL_TOOLS


def arguments(text):
    if isinstance(text, dict):
        return text
    if isinstance(text, str) and text.lstrip().startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except (ValueError, RecursionError):
            pass
    return {}


def command(text):
    args = arguments(text)
    cmd = args.get("command") or args.get("cmd") or args.get("CommandLine")
    if isinstance(cmd, list):
        return shlex.join([str(arg) for arg in cmd])
    return cmd.strip() if isinstance(cmd, str) else ""


def exit_code(data):
    objs = [data, data.get("output"), data.get("metadata"), data.get("message")]
    prov = data.get("providerData")
    tr = prov.get("toolResult") if isinstance(prov, dict) else None
    rr = tr.get("rawResponse") if isinstance(tr, dict) else None
    if isinstance(rr, dict):
        objs.append(rr)
    for obj in objs:
        if isinstance(obj, dict):
            for key in ("exit_code", "exitCode", "returncode"):
                if type(obj.get(key)) is int:
                    return obj[key]
    return None


def tool_error_code(data):
    prov = data.get("providerData") if isinstance(data, dict) else None
    tr = prov.get("toolResult") if isinstance(prov, dict) else None
    rr = tr.get("rawResponse") if isinstance(tr, dict) else None
    if isinstance(rr, dict):
        tec = rr.get("tool_error_code")
        if tec is not None and str(tec) not in ("", "0"):
            return str(tec)
    return None


def is_tool_error(data):
    prov = data.get("providerData") if isinstance(data, dict) else None
    tr = prov.get("toolResult") if isinstance(prov, dict) else None
    rr = tr.get("rawResponse") if isinstance(tr, dict) else None
    return bool(isinstance(rr, dict) and rr.get("is_error") is True)


def link_tools(ctx):
    """保留并行调用的身份。无 ID 时只在有唯一兼容候选时按顺序关联。"""
    pending, ids = {}, {}
    for i, b in enumerate(ctx):
        kind = b["k"]
        if kind == "user":
            pending.clear()
            continue
        if kind not in ("tool_call", "tool_result"):
            continue
        cid, tool = b.pop("cid", None), b.get("tool", "")
        if kind == "tool_call":
            pending[i] = tool
            if cid:
                ids[cid] = i
            if is_shell(tool) and not b.get("c"):
                b["c"] = command(b["t"])
            continue
        # 数据源已按 ID 直接配对时保留原始 link_basis 与 request_idx，避免被顺序规则降级。
        pre_req = b.get("request_idx")
        if pre_req is not None:
            if cid:
                ids.pop(cid, None)
            pending.pop(pre_req, None)
            if 0 <= pre_req < len(ctx) and ctx[pre_req].get("c") and not b.get("c"):
                b["c"] = ctx[pre_req]["c"]
            continue
        if b.get("link_basis") == "id" and not cid:
            continue
        start = ids.pop(cid, None) if cid else None
        basis = "id"
        if start is None and not cid:
            possible = [k for k, name in pending.items() if not tool or tool == name]
            if len(possible) == 1:
                start = possible[0]
                basis = "order"
        if start is None:
            continue
        pending.pop(start, None)
        request = ctx[start]
        request["result_idx"] = i
        b["request_idx"] = start
        b["link_basis"] = basis
        b["tool"] = request.get("tool") or tool
        if not tool and b["tool"]:
            b["l"] = "工具返回 · " + b["tool"]
        if request.get("c"):
            b["c"] = request["c"]


def snippet(text, pos, width, size):
    start = max(0, min(pos - max(0, size - width) // 2, len(text) - size))
    return text[start:start + size]
