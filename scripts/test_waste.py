"""开销诊断回归。仅使用内存样本和临时目录中的虚构记录，不连接运行中的服务。"""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.privacy import PrivacyRules
from core.text import day_key, est_tokens
from scripts import test_agent as agent
from scripts.handoff_cases import edit, sample, shell
from server import actions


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

    def test_web_cost(self):
        s = agent.sid("workbuddy")
        doc = agent.T.v_session({"view": ["cost"]}, s)
        self.assertIn("?view=cost", agent.T.v_session({}, s))
        self.assertIn("55,040", doc)
        self.assertIn("/s/"+s+"/b/3", doc)
        self.assertIn("view=priority", doc)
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
        self.assertEqual(doc["meta"]["coverage_by_src"], {"antigravity": "unknown"})
        self.assertIn("低估", doc["meta"]["note"])
        failed = shell("pytest", "FAIL", 1)
        row = report(failed, failed, compaction=2)["data"][0]
        self.assertEqual(row["usage_carry_tokens"], 0)
        self.assertIn("压缩", row["suggestion"])
        self.assertIn("重试", row["suggestion"])


if __name__ == "__main__":
    unittest.main()
