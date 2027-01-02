"""OpenCode 数据源（V2 / V1 / 敏感表隔离 / 压缩可见范围 / idle 原生终态 / 全链路接入）回归测试。"""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _create_v2_db(path):
    con = sqlite3.connect(str(path))
    con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT);
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY, project_id TEXT, workspace_id TEXT,
            parent_id TEXT, fork_session_id TEXT, fork_boundary TEXT,
            directory TEXT, title TEXT, agent TEXT, model TEXT,
            time_created INTEGER, time_updated INTEGER, idle_outcome TEXT,
            tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
            tokens_cache_read INTEGER, tokens_cache_write INTEGER, cost REAL
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
            time_created INTEGER, time_updated INTEGER, data TEXT
        );
        CREATE TABLE session_part (
            message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT,
            call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT,
            PRIMARY KEY (message_id, ordinal)
        );
        -- 敏感表：适配器绝不能查询或泄露这些金丝雀凭据
        CREATE TABLE account (id TEXT, email TEXT);
        CREATE TABLE credential (id TEXT, secret TEXT);
        CREATE TABLE env_secret (key TEXT, value TEXT);
        INSERT INTO account VALUES ('acc1', 'CANARY_SECRET_EMAIL');
        INSERT INTO credential VALUES ('cred1', 'CANARY_SECRET_TOKEN_XYZ');
        INSERT INTO env_secret VALUES ('API_KEY', 'CANARY_SECRET_ENV_999');
    """)

    t0 = 1798796000000
    con.execute("INSERT INTO project VALUES (?, ?)", ("proj1", "/work/oc-proj"))
    # 主会话（含压缩、工具成功/失败/shell退出码、synthetic、idle 终态、标题生成隐藏差额）
    con.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses-11111111-2222-3333-4444-555555555555", "proj1", None, None, None, None,
         "/work/oc-proj", "修复缓存边界", "build",
         json.dumps({"id": "deepseek-v4.1-flash-free", "providerID": "opencode"}),
         t0, t0 + 120000, "succeeded",
         1000 + 219, 300 + 7, 500 + 73, 5000 + 256, 0, 0.0),
    )
    # 子代理会话（parent_id 指向主会话）
    con.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses_sub_001", "proj1", None,
         "ses-11111111-2222-3333-4444-555555555555", None, None,
         "", "子代理核查", "explore",
         json.dumps({"id": "deepseek-v4.1-flash-free", "providerID": "opencode"}),
         t0 + 5000, t0 + 8000, "failed",
         500, 40, 20, 200, 0, 0.0),
    )

    sid = "ses-11111111-2222-3333-4444-555555555555"
    msgs = [
        ("m1", sid, "user", 1, t0 + 1000, t0 + 1000, json.dumps({
            "time": {"created": t0 + 1000}, "text": "请检查 cache.py 并运行 pytest",
            "files": [{"filename": "notes.md"}],
        })),
        ("m2", sid, "assistant", 2, t0 + 2000, t0 + 2500, json.dumps({
            "time": {"created": t0 + 2000, "completed": t0 + 2500},
            "model": {"id": "deepseek-v4.1-flash-free"},
            "finish": "tool-calls", "content": [],
            "tokens": {"input": 400, "output": 80, "reasoning": 120,
                       "cache": {"read": 1000, "write": 50}},
        })),
        ("m3", sid, "synthetic", 3, t0 + 3000, t0 + 3000, json.dumps({
            "time": {"created": t0 + 3000}, "metadata": {"source": "shell"},
            "text": "background job finished",
        })),
        ("m4", sid, "compaction", 4, t0 + 4000, t0 + 4500, json.dumps({
            "time": {"created": t0 + 4000}, "status": "completed", "reason": "auto",
            "model": {"id": "deepseek-v4.1-flash-free"},
            "metadata": {"keepID": "m2"},
            "summary": "压缩摘要：已定位 cache.py 边界问题，准备复测。",
            "tokens": {"input": 300, "output": 100, "reasoning": 200,
                       "cache": {"read": 3500, "write": 0}},
        })),
        ("m5", sid, "assistant", 5, t0 + 5000, t0 + 5500, json.dumps({
            "time": {"created": t0 + 5000, "completed": t0 + 5500},
            "model": {"id": "deepseek-v4.1-flash-free"},
            "finish": "stop", "content": [],
            "tokens": {"input": 300, "output": 120, "reasoning": 180,
                       "cache": {"read": 500, "write": 0}},
        })),
        ("m6", sid, "idle", 6, t0 + 5600, t0 + 5600, json.dumps({
            "time": {"created": t0 + 5600}, "outcome": "succeeded",
        })),
        # 子代理消息（以 failed 终态结束）
        ("sm1", "ses_sub_001", "user", 1, t0 + 5100, t0 + 5100, json.dumps({
            "time": {"created": t0 + 5100}, "text": "核对边界测试",
        })),
        ("sm2", "ses_sub_001", "assistant", 2, t0 + 5200, t0 + 5400, json.dumps({
            "time": {"created": t0 + 5200}, "model": {"id": "deepseek-v4.1-flash-free"},
            "finish": "error", "content": [],
            "tokens": {"input": 500, "output": 40, "reasoning": 20,
                       "cache": {"read": 200, "write": 0}},
        })),
        ("sm3", "ses_sub_001", "idle", 3, t0 + 5500, t0 + 5500, json.dumps({
            "time": {"created": t0 + 5500}, "outcome": "failed",
        })),
    ]
    con.executemany("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", msgs)

    parts = [
        ("m2", sid, 0, "reasoning", None, t0 + 2100, t0 + 2200, json.dumps({
            "type": "reasoning", "text": "UNIQUE_REASONING_MARKER_42 先读 cache.py 再跑测试",
        })),
        ("m2", sid, 1, "tool", "call_read_1", t0 + 2200, t0 + 2300, json.dumps({
            "type": "tool", "id": "call_read_1", "name": "read", "executed": True,
            "state": {
                "status": "completed",
                "input": {"path": "/work/oc-proj/cache.py"},
                "content": [{"type": "text", "text": "def lru_get(): pass"}],
                "metadata": {"truncated": False},
            },
        })),
        ("m2", sid, 2, "tool", "call_sh_fail", t0 + 2300, t0 + 2400, json.dumps({
            "type": "tool", "id": "call_sh_fail", "name": "shell", "executed": True,
            "state": {
                "status": "completed",
                "input": {"command": "pytest -q tests/test_cache.py"},
                "content": [{"type": "text", "text": "1 failed"}],
                "metadata": {"status": "completed", "exit": 1},
            },
        })),
        # execute 即使 status=completed，metadata.error=True 仍须识别为失败
        ("m2", sid, 3, "tool", "call_exec_err", t0 + 2400, t0 + 2450, json.dumps({
            "type": "tool", "id": "call_exec_err", "name": "execute", "executed": True,
            "state": {
                "status": "completed",
                "input": {"code": "await tools.read({path: 'missing.py'})"},
                "content": [{"type": "text", "text": "ENOENT missing.py"}],
                "metadata": {"error": True},
            },
        })),
        ("m5", sid, 0, "tool", "call_edit_1", t0 + 5100, t0 + 5200, json.dumps({
            "type": "tool", "id": "call_edit_1", "name": "edit", "executed": True,
            "state": {
                "status": "completed",
                "input": {"path": "/work/oc-proj/cache.py", "oldString": "a", "newString": "b"},
                "content": [{"type": "text", "text": "Successfully edited file: cache.py"}],
                "metadata": {"files": [{"path": "/work/oc-proj/cache.py"}]},
            },
        })),
        ("m5", sid, 1, "tool", "call_sh_ok", t0 + 5200, t0 + 5300, json.dumps({
            "type": "tool", "id": "call_sh_ok", "name": "shell", "executed": True,
            "state": {
                "status": "completed",
                "input": {"command": "pytest -q tests/test_cache.py"},
                "content": [{"type": "text", "text": "3 passed in 0.12s"}],
                "metadata": {"status": "completed", "exit": 0},
            },
        })),
        ("m5", sid, 2, "text", None, t0 + 5400, t0 + 5500, json.dumps({
            "type": "text", "text": "已修复 cache.py 并通过全部 3 项 pytest。",
        })),
        ("sm2", "ses_sub_001", 0, "text", None, t0 + 5300, t0 + 5400, json.dumps({
            "type": "text", "text": "子代理检查中止。",
        })),
    ]
    con.executemany("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)", parts)
    con.commit()
    con.close()


def _create_v1_db(path):
    con = sqlite3.connect(str(path))
    con.executescript("""
        CREATE TABLE session (
            id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT,
            time_created INTEGER, time_updated INTEGER, time_deleted INTEGER
        );
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
    """)
    t0 = 1798700000000
    con.execute("INSERT INTO session VALUES (?,?,?,?,?,?,NULL)",
                ("ses_v1_01", None, "/work/v1-proj", "V1 兼容测试", t0, t0 + 5000))
    con.execute("INSERT INTO message VALUES (?,?,?,?)",
                ("u1", "ses_v1_01", t0 + 100, json.dumps({"role": "user", "time": {"created": t0 + 100}})))
    con.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                ("p1", "u1", "ses_v1_01", t0 + 100, json.dumps({"type": "text", "text": "V1 用户问题"})))
    con.execute("INSERT INTO message VALUES (?,?,?,?)",
                ("a1", "ses_v1_01", t0 + 200, json.dumps({
                    "role": "assistant", "modelID": "claude-sonnet-4",
                    "time": {"created": t0 + 200},
                    "tokens": {"input": 100, "output": 25, "reasoning": 10,
                               "cache": {"read": 400, "write": 20}},
                })))
    con.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                ("p2", "a1", "ses_v1_01", t0 + 210, json.dumps({
                    "type": "tool", "callID": "tc1", "tool": "bash",
                    "state": {"status": "completed", "input": {"command": "echo ok"},
                              "output": "ok\n", "metadata": {"exit": 0}},
                })))
    con.execute("INSERT INTO part VALUES (?,?,?,?,?)",
                ("p3", "a1", "ses_v1_01", t0 + 220, json.dumps({"type": "text", "text": "V1 回答完成"})))
    con.commit()
    con.close()


class OpenCodeTests(unittest.TestCase):
    def test_v2_scan_build_compaction_tools_and_secret_isolation(self):
        from core import events
        from sources import opencode

        with tempfile.TemporaryDirectory(prefix="tt-oc-v2-") as td:
            db = Path(td) / "opencode.db"
            _create_v2_db(db)
            con = opencode.connect(td)
            try:
                ss = opencode.scan(con, home=td)
                self.assertEqual(len(ss), 2)
                by_id = {s["id"]: s for s in ss}
                main_id = "opencode-ses-11111111-2222-3333-4444-555555555555"
                sub_id = "opencode-ses_sub_001"
                ms = by_id[main_id]
                # 逐调用合计（m2 + compaction m4 + m5），不伪造 session_v2 中的标题生成差额
                self.assertEqual(ms["calls"], 3)
                self.assertEqual(ms["pin"], (400 + 1000 + 50) + (300 + 3500) + (300 + 500))
                self.assertEqual(ms["hit"], 1000 + 3500 + 500)
                self.assertEqual(ms["pout"], 80 + 100 + 120)
                self.assertEqual(ms["reasoning_tokens"], 120 + 200 + 180)
                self.assertEqual(ms["ws"], "/work/oc-proj")
                self.assertEqual(ms["is_sub"], 0)
                self.assertEqual(ms["src"], "opencode")

                # 子代理继承 project.worktree 并关联 parent_id
                ssub = by_id[sub_id]
                self.assertEqual(ssub["ws"], "/work/oc-proj")
                self.assertEqual(ssub["is_sub"], 1)
                self.assertEqual(ssub["root"], "ses-11111111-2222-3333-4444-555555555555")

                ctx, calls, meta, turns = opencode.build(con, "ses-11111111-2222-3333-4444-555555555555")
                results_by_cid = {b["cid"]: b for b in ctx if b["k"] == "tool_result"}
                events.link_tools(ctx)
                self.assertEqual(len(calls), 3)
                # reasoning 只进 out，不进 ctx
                self.assertFalse(any("UNIQUE_REASONING_MARKER_42" in b["t"] for b in ctx))
                self.assertTrue(any("UNIQUE_REASONING_MARKER_42" in o["text"]
                                    for o in calls[0]["out"] if o["kind"] == "thinking"))
                # compaction 推进 vf 且记录 _compactions
                self.assertEqual(len(meta["_compactions"]), 1)
                at = meta["_compactions"][0]["at"]
                self.assertEqual(ctx[at]["origin"], "compact")
                self.assertEqual(calls[0]["vf"], 0)
                self.assertEqual(calls[1]["vf"], 0)
                self.assertEqual(calls[2]["vf"], at)
                self.assertTrue(calls[2]["compact"])
                # 工具状态：read tool_ok=True，shell exit=1/0，execute metadata.error=True -> failed
                self.assertTrue(results_by_cid["call_read_1"].get("tool_ok"))
                self.assertEqual(results_by_cid["call_sh_fail"]["exit_code"], 1)
                self.assertEqual(results_by_cid["call_sh_ok"]["exit_code"], 0)
                self.assertEqual(results_by_cid["call_exec_err"].get("tool_status"), "error")
                # 原生 idle 终态
                evs = meta["_turn_events"]
                self.assertEqual([e["kind"] for e in evs], ["start", "completed"])
                self.assertEqual(evs[1]["basis"], "idle_succeeded")
                self.assertIsNotNone(evs[1].get("reply_idx"))
                # 绝不泄露敏感表内容
                blob = json.dumps({"ss": ss, "ctx": ctx, "calls": calls, "meta": meta}, ensure_ascii=False)
                for secret in ("CANARY_SECRET_EMAIL", "CANARY_SECRET_TOKEN_XYZ", "CANARY_SECRET_ENV_999"):
                    self.assertNotIn(secret, blob)
            finally:
                con.close()

    def test_v2_inline_content_fallback_and_v1_schema(self):
        from sources import opencode

        with tempfile.TemporaryDirectory(prefix="tt-oc-compat-") as td:
            # 1) 旧版 V2：无 session_part 表，正文内联在 session_message.data.content
            db_inline = Path(td) / "inline.db"
            con = sqlite3.connect(str(db_inline))
            con.executescript("""
                CREATE TABLE session_v2 (
                    id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
                    directory TEXT, title TEXT, agent TEXT, model TEXT,
                    time_created INTEGER, time_updated INTEGER
                );
                CREATE TABLE session_message (
                    id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
                    time_created INTEGER, time_updated INTEGER, data TEXT
                );
            """)
            t0 = 1798710000000
            con.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?)",
                        ("ses_inline", None, None, "/work/in", "Inline V2", "build", "gpt-5", t0, t0 + 1000))
            con.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                        ("u1", "ses_inline", "user", 1, t0 + 10, t0 + 10, json.dumps({"text": "hello inline"})))
            con.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                        ("a1", "ses_inline", "assistant", 2, t0 + 20, t0 + 20, json.dumps({
                            "model": {"id": "gpt-5"},
                            "tokens": {"input": 50, "output": 10, "cache": {"read": 100, "write": 0}},
                            "content": [{"type": "text", "text": "inline reply ok"}],
                        })))
            con.commit()
            con.close()
            c_in = opencode.connect(str(db_inline))
            try:
                ss = opencode.scan(c_in, home=str(db_inline))
                self.assertEqual((len(ss), ss[0]["pin"]), (1, 150))
                ctx, calls, meta, _ = opencode.build(c_in, "ses_inline")
                self.assertEqual([b["t"] for b in ctx], ["hello inline", "inline reply ok"])
            finally:
                c_in.close()

            # 2) V1 回退表（session / message / part）
            db_v1 = Path(td) / "v1.db"
            _create_v1_db(db_v1)
            c_v1 = opencode.connect(str(db_v1))
            try:
                ss1 = opencode.scan(c_v1, home=str(db_v1))
                self.assertEqual(len(ss1), 1)
                self.assertEqual((ss1[0]["pin"], ss1[0]["hit"], ss1[0]["pout"]), (520, 400, 25))
                ctx1, calls1, meta1, _ = opencode.build(c_v1, "ses_v1_01")
                self.assertEqual([b["k"] for b in ctx1], ["user", "tool_call", "tool_result", "assistant"])
                self.assertEqual(calls1[0]["model"], "claude-sonnet-4")
            finally:
                c_v1.close()

    def test_end_to_end_server_api_cli_and_incremental_refresh(self):
        import trace_server as T
        from core import cli
        from sources import antigravity, bridge, codex, dsh, opencode, zcode

        with tempfile.TemporaryDirectory(prefix="tt-oc-e2e-") as td:
            oc_dir = Path(td) / "opencode"
            oc_dir.mkdir()
            db = oc_dir / "opencode.db"
            _create_v2_db(db)
            empty = str(Path(td) / "empty")
            os.makedirs(empty, exist_ok=True)
            old_homes = (codex.CODEX_HOME, zcode.ZCODE_HOME, dsh.DSH_HOME,
                         antigravity.AG_HOME, opencode.OPENCODE_HOME)
            old_env = {k: os.environ.get(k) for k in (
                "WORKBUDDY_HOME", "CODEX_HOME", "ZCODE_HOME", "DSH_HOME", "AG_HOME", "OPENCODE_HOME", "TRACE_NO_PARALLEL")}
            saved_caches = (dict(T.G._EXT_DEEP_CACHE), dict(T.G._EXT_SRC_CACHE),
                            dict(T.G._EXT_DIGEST_CACHE), dict(bridge._CACHE))
            try:
                os.environ.update(WORKBUDDY_HOME=empty, CODEX_HOME=empty, ZCODE_HOME=empty,
                                  DSH_HOME=empty, AG_HOME=empty, OPENCODE_HOME=str(oc_dir),
                                  TRACE_NO_PARALLEL="1")
                codex.CODEX_HOME = zcode.ZCODE_HOME = dsh.DSH_HOME = antigravity.AG_HOME = empty
                opencode.OPENCODE_HOME = str(oc_dir)
                T.G._EXT_DEEP_CACHE.update(sig=None, no_rows=None, out=None)
                T.G._EXT_SRC_CACHE.clear()
                T.G._EXT_DIGEST_CACHE.clear()
                bridge._CACHE.update(sig=None, out=[])
                T.STORE.sessions(refresh=True)

                def api(path, **params):
                    code, _, body = T.api_route(path, parse_qs(urlencode(params)))
                    return code, json.loads(body)

                main_sid = "opencode-ses-11111111-2222-3333-4444-555555555555"
                sub_sid = "opencode-ses_sub_001"
                code, sdoc = api("/api/sessions", src="opencode")
                self.assertEqual(code, 200)
                self.assertEqual({r["id"] for r in sdoc["data"]}, {main_sid, sub_sid})
                # 裸 UUID 排除匹配 opencode-ses-<uuid>
                _, exdoc = api("/api/sessions", exclude_sid="11111111-2222-3333-4444-555555555555")
                self.assertEqual(exdoc["meta"]["excluded_sids"], [main_sid])
                # 压缩校验口径 visible_range
                code, cdoc = api("/api/s/%s/compact" % main_sid)
                self.assertEqual(code, 200)
                self.assertEqual(cdoc["meta"]["coverage"], "visible_range")
                self.assertEqual(cdoc["meta"]["total"], 1)
                self.assertEqual(cdoc["data"]["consistent"], 1)
                self.assertEqual(cdoc["data"]["events"][0]["before_seq"], 2)
                self.assertEqual(cdoc["data"]["events"][0]["after_seq"], 3)
                self.assertTrue(cdoc["data"]["events"][0]["consistent"])
                # 原生轮次状态（主会话 completed，子会话 failed）
                code, tdoc = api("/api/s/%s/turn-status" % main_sid, reply=1)
                self.assertEqual(code, 200)
                self.assertEqual(tdoc["data"]["status"], "completed")
                self.assertEqual(tdoc["data"]["basis"], "idle_succeeded")
                self.assertIn("pytest", tdoc["data"]["final_reply"])
                code, sub_tdoc = api("/api/s/%s/turn-status" % sub_sid)
                self.assertEqual((code, sub_tdoc["data"]["status"]), (200, "failed"))
                # 父子树聚合
                code, tree = api("/api/s/%s/tree" % main_sid)
                self.assertEqual(code, 200)
                self.assertEqual([r["sid"] for r in tree["data"]], [main_sid, sub_sid])
                # 交接单、工具操作、携带量与搜索
                code, hdoc = api("/api/s/%s/handoff" % main_sid, context_chars=1600)
                self.assertEqual((code, hdoc["data"]["context"]["status"]["key"]), (200, "completed"))
                code, adoc = api("/api/actions", sid=main_sid)
                self.assertEqual(code, 200)
                by_tool = {(a["tool"], a["status"]) for a in adoc["data"]}
                self.assertIn(("shell", "failed"), by_tool)
                self.assertIn(("shell", "ok"), by_tool)
                self.assertIn(("execute", "failed"), by_tool)
                self.assertIn(("read", "ok"), by_tool)
                code, carry = api("/api/tools", view="carry", src="opencode")
                self.assertEqual(code, 200)
                self.assertTrue(carry["data"])
                code, srch = api("/api/search", q="UNIQUE_REASONING_MARKER_42", scope="all", src="opencode")
                self.assertEqual((code, len(srch["data"])), (200, 1))
                # CLI --src opencode 参数合法
                p = cli.parser()
                path_q, params_q = cli.build_request(p.parse_args(["sessions", "--src", "opencode"]))
                self.assertEqual((path_q, params_q["src"]), ("/api/sessions", "opencode"))
                # HTML 首页含 OpenCode 平台标识与样式钩子
                html_text = T.v_index({})
                self.assertIn('data-src="opencode"', html_text)
                self.assertIn("#tt-p-opencode", html_text)
                # 增量追加消息后刷新即生效
                wcon = sqlite3.connect(str(db))
                wcon.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", (
                    "m7", "ses-11111111-2222-3333-4444-555555555555", "assistant", 7,
                    1798796009000, 1798796009000, json.dumps({
                        "time": {"created": 1798796009000},
                        "model": {"id": "deepseek-v4.1-flash-free"},
                        "tokens": {"input": 100, "output": 10, "cache": {"read": 100, "write": 0}},
                        "content": [{"type": "text", "text": "incremental ok"}],
                    }),
                ))
                wcon.commit()
                wcon.close()
                code, sdoc2 = api("/api/sessions", src="opencode", fresh=1)
                self.assertEqual(code, 200)
                m2 = next(r for r in sdoc2["data"] if r["id"] == main_sid)
                self.assertEqual(m2["calls"], 4)
            finally:
                codex.CODEX_HOME, zcode.ZCODE_HOME, dsh.DSH_HOME, antigravity.AG_HOME, opencode.OPENCODE_HOME = old_homes
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                T.G._EXT_DEEP_CACHE.clear()
                T.G._EXT_DEEP_CACHE.update(saved_caches[0])
                T.G._EXT_SRC_CACHE.clear()
                T.G._EXT_SRC_CACHE.update(saved_caches[1])
                T.G._EXT_DIGEST_CACHE.clear()
                T.G._EXT_DIGEST_CACHE.update(saved_caches[2])
                bridge._CACHE.clear()
                bridge._CACHE.update(saved_caches[3])
                T.STORE.sessions(refresh=True)


if __name__ == "__main__":
    unittest.main()
