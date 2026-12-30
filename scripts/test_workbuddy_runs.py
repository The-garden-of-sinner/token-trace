"""WorkBuddy 交接回归。所有文本均为人工构造，不依赖真实历史或网络。"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.handoff_cases import edit, sample
from server import analytics, history, handoff


def bash(cmd, output, code=0):
    return ("Bash", {"command": cmd},
            "Stdout: %s\r\n\nStderr: (empty)\nExit Code: %s\nSignal: (none)" % (output, code))


def start(task="abc", command='python3 -B scripts/selftest.py > sample.log 2>&1; echo "EXIT=$?"; tail sample.log'):
    return ("Bash", {"command": command, "run_in_background": True},
            "Status: Running in background with task_id: %s\nCurrent Output (partial):" % task)


def poll(launch, output, state="completed", task=None, start_at=0):
    task_id = launch[2].splitlines()[0].split()[-1]
    return ("TaskOutput", {"task_id": task_id},
            "Shell ID: %s\nCommand: %s\nStatus: %s\nDuration: 1s\nTimestamp: 2026-01-01\n\n"
            "Stdout (delta; chars=%d-100; caught_up=true; more_expected=false):\n%s\n\n"
            "Stderr (delta; chars=0-0; caught_up=true; more_expected=false):\n(no new output)"
            % (task or task_id, launch[1]["command"], state, start_at, output))


def evaluate(*events):
    d = sample(*events, src="workbuddy")
    return list(history.actions(d["s"], d["ctx"])), handoff.report(analytics, d, {})["data"]


class WorkBuddyTests(unittest.TestCase):
    def test_shell_footer(self):
        ok = bash("cat foo.log", "Exit Code: 1\nFAIL unrelated")
        failure = bash("python3 -B scripts/selftest.py", "FAIL", 1)
        raw = ("Bash", {"command": "cat log"}, "Stdout: log\nExit Code: 0\nSignal: (none)")
        rows, data = evaluate(ok, failure, raw)
        self.assertEqual([r["exit_code"] for r in rows], [0, 1, None])
        self.assertEqual(data["failed"][0]["refs"], [2, 3])
        self.assertEqual(data["pending"][0]["kind"], "log")
        d = sample(failure, src="codex")
        self.assertIsNone(next(history.actions(d["s"], d["ctx"]))["exit_code"])

    def test_user_wrapper_and_receipt(self):
        path = "/hidden/path/example.py"
        _, data = evaluate(("user", "<user_query>修复错误</user_query>"),
                           edit(path, "Successfully edited file: "+path),
                           ("user", "<send_user_message_question_reply>approve</send_user_message_question_reply>"))
        self.assertEqual(data["goal"]["refs"], [0])
        self.assertEqual(data["completed"][0]["basis"], "receipt")
        self.assertNotIn(path, str(data))
        _, diff = evaluate(edit(path, "Successfully edited file: another.py"))
        self.assertFalse(diff["completed"])

    def test_unique_and_parallel(self):
        a, b = start(), start("xyz")
        ok = "EXIT=0\n共 16 项检查，失败 0 项"
        rows, doc = evaluate(a, b, poll(a, "EXIT=0", "running"), poll(b, "EXIT=1\nTraceback"),
                             poll(a, ok))
        self.assertEqual([x["status"] for x in rows[:2]], ["ok", "failed"])
        self.assertEqual(rows[0]["status_basis"], "heuristic")
        self.assertIsNone(rows[0]["exit_code"])
        self.assertEqual(rows[0]["result_idx"], 1)
        self.assertEqual(doc["completed"][0]["refs"], [0, 1, 4, 5, 8, 9])
        self.assertEqual(doc["failed"][0]["refs"], [2, 3, 6, 7])
        self.assertNotIn("sample.log", str(doc))

    def test_untrusted_or_missing(self):
        a = start()
        ok = "EXIT=0\n共 16 项检查，失败 0 项"
        fake = start(command="cat report.log")
        for events in [(a,), (a, poll(a, ok, "running")), (a, poll(a, ok, task="different")),
                       (a, poll(a, ok, start_at=12)), (a, poll(a, "EXIT=0")),
                       (a, poll(a, ok+"\nEXIT=1")), (a, poll(a, "EXIT=0\n共 16 项检查，失败 1 项")),
                       (a, a, poll(a, ok)), (fake, poll(fake, ok)), (poll(a, ok),)]:
            rows, doc = evaluate(*events)
            self.assertTrue(all(row["status"] == "unknown" for row in rows))
            self.assertFalse(doc["completed"])

    def test_closeout(self):
        events = []
        for i in range(5):
            events.append(bash("cat old.log", "FAIL previous step"))
        for i in range(2):
            a = start("a%d" % i)
            events.extend((a, poll(a, "EXIT=0\n共 %d 项检查，失败 0 项" % (10+i))))
        events.extend([edit(".workbuddy/memory/progress.md", "Successfully edited file: .workbuddy/memory/progress.md"),
                       ("user", "<user_query>清理后 push</user_query>"),
                       bash("git push upstream stage 2>&1 | tail", "To host:org/project\n   a123456..b234567  stage -> stage"),
                       bash("git status -sb", "## stage...upstream/stage")])
        _, data = evaluate(*events)
        self.assertEqual(data["next"]["kind"], "workspace")
        self.assertEqual(data["goal"]["refs"], [20])
        self.assertEqual(data["next"]["refs"], [21, 22, 23, 24])
        self.assertEqual(sum(row["kind"]=="test" for row in data["completed"]), 2)
        self.assertNotIn("recheck", [row["kind"] for row in data["pending"]])
        self.assertNotIn("upstream", str(data))
        for bad in (bash("git status -sb", "## stage...upstream/stage [ahead 1]"),
                    bash("echo test", "## stage...upstream/stage")):
            _, other = evaluate(*events[:-1], bad)
            self.assertFalse(any(r["kind"] == "git_tracking" for r in other["completed"]))

    def test_full_snapshot_and_performance_audit(self):
        a = start()
        name, args, raw = poll(a, "EXIT=0\n共 22 项检查，失败 0 项")
        full = (name, args, raw.replace("delta;", "full snapshot;"))
        note = ("Write", {"file_path": "review.md"}, "Successfully created and wrote to new file: review.md")
        rows, doc = evaluate(("user", "<user_query>请审计性能</user_query>"),
                             bash("git show HEAD:stats", "RSS 1.2 GB · 60 fps"),
                             bash("git pull", "Updating abc..def\nFast-forward"),
                             a, full, bash("python measure.py", "p50 (ms) 14.30, p95 23.0"), note)
        self.assertEqual(rows[2]["status"], "ok")
        self.assertEqual(doc["next"]["refs"], [1, 2, 9, 10])
        self.assertEqual(doc["next"]["kind"], "baseline")
        self.assertTrue({"git_pull", "test", "document"} <= {r["kind"] for r in doc["completed"]})
        self.assertFalse(any(r["kind"] == "recheck" for r in doc["pending"]))
        self.assertEqual(evaluate(a, (name, args, full[2].replace("chars=0-", "chars=10-")))[0][0]["status"],
                         "unknown")

    def test_raw_response_exit_code_and_incomplete_status(self):
        from core import events
        import gen_trace, tempfile, json
        rows_in = [
            {"id": "c1", "timestamp": 1000, "type": "function_call", "callId": "k1",
             "name": "Bash", "arguments": '{"command":"echo hi"}'},
            {"id": "r1", "timestamp": 1001, "type": "function_call_result", "callId": "k1",
             "name": "Bash", "status": "completed",
             "output": {"text": "Stdout: hi\nStderr: (empty)\nExit Code: 0\nSignal: (none)\n" + "x" * 280},
             "providerData": {"toolResult": {"rawResponse": {"exitCode": 0, "tool_error_code": "0"}}}},
            {"id": "c2", "timestamp": 1002, "type": "function_call", "callId": "k2",
             "name": "Edit", "arguments": '{"file_path":"a.py"}'},
            {"id": "r2", "timestamp": 1003, "type": "function_call_result", "callId": "k2",
             "name": "Edit", "status": "incomplete", "output": {"text": "not found"},
             "providerData": {"toolResult": {"error": "not found", "rawResponse": {"tool_error_code": "4003"}}}},
            {"id": "c3", "timestamp": 1004, "type": "function_call", "callId": "k3",
             "name": "Bash", "arguments": '{"command":"false"}'},
            {"id": "r3", "timestamp": 1005, "type": "function_call_result", "callId": "k3",
             "name": "Bash", "status": "completed", "output": {"text": "Stdout: \nStderr: err"},
             "providerData": {"toolResult": {"rawResponse": {"exitCode": 1, "tool_error_code": "8002"}}}},
        ]
        self.assertEqual(events.exit_code(rows_in[1]), 0)
        self.assertIsNone(events.tool_error_code(rows_in[1]))
        self.assertIsNone(events.exit_code(rows_in[3]))
        self.assertEqual(events.tool_error_code(rows_in[3]), "4003")
        self.assertEqual(events.exit_code(rows_in[5]), 1)
        self.assertEqual(events.tool_error_code(rows_in[5]), "8002")
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            for r in rows_in:
                fh.write(json.dumps(r) + "\n")
            tmp_p = fh.name
        try:
            ctx, _, _, _ = gen_trace.build(tmp_p, full=True)
            events.link_tools(ctx)
            acts = list(history.actions({"id": "s1", "src": "workbuddy"}, ctx))
            self.assertEqual([(a["status"], a["status_basis"], a["exit_code"]) for a in acts], [
                ("ok", "exit_code", 0),
                ("failed", "tool_status", None),
                ("failed", "exit_code", 1),
            ])
            self.assertEqual(acts[1].get("tool_status"), "incomplete")
            self.assertEqual(acts[1].get("tool_error_code"), "4003")
            self.assertEqual(acts[2].get("tool_error_code"), "8002")
            self.assertNotIn("tool_status", acts[0])
            self.assertNotIn("tool_error_code", acts[0])
            report = handoff.report(analytics, {"s": {"id": "s1", "src": "workbuddy"}, "ctx": ctx}, {})
            doc = report["data"]
            self.assertTrue(any(f["basis"] == "tool_status" for f in doc["failed"]))
            # 文本交接单必须能渲染 tool_status 依据（此前缺标签会 KeyError）。
            from core import handoff_text
            self.assertIn("[工具未完成或被拦]", handoff_text.sheet(doc, report["meta"]))
            self.assertIn("[tool incomplete or blocked]", handoff_text.sheet(doc, report["meta"], en=True))
        finally:
            Path(tmp_p).unlink(missing_ok=True)

    def test_list_output_and_completed_is_error(self):
        from core import events
        import gen_trace, tempfile, json
        rows_in = [
            {"id": "c1", "timestamp": 1000, "type": "function_call", "callId": "k1",
             "name": "present_files", "arguments": '{"paths":["a.md"]}'},
            {"id": "r1", "timestamp": 1001, "type": "function_call_result", "callId": "k1",
             "name": "present_files", "status": "completed",
             "output": [{"type": "input_text", "text": "presented ok"}]},
            {"id": "c2", "timestamp": 1002, "type": "function_call", "callId": "k2",
             "name": "DeferExecuteTool", "arguments": '{"tool":"edit"}'},
            {"id": "r2", "timestamp": 1003, "type": "function_call_result", "callId": "k2",
             "name": "DeferExecuteTool", "status": "completed",
             "output": {"type": "text", "text": "edit failed"},
             "providerData": {"toolResult": {"rawResponse": {"is_error": True}}}},
        ]
        self.assertTrue(events.is_tool_error(rows_in[3]))
        self.assertFalse(events.is_tool_error(rows_in[1]))
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            for r in rows_in:
                fh.write(json.dumps(r) + "\n")
            tmp_p = fh.name
        try:
            ctx, _, _, _ = gen_trace.build(tmp_p, full=True)
            events.link_tools(ctx)
            acts = list(history.actions({"id": "s2", "src": "workbuddy"}, ctx))
            self.assertEqual(ctx[acts[0]["result_idx"]]["t"], "presented ok")
            self.assertEqual((acts[1]["status"], acts[1]["status_basis"], acts[1].get("tool_status")),
                             ("failed", "tool_status", "error"))
        finally:
            Path(tmp_p).unlink(missing_ok=True)

    def test_scan_light_fast_paths_edge_cases(self):
        import gen_trace, tempfile, json
        # 1) reasoning 含转义引号/逗号、末尾双反斜杠、其后紧跟整型键 queuePosition 与 model，且行尾补读 cache_read_input_tokens
        fc_r = {
            "id": "fc1", "parentId": "p0", "timestamp": 1000, "type": "function_call",
            "providerData": {
                "conversationRequestId": "r1", "messageId": "m1", "stepSeq": 1,
                "reasoning": ('说明 ","model":"fake",\\"not_end\\":1 结尾\\\\' * 40),
                "queuePosition": 3, "queueTotal": 5, "model": "hy4-flash-free",
                "requestModelId": "hy4-flash-free", "requestModelName": "Hy4 flash",
                "traceId": "t1",
                "rawUsage": {"prompt_tokens": 200, "completion_tokens": 20, "credit": 0},
                "agent": "coder", "argumentsDisplayText": "echo hi",
            },
            "callId": "c1", "name": "Bash",
            "arguments": '{"command":"' + "a" * 1200 + '"}',
            "sessionId": "s1",
            "message": {"usage": {"input_tokens": 200, "cache_read_input_tokens": 120}},
        }
        # 2) 无 reasoning，rawUsage 缺 prompt_cache_hit_tokens，从行尾 message.usage 提取缓存命中
        fc_no_r = {
            "id": "fc2", "parentId": "fc1", "timestamp": 2000, "type": "function_call",
            "providerData": {
                "model": "deepseek-v4.1-flash", "agent": "coder",
                "rawUsage": {"prompt_tokens": 300, "completion_tokens": 30, "credit": 0.5},
            },
            "callId": "c2", "name": "Agent",
            "arguments": '{"prompt":"' + "b" * 1200 + '"}',
            "sessionId": "s1",
            "message": {"usage": {"input_tokens": 300, "cache_read_input_tokens": 150}},
        }
        # 3) message 的巨型 content 在 providerData 之前
        msg_tail = {
            "id": "m1", "parentId": "fc2", "timestamp": 3000, "type": "message",
            "role": "user", "content": "x" * 2000,
            "providerData": {"agent": "coder", "startsNewUserRequest": True},
            "sessionId": "s1",
        }
        # 4) 伪装嵌套 type=reasoning 的合法 function_call 行（depth!=1 不得误跳过）
        rows = [fc_r, fc_no_r, msg_tail]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")
            tmp_p = fh.name
        try:
            light = gen_trace.scan_light(tmp_p)
            deep = gen_trace.scan_file(tmp_p)
            self.assertEqual(light["calls"], 2)
            self.assertEqual(light["pin"], 500)
            self.assertEqual(light["hit"], 270)
            self.assertEqual(light["turns"], 1)
            self.assertEqual(light["models"], deep["models"])
            self.assertEqual(light["agent_calls"], [2000000])
            self.assertEqual(
                {k: light[k] for k in light if k != "digest"},
                {k: deep[k] for k in light if k != "digest"},
            )
            # 校验非 mmap 回退路径（直接走 _fast_cut_light）
            raw1 = (json.dumps(fc_r, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            m = gen_trace._TYPE_RX.search(raw1, 0, 400)
            self.assertIsNotNone(m)
            cand = gen_trace._fast_cut_light(raw1, 0, len(raw1), m.group(1), m.end())
            self.assertEqual(cand["providerData"]["model"], "hy4-flash-free")
            self.assertEqual(cand["message"]["usage"]["cache_read_input_tokens"], 120)
            # 校验 depth-1 守卫：嵌套对象内的 "type":"reasoning" 不得被误判跳过
            nested = b'{"x":{"type":"reasoning"},"type":"message","role":"user","timestamp":4000}\n'
            mn = gen_trace._TYPE_RX.search(nested, 0, 400)
            self.assertFalse(gen_trace._json_top_depth_one(nested[:mn.start()], mn.start()))
        finally:
            Path(tmp_p).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
