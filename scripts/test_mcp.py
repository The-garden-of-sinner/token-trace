"""MCP 握手、边界与线协议回归。临时服务只装载合成记录。"""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import mcp
from scripts import test_agent as agent


def message(method, rid=None, **params):
    row = dict(jsonrpc="2.0", method=method, params=params)
    if rid is not None:
        row["id"] = rid
    return row


def handshake():
    return [message("initialize", 1, protocolVersion=mcp.PROTOCOL, capabilities={},
                    clientInfo=dict(name="unit", version="1")), message("notifications/initialized")]


def exchange(args, env, requests):
    wire = "".join(json.dumps(r)+"\n" for r in requests)
    p = subprocess.run([sys.executable, "-B", str(ROOT/"core/cli.py"), "mcp", *args],
                       input=wire, capture_output=True, env=env, encoding="utf8", check=True, timeout=40)
    return [json.loads(line) for line in p.stdout.splitlines()]


class Protocol(unittest.TestCase):
    def test_wait_is_opt_in_and_bounded(self):
        reader = Mock()
        for sid, fetch in ((None, reader), ("allowed", None), ("allowed", reader)):
            session = mcp.Session(sid, None, fetch)
            for msg in handshake():
                session.reply(msg)
            tools = session.reply(message("tools/list", 2))["result"]["tools"]
            self.assertEqual("tt_wait" in [t["name"] for t in tools], bool(sid and fetch))
            for args in ({"sid": "other"}, {"reply": True}, {"candidate": 1}, {"path": "/shutdown"},
                         {"timeout_seconds": True}, {"timeout_seconds": 0}, {"timeout_seconds": 16},
                         {"next": 1}, {"cursor": None}, {"cursor": "x"}, {"cursor": "turn:"+"0"*32, "next": True}):
                res = session.reply(message("tools/call", 3, name="tt_wait", arguments=args))
                self.assertEqual(res["error"]["code"], -32602)
        reader.assert_not_called()
        with self.assertRaises(subprocess.CalledProcessError):
            exchange(["--demo", "--with-wait"], dict(os.environ, TRACE_PORT="invalid"), [])

    def test_wait_cannot_request_text(self):
        private = "hidden-value"
        anchor = "a"*32
        payload = dict(ok=True, data=dict(sid="fixed", status="completed", turn_id="b", refs=[12],
                                          final_reply=private, candidate_reply=private, extra=private),
                       meta=dict(anchor=anchor, activity="1", extra=private))
        reader = Mock(side_effect=[payload, RuntimeError(private)])
        session = mcp.Session("fixed", None, reader)
        for msg in handshake():
            session.reply(msg)
        request = message("tools/call", 3, name="tt_wait", arguments={"cursor":"turn:"+anchor})
        result = session.reply(request)["result"]
        self.assertFalse(result["isError"])
        self.assertNotIn(private, str(result))
        self.assertEqual(json.loads(result["content"][0]["text"])["data"]["refs"], [12])
        self.assertEqual(json.loads(result["content"][0]["text"])["meta"]["next_cursor"], "after:"+anchor)
        path, params, seconds = reader.call_args.args
        self.assertEqual((path, params), ("/api/s/fixed/turn-status", {"turn":anchor}))
        self.assertTrue(0 < seconds <= mcp.WAIT_DEFAULT)
        denied = session.reply(request)["result"]
        self.assertTrue(denied["isError"])
        self.assertNotIn(private, str(denied))

    def test_demo(self):
        rows = exchange(["--demo"], dict(os.environ, TRACE_PORT="invalid"),
                        handshake()+[message("ping", 2), message("tools/list", "list"),
                                     message("tools/call", 4, name="tt_handoff"),
                                     message("tools/call", 5, name="tt_priority")])
        self.assertEqual([x["id"] for x in rows], [1, 2, "list", 4, 5])
        self.assertEqual(rows[0]["result"]["protocolVersion"], mcp.PROTOCOL)
        self.assertEqual(rows[0]["result"]["serverInfo"]["version"], (ROOT/"scripts/VERSION").read_text().strip())
        self.assertEqual([t["name"] for t in rows[2]["result"]["tools"]], ["tt_handoff"])
        doc = json.loads(rows[3]["result"]["content"][0]["text"])
        self.assertTrue(doc["meta"]["demo"])
        self.assertEqual(doc["data"]["next"]["refs"], [72, 73])
        self.assertEqual(doc["meta"]["pre_compaction_user_idx"], 53)
        self.assertEqual(doc["meta"]["post_compaction_user_idx"], 61)
        self.assertNotIn("singleflight", str(doc))
        self.assertEqual(rows[4]["error"]["code"], -32602)

    def test_no_scope_or_bad_sid(self):
        for args in ([], ["--sid","../other"], ["--sid","s", "--demo"]):
            with self.assertRaises(subprocess.CalledProcessError):
                exchange(args, dict(os.environ, TRACE_PORT="invalid"), [])

    def test_result_projection(self):
        private = "sensitive-value"
        doc = {"data": [dict(sid="a", idx=i, tool=private, command=private,
                             line_sample=dict(sample_chars=42, text=private)) for i in range(7)],
               "meta": dict(view="priority", next=private, scope={"cwd": private})}
        result = mcp._call("tt_priority", "a", Mock(return_value=doc))
        self.assertNotIn(private, str(result))
        rows = json.loads(result["content"][0]["text"])["data"]
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["line_sample"], {"sample_chars": 42})
        self.assertEqual(doc["data"][0]["tool"], private)
        source = json.loads(mcp._call("tt_handoff", None, None)["content"][0]["text"])
        source["data"].update(sid="a", title=private)
        source["data"]["completed"][0]["execution"] = dict(
            final_snippet=private, steps=[dict(idx=1, result_idx=2, body=private)])
        fetch = Mock(return_value=source)
        result = mcp._call("tt_handoff", "a", fetch)
        self.assertNotIn(private, str(result))
        data = json.loads(result["content"][0]["text"])["data"]
        self.assertEqual(data["completed"][0]["execution"], {"steps": [{"idx": 1, "result_idx": 2}]})
        with patch.object(mcp, "MAX_RESULT", 32):
            self.assertTrue(mcp._call("tt_handoff", "a", fetch)["isError"])
        for key, value in (("text", {"raw": private}), ("refs", [1, {"raw": private}])):
            with self.assertRaises(ValueError):
                mcp._finding({key: value})

    def test_requires_handshake_and_fixed_scope(self):
        fetch = Mock()
        session = mcp.Session("x", fetch)
        self.assertIn("error", session.reply(message("tools/list", 0)))
        for msg in handshake():
            session.reply(msg)
        for request in (message("initialize", 4, protocolVersion="x"),
                        message("tools/call", 2, name="tt_handoff", arguments={"sid":"other"}),
                        message("tools/call", 3, name="tt_priority", path="/shutdown"),
                        message("tools/call", 4, name="tt_handoff", arguments=["unsafe"]),
                        message("tools/call", 5, name="tt_block"), message("shutdown", 6)):
            self.assertIn("error", session.reply(request))
        self.assertIsNone(session.reply(message("tools/call", name="tt_handoff")))
        fetch.assert_not_called()

    def test_malformed_framing(self):
        source = io.BytesIO(b'x'*(mcp.MAX_LINE+10)+b'\n[]\n{"id":1,"id":2}\n\xff\n'
                            b'{"jsonrpc":"2.0","method":"ping","id":true}\n'
                            b'{"jsonrpc":"2.0","method":"ping","id":"ok"}\n')
        sink = io.BytesIO()
        mcp.serve(None, None, source, sink)
        rows = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual(len(rows), 6)
        self.assertTrue(all("error" in r for r in rows[:-1]))
        self.assertEqual(rows[-1]["result"], {})

    def test_no_leak_on_error_or_scope_mismatch(self):
        session = mcp.Session("a", Mock(side_effect=RuntimeError("sensitive-value")))
        for msg in handshake():
            session.reply(msg)
        for name in ("tt_handoff", "tt_priority"):
            for fetch in (Mock(side_effect=RuntimeError("sensitive-value")),
                          Mock(return_value={"data":{"mode":"handoff","sid":"sensitive-value"}}),
                          Mock(return_value={"meta":{"view":"priority"},
                                             "data":[{"sid":"a","target":"sensitive-value"}]})):
                session.fetch = fetch
                r = session.reply(message("tools/call", 3, name=name))["result"]
                self.assertTrue(r["isError"])
                self.assertNotIn("sensitive-value", str(r))

    def test_privacy_change(self):
        from core.privacy import PrivacyRules
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}):
            agent.setup(Path(tmp))
            sid = agent.sid("workbuddy")
            def fetch(path, q):
                self.assertEqual(q.get("sid",sid), sid)
                return agent.query(path, **q)
            session = mcp.Session(sid, fetch)
            for msg in handshake():
                session.reply(msg)
            tools = session.reply(message("tools/list", 1))["result"]["tools"]
            self.assertEqual([x["name"] for x in tools], ["tt_handoff", "tt_priority"])
            for t in tools:
                request = message("tools/call", 3, name=t["name"], arguments={})
                r = session.reply(request)["result"]
                self.assertFalse(r["isError"])
                self.assertNotIn("kubectl", str(r))
                self.assertIn(sid, str(r))
                token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={sid: True}), "display": {}})
                try:
                    denied = session.reply(request)["result"]
                    self.assertTrue(denied["isError"])
                    self.assertNotIn(sid, str(denied))
                finally:
                    agent.T.PUBLIC_VIEW.reset(token)


if __name__ == "__main__":
    unittest.main()
