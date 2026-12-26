"""可复用的交接评测样本。只生成虚构的内存块，不读取会话目录。"""
import json

from core.events import link_tools


def sample(*events, src="codex", sid="demo", parts=1, skipped=0, compaction=None):
    """(角色, 正文) 表示消息，(工具, 参数, 结果[, 退出码]) 表示一次操作。"""
    ctx = []

    def push(k, text, **fields):
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        ctx.append(dict(k=k, t=text, n=len(text), l=k, ts=len(ctx)*1000, c="", src=src, **fields))

    for i, event in enumerate(events):
        if len(event) == 2:
            push(*event)
        else:
            name, args, result, *code = event
            push("tool_call", args, tool=name, cid=str(i))
            if result is not None:
                push("tool_result", result, tool=name, cid=str(i), exit_code=code[0] if code else None)
    link_tools(ctx)
    return dict(s=dict(id=sid, src=src, title="synthetic", ws="/work/demo", _parts=parts),
                ctx=ctx, meta={"_skipped_lines": skipped}, calls=[],
                compacts=[] if compaction is None else [{"at": compaction, "marker_only": src == "codex"}])


def shell(cmd, result, code=None):
    return "exec_command", {"cmd": cmd}, result, code


def edit(path="lib/example.py", result="Done"):
    return "edit", {"file_path": path}, result
