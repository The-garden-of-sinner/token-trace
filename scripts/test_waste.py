"""开销诊断回归。仅使用内存样本和临时目录中的虚构记录，不连接运行中的服务。"""
from copy import deepcopy
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import cli
from core.privacy import PrivacyRules
from core.text import day_key, est_tokens
from scripts import test_agent as agent
from scripts.handoff_cases import edit, sample, shell
from server import actions, scans


def snapshot(*events, **options):
    d = sample(*events, **options)
    for b in d["ctx"]:
        b["e"] = est_tokens(b["t"])
    d["meta"]["_compactions"] = d["compacts"]
    return d


def report(*events, **options):
    return actions.waste_session(agent.T, snapshot(*events, **options), limit=50)


def write_sample(path):
    rows = []
    for i in range(4):
        if i == 2:
            rows.extend([dict(type="message", role="assistant", content=[{"text": "answer"}]),
                         dict(type="message", role="user", content=[{"text": "summary"}],
                              providerData={"isCompacted": True})])
        rows.append(dict(type="function_call", name="Read", arguments='{"file_path":"example.py"}',
                         callId=str(i), providerData={"rawUsage": {"prompt_tokens": 10}}))
        if i < 3:
            rows.append(dict(type="function_call_result", name="Read", callId=str(i),
                             output={"text": "X" * 100}))
    rows.append(dict(type="message", role="assistant", content=[{"text": "done"}],
                     providerData={"rawUsage": {"prompt_tokens": 10}}))
    path.write_text("".join(json.dumps(dict(r, timestamp=1797800000000 + (i >= 5)*86400000 + i*1000))
                            + "\n" for i, r in enumerate(rows)), encoding="utf-8")


class Waste(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="tt-waste-")
        cls.addClassCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {})
        env.start()
        cls.addClassCleanup(env.stop)
        agent.HOME = Path(tmp.name)
        agent.setup(agent.HOME)
        folder = agent.HOME / "projects" / "diagnosis"
        folder.mkdir(parents=True)
        for sid in ("probe-a", "probe-b"):
            write_sample(folder / (sid + ".jsonl"))
        agent.query("/api/sessions", fresh=1)

    def query(self, **params):
        return agent.query("/api/waste", sid="probe-a", min_tokens=25, **params)

    def test_observations_and_priority(self):
        raw = self.query()
        self.assertEqual(raw, self.query(view="observations"))
        self.assertEqual([(r["idx"], r["reason"]) for r in raw["data"]],
                         [(7, "large_result"), (1, "large_result"), (3, "large_result"),
                          (3, "repeated_read"), (7, "repeated_read")])
        self.assertEqual(raw["meta"]["candidates"], 4)
        doc = self.query(view="priority")
        for meta in (raw["meta"], doc["meta"]):
            self.assertTrue(meta["estimated"])
            self.assertEqual((meta["observations"], meta["unique_blocks"]), (5, 3))
            self.assertEqual((meta["missing_results"], meta["after_compaction"]), (1, 1))
            self.assertEqual(meta["usage_carry_tokens"], 75)
            self.assertEqual(meta["coverage_by_src"], {"workbuddy": "visible_range"})
            self.assertIn("不能推算节省费用", meta["note"])
        self.assertEqual(doc["meta"]["candidates"], 2)
        rows = doc["data"]
        self.assertNotIn("target", rows[0])
        self.assertIn("target", raw["data"][0])
        self.assertEqual([(r["idx"], r["uses"], r["usage_uses"]) for r in rows],
                         [(1, 2, 1), (3, 1, 0), (7, 2, 2)])
        self.assertEqual(rows[1]["reasons"], ["repeated_read", "large_result"])
        self.assertEqual(rows[1]["previous_request_idx"], 0)
        self.assertEqual(rows[2]["compaction_idx"], 5)
        self.assertIn("压缩", rows[2]["suggestion"])
        self.assertNotIn("X" * 100, str(doc))
        for r in rows:
            self.assertIn("阈值", r["basis"])
            self.assertTrue(r["suggestion"])
            self.assertEqual(r["usage_carry_tokens"], r["est"] * r["usage_uses"])
            counts = agent.query(r["uses_url"])["meta"]
            self.assertEqual((counts["uses"], counts["usage_uses"]), (r["uses"], r["usage_uses"]))
            for prefix in ("", "request_", "previous_", "previous_request_"):
                idx, url = r[prefix+"idx"], r[prefix+"url"]
                if idx is None:
                    self.assertIsNone(url)
                else:
                    self.assertEqual(agent.get(url)["idx"], idx)

    def test_repeated_lines(self):
        log = "private-repetitive-message\n" * 800
        d = snapshot(shell("cat private-path", log), shell("cat private-path", log))
        doc = actions.waste_session(agent.T, d, min_tokens=1)
        self.assertEqual(doc["meta"]["unique_blocks"], 2)
        for r in doc["data"]:
            self.assertEqual(r["line_sample"]["repeated_lines"], 799)
            self.assertIn("聚合", r["suggestion"])
        self.assertNotIn("private-", str(doc))
        clipped = actions._repeat_lines("only-one-line" * 20000)
        self.assertTrue(clipped["partial"])
        self.assertEqual(clipped["sample_chars"], 0)

    def test_pagination_and_filters(self):
        page = self.query(view="priority", limit=1, fresh=1, token="private")
        meta = page["meta"]
        self.assertEqual((meta["total"], meta["usage_carry_tokens"]), (3, 75))
        self.assertIn("view=priority", meta["next"])
        self.assertNotIn("private", meta["next"])
        self.assertNotIn("fresh", meta["next"])
        self.assertEqual(self.query(view="priority", limit=1, offset=1)["data"][0]["idx"], 3)
        self.assertTrue(agent.query("/api/waste", max_sessions=1)["meta"]["scope"]["partial"])
        recent = self.query(view="priority", **{"from": day_key(1797800000000 + 86400000)})
        self.assertEqual([(r["idx"], r["reasons"]) for r in recent["data"]], [(7, ["large_result"])])
        self.query(view="unsupported", expected=400)
        self.query(view="priority", limit=0, expected=400)

    def test_filtered_totals_and_top_groups_precede_pagination(self):
        def rendered(doc):
            output = io.StringIO()
            with redirect_stdout(output):
                cli.render(doc, "waste")
            return output.getvalue()
        page = self.query(view="priority", limit=1, reason="repeated_read")
        meta = page["meta"]
        self.assertEqual(meta["total"], 2)
        self.assertEqual(meta["observations"], 5)
        self.assertEqual(meta["filtered"], dict(observations=2, unique_blocks=2, usage_carry_tokens=50,
                                                repeated_reads=1, reads_after_compaction=1))
        self.assertEqual(meta["top_sessions"], [dict(sid="probe-a", count=2, usage_carry_tokens=50)])
        self.assertEqual(meta["top_tools"], [dict(tool="Read", count=2, usage_carry_tokens=50)])
        line = rendered(page).splitlines()[0]
        self.assertIn("2 次命中", line)
        self.assertIn("50 token·次", line)
        self.assertIn("同一压缩区间 1 块 · 跨压缩 1 块", rendered(page))
        empty = self.query(view="priority", reason="repeated_failure")
        self.assertEqual(empty["meta"]["top_sessions"], [])
        self.assertEqual(empty["meta"]["filtered"]["usage_carry_tokens"], 0)
        self.assertIn("0 次命中", rendered(empty).splitlines()[0])
        self.assertIn("全部原因合计 5 次命中", rendered(empty))
        legacy = deepcopy(page)
        del legacy["meta"]["filtered"]
        self.assertEqual(rendered(legacy).splitlines()[0], line)
        all_rows = self.query(view="priority")
        all_meta = all_rows["meta"]
        self.assertEqual(all_meta["filtered"]["unique_blocks"], 3)
        self.assertEqual(all_meta["filtered"]["usage_carry_tokens"], 75)
        self.assertEqual(all_meta["by_reason"]["large_result"]["count"], 3)
        self.assertEqual(self.query()["meta"]["by_reason"], all_meta["by_reason"])
        multi = agent.query("/api/waste", view="priority", limit=1, reason="repeated_read",
                            min_tokens=25, max_sessions=0)
        self.assertTrue({"probe-a", "probe-b"} <= {r["sid"] for r in multi["meta"]["top_sessions"]})

    def test_cached_metrics_version_filter_visibility_and_budget(self):
        store = agent.T.STORE
        store.sessions(refresh=True)
        with patch.object(actions, "_session_waste", wraps=actions._session_waste) as run:
            page = self.query(view="priority", limit=1)
            again = self.query(view="priority", reason="repeated_read", offset=1)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(again["meta"]["total"], 2)
            self.assertEqual(page["meta"]["total"], 3)
            self.query(view="priority", **{"from": day_key(1797800000000)})
            agent.query("/api/waste", sid="probe-a", view="priority", min_tokens=26)
            self.assertEqual(run.call_count, 3)
        payload = zlib.decompress(store._metrics[("probe-a", "waste")][1])
        for private in (b"example.py", b"target", b"X"*100):
            self.assertNotIn(private, payload)
        original = store.by_id("probe-a")
        different = dict(original, _rev=("changed",))
        self.assertEqual(store.session_metrics(different, "waste", (("", ""), 26), lambda: 42), 42)
        store.session_metrics(original, "large", (), lambda: "Z"*4200000)
        self.assertNotIn(("probe-a", "large"), store._metrics)
        with store.lock:
            rules, stamp = store.privacy, store._privacy_stamp
            try:
                store._use_privacy(PrivacyRules(sessions={"probe-a": True}), None)
                self.assertEqual(store._metrics_bytes, 0)
                self.assertFalse(store._metrics)
            finally:
                store._use_privacy(rules, stamp)

    def test_observations_cache_is_isolated_from_priority_and_privacy(self):
        store = agent.T.STORE
        store.sessions(refresh=True)
        with store.lock:
            store._metrics.clear()
            store._metrics_bytes = 0
        with patch.object(actions, "_session_waste", wraps=actions._session_waste) as run:
            first = self.query(view="observations")
            second = self.query(view="observations", reason="repeated_read")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(first["meta"]["total"], 5)
            self.assertEqual(second["meta"]["total"], 2)
        self.assertIn(("probe-a", "waste_obs"), store._metrics)
        self.assertNotIn(("probe-a", "waste"), store._metrics)
        prio = self.query(view="priority")
        self.assertEqual(prio["meta"]["total"], 3)
        payload = zlib.decompress(store._metrics[("probe-a", "waste")][1])
        for private in (b"example.py", b"target", b"X"*100):
            self.assertNotIn(private, payload)
        with store.lock:
            rules, stamp = store.privacy, store._privacy_stamp
            try:
                store._use_privacy(PrivacyRules(sessions={"probe-a": True}), None)
                self.assertEqual(store._metrics_bytes, 0)
                self.assertFalse(store._metrics)
            finally:
                store._use_privacy(rules, stamp)

    def test_changed_session_replaces_cached_summary(self):
        path = agent.HOME / "projects" / "diagnosis" / "growth.jsonl"
        write_sample(path)
        try:
            def counts():
                doc = agent.query("/api/waste", sid="growth", view="priority", min_tokens=25, fresh=1)
                return doc["meta"]["unique_blocks"]
            self.assertEqual(counts(), 3)
            with path.open("a", encoding="utf-8") as f:
                for row in [dict(type="function_call", callId="extra", name="Bash", arguments='{"command":"ls"}'),
                            dict(type="function_call_result", callId="extra", name="Bash", output={"text": "Y"*400})]:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(counts(), 4)
        finally:
            path.unlink()
            agent.T.STORE.sessions(refresh=True)

    def test_public_metrics_with_a_hidden_neighbor(self):
        store = agent.T.STORE
        store.sessions(refresh=True)
        hidden = PrivacyRules(sessions={"probe-b": True})
        token = agent.T.PUBLIC_VIEW.set({"rules": hidden, "display": {}})
        original = store.privacy, store._privacy_stamp
        try:
            with store.lock:
                store._use_privacy(hidden, original[1])
            with patch.object(actions, "_session_waste", wraps=actions._session_waste) as run:
                self.query(view="priority")
                self.query(view="priority", reason="repeated_read")
                self.assertEqual(run.call_count, 1)
                agent.query("/api/waste", sid="probe-b", view="priority", expected=404)
                self.assertNotIn(("probe-b", "waste"), store._metrics)
            with store.lock:
                store._use_privacy(PrivacyRules(sessions={"probe-a": True}), original[1])
                self.assertFalse(store._metrics)
        finally:
            with store.lock:
                store._use_privacy(*original)
            agent.T.PUBLIC_VIEW.reset(token)

    def test_repeated_large_result_is_inspected_once_per_session(self):
        for tool, advice in (("WebFetch", "章节"), ("DeferExecuteTool", "实际调用")):
            value = "".join("different result line %d\n" % i for i in range(900))
            row = (tool, {"path": "a"}, value)
            with patch.object(actions, "_inspect_large_text", wraps=actions._inspect_large_text) as inspect:
                report_data = report(row, row, row)
                self.assertEqual(inspect.call_count, 1)
            self.assertIn(advice, report_data["data"][0]["suggestion"])
            self.assertNotIn(value, str(report_data))

    def test_workbuddy_context_without_reasoning(self):
        g = agent.T.G
        records = [(1, dict(type="message", role="user", content=[{"text": "task"}])),
                   (2, dict(type="reasoning", content=[{"text": "unused notes"}])),
                   (3, dict(type="function_call", name="Bash", arguments='{"command":"ls"}', callId="a")),
                   (4, dict(type="function_call_result", callId="a", output={"text": "file"})),
                   (5, dict(type="message", role="assistant", content=[{"text": "answer"}]))]
        full = g.build("sample", full=True, rows=records)
        thin = g.build("sample", full=True, rows=records, keep_outputs=False)
        self.assertEqual((full[0], full[2:]), (thin[0], thin[2:]))
        self.assertTrue(all(not c["out"] for c in thin[1]))
        self.assertIn("unused notes", str(full))
        self.assertNotIn("unused notes", str(thin))
        self.assertEqual([dict(c, out=[]) for c in full[1]], thin[1])

        # 嵌套 type 不能让真正的工具结果消失。损坏尾行仍要报告。
        records[3] = (4, dict(nested={"type": "reasoning"}, **records[3][1]))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"example.jsonl"
            body = "\r\n".join(json.dumps(r) for _, r in records)
            path.write_bytes(("\ufeff" + body + '\r\n{"type":').encode())
            full = g.build(str(path), full=True)
            thin = g.build(str(path), full=True, keep_outputs=False)
            self.assertEqual((full[0], full[2:]), (thin[0], thin[2:]))
            self.assertEqual(thin[2]["_skipped_lines"], 1)

    def test_parallel_and_serial_match_and_use_cached_totals(self):
        from concurrent.futures import ThreadPoolExecutor
        def reads():
            opts = dict(src="workbuddy", max_sessions=0, limit=2, offset=1)
            return [agent.query("/api/actions", **opts),
                    agent.query("/api/waste", **opts, min_tokens=25),
                    agent.query("/api/waste", **opts, min_tokens=25, view="priority")]

        store = agent.T.STORE
        store.sessions(refresh=True)
        serial = reads()
        store.sessions(refresh=True)
        with patch.object(scans, "_workers", side_effect=lambda g, jobs: 2 if jobs else 0), \
                patch("concurrent.futures.ProcessPoolExecutor",
                      side_effect=lambda count, **kw: ThreadPoolExecutor(count)) as pool, \
                patch.object(actions, "content", side_effect=AssertionError("unexpected reparse")):
            self.assertEqual(reads(), serial)
            self.assertEqual(pool.call_count, 3)
            agent.query("/api/waste", view="priority", src="workbuddy", max_sessions=0,
                        min_tokens=25, reason="repeated_read")
            self.assertEqual(pool.call_count, 3)
        with patch.object(scans, "_workers", return_value=2), \
                patch("concurrent.futures.ProcessPoolExecutor", side_effect=OSError("no pool")):
            self.assertEqual(reads(), serial)
        self.assertFalse(scans._POOL_SLOT.locked())

    def test_budget_and_pagination_before_snippets(self):
        g = agent.T.G
        jobs = [dict(_rev=("codex", "a", (0, 30 << 20)))] * 6
        with patch.object(g, "_can_spawn_pool", return_value=True), \
                patch.object(g, "_cpu_workers", return_value=16), \
                patch.object(scans.memory, "live_available_mb", return_value=8192):
            self.assertEqual(scans._workers(g, jobs), 4)
            self.assertEqual(scans._workers(g, jobs[:1]), 0)
            with patch.object(scans.memory, "live_available_mb", return_value=600):
                self.assertEqual(scans._workers(g, jobs), 0)
        with patch.object(actions.history, "evidence", wraps=actions.history.evidence) as snippet:
            page = agent.query("/api/actions", sid="probe-a", limit=1)
        self.assertEqual(snippet.call_count, 1)
        self.assertEqual((page["meta"]["total"], page["meta"]["missing_results"]), (4, 1))
        self.assertEqual(page["data"], agent.query("/api/actions", sid="probe-a")["data"][:1])

    def test_scan_disconnect_and_privacy_change_drop_results(self):
        from server.routing import Handler
        from unittest.mock import Mock
        peer = Mock()
        rules = agent.T.STORE.current_privacy()
        q = {"sid": ["probe-a"], "view": ["priority"]}
        with patch("select.select", return_value=([peer.connection], [], [])):
            peer.connection.recv.return_value = b""
            with self.assertRaises(BrokenPipeError):
                list(Handler._scan_frames(peer, "/api/waste", q, rules))
        self.assertIsNone(scans.PROGRESS.get())
        self.assertFalse(peer._chunk.called)
        with patch.object(agent.T.STORE, "current_privacy", return_value=PrivacyRules()):
            frames = list(Handler._scan_frames(peer, "/api/waste", q, rules))
        self.assertEqual(json.loads(frames[-2])["status"], 409)
        self.assertFalse(json.loads(frames[-1])["ok"])
        self.assertNotIn(b"probe-a", b"".join(frames))
        self.assertIsNone(scans.PROGRESS.get())

    def test_web_cost(self):
        s = agent.sid("workbuddy")
        agent.T.STORE.sessions(refresh=True)
        with patch.object(actions, "_session_waste", wraps=actions._session_waste) as run:
            doc = agent.T.v_session({"view": ["cost"]}, s)
            empty = agent.T.v_session({"view": ["cost"], "reason": ["repeated_failure"]}, s)
            self.assertEqual(run.call_count, 1)
        self.assertIn("?view=cost", agent.T.v_session({}, s))
        self.assertIn("55,040", doc)
        self.assertIn("/s/"+s+"/b/3", doc)
        self.assertIn("view=priority", doc)
        self.assertIn("reason=large_result", doc)
        self.assertIn("共 0 次命中", empty)
        self.assertNotIn("55,040", empty)
        self.assertIn("全部原因合计 1 次命中", empty)
        self.assertIn("reason=repeated_failure", empty)
        self.assertNotIn("kubectl", doc)
        self.assertNotIn("<script", doc.lower())
        self.assertLess(len(doc.encode()), 200*1024)
        token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={s: True}), "display": {}})
        try:
            with self.assertRaises(KeyError):
                agent.T.v_session({"view": ["cost"]}, s)
        finally:
            agent.T.PUBLIC_VIEW.reset(token)

    def test_snapshot_parity(self):
        d = agent.T.STORE.get("probe-a")
        original = deepcopy(d["ctx"])
        with patch.object(agent.T.STORE, "sessions", side_effect=AssertionError("rescan")), \
             patch.object(agent.T.STORE, "get", side_effect=AssertionError("reload")):
            doc = actions.waste_session(agent.T, d, limit=2, min_tokens=25)
        self.assertEqual(d["ctx"], original)
        api_doc = self.query(view="priority", limit=2)
        self.assertEqual(parse_qs(urlsplit(doc["meta"].pop("next")).query),
                         parse_qs(urlsplit(api_doc["meta"].pop("next")).query))
        self.assertEqual(doc, api_doc)

    def test_scope_and_privacy(self):
        def ids():
            doc = agent.query("/api/waste", view="priority", max_sessions=0, min_tokens=25, limit=500)
            return sorted(r["sid"] for r in doc["data"] if r["idx"] == 3 and r["sid"].startswith("probe-"))

        self.assertEqual(ids(), ["probe-a", "probe-b"])
        token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={"probe-a": True}), "display": {}})
        try:
            self.assertEqual(ids(), ["probe-b"])
            self.query(view="priority", expected=404)
            self.query(view="carry", expected=404)
        finally:
            agent.T.PUBLIC_VIEW.reset(token)

    def test_read_and_shell_evidence(self):
        read = ("Read", {"file_path": "f"}, "abc")
        changed = ("Read", {"file_path": "f"}, "abd")
        self.assertFalse(report(read, edit("f"), read, changed)["data"])
        command = shell("git status", "clean", 0)
        fail = shell("pytest", "1 failed")
        other = shell("pytest example.py", "error", 2)
        doc = report(command, command, fail, fail, other, other, parts=2, skipped=3)
        self.assertEqual((doc["meta"]["multipart_sessions"], doc["meta"]["skipped_lines"]), (1, 3))
        a, b, c = doc["data"]
        self.assertEqual(a["reason"], "repeated_shell")
        self.assertIn("只读", a["suggestion"])
        self.assertEqual((b["reason"], b["status_basis"]), ("repeated_failure", "heuristic"))
        self.assertIn("推断", b["basis"])
        self.assertEqual(c["status_basis"], "exit_code")
        self.assertIn("退出码", c["basis"])

    def test_injection_evidence(self):
        catalog = ("injected", "<skills_instructions>\n### Available skills\n"
                   "- private:demo: example (file: r1/demo/SKILL.md)\n</skills_instructions>")
        plugin = ("injected", "<recommended_plugins>demo</recommended_plugins>")
        skill = ("Skill", {"skill": "private:demo"}, "called")
        doc = report(catalog, catalog, ("Skill", {"skill": "demo"}, "other"), skill, skill,
                     catalog, ("user", "Skill private:demo"), plugin, plugin, skill, compaction=12)
        self.assertNotIn("private:demo", str(doc))
        a, b, c = doc["data"]
        self.assertEqual((a["previous_idx"], a["invocation_idx"], a["invocation_count"]), (0, 4, 2))
        self.assertEqual(a["invocation_basis"], "listed_skill_name")
        self.assertEqual(a["invocation_url"], "/api/s/demo/blocks/4")
        self.assertEqual(c["injection_kind"], "recommended_plugins")
        for r in (b, c):
            self.assertEqual(r["invocation"], "unknown")
            self.assertIsNone(r["invocation_count"])
            self.assertIsNone(r["invocation_url"])
        note = ("injected", "Skill private:demo")
        r = report(note, note, skill, compaction=1)["data"][0]
        self.assertEqual((r["invocation"], r["compaction_idx"], r["coverage"]), ("unknown", 1, "markers"))
        d = snapshot(note, note, src="zcode")
        for block in d["ctx"]:
            block["l"] = "附件 · example.txt"
        row = actions.waste_session(agent.T, d)["data"][0]
        self.assertEqual(row["coverage"], "unknown")
        self.assertIn("附件名", row["basis"])

    def test_ambiguous_or_unrelated_invocations(self):
        catalog = ("injected", "<skills_instructions>\r\n### Available skills\r\n"
                   "- demo: example (file: r1/demo/SKILL.md)\r\n"
                   "Example\r\n- other: example (file: r1/other/SKILL.md)\r\n</skills_instructions>")
        skill = ("Skill", {"skill": "demo"}, "called")
        for request in (("Skill", '{"skill":"unknown","skill":"demo"}', "ambiguous"),
                        ("Skill", {"skill": "other"}, "example"),
                        ("Skill", {"skill": ["demo"]}, "not a name"),
                        ("demo", {"skill": "demo"}, "different tool"),
                        shell('echo Skill demo', "text")):
            row = report(catalog, catalog, request)["data"][0]
            self.assertEqual(row["invocation"], "unknown")
        self.assertEqual(report(catalog, catalog, skill)["data"][0]["invocation"], "matched")
        changed = ("injected", catalog[1].replace("demo", "new"))
        row = report(catalog, catalog, changed, skill)["data"][0]
        self.assertIsNone(row["invocation_count"])

    def test_no_usage_and_missing_evidence(self):
        doc = report(("Read", {"path": "a"}, None), ("Read", {"path": "a"}, ""), src="antigravity")
        self.assertFalse(doc["data"])
        self.assertEqual(doc["meta"]["missing_results"], 1)
        self.assertEqual(doc["meta"]["coverage_by_src"], {"antigravity": "inferred"})
        self.assertIn("低估", doc["meta"]["note"])
        failed = shell("pytest", "FAIL", 1)
        row = report(failed, failed, compaction=2)["data"][0]
        self.assertEqual(row["usage_carry_tokens"], 0)
        self.assertIn("压缩", row["suggestion"])
        self.assertIn("重试", row["suggestion"])

    def test_codex_envelope_dedup_shapes_injections_and_reason_filter(self):
        wrap1 = json.dumps([
            {"type": "input_text", "text": "Script completed\nWall time 0.1 seconds\nOutput:\n"},
            {"type": "input_text", "text": json.dumps({"chunk_id": "aaa", "wall_time_seconds": 0.1,
                                                       "exit_code": 0, "output": "clean\n"})},
        ])
        wrap2 = json.dumps([
            {"type": "input_text", "text": "Script completed\nWall time 2.4 seconds\nOutput:\n"},
            {"type": "input_text", "text": json.dumps({"chunk_id": "bbb", "wall_time_seconds": 2.4,
                                                       "exit_code": 0, "output": "clean\n"})},
        ])
        big_rep = json.dumps([{"type": "input_text", "text": "Script completed\nWall time 0.2 seconds\nOutput:\n"
                               + "secret-repeated-log-line\n" * 12000}])
        big_blob = "X" * 6000
        cmd_sess = ("injected", "<command_sessions>secret-pid-123</command_sessions>")
        big_inj = ("injected", "S" * 12000)
        d = snapshot(
            big_inj,
            cmd_sess, cmd_sess, cmd_sess,
            ("exec", "exec_command({cmd:'git status'})", wrap1),
            ("exec", "exec_command({cmd:'git status'})", wrap2),
            ("read_file", {"Path": "/secret/path/file.py"}, big_blob),
            ("exec", "exec_command({cmd:'cat secret.log'})", big_rep),
            src="codex",
        )
        doc = actions.waste_session(agent.T, d, limit=20, min_tokens=500)
        meta = doc["meta"]
        self.assertIn("repeated_shell", meta["by_reason"])
        self.assertIn("repeated_injection", meta["by_reason"])
        self.assertIn("large_result", meta["by_reason"])
        self.assertEqual(meta["injection_groups"][0]["kind"], "command_sessions")
        self.assertEqual(meta["injection_groups"][0]["count"], 2)
        self.assertEqual(meta["other_large_blocks"]["injected"]["count"], 1)
        by_idx = {r["idx"]: r for r in doc["data"]}
        rep_row = next(r for r in doc["data"] if r["reason"] == "large_result" and r["tool"] == "exec")
        self.assertTrue(rep_row["line_sample"]["unwrapped"])
        self.assertEqual(rep_row["line_sample"]["shape"], "repetitive_log")
        self.assertIn("聚合", rep_row["suggestion"])
        read_row = next(r for r in doc["data"] if r["tool"] == "read_file")
        self.assertEqual(read_row["line_sample"]["shape"], "single_line_blob")
        self.assertIn("超长单行", read_row["basis"])
        self.assertNotIn("secret-", str(doc))
        # Read-tool advice on multi-line file reads mentions line range / outline.
        d_read = snapshot(("read_file", {"Path": "/secret/a.py"}, "line\n" * 600), src="antigravity")
        r_read = actions.waste_session(agent.T, d_read, min_tokens=100)["data"][0]
        self.assertIn("行号范围", r_read["suggestion"])
        # Reason filter keeps summary metadata and filters returned data; invalid reason returns 400.
        filtered = self.query(view="priority", reason="repeated_read")
        self.assertTrue(all("repeated_read" in r["reasons"] for r in filtered["data"]))
        self.assertEqual(filtered["meta"]["unique_blocks"], 3)
        self.query(view="priority", reason="bogus", expected=400)
        # carry_exceeds_pin is computed accurately.
        self.assertTrue(self.query(view="priority")["meta"]["carry_exceeds_pin"])
        self.assertEqual(by_idx[read_row["idx"]]["tool"], "read_file")


if __name__ == "__main__":
    unittest.main()
