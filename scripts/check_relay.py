"""只读核对一次 Codex 接力。只访问已运行的 tt，不启动模型或投递消息。"""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import cli, waiting


def matches(data, sid, marker):
    """只认原生终态、完整正式回复及独立一行的唯一标记，不匹配引用或工具输出。"""
    if (data.get("sid") != sid or not data.get("turn_id") or data.get("status") != "completed"
            or data.get("basis") not in ("task_complete", "turn_complete")
            or not data.get("ended_at") or data.get("truncated") is not False):
        return False
    lines = (data.get("final_reply") or "").rstrip("\r\n").splitlines()
    return (lines[-1:] == [marker] and
            sum(line.startswith(("TT-READY/1 ", "TT-ACK/1 ")) for line in lines) == 1)


def check(sid, nonce, fetch, *, cursor=None, timeout):
    if not re.fullmatch(r"codex-[A-Za-z0-9_-]+", sid) or not re.fullmatch(r"[a-f0-9]{24}", nonce):
        raise ValueError("invalid target")
    if not 0 < timeout <= 600:
        raise ValueError("invalid timeout")
    if cursor is None:
        # 与 tt wait --next 使用同一等待器。若观察期间已有新轮次，不能继续投递。
        result = waiting.wait(sid, fetch, next_turn=True, timeout=timeout)
        token = result["meta"].get("wait_cursor", "")
        if result["data"]["status"] != "timeout" or not token.startswith("after:"):
            return 6, dict(status="stopped", reason="no_waiting_boundary")
        # 取游标后再次确认目标仍停在发出 READY 的那一轮。
        doc = fetch("/api/s/%s/turn-status" % sid, {"reply": 1}, 20)
        d, m = doc["data"], doc["meta"]
        if (not doc.get("ok") or d.get("src") != "codex"
                or not matches(d, sid, "TT-READY/1 " + nonce)
                or m.get("anchor") != token[6:] or m.get("cursor") != token[6:]):
            return 6, dict(status="stopped", reason="ready_not_current")
        return 0, dict(status="ready", wait_cursor=token, turn_id=d["turn_id"])

    # 续等从不退回最新轮次。任何失败都不能用作自动重发的依据。
    result = waiting.wait(sid, fetch, cursor=cursor, reply=True, timeout=timeout)
    d = result["data"]
    if d["status"] == "timeout":
        return 4, dict(status="timeout", wait_cursor=result["meta"]["wait_cursor"])
    if not matches(d, sid, "TT-ACK/1 " + nonce):
        stopped = dict(status="stopped", reason="ack_unconfirmed", turn_status=d["status"])
        # 排队期间可能有用户插话。只给出本次目标的复核入口，不能自动跳到下一轮找 ACK。
        boundary = result["meta"].get("next_cursor")
        if boundary:
            stopped["review_cursor"] = "turn:" + boundary.split(":", 1)[1]
        return 6, stopped
    return 0, dict(status="confirmed", turn_id=d["turn_id"], ended_at=d["ended_at"],
                   reply_idx=d.get("reply_idx"), reply_ref=d.get("reply_ref"),
                   next_cursor=result["meta"]["next_cursor"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for name, seconds in (("arm", 5), ("verify", 120)):
        p = sub.add_parser(name)
        p.add_argument("sid", help="tt 公开的 codex- 会话 ID")
        p.add_argument("nonce", help="本次接力的 24 位小写十六进制编号")
        p.add_argument("--timeout", type=float, default=seconds, help="等待秒数，最多 600")
        if name == "verify":
            p.add_argument("--cursor", required=True, help="上一步返回的 wait_cursor")
    args = parser.parse_args()
    try:
        port = int(os.getenv("TRACE_PORT") or 8765)
        token = os.getenv("TRACE_TOKEN", "")

        def fetch(path, params, remaining):
            return cli.fetch(path, params, port, token, start=False, timeout=min(remaining, 30))

        code, result = check(args.sid, args.nonce, fetch, cursor=getattr(args, "cursor", None),
                             timeout=args.timeout)
    except (ValueError, OSError, RuntimeError, http.client.HTTPException, KeyError, TypeError,
            AttributeError, OverflowError):
        code, result = 7, dict(status="stopped", reason="invalid_input_or_unavailable")
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
