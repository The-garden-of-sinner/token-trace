"""交接入口回归，临时目录只含合成的五源记录。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import html
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import test_agent as agent
from scripts.handoff_cases import edit, sample, shell
from core import cli, demo
from server import analytics, handoff, history


def text(doc, lang="zh"):
    output = io.StringIO()
    with redirect_stdout(output):
        cli.render(doc, "handoff", lang)
    return output.getvalue()


def report(d, budget=900, context_chars=0):
    return handoff.report(analytics, d, {"budget_chars": [str(budget)],
                                        "context_chars": [str(context_chars)]})


class Evidence(unittest.TestCase):
    def test_candidate_followup_and_short_budget(self):
        d = sample(("user", "对照 /work/demo 的冷启动与首屏耗时"), ("user", "压缩摘要"),
                   ("user", "继续"), ("assistant", "private reply"), ("user", "后台注入"),
                   ("user", "<user_query>好了么？</user_query>"),
                   shell("secret command", "secret result"))
        d["ctx"][1]["origin"] = "compact"
        d["ctx"][4]["origin"] = "injected"
        d["s"]["title"] = "旧标题\n\x1b[31m"
        row = handoff._candidate(d["s"], d["ctx"], 160)
        preview = row["preview"]
        self.assertEqual([r["idx"] for r in preview["requests"]], [5, 2, 0])
        self.assertIn("对照 . 的冷启动", str(preview))
        for hidden in ("private", "secret", "压缩摘要", "后台注入", "<user_query>", "\n", "\x1b"):
            self.assertNotIn(hidden, str(preview) + preview.get("title", ""))
        self.assertNotIn("preview", handoff._candidate(d["s"], d["ctx"]))
        short = handoff._candidate(d["s"], d["ctx"], 2)["preview"]
        self.assertEqual(short, {"requests": [{"idx": 5, "text": "好了"}]})
        multi = handoff._candidate(dict(d["s"], _parts=2), d["ctx"], 160)
        self.assertTrue(multi["preview"]["main_part_only"])
        data = {"mode": "candidates", "candidates": [row, multi]}
        doc = dict(data=data, meta=dict(matched_sessions=2, next_offset=None, context_chars=1600))
        self.assertIn("最近请求 #5", text(doc))
        self.assertIn("主分片 #5", text(doc))
        self.assertIn("tt handoff demo", text(doc))
        self.assertNotRegex(text(doc, "en"), r"[\u4e00-\u9fff]")
        row["sid"] = "unknown && command"
        self.assertNotIn("&& command", text(doc))
        self.assertEqual(report(sample(("user", "改一下"), edit(), ("user", "好了么？")))["data"]["next"]["refs"], [1, 2])

    def test_request_boundary_and_followup(self):
        from scripts.test_workbuddy_runs import bash
        events = [("user", "修复文件"), edit(), ("assistant", "已修改")]
        d = sample(*events, ("user", "切到桌面"), src="workbuddy")
        hand = report(d, context_chars=1600)["data"]
        self.assertEqual(hand["next"]["refs"], [4])
        self.assertIsNone(hand["context"]["last_reply"])
        self.assertEqual(hand["context"]["status"]["reason"], "no_terminal_signal")
        self.assertEqual(hand["pending"][0]["kind"], "recheck")
        d = sample(*events, ("user", "切到桌面"), ("assistant", "已切换"), src="workbuddy")
        self.assertEqual(report(d)["data"]["next"]["refs"], [5])
        noise = [("Read", {"file_path": "a"}, "ok")] * 35
        d = sample(*events, *noise, ("user", "继续复测刚才的改动"))
        self.assertEqual(report(d)["data"]["next"]["refs"], [1, 2])
        d = sample(*events, ("user", "push 一下"),
                   bash("git push", "To example:repo\n   1234567..0123456  main -> main"), src="workbuddy")
        self.assertEqual(report(d)["data"]["next"]["refs"], [5, 6])
        self.assertEqual(report(sample())["data"]["context"]["status"]["reason"], "no_turn")

    def test_distinct_writes_safe_labels_and_refs(self):
        for root, files in (("/work/token-trace", ["a.py", "b.py", "c.py"]),
                            ("C:/repo", ["a.py", "b.py", "c.py"])):
            def event(f):
                path = root + "/src/" + f
                return ("Edit", {"file_path": path}, "Successfully edited file: " + path)
            d = sample(("user", "修复"), *(event(f) for f in files), src="workbuddy")
            d["s"]["ws"] = root
            hand = report(d, context_chars=1600)["data"]
            self.assertEqual(hand["next"]["refs"], [5, 6])
            self.assertIn("c.py", hand["next"]["text"])
            self.assertNotIn("a.py", hand["next"]["text"])
            plain = report(d)
            self.assertNotIn("c.py", str(plain))
            self.assertEqual(len(plain["data"]["completed"]), 3)
            self.assertNotIn(root, str(hand) + str(plain))
            for path in ("secret.py", "../private.py", "dir/.env", "pass/token.py"):
                d = sample(event("a.py"), event(path), src="workbuddy")
                d["s"]["ws"] = root
                result = report(d, context_chars=1600)["data"]
                self.assertNotIn("a.py", result["next"]["text"])
                self.assertNotIn(path.split("/")[-1], str(result))
        self.assertEqual(handoff._file(["/work/demo2/other.py"], "/work/demo"), "other.py（工作区外）")
        self.assertEqual(handoff._file(["/tmp/other.py"]), "文件")
        self.assertEqual(handoff._file(["/home/person/.config/other.py"], "/work/demo"), "文件")
        self.assertEqual(handoff._file([r"C:\Repo\lib\Name.py"], "c:/repo"), "Name.py")

    def test_workbuddy_windows_write_receipt_separators(self):
        events = (
            ("user", "更新说明"),
            ("Edit", {"file_path": "C:/repo/src/a.py"}, r"Successfully edited file: C:\repo\src\a.py"),
            ("Write", {"file_path": r"C:\repo\notes.md"}, "Successfully created and wrote to new file: C:/repo/notes.md"),
        )
        d = sample(*events, src="workbuddy")
        data = report(d)["data"]
        self.assertFalse(any(r["kind"] == "write" for r in data["pending"]), data["pending"])
        self.assertEqual(sorted(r["kind"] for r in data["completed"]), ["document", "write"])
        self.assertTrue(handoff._wb_write_receipt("Edit", ["C:/repo/a.py"], r"Successfully edited file: C:\repo\a.py"))
        self.assertFalse(handoff._wb_write_receipt("Edit", ["C:/repo/a.py"], r"Successfully edited file: C:\repo\b.py"))
        self.assertFalse(handoff._wb_write_receipt("Edit", ["/work/a.py"], "Successfully edited file: /work\\a.py"))

    def test_workbuddy_native_terminal_status(self):
        d = sample(("user", "<user_query>检查本轮结果</user_query>"), ("assistant", "完成"),
                   src="workbuddy")
        d["meta"]["_turn_events"] = [
            dict(kind="start", turn_id="req-1", basis="acp_request", at=0, ts=1),
            dict(kind="completed", turn_id="req-1", basis="acp_end_turn", at=2, ts=2, reply_idx=1),
        ]
        doc = report(d, context_chars=1600)
        self.assertEqual(doc["data"]["context"]["status"],
                         {"key": "completed", "hint": "native", "refs": [0, 1]})
        self.assertIn("最近一轮已正常结束", text(doc))
        self.assertEqual(doc["data"]["next"]["kind"], "reply")

    def test_workbuddy_inferred_terminal_status(self):
        d = sample(("user", "<user_query>检查本轮结果</user_query>"), ("assistant", "完成"),
                   src="workbuddy")
        d["meta"]["_turn_events"] = [
            dict(kind="start", turn_id="req-1", basis="acp_request", at=0, ts=1),
            dict(kind="completed", turn_id="req-1", basis="inferred_final_reply", at=2, ts=2, reply_idx=1),
        ]
        doc = report(d, context_chars=1600)
        self.assertEqual(doc["data"]["context"]["status"],
                         {"key": "completed", "hint": "inferred", "refs": [0, 1]})
        self.assertIn("推断已结束", text(doc))
        self.assertNotIn("最近一轮已正常结束", text(doc))
        self.assertIn("inferred", text(doc, "en"))
        self.assertEqual(doc["data"]["next"]["kind"], "reply")

    def test_pending_evidence_snippet_only_with_context_budget(self):
        d = sample(("user", "修复"), shell("pytest -q", "7 failed", 1),
                   ("assistant", "测试全部通过"), src="workbuddy")
        plain = report(d)["data"]
        self.assertTrue(plain["pending"])
        self.assertTrue(all("evidence_snippet" not in r for r in plain["pending"]))
        data = report(d, context_chars=1600)["data"]
        snippets = [r["evidence_snippet"] for r in data["pending"][:3] if "evidence_snippet" in r]
        self.assertTrue(snippets)
        self.assertTrue(all(len(s) <= 240 for s in snippets))

    def test_pending_evidence_snippet_only_with_context_budget(self):
        d = sample(("user", "修复"), shell("pytest -q", "7 failed", 1),
                   ("assistant", "测试全部通过"), src="workbuddy")
        plain = report(d)["data"]
        self.assertTrue(plain["pending"])
        self.assertTrue(all("evidence_snippet" not in r for r in plain["pending"]))
        data = report(d, context_chars=1600)["data"]
        snippets = [r["evidence_snippet"] for r in data["pending"][:3] if "evidence_snippet" in r]
        self.assertTrue(snippets)
        self.assertTrue(all(len(s) <= 240 for s in snippets))

    def test_recent_records_do_not_lose_to_old_pushes(self):
        from scripts.test_workbuddy_runs import bash
        push = bash("git push", "To host:repo\n   1234567..2345678  main -> main")
        d = sample(*([push] * 12), ("user", "检查工作区"), bash("git status -sb", "## main...origin/main"),
                   bash("ls", "bad", 2), src="workbuddy")
        r = report(d)["data"]
        self.assertEqual(r["completed"][0]["kind"], "git_tracking")
        self.assertEqual(r["next"]["kind"], "failure")
        self.assertEqual(r["next"]["refs"], [27, 28])
        for cap in (1, 4, 13, 100):
            doc = report(d, context_chars=cap)
            self.assertLessEqual(doc["meta"]["used_context_chars"], cap)

    def test_brief_explains_limits(self):
        d = sample(*([("user", "需求" * 80), ("assistant", "答复" * 100)] * 8))
        doc = history.brief(analytics, d, {"budget_chars": ["100"]})
        self.assertEqual((doc["meta"]["user_count"], doc["meta"]["reply_count"]), (8, 8))
        out = io.StringIO()
        with redirect_stdout(out):
            cli.render(doc, "brief")
        self.assertIn("5/8", out.getvalue())
        self.assertIn("--last", out.getvalue())
        self.assertIn("--budget", out.getvalue())

    def test_english_preserves_evidence_without_another_query(self):
        from core import handoff_en
        from scripts.benchmark_handoff import cases
        self.assertTrue(set(handoff._NEXT) <= set(handoff_en.NEXT))
        self.assertTrue({label for _, label in handoff._GOALS} <= set(handoff_en.GOALS))
        for name, d, *_ in cases():
            with self.subTest(name=name), patch.object(cli, "fetch", side_effect=AssertionError):
                doc = report(d)
                original = deepcopy(doc)
                zh, en = text(doc), text(doc, "en")
                self.assertEqual(doc, original)
                self.assertEqual(re.findall(r"#\d+", zh), re.findall(r"#\d+", en))
                self.assertNotRegex(en, r"[\u4e00-\u9fff]|Review the cited evidence")
                for label in ("Completed", "Past failures", "Needs verification"):
                    self.assertIn(label, en)

    def test_english_does_not_reveal_hidden_text_or_promote_a_claim(self):
        d = sample(("user", "fix secretPrompt"), edit("/home/person/secret.py"),
                   shell("pytest secret", "7 failed", 1),
                   shell("pytest secret", "7 passed", 0), ("assistant", "CI passed"))
        doc = report(d)
        en = text(doc, "en")
        self.assertNotRegex(en, r"secret|person|pytest|CI passed")
        self.assertIn("same command later passed", en)
        self.assertIn("assistant claim", en)
        self.assertIn("exit code 1", en)
        doc["data"]["failed"][0]["text"] = "unknown secret label"
        self.assertNotIn("secret", text(doc, "en"))

    def test_language_is_local_and_empty_results_suggest_an_offline_sample(self):
        for target in ("--here", "codex-demo"):
            base = ["handoff", target, "--json"]
            self.assertEqual(cli.build_request(cli.parser().parse_args(base)),
                             cli.build_request(cli.parser().parse_args(base+["--lang", "en"])))
        doc = dict(data=dict(mode="empty"), meta={})
        self.assertIn("tt demo --handoff --lang en", text(doc, "en"))
        self.assertIn("先体验离线示例", text(doc))

    def test_checkout(self):
        d = demo.sample()
        original = deepcopy(d["ctx"])
        doc = report(d)
        self.assertEqual(d["ctx"], original)
        data = doc["data"]
        self.assertEqual(data["goal"]["refs"], [75])
        self.assertEqual(data["next"]["kind"], "ci_log")
        self.assertEqual(data["next"]["refs"], [72, 73])
        self.assertIn(([57, 58], "diff"), [(r["refs"], r["basis"]) for r in data["completed"]])
        self.assertIn(([62, 63], "heuristic"), [(r["refs"], r["basis"]) for r in data["completed"]])
        self.assertEqual([r["refs"] for r in data["failed"]], [[54, 55]])
        self.assertIn([74], [r["refs"] for r in data["pending"]])
        self.assertIn(("ci_revision", [79, 80]), [(r["kind"], r["refs"]) for r in data["pending"]])
        self.assertNotIn("d0d4f0a", str(doc))
        self.assertIn("lru.go", text(doc))
        self.assertIn("18427", text(doc))
        self.assertNotIn("gh run", str(doc))

    def test_local_commits_are_only_pointers_for_ci_review(self):
        ci = shell("gh run view 42 --log-failed", "FAIL example")
        log = shell("git log --oneline -5", "abcdef0 secretSubject\n0123456 another", 0)
        doc = report(sample(ci, log, log))
        self.assertEqual(doc["data"]["next"]["refs"], [0, 1])
        self.assertEqual([r["refs"] for r in doc["data"]["pending"] if r["kind"] == "ci_revision"], [[4, 5]])
        self.assertFalse(doc["data"]["completed"])
        self.assertNotRegex(str(doc)+text(doc, "en"), "abcdef0|secretSubject")
        for events in ((log,), (log, ci), (ci, shell("git log --oneline", "fatal: missing", 1)),
                       (ci, shell("git log --oneline -5", None, None)),
                       (ci, shell("git log --oneline | tail -5", "abcdef0 not trusted", 0)),
                       (ci, shell("git log --oneline", "abcdef0 unconfirmed", 1)),
                       (ci, shell("echo git log --oneline", "abcdef0 not trusted", 0))):
            self.assertNotIn("ci_revision", str(report(sample(*events))))

    def test_requests_around_compaction(self):
        doc = report(demo.sample())
        self.assertIn("用户请求  压缩前 #53 · 压缩后 #61", text(doc))
        self.assertNotIn("singleflight", str(doc))
        rows = [("user", "<user_query>secretBefore</user_query>"),
                ("user", "# AGENTS.md instructions"), ("user", "secretSummary"),
                ("user", "secretInjected"), ("user", "secretTask"), ("user", "secretAfter"),
                ("user", "secretLatest")]
        d = sample(*rows, src="workbuddy", compaction=2)
        for i, origin in enumerate(("compact", "injected", "task"), 2):
            d["ctx"][i]["origin"] = origin
        doc = report(d, 100)
        self.assertEqual(doc["data"]["goal"]["refs"], [6])
        self.assertEqual(doc["meta"]["pre_compaction_user_idx"], 0)
        self.assertEqual(doc["meta"]["post_compaction_user_idx"], 5)
        self.assertNotIn("secret", text(doc) + str(doc))
        self.assertIn("压缩前 #0 · 压缩后 #5", text(doc))
        for at, before, after in ((None, None, None), (0, None, 0), (1, 0, 1), (2, 1, None)):
            d = sample(("user", "one"), ("user", "two"), compaction=at)
            meta = report(d)["meta"]
            self.assertEqual((meta["pre_compaction_user_idx"], meta["post_compaction_user_idx"]),
                             (before, after))
        d["compacts"] = [{"at": 0}, {"at": 1}]
        self.assertIn("压缩前 #0 · 压缩后 #1", text(report(d)))

    def test_test_outcomes(self):
        d = sample(shell("pytest a", "1 failed", 1), shell("pytest b", "2 passed", 0))
        self.assertEqual(report(d)["data"]["next"]["kind"], "failure")
        d = sample(shell("pytest a", "1 failed", 1), shell("pytest a", "2 passed", 0))
        r = report(d)["data"]
        self.assertEqual(r["failed"][0]["retry_refs"], [2, 3])
        self.assertEqual(r["completed"][0]["exit_code"], 0)
        self.assertEqual(r["next"]["kind"], "workspace")
        for cmd, output, code, kind in (("pytest", "1 failed", 0, "conflict"),
                                        ("python3 scripts/selftest.py", "共 12 项检查，失败 1 项", 0, "conflict"),
                                        ("pytest --collect-only", "5 tests collected", 0, "unconfirmed"),
                                        ("pytest", "no tests ran", 0, "unconfirmed"),
                                        ("pytest | tail", "4 passed", 0, "compound"),
                                        ("cat pytest.log", "FAIL", 0, "log"),
                                        ("pytest", None, None, "unconfirmed")):
            data = report(sample(shell(cmd, output, code)))["data"]
            self.assertFalse(data["completed"])
            self.assertFalse(data["failed"])
            self.assertEqual(data["pending"][0]["kind"], kind)

    def test_claims_and_staleness(self):
        doc = report(sample(("user", "修复缓存"), ("user", "先审查"), ("assistant", "已部署")))
        self.assertEqual(doc["data"]["goal"]["refs"], [1])
        self.assertFalse(doc["data"]["completed"])
        self.assertEqual(doc["data"]["pending"][0]["basis"], "assistant")
        doc = report(sample(shell("go test ./...", "ok cache"), edit()))
        self.assertEqual(doc["data"]["next"]["kind"], "recheck")
        self.assertEqual(doc["data"]["next"]["refs"], [0, 1, 2, 3])
        self.assertFalse(report(sample(edit(result=None)))["data"]["completed"])
        doc = report(sample(edit(), shell("cargo build", "ok", 0)))
        self.assertEqual(doc["data"]["next"]["kind"], "recheck")

    def test_unverified_claim_after_partial_pass(self):
        failed = shell("pytest tests/test_export.py", "1 failed", 1)
        passed = shell("pytest tests/test_core.py", "7 passed", 0)
        for msg in ("测试全都通过了，已经发布", "测试均通过", "所有测试通过", "All tests passed"):
            data = report(sample(failed, edit("src/format.py"), passed, ("assistant", msg)))["data"]
            self.assertEqual(data["next"]["refs"], [0, 1])
            self.assertNotIn("retry_refs", data["failed"][0])
            self.assertEqual([(r["kind"], r["refs"]) for r in data["pending"]], [("claim", [6])])
        for msg in ("已经发布", "CI通过"):
            data = report(sample(passed, ("assistant", msg)))["data"]
            self.assertEqual(data["pending"][0]["basis"], "assistant")
        for msg in ("测试未全部通过", "Not all tests passed", "not deployed"):
            self.assertFalse(report(sample(("assistant", msg)))["data"]["pending"])

    def test_overlapping_checks(self):
        start = shell("pytest", "Wall time: 0.1 seconds\nProcess running with session ID 411\nOutput:\n")
        def end(code):
            return ("write_stdin", {"session_id": 411, "chars": ""},
                    "Wall time: 1.0 seconds\nProcess exited with code %d\nOutput:\n" % code)
        data = report(sample(start, edit("tests/test_import.py"), end(0)))["data"]
        self.assertEqual(data["completed"][0]["refs"], [0, 1, 4, 5])
        self.assertIn("覆盖范围", data["pending"][0]["text"])
        self.assertEqual(data["next"]["refs"], list(range(6)))
        passed = shell("pytest", "1 passed", 0)
        overlap = (start, passed, end(1))
        self.assertNotIn("retry_refs", report(sample(*overlap))["data"]["failed"][0])
        data = report(sample(*overlap, passed))["data"]
        self.assertEqual(data["failed"][0]["retry_refs"], [6, 7])
        self.assertEqual(data["next"]["kind"], "workspace")

    def test_multiple_retries(self):
        fail = shell("pytest", "failed", 1)
        doc = report(sample(fail, fail, shell("pytest", "1 passed", 0)))
        self.assertEqual([r.get("retry_refs") for r in doc["data"]["failed"]], [[4, 5], [4, 5]])
        self.assertEqual(doc["data"]["next"]["kind"], "workspace")

    def test_wrapped_stats(self):
        start = ("exec", "run()", agent.CodexRunTests.wrapped('{"session":42}'))
        def summary(output, code):
            result = dict(chunk_id="abc", wall_time_seconds=0.3, output=output, exit_code=code)
            end = ("exec", agent.CodexRunTests.poll, agent.CodexRunTests.wrapped(json.dumps(result)))
            return report(sample(start, end))["data"]

        ok = "共 123 项检查，失败 0 项"
        fail = "共 123 项检查，失败 1 项"
        data = summary(ok, 0)
        self.assertEqual(data["completed"][0]["refs"], [0, 1, 2, 3])
        self.assertEqual(data["completed"][0]["basis"], "output")
        self.assertEqual(data["next"]["kind"], "scope")
        self.assertFalse(summary(ok, 2)["completed"])
        self.assertFalse(summary(fail+"\n"+ok, 0)["completed"])
        self.assertEqual(summary(fail, 1)["failed"][0]["kind"], "report")

    def test_fixed_cases(self):
        from scripts.benchmark_handoff import run
        result = run(rounds=1)
        self.assertEqual(result["unexpected_completed"], 0)
        self.assertEqual(result["missed_failures"] + result["missed_pending"], 0)
        self.assertEqual(result["correct_next"], result["tasks"])
        self.assertEqual(result["modes"]["handoff"]["complete"], result["tasks"])

    def test_privacy_and_budget(self):
        sentinel = "hiddenSentinel"
        d = sample(("user", "修复 "+sentinel), ("assistant", "已上线 "+sentinel),
                   ("user", "<send_user_message_question_reply>授权</send_user_message_question_reply>"),
                   edit("/home/"+sentinel+"/demo.py"), edit(r"C:\secrets\hiddenSentinel.py"),
                   edit("token_hiddenSentinel.py"), shell("pytest --token "+sentinel, sentinel, 0),
                   *[shell("pytest %d" % i, "secret", 1) for i in range(9)],
                   skipped=2, parts=3, compaction=2)
        d["s"].update(ws="/"+sentinel, title=sentinel)
        for size in (100, 150, 900):
            doc = report(d, size)
            self.assertNotIn(sentinel, str(doc) + text(doc))
            self.assertEqual(doc["data"]["goal"]["refs"], [0])
            self.assertLessEqual(doc["meta"]["used_chars"], size)
            self.assertTrue(doc["meta"]["omitted"]["failed"])
            self.assertIn("只有标记", text(doc))
            self.assertIn("3 个分片", text(doc))
            self.assertIn("跳过 2 行", text(doc))
        self.assertIsNone(report(sample())["data"]["goal"])
        self.assertNotIn("#-1", text(report(sample())))

    def test_context_skeleton_is_optional_budgeted_and_private(self):
        d = sample(("user", "<user_query>修复 cache.py 在 /work/demo 下的超时</user_query>"),
                   ("user", "secretInjected"), ("user", "secretCompact"),
                   ("assistant", "已修改 cache.py，仍需复测"),
                   ("user", "再检查一遍测试"),
                   edit("src/cache.py"), shell("pytest", "1 failed", 1), ("assistant", "测试还没跑完"))
        for i, origin in ((1, "injected"), (2, "compact")):
            d["ctx"][i]["origin"] = origin

        plain = report(d)
        self.assertNotIn("user_requests", plain["data"]["context"])
        for secret in ("secretInjected", "secretCompact", "cache.py 在"):
            self.assertNotIn(secret, str(plain) + text(plain))
        self.assertIn("check_commands", plain["data"]["context"])
        self.assertIn("当前状态", text(plain))
        self.assertIn("核对现状", text(plain))

        full = report(d, context_chars=700)
        ctx = full["data"]["context"]
        joined = [r["text"] for r in ctx["user_requests"]]
        self.assertTrue(any("修复 cache.py 在 . 下的超时" in t for t in joined))
        self.assertTrue(any("再检查一遍测试" in t for t in joined))
        self.assertFalse(any("secret" in t for t in joined))
        self.assertTrue(all(not t.startswith("<") for t in joined))
        self.assertIn("测试还没跑完", ctx["last_reply"]["text"])
        self.assertLessEqual(full["meta"]["used_context_chars"], 700)
        self.assertLessEqual(full["meta"]["used_chars"], full["meta"]["budget_chars"])
        self.assertNotIn("/work/demo", str(full))

        zh, en = text(full), text(full, "en")
        self.assertEqual(re.findall(r"#\d+", zh), re.findall(r"#\d+", en))
        self.assertNotRegex(en, r"[\u4e00-\u9fff]|secret|pytest")
        for label in ("Current status", "Recent user requests", "Last assistant reply", "Check current tree"):
            self.assertIn(label, en)

    def test_next_text_names_concrete_target_without_breaking_kind(self):
        recheck = report(sample(shell("go test ./...", "ok cache"), edit("src/lru.go")))["data"]["next"]
        self.assertEqual(recheck["kind"], "recheck")
        self.assertIn("lru.go", recheck["text"])
        self.assertNotIn("#", recheck["text"])
        patch_event = ("exec",
                       "text(await tools.apply_patch(String.raw`*** Begin Patch\n*** Update File: README.md\n*** End Patch`)",
                       "Done")
        patch_open = (patch_event[0], patch_event[1], None)
        patch = report(sample(patch_open))["data"]["next"]
        self.assertEqual(patch["kind"], "patch")
        self.assertIn("README.md", patch["text"])
        self.assertNotIn("#", patch["text"])
        done_patch = report(sample(patch_event))["data"]
        self.assertTrue(any(r["kind"] == "write" for r in done_patch["completed"]))
        self.assertFalse(any(r["kind"] == "patch" for r in done_patch["pending"]))


class PublicAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="tt-handoff-")
        cls.addClassCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {})
        env.start()
        cls.addClassCleanup(env.stop)
        agent.HOME = Path(tmp.name)
        agent.setup(agent.HOME)

    def test_five_sources(self):
        for src in ("workbuddy", "codex", "dsh", "zcode", "antigravity"):
            sid = agent.sid(src)
            path = "/api/s/" + sid
            doc = agent.query(path + "/handoff")
            self.assertEqual(doc["data"]["sid"], sid)
            self.assertIn("回查", text(doc))
            self.assertIn("Inspect  tt around " + sid, text(doc, "en"))
            for key in ("completed", "failed", "pending"):
                for row in doc["data"][key]:
                    for idx in row["refs"]:
                        self.assertIn("text", agent.get(path + "/blocks/%d" % idx))
            if src == "antigravity":
                self.assertFalse(doc["data"]["completed"])
                self.assertTrue(doc["data"]["pending"])
                self.assertFalse(doc["meta"]["tool_results"])

    def test_private_and_invalid(self):
        from core.privacy import PrivacyRules
        s = agent.sid("workbuddy")
        p = "/api/s/"+s+"/handoff"
        agent.query(p, expected=400, budget_chars=99)
        args = cli.parser().parse_args(["handoff", s, "--json"])
        self.assertEqual(cli.build_request(args), (p, {"fresh": 1, "context_chars": 1600}))
        for extra, expected in ((["--evidence-only"], 0), (["--context-chars", "0"], 0),
                                (["--context-chars", "500"], 500)):
            req = cli.build_request(cli.parser().parse_args(["handoff", s, "--json"] + extra))
            self.assertEqual(req, (p, {"fresh": 1, "context_chars": expected}))
        with self.assertRaises(ValueError):
            cli.build_request(cli.parser().parse_args(["handoff", s, "--evidence-only", "--context-chars", "100"]))
        agent.query(p)
        token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={s: True}), "display": {}})
        try:
            agent.query(p, expected=404)
            agent.query("/api/s/no-such-sid/handoff", expected=404)
            with self.assertRaises(KeyError):
                agent.T.v_session({"view": ["handoff"]}, s)
        finally:
            agent.T.PUBLIC_VIEW.reset(token)

    def test_handoff_page(self):
        s = agent.sid("workbuddy")
        with patch.object(handoff, "report", side_effect=AssertionError("eager analysis")):
            self.assertIn("?view=handoff", agent.T.v_session({}, s))
        page = agent.T.v_session({"view": ["handoff"]}, s)
        copy = re.search(r'<textarea readonly[^>]*>(.*?)</textarea>', page, re.S)
        self.assertIsNotNone(copy)
        self.assertEqual(html.unescape(copy[1]),
                         text(agent.query("/api/s/"+s+"/handoff", context_chars=1600)).rstrip("\n"))
        self.assertIn("最近用户要求", html.unescape(copy[1]))
        self.assertIn("context_chars=0", page)
        plain = agent.T.v_session({"view": ["handoff"], "context_chars": ["0"]}, s)
        plain_copy = re.search(r'<textarea readonly[^>]*>(.*?)</textarea>', plain, re.S)[1]
        self.assertEqual(html.unescape(plain_copy),
                         text(agent.query("/api/s/"+s+"/handoff", context_chars=0)).rstrip("\n"))
        self.assertNotIn("最近用户要求", html.unescape(plain_copy))
        self.assertIn('/s/'+s+'/b/73"', page)
        self.assertIn('/s/'+s+'/b/53"', page)
        self.assertIn('/s/'+s+'/b/61"', page)
        self.assertIn('/api/s/'+s+'/handoff"', page)
        self.assertNotIn("gh run view", page)
        self.assertNotIn(agent.T.STORE.by_id(s)["ws"], page)
        self.assertNotIn("<script", page.lower())
        self.assertLessEqual(len(page.encode()), 200*1024)
        from server.views import _handoff_page
        doc = report(demo.sample())
        doc["data"]["next"]["text"] = '</textarea><script>unsafe()</script>'
        with patch.object(handoff, "report", return_value=doc):
            escaped = _handoff_page({})
        self.assertEqual(escaped.count("</textarea>"), 1)
        self.assertNotIn("<script", escaped.lower())

    def test_candidates_not_selected_by_page_size(self):
        ws = agent.T.STORE.by_id(agent.sid("workbuddy"))["ws"]
        first = agent.query("/api/handoff", ws=ws+"/internal")
        self.assertEqual(first["data"]["mode"], "candidates")
        self.assertEqual(len(first["data"]["candidates"]), 3)
        self.assertNotIn(ws, str(first))
        self.assertIn("--offset 3", text(first))
        en = text(first, "en")
        self.assertNotIn(ws, en)
        self.assertNotRegex(en, r"[\u4e00-\u9fff]")
        self.assertIn("tt handoff SID --lang en", en)
        self.assertIn("--offset 3", en)
        with patch.object(handoff, "report", side_effect=AssertionError("candidate preview leaked")), \
                patch.object(handoff.retrieval, "content", wraps=handoff.retrieval.content) as content:
            one = agent.query("/api/handoff", ws=ws, limit=1)
            self.assertEqual(content.call_count, 1)
        self.assertEqual(one["data"]["mode"], "candidates")
        self.assertNotIn("completed", str(one))
        self.assertNotIn("title", str(one))
        self.assertEqual(one["data"]["candidates"], first["data"]["candidates"][:1])
        second = agent.get("/api/handoff", ws=ws, offset=1, limit=1)
        self.assertEqual(second["candidates"], first["data"]["candidates"][1:2])
        for args in ({}, {"ws": ws, "sid": "x"}, {"ws": ws, "limit": 11},
                     {"ws": ws, "ws_mode": "tree"}, {"ws": ws, "budget_chars": 0}):
            agent.query("/api/handoff", expected=400, **args)

    def test_unique_and_privacy_change(self):
        s = agent.sid("codex")
        ws = agent.T.STORE.by_id(s)["ws"]
        self.assertEqual(agent.get("/api/handoff", ws=ws, src="codex")["sid"], s)
        self.assertEqual(agent.get("/api/handoff", ws=ws, src="codex", exclude_sid=s)["mode"], "empty")
        visible = agent.query("/api/handoff", ws=ws, limit=10, context_chars=120)
        self.assertIn(s, str(visible))
        used = 0
        for row in visible["data"]["candidates"]:
            preview = row["preview"]
            used += len(preview.get("title", "")) + sum(len(r["text"]) for r in preview["requests"])
        self.assertTrue(0 < used <= 120)
        self.assertIn("--context-chars 120", text(visible))
        plain = agent.query("/api/handoff", ws=ws, limit=10, context_chars=0)
        self.assertNotIn("preview", str(plain["data"]))
        self.assertIn("--evidence-only", text(plain))
        self.assertIn("--offset 0", text(agent.query("/api/handoff", ws=ws, offset=1000)))
        from core.privacy import PrivacyRules
        token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={s: True}), "display": {}})
        try:
            hidden = agent.query("/api/handoff", ws=ws, limit=10, context_chars=120)
            self.assertNotIn(s, str(hidden))
            self.assertEqual(hidden["meta"]["matched_sessions"], visible["meta"]["matched_sessions"]-1)
            agent.query("/api/s/"+s+"/handoff", expected=404)
        finally:
            agent.T.PUBLIC_VIEW.reset(token)

    def test_no_parent_fallback(self):
        base = [dict(id="child", src="codex", ws="/work/demo"), dict(id="parent", src="dsh", ws="/work")]
        with patch.object(agent.T.STORE, "sessions", return_value=base):
            for params in ({"exclude_sid": "child"}, {"src": "dsh"}):
                doc = agent.query("/api/handoff", ws="/work/demo/src", **params)
                self.assertEqual(doc["data"], {"mode": "empty", "candidates": []})
                self.assertNotIn("parent", str(doc))

    def test_workbuddy_preview_uses_only_stable_line_numbers(self):
        import zlib
        store = agent.T.STORE
        store.sessions(refresh=True)
        sid = agent.sid("workbuddy")
        s = store.by_id(sid)
        original = handoff._candidate_row(agent.T, s, 160)
        self.assertTrue(original["preview"]["requests"])
        saved = zlib.decompress(store._metrics[sid, "candidate"][1])
        self.assertNotIn(b'"preview"', saved)
        self.assertNotIn(b'"text"', saved)
        with patch.object(handoff.retrieval, "content", side_effect=AssertionError("full scan")), \
                patch.object(agent.T.G, "build_lines", wraps=agent.T.G.build_lines) as lines:
            self.assertNotIn("preview", handoff._candidate_row(agent.T, s, 0))
            lines.assert_not_called()
            self.assertEqual(handoff._candidate_row(agent.T, s, 160), original)
            self.assertLessEqual(len(lines.call_args.args[1]), 3)
            small = handoff._candidate_row(agent.T, s, 5)
            self.assertLessEqual(len(small["preview"]["requests"][0]["text"]), 5)
        with patch.object(agent.T.G, "build_lines", return_value=([], [], {}, [])):
            self.assertEqual(handoff._candidate_row(agent.T, s, 160), original)

    def test_cli_selection(self):
        parser = cli.parser()
        for args in (["--here"], ["--here", "--json"], ["demo", "--json"]):
            self.assertEqual(cli.build_request(parser.parse_args(["handoff"] + args))[1]["context_chars"], 1600)
            plain = parser.parse_args(["handoff", "--evidence-only"] + args)
            self.assertEqual(cli.build_request(plain)[1]["context_chars"], 0)
        for args in (["handoff"], ["handoff", "x", "--here"]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                parser.parse_args(args)
        with self.assertRaises(ValueError):
            cli.build_request(parser.parse_args(["handoff", "x", "--limit", "1"]))
        args = parser.parse_args(["handoff", "--here", "--exclude-sid", "old"])
        clean_env = {"CODEBUDDY_SESSION_ID": "", "CLAUDE_SESSION_ID": "",
                     "CODEX_THREAD_ID": "", "TT_EXCLUDE_SID": ""}
        with patch.dict(os.environ, dict(clean_env, CODEX_THREAD_ID="new"), clear=False):
            path, q = cli.build_request(args)
            self.assertEqual((path, q["ws_mode"], q["ws"]), ("/api/handoff", "here", os.getcwd()))
            self.assertEqual(q["exclude_sid"], "old,codex-new")
            self.assertEqual(q["fresh"], 1)
        with patch.dict(os.environ, dict(clean_env, CODEX_THREAD_ID="bad,other"), clear=False):
            self.assertEqual(cli.build_request(args)[1]["exclude_sid"], "old")

    def test_cli_self_and_exclusion_options(self):
        from server.retrieval import exclude_sid_matcher
        parser = cli.parser()
        clean_env = {"CODEBUDDY_SESSION_ID": "", "CLAUDE_SESSION_ID": "",
                     "CODEX_THREAD_ID": "", "TT_EXCLUDE_SID": ""}

        def req(argv, **env):
            with patch.dict(os.environ, dict(clean_env, **env), clear=False):
                return cli.build_request(parser.parse_args(argv))[1]

        # handoff --here 同时识别 WorkBuddy 与 Codex 当前会话；--include-self 关闭自动排除
        q = req(["handoff", "--here"], CODEBUDDY_SESSION_ID="wb-1", CODEX_THREAD_ID="cx-1")
        self.assertEqual(q["exclude_sid"], "wb-1,codex-cx-1")
        q = req(["handoff", "--here", "--include-self"], CODEBUDDY_SESSION_ID="wb-1", CODEX_THREAD_ID="cx-1")
        self.assertNotIn("exclude_sid", q)

        # --exclude-self 显式排除并合并 TT_EXCLUDE_SID；TT_EXCLUDE_SID 不影响单会话命令
        q = req(["search", "foo", "--exclude-sid", "manual", "--exclude-self"],
                CODEBUDDY_SESSION_ID="self-wb", TT_EXCLUDE_SID=" bench-1, ,bench-2 ")
        self.assertEqual(q["exclude_sid"], "manual,self-wb,bench-1,bench-2")
        q = req(["search", "foo"], TT_EXCLUDE_SID="bench-9")
        self.assertEqual(q["exclude_sid"], "bench-9")
        q = req(["brief", "s1"], TT_EXCLUDE_SID="bench-9")
        self.assertNotIn("exclude_sid", q)
        q = req(["handoff", "s1"], TT_EXCLUDE_SID="bench-9")
        self.assertNotIn("exclude_sid", q)
        with self.assertRaises(ValueError), patch.dict(os.environ, clean_env, clear=False):
            cli.build_request(parser.parse_args(["search", "foo", "--exclude-self"]))
        for argv in (["handoff", "s1", "--exclude-self"], ["audit", "s1", "--exclude-self"],
                     ["handoff", "s1", "--include-self"]):
            with self.assertRaises(ValueError):
                cli.build_request(parser.parse_args(argv))
        for argv in (["handoff", "--here", "--include-self", "--exclude-self"], ["handoff", "--include-self"]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                parser.parse_args(argv)

        # 裸 UUID 规范化匹配（大小写不敏感）：WB 裸 UUID 与 codex-/antigravity-/dsh-/zcode-；完整 SID 精确匹配
        uid = "da171d1f-7bb2-4d6a-9a70-29dd5f7452ec"
        match = exclude_sid_matcher("old, " + uid.upper())
        for sid in ("old", uid, "codex-" + uid, "antigravity-" + uid, "dsh-session-" + uid, "zcode-" + uid):
            self.assertTrue(match(sid), sid)
        for sid in ("old2", "zcode-session_" + uid, "wb-other", "x" + uid):
            self.assertFalse(match(sid), sid)

        # --q 与位置参数互容、--from/--to 与 --days 互斥、--kind 枚举校验、--from-idx/--to-idx
        self.assertEqual(req(["search", "--q", "foo"])["q"], "foo")
        self.assertEqual(req(["search", "foo"])["q"], "foo")
        self.assertEqual(req(["commands", "go test"])["q"], "go test")
        self.assertEqual(req(["commands", "--q", "go test"])["q"], "go test")
        self.assertEqual(req(["actions", "lru"])["q"], "lru")
        with self.assertRaises(ValueError):
            req(["search", "a", "--q", "b"])
        with self.assertRaises(ValueError):
            req(["commands", "a", "--q", "b"])
        q = req(["search", "foo", "--from", "2026-12-01", "--to", "2026-12-10"])
        self.assertEqual((q["from"], q["to"], q["time_by"]), ("2026-12-01", "2026-12-10", "event"))
        with self.assertRaises(ValueError):
            req(["search", "foo", "--days", "3", "--from", "2026-12-01"])
        with self.assertRaises(ValueError):
            req(["search", "foo", "--from", "2026-12-10", "--to", "2026-12-01"])
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            parser.parse_args(["search", "foo", "--from", "2026-13-01"])
        q = req(["search", "--sid", "s1", "--from-idx", "10", "--to-idx", "20", "--kind", " user , assistant "])
        self.assertEqual((q["after"], q["before"], q["kind"]), (10, 20, "user,assistant"))
        with self.assertRaises(ValueError):
            req(["search", "--sid", "s1", "--from-idx", "10", "--after", "10"])
        with self.assertRaises(ValueError):
            req(["search", "foo", "--kind", "system"])
        with self.assertRaises(ValueError):
            req(["brief", "s1", "--kind", "tool_result"])
        with self.assertRaises(ValueError):
            req(["search", "foo", "--kind", "user", "--scope", "turns"])
        q = req(["audit", "--here", "--days", "3"])
        self.assertIn("from", q)

    def test_api_exclude_sid_normalization(self):
        cx = [s for s in agent.get("/api/sessions", src="codex") if s["id"].startswith("codex-")]
        self.assertTrue(cx)
        full_sid = cx[0]["id"]
        bare = full_sid[len("codex-"):]
        doc = agent.query("/api/sessions", exclude_sid=bare, limit=0)
        self.assertIn(full_sid, doc["meta"]["excluded_sids"])
        self.assertTrue(all(r["id"] != full_sid for r in doc["data"]))
        # 未传 exclude_sid 时 meta 不新增 excluded_sids 键，保持原响应结构
        plain = agent.query("/api/sessions", limit=2)
        self.assertNotIn("excluded_sids", plain["meta"])
        # carry 支持 exclude_sid 回显与按会话 mtime 的 from/to 圈选
        cdoc = agent.query("/api/tools", view="carry", exclude_sid=bare)
        self.assertEqual(cdoc["meta"]["excluded_sids"], [full_sid])
        from datetime import datetime
        mtime_day = datetime.fromtimestamp(agent.T.STORE.by_id(full_sid)["mtime"]).strftime("%Y-%m-%d")
        only_today = agent.query("/api/tools", view="carry", sid=full_sid, **{"from": mtime_day, "to": mtime_day})
        self.assertGreater(only_today["meta"]["sessions"], 0)
        self.assertEqual(only_today["meta"]["date_basis"], "session_mtime")
        empty_range = agent.query("/api/tools", view="carry", sid=full_sid,
                                  **{"from": "2000-01-01", "to": "2000-01-02"})
        self.assertEqual(empty_range["meta"]["sessions"], 0)
        self.assertEqual(empty_range["data"], [])
        # /api/sessions 分页返回 meta.next，且 sort=default + exclude_sid 不改默认排序
        paged_s = agent.query("/api/sessions", limit=1, offset=0)
        if paged_s["meta"]["has_more"]:
            self.assertIn("offset=1", paged_s["meta"].get("next", ""))
        all_default = [r["id"] for r in agent.get("/api/sessions", limit=0)]
        excl_default = [r["id"] for r in agent.get("/api/sessions", exclude_sid=bare, limit=0)]
        self.assertEqual(excl_default, [i for i in all_default if i != full_sid])
        # /api/stats、/api/analytics/calls、/api/analytics/aggregate 支持 exclude_sid 并按需回显
        st_all = agent.query("/api/stats")
        self.assertNotIn("excluded_sids", st_all["meta"])
        st_ex = agent.query("/api/stats", exclude_sid=bare)
        self.assertEqual(st_ex["meta"]["excluded_sids"], [full_sid])
        self.assertEqual(st_ex["data"]["sessions"], st_all["data"]["sessions"] - 1)
        ac_all = agent.query("/api/analytics/calls", limit=500)
        self.assertNotIn("excluded_sids", ac_all["meta"])
        ac_ex = agent.query("/api/analytics/calls", exclude_sid=bare, limit=500)
        self.assertEqual(ac_ex["meta"]["excluded_sids"], [full_sid])
        self.assertTrue(all(r["sid"] != full_sid for r in ac_ex["data"]))
        ag_all = agent.query("/api/analytics/aggregate", by="src")
        self.assertNotIn("excluded_sids", ag_all["meta"])
        ag_ex = agent.query("/api/analytics/aggregate", by="src", exclude_sid=bare)
        self.assertEqual(ag_ex["meta"]["excluded_sids"], [full_sid])
        self.assertLess(ag_ex["meta"]["totals"]["calls"], ag_all["meta"]["totals"]["calls"])
        # /api/search 带 offset 且无其它筛选时统一返回 400（与带 sort=latest 一致）
        agent.query("/api/search", q="singleflight", offset=1, expected=400)
        # /api/search 无关键词列块模式返回 meta.next
        wb_sid = agent.sid("workbuddy")
        listed = agent.query("/api/search", sid=wb_sid, limit=1, offset=0)
        self.assertEqual(listed["meta"]["mode"], "list")
        if listed["meta"]["has_more"]:
            self.assertIn("offset=1", listed["meta"].get("next", ""))

    def test_cli_batch2_views_aliases_and_paging(self):
        from urllib.parse import parse_qs, urlencode
        parser = cli.parser()
        help_buf = io.StringIO()
        with redirect_stdout(help_buf), self.assertRaises(SystemExit):
            parser.parse_args(["--help"])
        help_text = help_buf.getvalue()
        self.assertNotIn("==SUPPRESS==", help_text)
        listed = {line.strip().split()[0] for line in help_text.splitlines() if line.startswith("    ") and line.strip()}
        self.assertTrue({"sessions", "search", "timeline", "waste", "handoff", "wait"} <= listed)
        self.assertTrue(not ({"around", "carry", "relay", "demo"} & listed), listed)
        for argv in (["around", "s", "1"], ["carry"], ["relay", "new"], ["demo", "--handoff"]):
            parser.parse_args(argv)  # 兼容与辅助命令仍可正常解析

        # build_request 映射与互斥约束
        p1, q1 = cli.build_request(parser.parse_args(["around", "abc", "62", "--before", "2"]))
        p2, q2 = cli.build_request(parser.parse_args(["timeline", "abc", "--around", "62", "--before", "2"]))
        self.assertEqual((p1, q1["around"], q1["before"]), (p2, q2["around"], q2["before"]))
        pw, qw = cli.build_request(parser.parse_args(["waste", "--here", "--by-tool", "--days", "7"]))
        self.assertEqual((pw, qw["view"], qw["ws_mode"]), ("/api/tools", "carry", "here"))
        self.assertIn("from", qw)
        pf, qf = cli.build_request(parser.parse_args(["search", "foo", "--offset", "20"]))
        self.assertEqual((pf, qf["offset"]), ("/api/find", 20))
        self.assertNotIn("per", qf)
        pf0, _ = cli.build_request(parser.parse_args(["search", "foo"]))
        self.assertEqual(pf0, "/api/search")

        def local_fetch(path, params, port, token, **kw):
            code, _, body = agent.T.api_route(path, parse_qs(urlencode(params)))
            doc = json.loads(body)
            if code != 200 or not doc.get("ok"):
                raise RuntimeError("HTTP %d %s" % (code, doc.get("error", "")))
            return json.loads(json.dumps(doc, ensure_ascii=False))

        clean_env = {"CODEBUDDY_SESSION_ID": "", "CLAUDE_SESSION_ID": "",
                     "CODEX_THREAD_ID": "", "TT_EXCLUDE_SID": ""}

        def run_main(argv):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(cli, "fetch", side_effect=local_fetch), \
                    patch.object(cli, "_check_stale_source"), \
                    patch.dict(os.environ, clean_env, clear=False), \
                    redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(argv)
            return rc, out.getvalue(), err.getvalue()

        s = agent.sid("workbuddy")
        rc, out_old, _ = run_main(["around", s, "62", "--json"])
        rc2, out_new, _ = run_main(["timeline", s, "--around", "62", "--json"])
        self.assertEqual((rc, rc2), (0, 0))
        self.assertEqual(json.loads(out_old)["data"], json.loads(out_new)["data"])
        self.assertEqual(json.loads(out_old)["meta"], json.loads(out_new)["meta"])
        # 旧 around 与位置参数 timeline 文本输出逐字一致
        self.assertEqual(run_main(["around", s, "62"])[1], run_main(["timeline", s, "62"])[1])

        # waste --by-tool 与 carry 输出一致
        c_old = run_main(["carry", "--here", "--json"])
        c_new = run_main(["waste", "--by-tool", "--here", "--json"])
        self.assertEqual(c_old[0], 0)
        self.assertEqual(json.loads(c_old[1])["data"], json.loads(c_new[1])["data"])
        self.assertEqual(run_main(["carry", "--here"])[1], run_main(["waste", "--by-tool", "--here"])[1])
        c_excl = json.loads(run_main(["waste", "--by-tool", "--here", "--exclude-sid", s, "--json"])[1])
        self.assertIn(s, c_excl["meta"]["excluded_sids"])

        # 关键词 --offset 翻页与排除（第一页须显式传 --offset 0 才走 /api/find 返回 next）
        term = "singleflight"
        first = json.loads(run_main(["search", term, "--limit", "1", "--offset", "0", "--json"])[1])
        self.assertTrue(first["meta"].get("next"), first["meta"])
        second_doc = json.loads(run_main(["search", term, "--limit", "1", "--offset", "1", "--json"])[1])
        self.assertEqual(second_doc["meta"]["offset"], 1)
        ids1 = {(r["sid"], r["idx"]) for r in first["data"]}
        ids2 = {(r["sid"], r["idx"]) for r in second_doc["data"]}
        self.assertFalse(ids1 & ids2, (ids1, ids2))
        rc_txt, txt_out, _ = run_main(["search", term, "--limit", "1", "--offset", "0"])
        self.assertEqual(rc_txt, 0)
        self.assertIn("--offset 1", txt_out)
        self.assertNotIn("结果受限", txt_out)
        # --per 在关键词翻页下会提示已忽略
        rc_per, _, err_per = run_main(["search", term, "--limit", "1", "--offset", "0", "--per", "5"])
        self.assertEqual(rc_per, 0)
        self.assertIn("--per", err_per)
        # 无关键词列块模式分页提示具体下一页 offset，不再误提示 --offset 0
        rc_list, list_out, _ = run_main(["search", "--sid", s, "--limit", "1"])
        self.assertEqual(rc_list, 0)
        self.assertIn("下一页可加 --offset 1", list_out)
        self.assertNotIn("--offset 0", list_out)
        # wait 与 mcp 均接受子命令位置与根位置的 --no-start 并透传给底层连接
        for argv in (["wait", s, "--no-start"], ["--no-start", "wait", s]):
            parsed = parser.parse_args(argv)
            self.assertTrue(getattr(parsed, "no_start", False))
        for argv in (["mcp", "--sid", s, "--no-start"], ["--no-start", "mcp", "--sid", s]):
            parsed = parser.parse_args(argv)
            self.assertTrue(getattr(parsed, "no_start", False))
        seen_start = []
        def fake_wait_reader(port, token, *, start=True):
            seen_start.append(start)
            raise OSError("not running")
        with patch.object(cli, "_wait_reader", side_effect=fake_wait_reader), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["wait", s, "--no-start"]), 7)
        self.assertEqual(seen_start, [False])
        # /api/find 缓存：翻页复用已扫描块列表，不重扫 retrieval.search
        from server import retrieval
        with patch.object(retrieval, "search", wraps=retrieval.search) as spy:
            p1 = agent.query("/api/find", q=term, sort="latest", offset="0", limit="1", refresh="1")
            self.assertEqual(spy.call_count, 1)
            p2 = agent.query("/api/find", q=term, sort="latest", offset="1", limit="1")
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(p1["meta"]["total"], p2["meta"]["total"])
            self.assertNotEqual(p1["data"][0]["idx"], p2["data"][0]["idx"])
        # /api/find 显式传 scope=all 返回 400
        self.assertEqual(agent.T.api_route("/api/find", parse_qs(urlencode(dict(q=term, scope="all"))))[0], 400)
        # TT_EXCLUDE_SID 未匹配时 stderr 提示
        out_env, err_env = io.StringIO(), io.StringIO()
        with patch.object(cli, "fetch", side_effect=local_fetch), \
                patch.object(cli, "_check_stale_source"), \
                patch.dict(os.environ, dict(clean_env, TT_EXCLUDE_SID="missing-sid-xyz"), clear=False), \
                redirect_stdout(out_env), redirect_stderr(err_env):
            rc_env = cli.main(["search", term, "--limit", "1", "--offset", "0"])
        self.assertEqual(rc_env, 0)
        self.assertIn("未匹配到任何公开会话", err_env.getvalue())
        # waste --by-tool 带日期范围时文本输出显式说明 session_mtime 口径
        rc_bt, out_bt, _ = run_main(["waste", "--by-tool", "--here", "--days", "30"])
        self.assertEqual(rc_bt, 0)
        self.assertIn("按会话修改日圈选整段会话", out_bt)
        # exclusion_meta 复用已有 base 快照：actions / waste / compare 带 exclude_sid 时只调用一次 STORE.sessions
        from server import actions, comparison
        with patch.object(agent.T.STORE, "sessions", wraps=agent.T.STORE.sessions) as sess_spy:
            actions.query(agent.T, {"exclude_sid": [s]})
            self.assertEqual(sess_spy.call_count, 1)
        with patch.object(agent.T.STORE, "sessions", wraps=agent.T.STORE.sessions) as sess_spy:
            actions.waste(agent.T, {"exclude_sid": [s]})
            self.assertEqual(sess_spy.call_count, 1)
        with patch.object(agent.T.STORE, "sessions", wraps=agent.T.STORE.sessions) as sess_spy:
            comparison.query(agent.T, {"ws": [os.getcwd()], "ws_mode": ["here"],
                                       "from": ["2026-12-01"], "to": ["2026-12-07"], "exclude_sid": [s]})
            self.assertEqual(sess_spy.call_count, 1)
        third = json.loads(run_main(["search", term, "--limit", "2", "--offset", "0", "--exclude-sid", s, "--json"])[1])
        self.assertIn(s, third["meta"]["excluded_sids"])
        self.assertTrue(all(r["sid"] != s for r in third["data"]))

        # 无效组合退出码 1 且 stdout 干净
        for argv in (["search", term, "--offset", "2", "--group"],
                     ["search", term, "--offset", "2", "--scope", "turns"],
                     ["search", term, "--offset", "2", "--scope", "all"],
                     ["waste", "--by-tool", "--max-sessions", "5"],
                     ["timeline", s, "62", "--after-idx", "5"]):
            rc, out, err = run_main(argv)
            self.assertEqual((rc, out), (1, ""), (argv, out))
            self.assertTrue(err, argv)

    def test_no_preview_index_only_and_slow_hint(self):
        import time as _time
        ws = agent.T.STORE.by_id(agent.sid("workbuddy"))["ws"]
        with patch.object(handoff.retrieval, "content", side_effect=AssertionError("should not parse")):
            doc = agent.query("/api/handoff", ws=ws, preview=0, limit=2)
        self.assertEqual(doc["data"]["mode"], "candidates")
        self.assertEqual(doc["meta"]["preview"], 0)
        self.assertTrue(all(r["last"] is None and r["source_bytes"] >= 0 for r in doc["data"]["candidates"]))
        rendered = text(doc)
        self.assertIn("仅基于索引列出", rendered)
        plain = agent.query("/api/handoff", ws=ws, preview=0, context_chars=0, limit=2)
        self.assertTrue(all("preview" not in r for r in plain["data"]["candidates"]))
        self.assertNotRegex(text(doc, "en"), r"[\u4e00-\u9fff]")

        # CLI 单次慢查询提示：超阈值仅输出一行到 stderr，stdout 保持完整 JSON；快请求与 --no-progress 无提示。
        self.assertEqual(cli._estimate_wait_seconds(10 * 1024 * 1024, "codex"), (1, 2))
        lo, hi = cli._estimate_wait_seconds(100 * 1024 * 1024, "codex")
        self.assertTrue(5 <= lo < hi <= 40, (lo, hi))
        self.assertIn("50.0 MB", cli._format_slow_hint(50 * 1024 * 1024, 1, "codex"))
        self.assertIn("2 个候选会话", cli._format_slow_hint(80 * 1024 * 1024, 2, "codex"))
        self.assertIn("压缩文件", cli._format_slow_hint(20 * 1024 * 1024, 1, "dsh", compressed=True))
        self.assertEqual(cli._format_slow_hint(1024, 1, "codex"), cli._SLOW_FALLBACK)

        class _FakeResp:
            status = 200
            headers = {"server": "TokenTrace/test", "content-type": "application/json"}
            def __init__(self, payload, delay):
                self._payload = payload
                self._delay = delay
            def read(self):
                if self._delay:
                    _time.sleep(self._delay)
                return self._payload
            def close(self):
                pass

        payload = json.dumps({"ok": True, "data": {"mode": "handoff"}, "meta": {}}).encode()
        diag = json.dumps({"ok": True, "data": {"session": {"source_bytes": 60 * 1024 * 1024, "src": "codex"}}, "meta": {}}).encode()

        def fake_conn(port, url, headers, timeout):
            if "/diagnose" in url:
                return _FakeResp(diag, 0)
            return _FakeResp(payload, 0.35)

        stderr_buf = io.StringIO()
        stdout_buf = io.StringIO()
        with patch.object(cli, "_SLOW_HINT_SECONDS", 0.08), \
                patch.object(cli, "_loopback_response", side_effect=fake_conn), \
                redirect_stderr(stderr_buf), redirect_stdout(stdout_buf):
            code = cli.main(["handoff", "codex-demo", "--json"])
        self.assertEqual(code, 0)
        lines = [ln for ln in stderr_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("60.0 MB", lines[0])
        self.assertIn("预估还需解析", lines[0])
        self.assertEqual(json.loads(stdout_buf.getvalue())["data"]["mode"], "handoff")

        # 快请求无提示
        fast_err = io.StringIO()
        with patch.object(cli, "_SLOW_HINT_SECONDS", 0.5), \
                patch.object(cli, "_loopback_response", return_value=_FakeResp(payload, 0)), \
                redirect_stderr(fast_err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["handoff", "codex-demo", "--json"]), 0)
        self.assertEqual(fast_err.getvalue(), "")

        # 候选页慢查询探测 /api/sessions 汇总体积
        sessions_probe = json.dumps({"ok": True, "data": [
            {"id": "a", "src": "codex", "source_bytes": 40 * 1024 * 1024},
            {"id": "b", "src": "codex", "source_bytes": 60 * 1024 * 1024},
        ], "meta": {}}).encode()

        def fake_cand_conn(port, url, headers, timeout):
            if url.startswith("/api/sessions"):
                return _FakeResp(sessions_probe, 0)
            from urllib.parse import parse_qs, urlsplit
            excl = parse_qs(urlsplit(url).query).get("exclude_sid", [])
            meta = ({"excluded_sids": [x for item in excl for x in item.split(",") if x]} if excl else {})
            return _FakeResp(json.dumps({"ok": True, "data": {"mode": "candidates", "candidates": []}, "meta": meta}).encode(), 0.35)

        cand_err = io.StringIO()
        with patch.object(cli, "_SLOW_HINT_SECONDS", 0.08), \
                patch.object(cli, "_loopback_response", side_effect=fake_cand_conn), \
                redirect_stderr(cand_err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["handoff", "--here", "--json"]), 0)
        self.assertIn("2 个候选会话", cand_err.getvalue())
        self.assertIn("100 MB", cand_err.getvalue())

        # 探测失败时退回通用提示，不编造文件体积
        def fake_err_conn(port, url, headers, timeout):
            if "/diagnose" in url:
                raise OSError("boom")
            return _FakeResp(payload, 0.35)

        fb_err = io.StringIO()
        with patch.object(cli, "_SLOW_HINT_SECONDS", 0.08), \
                patch.object(cli, "_loopback_response", side_effect=fake_err_conn), \
                redirect_stderr(fb_err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["handoff", "codex-demo", "--json"]), 0)
        self.assertEqual(fb_err.getvalue().strip(), cli._SLOW_FALLBACK)

        # --no-progress 关闭慢查询提示
        silent_err = io.StringIO()
        with patch.object(cli, "_SLOW_HINT_SECONDS", 0.05), \
                patch.object(cli, "_loopback_response", side_effect=fake_conn), \
                redirect_stderr(silent_err):
            cli.fetch("/api/s/codex-demo/handoff", {}, 8765, "", notify_slow=True, progress=False)
        self.assertEqual(silent_err.getvalue(), "")

    def test_claim_audit_rules_evidence_and_api(self):
        # 1) 否定、问句、假设、代码块、引用和日志陈述不误报。
        non_claims = (
            "测试未全部通过",
            "测试尚未全部通过，仍需排查",
            "Not all tests passed",
            "Tests have not passed yet",
            "not yet deployed",
            "never pushed to origin",
            "测试全部通过了吗？",
            "是否已推送？",
            "Are all tests passed?",
            "如果测试通过，我就推送",
            "测试通过后再提交",
            "If all tests passed, we can release.",
            "日志显示全部通过",
            "```\nall tests passed\n已部署\n```",
            "> 已上线",
            "检查 `all tests passed` 关键字",
            "不要说已经推送了",
        )
        for msg in non_claims:
            with self.subTest(msg=msg):
                self.assertEqual(handoff.claims(sample(("assistant", msg))), [])

        # 逗号前有否定不影响逗号后的肯定断言
        pos = handoff.claims(sample(("assistant", "未发现异常，全部测试通过。")))
        self.assertEqual([(c["type"], c["status"]) for c in pos], [("test", "unverified")])

        # 2) 多项断言不再被 push 回执短路
        push = shell("git push origin main", "To https://example.com/r.git\n  abcdef0..1234567 main -> main\n", 0)
        both = sample(push, ("assistant", "代码已推送，且所有测试通过"))
        both_claims = {c["type"]: c for c in handoff.claims(both)}
        self.assertEqual(both_claims["push"]["status"], "verified")
        self.assertEqual(both_claims["test"]["status"], "unverified")
        self.assertTrue(any(r["kind"] == "claim" for r in report(both)["data"]["pending"]))

        # 3) 证据关联：stale / verified / retry_refs / contradicted / unverified
        stale_d = sample(shell("pytest", "5 passed", 0), edit(), ("assistant", "全部测试通过"))
        stale_c = handoff.claims(stale_d)[0]
        self.assertEqual(stale_c["status"], "stale")
        self.assertEqual(stale_c["evidence_refs"], [0, 1, 2, 3])

        retried_d = sample(shell("pytest a", "1 failed", 1), edit(), shell("pytest a", "1 passed", 0),
                           ("assistant", "全部测试通过"))
        retried_c = handoff.claims(retried_d)[0]
        self.assertEqual(retried_c["status"], "verified")
        self.assertEqual(retried_c["evidence_refs"], [4, 5])
        self.assertEqual(retried_c["retry_refs"], [0, 1])

        contra_d = sample(shell("pytest a", "1 failed", 1), ("assistant", "所有测试通过"))
        self.assertEqual(handoff.claims(contra_d)[0]["status"], "contradicted")

        push_fail = sample(shell("git push origin main", "rejected", 1), ("assistant", "已经推送"))
        self.assertEqual(handoff.claims(push_fail)[0]["status"], "contradicted")

        push_stale = sample(push, shell("git commit -m fix", "[main 1234567] fix\n", 0), ("assistant", "已推送"))
        self.assertEqual(handoff.claims(push_stale)[0]["status"], "stale")

        build_ok = sample(shell("cargo build", "Finished", 0), ("assistant", "构建成功"))
        self.assertEqual(handoff.claims(build_ok)[0]["status"], "verified")

        ci_fail = sample(shell("gh run view 99 --log-failed", "FAIL: boom", 0), ("assistant", "CI 通过"))
        self.assertEqual(handoff.claims(ci_fail)[0]["status"], "contradicted")

        deploy_c = handoff.claims(sample(("assistant", "已部署到生产环境")))[0]
        self.assertEqual(deploy_c["status"], "unverified")
        self.assertIn("不表示未发生", deploy_c["reason"])

        # 运行中或用户尾块不误审上一轮答复
        running_d = sample(("user", "req1"), ("assistant", "已部署"), ("user", "req2"))
        running_d["meta"]["_turn_events"] = [
            dict(kind="start", basis="task_started", turn_id="t1", at=0, ts=1),
            dict(kind="completed", basis="task_complete", turn_id="t1", at=2, ts=2),
            dict(kind="start", basis="task_started", turn_id="t2", at=2, ts=3),
        ]
        audit_run = handoff.audit(analytics, running_d, {})
        self.assertEqual(audit_run["data"]["claims"], [])
        self.assertEqual(audit_run["meta"]["claim_scope"], "none")

        # 脱敏：context_chars=0 隐藏摘录，绝对路径与敏感文件隐去
        priv_d = sample(("assistant", "已推送 /work/demo/secret.env 配置"))
        priv_d["s"]["ws"] = "/work/demo"
        shown = handoff.audit(analytics, priv_d, {"context_chars": ["160"]})["data"]["claims"][0]
        self.assertNotIn("/work/demo", shown["text"])
        self.assertNotIn("secret.env", shown["text"])
        hidden = handoff.audit(analytics, priv_d, {"context_chars": ["0"]})["data"]["claims"][0]
        self.assertEqual(hidden["text"], handoff._CLAIM_SAFE_LABELS["push"])

        # 4) HTTP API 与 CLI 渲染/解析
        sid = agent.sid("workbuddy")
        ws = agent.T.STORE.by_id(sid)["ws"]
        single = agent.query("/api/s/" + sid + "/audit")
        self.assertEqual(single["data"]["mode"], "audit")
        self.assertIn("summary", single["data"])
        out_single = io.StringIO()
        with redirect_stdout(out_single):
            cli.render(single, "audit")
        self.assertIn(sid, out_single.getvalue())
        agent.query("/api/audit", expected=400)
        agent.query("/api/audit", ws=ws, status="bogus", expected=400)
        agent.query("/api/audit", ws=ws, **{"from": "bad"}, expected=400)
        lst = agent.query("/api/audit", ws=ws, limit=1, max_sessions=1)
        self.assertIn(lst["data"]["mode"], ("audit_list", "empty"))
        self.assertIn("audited_sessions", lst["meta"])
        out_list = io.StringIO()
        with redirect_stdout(out_list):
            cli.render(lst, "audit")
        self.assertTrue(out_list.getvalue().strip())
        from core.privacy import PrivacyRules
        token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={sid: True}), "display": {}})
        try:
            agent.query("/api/s/" + sid + "/audit", expected=404)
        finally:
            agent.T.PUBLIC_VIEW.reset(token)

        p = cli.parser()
        self.assertEqual(cli.build_request(p.parse_args(["audit", "codex-demo", "--evidence-only"])),
                         ("/api/s/codex-demo/audit", {"context_chars": 0, "fresh": 1}))
        path, params = cli.build_request(p.parse_args(["audit", "--here", "--days", "7", "--status", "contradicted,unverified"]))
        self.assertEqual(path, "/api/audit")
        self.assertEqual(params["status"], "contradicted,unverified")
        self.assertIn("from", params)
        with self.assertRaises(ValueError):
            cli.build_request(p.parse_args(["audit", "codex-demo", "--limit", "2"]))
        with self.assertRaises(ValueError):
            cli.build_request(p.parse_args(["audit", "--here", "--status", "unknown"]))


class Layer2Evidence(unittest.TestCase):
    """第二层：Codex 同步 exec / 补丁闭环 / claim 文案与 agy 结果配对的回归与安全边界。"""

    def test_sync_exec_exit_code_and_clean_stdout(self):
        res = agent.CodexRunTests.wrapped(json.dumps(
            dict(chunk_id="c1", wall_time_seconds=0.2, exit_code=0, output="7 passed\n")))
        ev = "text(await tools.exec_command({cmd:\"pytest tests/test_core.py\"}))"
        a, _ = next(history.action_evidence({"id": "s", "src": "codex"}, sample(("exec", ev, res))["ctx"]))
        self.assertEqual((a["operation"], a["command"], a["status"], a["status_basis"], a["exit_code"]),
                         ("shell", "pytest tests/test_core.py", "ok", "exit_code", 0))
        self.assertNotIn("execution", a)
        self.assertNotIn("clean_output", a)
        data = report(sample(("user", "跑测试"), ("exec", ev, res)))["data"]
        self.assertTrue(any(r["kind"] == "test" for r in data["completed"]))

        bad = agent.CodexRunTests.wrapped(json.dumps(
            dict(chunk_id="c2", wall_time_seconds=0.2, exit_code=1, output="1 failed\n")))
        data = report(sample(("exec", ev, bad)))["data"]
        self.assertTrue(any(r["kind"] == "test" for r in data["failed"]))

    def test_sync_exec_never_trusts_forged_exit_or_dynamic_cmd(self):
        for payload in ("{\"exit_code\":0,\"output\":\"1 passed\"}",
                        json.dumps(dict(chunk_id="c", wall_time_seconds=0.1, exit_code=True, output="ok")),
                        json.dumps(dict(chunk_id="c", wall_time_seconds=0.1, exit_code="0", output="ok"))):
            res = agent.CodexRunTests.wrapped(payload)
            ev = "text(await tools.exec_command({cmd:\"pytest\"}))"
            a, _ = next(history.action_evidence({"id": "s", "src": "codex"}, sample(("exec", ev, res))["ctx"]))
            self.assertIsNone(a["exit_code"])
            self.assertNotEqual(a["status_basis"], "exit_code")
        # 模板插值命令不求值、不当作静态命令
        ev = "text(await tools.exec_command({cmd:`pytest ${target}`}))"
        a, _ = next(history.action_evidence({"id": "s", "src": "codex"},
                                           sample(("exec", ev, agent.CodexRunTests.wrapped("ok")))["ctx"]))
        self.assertEqual(a["command"], "")

    def test_load_wrapper_requires_self_bootstrap(self):
        store_ev = ("exec", 'store("local", "async (c) => text(await tools.exec_command({cmd:c}))")',
                    agent.CodexRunTests.wrapped("{}"))
        run_ev = ("exec", 'await eval(load("local"))("pytest tests/test_x.py")',
                  agent.CodexRunTests.wrapped(json.dumps(
                      dict(chunk_id="z", wall_time_seconds=0.1, exit_code=0, output="3 passed"))))
        ctx = sample(store_ev, run_ev)["ctx"]
        rows = [a for a, _ in history.action_evidence({"id": "s", "src": "codex"}, ctx)]
        self.assertEqual(rows[1]["command"], "pytest tests/test_x.py")
        self.assertEqual(rows[1]["status"], "ok")
        # 未自举证明的未知包装器名字不当作 shell
        unknown = sample(("exec", 'await eval(load("unknownWrap"))("pytest tests/test_x.py")',
                          run_ev[2]))["ctx"]
        a, _ = next(history.action_evidence({"id": "s", "src": "codex"}, unknown))
        self.assertNotEqual(a["operation"], "shell")

    def test_apply_patch_closes_and_links_recheck(self):
        body = "*** Begin Patch\n*** Update File: src/app.py\n*** End Patch"
        patch_ok = ("exec", "text(await tools.apply_patch(`" + body + "`))",
                    agent.CodexRunTests.wrapped("{}"))
        patch_bad = ("exec", "text(await tools.apply_patch(`" + body + "`))",
                     agent.CodexRunTests.wrapped("Script error:\napply_patch verification failed: x").replace(
                         "Script completed", "Script failed"))
        r1 = report(sample(patch_ok))["data"]
        self.assertTrue(any(r["kind"] == "write" and "app.py" in r["text"] for r in r1["completed"]))
        self.assertFalse(any(r["kind"] == "patch" for r in r1["pending"]))
        self.assertEqual(r1["next"]["kind"], "recheck")
        # 补丁成功后跑过测试即闭环，不再报改后未测
        r2 = report(sample(patch_ok, shell("pytest", "5 passed", 0)))["data"]
        self.assertFalse(any(r["kind"] == "recheck" for r in r2["pending"]))
        # 应用失败进补丁失败，不冒充写入成功
        r3 = report(sample(patch_bad))["data"]
        self.assertTrue(any(r["kind"] == "write" for r in r3["failed"]))
        self.assertFalse(any(r["kind"] == "write" for r in r3["completed"]))
        # 同文件多次写入回执去重只留最新，omitted 不虚高
        doc = report(sample(*([patch_ok] * 20)), budget=100000)
        self.assertEqual(sum(doc["meta"]["omitted"].values()), 0)

    def test_claim_wording_and_push_receipt_support(self):
        push = shell("git push origin main", "To https://example.com/r.git\n  abcdef0..1234567 main -> main\n", 0)
        data = report(sample(push, ("assistant", "代码已经推送了")))["data"]
        self.assertFalse(any(r["kind"] == "claim" for r in data["pending"]))
        data = report(sample(("user", "推送代码"), ("assistant", "已经全部推送完成")))["data"]
        self.assertTrue(any(r["kind"] == "claim" for r in data["pending"]))
        said = text(report(sample(("user", "推送代码"), ("assistant", "已经推送"))))
        self.assertNotIn("未找到对应成功回执", said)
        self.assertNotIn("未匹配到", said)
        self.assertIn("不表示未发生", said)

    def test_poll_report_excludes_log_reads_and_chain_steps(self):
        out = json.dumps([["line\n共 12 项检查，失败 0 项\n", None, 0]], ensure_ascii=False)
        # 包装成数组段字符串（模拟 pollTT 输出）
        inner = json.dumps(["line\n共 12 项检查，失败 0 项\n", None, 0])
        res = agent.CodexRunTests.wrapped(inner)
        ev = ("exec", "await eval(load('pollTT'))(29720,7000,420)", res)
        data = report(sample(ev))["data"]
        self.assertTrue(any(r["kind"] == "report" for r in data["completed"]))
        self.assertTrue(any(r["kind"] == "scope" for r in data["pending"]))
        # 读取日志里含同样的统计行不算本次测试通过
        log_ev = ("exec", 'text(await tools.exec_command({cmd:"rg 检查 dist/selftest.log"}))',
                  agent.CodexRunTests.wrapped(json.dumps(
                      dict(chunk_id="l", wall_time_seconds=0.1, exit_code=0, output="共 12 项检查，失败 0 项\n"))))
        self.assertFalse(report(sample(log_ev))["data"]["completed"])
        del out

    def test_write_exit_code_is_not_called_receipt(self):
        # 只有退出码 0、没有工具确认原文时，按退出码陈述，不称“回执”
        data = report(sample(("edit", {"file_path": "src/app.py"}, "saved", 0)))["data"]
        row = next(r for r in data["completed"] if r["kind"] == "write")
        self.assertEqual(row["basis"], "exit_code")
        self.assertIn("写入进程正常退出", row["text"])
        self.assertNotIn("回执", row["text"])
        # 工具明确返回 Done/Success 时才保留“工具完成回执”措辞
        data = report(sample(("edit", {"file_path": "src/app.py"}, "Done", 0)))["data"]
        row = next(r for r in data["completed"] if r["kind"] == "write")
        self.assertEqual(row["basis"], "receipt")
        self.assertIn("收到工具完成回执", row["text"])
        # 补丁脚本未见报错时说明成功无差异输出，也不称回执
        patch_ok = ("exec", "text(await tools.apply_patch(`*** Begin Patch\n*** Update File: src/app.py\n*** End Patch`))",
                    agent.CodexRunTests.wrapped("{}"))
        row = next(r for r in report(sample(patch_ok))["data"]["completed"] if r["kind"] == "write")
        self.assertEqual(row["basis"], "heuristic")
        self.assertIn("成功时工具无差异输出", row["text"])
        self.assertNotIn("回执", row["text"])

    def test_next_file_label_ignores_sentence_only_rows(self):
        md = "/work/demo/notes.md"
        doc_ev = ("write", {"file_path": md},
                  "Successfully created and wrote to new file: " + md)
        py = "/work/demo/abs.py"
        w_ev = ("edit", {"file_path": py}, "Successfully edited file: " + py)
        data = report(sample(doc_ev, w_ev, src="workbuddy"))["data"]
        self.assertEqual(data["next"]["kind"], "recheck")
        self.assertNotIn("收到文档写入回执", data["next"]["text"])
        self.assertIn("最后写入的文件", data["next"]["text"])
        # 无文件名前缀的写入 pending 用“目标文件”兜底，不产生空标签
        again = report(sample(("write", {"file_path": md}, "partial"), src="workbuddy"))["data"]
        self.assertEqual(again["next"]["kind"], "write")
        self.assertIn("目标文件 的写入结果尚未确认", again["next"]["text"])
        self.assertNotIn("回执", again["next"]["text"])

    def test_ambiguous_dedup_doc_patch_injected_filter_and_agy_receipts(self):
        # 1) 相同 ambiguous 最多保留最近 2 条（兼容双任务冲突，避免旧冲突挤占全部待验证槽位）。
        d_amb = sample(("user", "审查"))
        amb_run = {"steps": [{"idx": 0, "result_idx": 1, "link_basis": "id"}],
                   "state": "ambiguous", "final_idx": None, "exit_code": None}
        fake_runs = {i: (dict(amb_run, steps=[{"idx": i, "result_idx": i + 1, "link_basis": "id"}]), None)
                     for i in (1, 3, 5, 7)}
        d_amb = sample(("user", "审查"), *(shell("echo x", "ok", 0) for _ in range(4)))
        with patch.object(handoff.history.codex_runs, "executions", return_value=fake_runs):
            out_amb = report(d_amb)["data"]
        self.assertEqual([r["refs"] for r in out_amb["pending"] if r["kind"] == "ambiguous"],
                         [[7, 8], [5, 6]])

        # 2) 纯 .md 补丁保留 kind="write"，但不误触发代码 recheck。
        md_patch = ("exec", "text(await tools.apply_patch(`*** Begin Patch\n*** Update File: NOTES.md\n*** End Patch`))",
                    agent.CodexRunTests.wrapped("{}"))
        out_md = report(sample(md_patch))["data"]
        self.assertTrue(any(r["kind"] == "write" for r in out_md["completed"]))
        self.assertFalse(any(r["kind"] == "recheck" for r in out_md["pending"]))

        # 3) brief 与 handoff 统一跳过标签注入和 ZCode/DSH 纯文本系统通知。
        noisy = sample(
            ("user", "真实问题"),
            ("user", "<system-reminder>Time sampled</system-reminder>"),
            ("user", "<send_user_message_question_reply>ok</send_user_message_question_reply>"),
            ("user", "The TodoWrite tool hasn't been used recently. Reminder."),
            ("user", "Available agent types for the Agent tool: - docs"),
            ("user", "background job bash-1 (echo hi) finished [status: completed, exit code: 0]. Output: hi"),
            ("assistant", "已答复"))
        h_ctx = report(noisy, context_chars=800)["data"]["context"]
        self.assertEqual([r["text"] for r in h_ctx["user_requests"]], ["真实问题"])
        b_doc = history.brief(analytics, noisy, {"budget_chars": ["1200"]})["data"]
        self.assertEqual([r["text"] for r in b_doc["dialogue"] if r["kind"] == "user"], ["真实问题"])

        # 4) Antigravity write_file/edit_file 支持 Path 字段与精确回执校验，拒绝伪造路径或尾随错误。
        d_agy = sample(
            ("write_file", {"Path": "/work/demo/app.py", "Content": "x"}, "Created file."),
            ("edit_file", {"Path": "/work/demo/notes.md"},
             "Made 1 replacement in /work/demo/notes.md starting at line 1 (+2/-1 lines)."),
            ("edit_file", {"Path": "/work/demo/bad.py"},
             "Applied 1 edit (1 replacement) in /work/demo/other.py (+1/-1 lines)."),
            src="antigravity")
        out_agy = report(d_agy)["data"]
        self.assertEqual([r["kind"] for r in out_agy["completed"]], ["document", "write"])
        self.assertEqual(len(out_agy["pending"]), 2)  # bad.py pending + recheck for app.py
        self.assertTrue(any(r["kind"] == "write" for r in out_agy["pending"]))

    def test_temp_script_edit_and_retry_closure(self):
        tmp = "/tmp/tt_rss_probe.py"
        w1 = ("write", {"file_path": tmp}, "Successfully created and wrote to new file: " + tmp)
        bad = shell("cd /tmp/work && python3 -B " + tmp + " 4,6,8,4", "SyntaxError", 1)
        w2 = ("edit", {"file_path": tmp}, "Successfully edited file: " + tmp)
        ok = shell("cd /tmp/work && python3 -B " + tmp + " 4,6,8", "w=4 done", 0)
        d = sample(w1, bad, w2, ok, src="workbuddy")
        out = report(d)["data"]
        self.assertFalse(any(r["kind"] == "recheck" for r in out["pending"]))
        failed_cmd = next(r for r in out["failed"] if r["kind"] == "command")
        self.assertEqual(failed_cmd["retry_refs"], [6, 7])
        # 若后续仅读取或删除临时脚本，不视为已复测；若改了工作区文件，仍需 recheck。
        d_cat = sample(w2, shell("cat " + tmp, "print(1)", 0), src="workbuddy")
        self.assertTrue(any(r["kind"] == "recheck" for r in report(d_cat)["data"]["pending"]))
        ws_edit = ("edit", {"file_path": "/work/demo/app.py"}, "Successfully edited file: /work/demo/app.py")
        d_ws = sample(ws_edit, ok, src="workbuddy")
        self.assertTrue(any(r["kind"] == "recheck" for r in report(d_ws)["data"]["pending"]))

    def test_codex_script_failed_and_plain_unwrap(self):
        from server import codex_runs
        plain_fail = codex_runs.unwrap_script("Script failed\nWall time 0.1 seconds\nOutput:\nsyntax boom")
        self.assertEqual((plain_fail["state"], plain_fail["text"]), ("failed", "syntax boom"))
        plain_done = codex_runs.unwrap_script("Script completed\nWall time 0.1 seconds\nOutput:\nok text")
        self.assertEqual((plain_done["state"], plain_done["text"]), ("completed", "ok text"))

        fail_list = agent.CodexRunTests.wrapped("Script error: SyntaxError: bad token").replace(
            "Script completed", "Script failed")
        d = sample(("exec", "throw new Error('x')", fail_list),
                   ("wait", '{"cell_id":"g1:1"}', fail_list))
        acts = list(history.actions(d["s"], d["ctx"]))
        self.assertEqual([(a["tool"], a["status"], a["status_basis"]) for a in acts],
                         [("exec", "failed", "heuristic"),
                          ("wait", "failed", "heuristic")])

    def test_codex_script_allows_input_image_items(self):
        from server import codex_runs
        chunk = json.dumps({"chunk_id": "abc", "wall_time_seconds": 0.2, "exit_code": 0, "output": "ok"})
        with_img = json.dumps([
            {"type": "input_text", "text": "Script completed\nWall time 0.2 seconds\nOutput:\n"},
            {"type": "input_text", "text": chunk},
            {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
        ])
        self.assertEqual(codex_runs._script(with_img, polling=True), (None, 0, "ok"))
        sess_img = json.dumps([
            {"type": "input_text", "text": "Script completed\nWall time 0.2 seconds\nOutput:\n"},
            {"type": "input_text", "text": json.dumps({"chunk_id": "abc", "wall_time_seconds": 0.2, "session_id": 42, "output": ""})},
            {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
        ])
        self.assertEqual(codex_runs._script(sess_img, polling=False), (("session_id", 42), None, None))
        bad_item = json.dumps([
            {"type": "input_text", "text": "Script completed\nWall time 0.2 seconds\nOutput:\n"},
            {"type": "input_text", "text": chunk},
            {"type": "unknown_type"},
        ])
        self.assertEqual(codex_runs._script(bad_item, polling=True), (None, None, None))



if __name__ == "__main__":
    unittest.main()
