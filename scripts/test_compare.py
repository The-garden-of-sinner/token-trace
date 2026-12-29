"""前后对照回归。只读临时合成会话，按运行机器的本地午夜构造边界。"""
from copy import deepcopy
from contextlib import redirect_stdout
import io
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import test_agent as agent
from core import cli
from scripts.handoff_cases import sample, shell
from server import comparison, retrieval


DATES = {"from": "2024-03-01", "to": "2024-03-02"}
WS = "/compare/fixture"
SECRET = "private-content-must-not-appear"


def ms(day):
    return round(datetime.fromisoformat(day).timestamp() * 1000)


def call(day, pin, hit, cid=None, code=None):
    usage = dict(prompt_tokens=pin, prompt_cache_hit_tokens=hit)
    row = dict(timestamp=ms(day), providerData={"rawUsage": usage})
    if cid is None:
        return [dict(row, type="message", role="assistant", content=[{"text": SECRET}])]
    req = dict(row, type="function_call", name="Bash", callId=cid,
               arguments=json.dumps({"command": "pytest " + SECRET}))
    result = dict(timestamp=ms(day), type="function_call_result", name="Bash", callId=cid,
                  output={"text": SECRET, "exit_code": code})
    return [req, result]


def compare(**params):
    args = dict(DATES, **params)
    return comparison.query(agent.T, {k: [str(v)] for k, v in args.items()})


class Compare(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="tt-compare-")
        cls.addClassCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"TRACE_NO_ROWS": ""})
        env.start()
        cls.addClassCleanup(env.stop)
        agent.HOME = Path(tmp.name)
        agent.setup(agent.HOME)
        folder = agent.HOME / "projects" / "-compare-fixture"
        folder.mkdir(parents=True)
        rows = {
            "cmp-a": [*call("2024-02-27T23:59:59.999", 999, 0),
                      *call("2024-02-28", 100, 70),
                      *call("2024-02-29T23:59:59.999", 300, 200, "a", 1),
                      *call("2024-03-01", 50, 20, "b", 0),
                      *call("2024-03-01T00:00:01", 0, 0, "c", 0),
                      *call("2024-03-02T23:59:59.999", 150, 130),
                      *call("2024-03-03", 999, 0)],
            "cmp-b": call("2024-03-01", 20, 20, "other", 0),
            "cmp-outside": call("2024-04-01", 3000, 0, "late", 1),
        }
        for i, (sid, events) in enumerate(rows.items()):
            path = folder / (sid + ".jsonl")
            path.write_text("".join(json.dumps(r) + "\n" for r in events), encoding="utf-8")
            # mtime 全部落在观察期之外，最新一条恰好不匹配。
            timestamp = ms("2025-01-01") / 1000 + 60 * i
            os.utime(path, (timestamp, timestamp))
        agent.T.STORE.sessions(refresh=True)

    def test_public_query_and_cli(self):
        args = cli.parser().parse_args(["compare", "--sid", "cmp-a", "--from", DATES["from"], "--to", DATES["to"]])
        path, params = cli.build_request(args)
        self.assertEqual((path, params), ("/api/compare", dict(DATES, sid="cmp-a")))
        doc = agent.query(path, **params)
        self.assertEqual(doc, compare(sid="cmp-a"))
        out = io.StringIO()
        with redirect_stdout(out):
            cli.render(doc, "compare")
        self.assertIn("-7.5 个百分点", out.getvalue())
        self.assertIn("#2 失败 → #4 重试", out.getvalue())
        self.assertNotIn(SECRET, out.getvalue())
        agent.query(path, expected=400, **DATES)
        agent.query(path, expected=404, sid="not-a-session", **DATES)
        with patch("os.getcwd", return_value=WS):
            p, relative = cli.build_request(cli.parser().parse_args(["compare", "--here"]))
            self.assertEqual(relative["ws_mode"], "here")
            self.assertEqual(relative["max_sessions"], 0)
            self.assertEqual((datetime.fromisoformat(relative["to"])-datetime.fromisoformat(relative["from"])).days, 6)
        for args in ([], ["--days", "7"], ["--here", "--from", DATES["from"]],
                     ["--here", "--days", "1", "--from", DATES["from"], "--to", DATES["to"]]):
            with self.assertRaises(ValueError):
                cli.build_request(cli.parser().parse_args(["compare"] + args))

    def test_html(self):
        q = {k: [v] for k, v in dict(DATES, view="compare").items()}
        agent.T.STORE.sessions(refresh=True)
        with patch.object(agent.T.STORE, "get", side_effect=AssertionError("unexpected detail load")):
            page = agent.T.v_session(q, "cmp-a")
            self.assertIn("2024-03-03", agent.T.v_session({"view":["compare"]}, "cmp-a"))
        self.assertIn("2024-02-28 至 2024-02-29", page)
        self.assertIn("2024-03-01 至 2024-03-02", page)
        self.assertIn("25.0%", page)
        self.assertIn("-7.5", page)
        self.assertNotIn(SECRET, page)
        self.assertNotIn("<script", page.lower())
        self.assertLess(len(page.encode()), 200*1024)
        for idx in (2,3,4,5):
            self.assertIn('href="/s/cmp-a/b/%d"' % idx, page)
        bad = agent.T.v_session(dict(q, to=["<script>alert(1)</script>"]), "cmp-a")
        self.assertEqual(bad[0], 400)
        self.assertNotIn(b"alert(1)", bad[2])
        # 从另一会话切到工作区，重试必须指向原始会话的块。
        project = agent.T.v_session(dict(q, scope=["workspace"]), "cmp-b")
        self.assertIn('value="workspace" selected', project)
        self.assertIn("整个工作区 · 2 个匹配会话", project)
        self.assertIn('href="/s/cmp-a/b/4"', project)
        self.assertNotIn('href="/s/cmp-b/b/4"', project)
        self.assertIn("/api/compare?ws=", project)
        from core.privacy import PrivacyRules
        token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={"cmp-a": True}), "display": {}})
        try:
            private = agent.T.v_session(dict(q, scope=["workspace"]), "cmp-b")
            self.assertNotIn("cmp-a", private)
            self.assertIn("整个工作区 · 1 个匹配会话", private)
        finally:
            agent.T.PUBLIC_VIEW.reset(token)

    def test_local_dates_usage_and_retry(self):
        doc = compare(sid="cmp-a")
        self.assertNotIn(SECRET, json.dumps(doc))
        data = doc["data"]
        b, a, d = data["before"], data["after"], data["delta"]
        self.assertEqual((b["from"], b["to"], a["from"], a["to"]),
                         ("2024-02-28", "2024-02-29", "2024-03-01", "2024-03-02"))
        keys = ("calls", "usage_calls", "pin", "hit", "miss", "pin_per_call", "miss_per_call", "retries")
        self.assertEqual([b[k] for k in keys], [2, 2, 400, 270, 130, 200, 65, 0])
        self.assertEqual([a[k] for k in keys], [3, 2, 200, 150, 50, 100, 25, 1])
        self.assertEqual([d[k] for k in keys], [1, 0, -200, -120, -80, -100, -40, 1])
        self.assertEqual(a["missing_usage"], 1)
        self.assertAlmostEqual(d["miss_rate"], .25 - .325)
        self.assertEqual((b["failed_commands"], a["failed_commands"]), (1, 0))
        evidence, = a["retry_evidence"]
        self.assertEqual([evidence[k] for k in ("sid", "failed_idx", "failed_result_idx", "retry_idx",
                                                "retry_result_idx", "failed_basis", "retry_status")],
                         ["cmp-a", 2, 3, 4, 5, "exit_code", "ok"])

    def test_five_sources_match_analytics(self):
        for src in ("workbuddy", "zcode", "codex", "dsh", "antigravity"):
            with self.subTest(src=src):
                sid = agent.sid(src)
                calls = agent.T.STORE.by_id(sid)["rows_c"]
                days = [agent.T.G.day_key(c["ts"]) for c in calls]
                totals = agent.query("/api/analytics/aggregate", sid=sid, by="src")["meta"]["totals"]
                p = compare(sid=sid, src=src, **{"from": min(days), "to": max(days)})["data"]["after"]
                for key in ("calls", "pin", "hit", "miss"):
                    self.assertEqual(p[key], totals[key])
                self.assertEqual(p["usage_calls"], sum(c["pin"] > 0 for c in calls))
                self.assertEqual(p["miss_rate"], totals["miss"] / totals["pin"])

    def test_scope_before_parse(self):
        args = dict(ws=WS + "/src", ws_mode="here")
        agent.T.STORE.sessions(refresh=True)
        with patch.object(agent.T.STORE, "is_cached", return_value=False), \
                patch.object(agent.T.STORE, "get", side_effect=AssertionError("polluted LRU")), \
                patch.object(retrieval, "content", wraps=retrieval.content) as read:
            limited = compare(**args, max_sessions=1)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[1]["id"], "cmp-b")
            scope = limited["meta"]["scope"]
            self.assertEqual((scope["matched_sessions"], scope["selected_sessions"], scope["partial"]),
                             (2, 1, True))
            self.assertTrue(all(v is None for v in limited["data"]["delta"].values()))
            all_rows = compare(**args, max_sessions=0)
            self.assertFalse(all_rows["meta"]["scope"]["partial"])
            self.assertEqual(all_rows["data"]["after"]["sessions"], 2)
            self.assertEqual(all_rows["data"]["after"]["pin"], 220)
            self.assertEqual(all_rows["data"]["after"]["retries"], 1)
            self.assertEqual(compare(**args, exclude_sid="cmp-a,cmp-b")["data"]["after"]["calls"], 0)
            self.assertEqual(read.call_count, 2)  # 首个会话的命令统计直接复用。
            self.assertEqual(compare(**args), all_rows)
            self.assertEqual(read.call_count, 2)
        child = agent.T.STORE.by_id("cmp-b")
        parent = dict(child, id="parent", src="codex", ws="/compare")
        with patch.object(agent.T.STORE, "sessions", return_value=[child, parent]):
            for filters in (dict(src="codex"), dict(sid="parent"), dict(exclude_sid="cmp-b")):
                self.assertEqual(compare(**args, **filters)["meta"]["scope"]["selected_sessions"], 0)

    def test_bad_scope_and_dates(self):
        with patch.object(agent.T.STORE, "sessions", side_effect=AssertionError("unscoped scan")):
            for filters in ({}, dict(src="codex"), dict(ws=" ", sid=" "), dict(ws_mode="here")):
                with self.assertRaises(retrieval.BadQuery):
                    compare(**filters)
            for filters in ({"from": ""}, {"to": ""}, {"from": "2024-02-30"}, {"from": "2024-03-03"},
                            {"from": "2024-3-1"}, {"from": "0001-01-01"}, dict(max_sessions="bad"),
                            dict(max_sessions=-1), dict(max_sessions=100001), dict(src="unknown"),
                            dict(ws_mode="invalid")):
                with self.assertRaises(retrieval.BadQuery):
                    compare(ws=WS, **filters)
            with self.assertRaises(retrieval.BadQuery):
                compare(sid="cmp-a", ws_mode="here")

    def test_whole_window_and_explicit_cap_on_command_only_index(self):
        d = sample(shell("pytest", "failed", 1), shell("pytest", None))
        for i, b in enumerate(d["ctx"]):
            b["ts"] = ms("2024-02-29" if i < 2 else "2024-03-01")
        rb, rc, _ = agent.T.G.session_rows(d["ctx"], [])
        sessions = [dict(d["s"], id="command-%d" % i, ws=WS, rows_b=rb, rows_c=rc) for i in range(14)]
        with patch.object(agent.T.STORE, "sessions", return_value=sessions), \
                patch.object(retrieval, "content", return_value=(d["ctx"], [], {}, [])) as read:
            doc = compare(ws=WS, max_sessions=12)
            self.assertEqual(read.call_count, 12)
            full = compare(ws=WS)
            self.assertEqual(read.call_count, 12 + 14)
            self.assertEqual(full["data"]["after"]["retries"], 14)
            self.assertFalse(full["meta"]["scope"]["partial"])
            self.assertEqual(full["meta"]["scope"]["max_sessions"], 0)
        scope = doc["meta"]["scope"]
        self.assertEqual((scope["matched_sessions"], scope["max_sessions"], scope["partial"]), (14, 12, True))
        after, delta = doc["data"]["after"], doc["data"]["delta"]
        self.assertEqual((after["sessions"], after["calls"], after["unknown_status"]), (12, 0, 12))
        self.assertIsNone(delta["calls"])
        self.assertEqual(delta["retries"], 12)

    def test_default_compares_older_sessions_and_warns_on_partial_base(self):
        base = agent.T.STORE.by_id("cmp-a")
        sessions = []
        for index in range(13):
            ts = ms("2024-02-29" if index == 0 else "2024-03-01")
            rb, rc, _ = agent.T.G.session_rows([], [dict(
                seq=1, ts=ts, turn=1, model="test", tool="最终回答", credit=0, ctxN=0,
                pin=100, hit=60, pout=5, vf=0, out=[])])
            sessions.append(dict(base, id="period-%s" % index, rows_b=rb, rows_c=rc, mtime=index))
        with patch.object(agent.T.STORE, "sessions", return_value=sessions):
            default = compare(ws=WS)
            limited = compare(ws=WS, max_sessions=12)
            self.assertEqual(default, compare(ws=WS, max_sessions=0))
        self.assertEqual(default["data"]["before"]["calls"], 1)
        self.assertEqual(default["data"]["after"]["calls"], 12)
        self.assertEqual(limited["data"]["before"]["calls"], 0)
        self.assertIsNone(limited["data"]["delta"]["calls"])
        out = io.StringIO()
        with redirect_stdout(out):
            cli.render(limited, "compare")
        self.assertIn("12 / 13", out.getvalue())
        self.assertIn("未覆盖两期", out.getvalue())

    def test_privacy(self):
        from core.privacy import PrivacyRules
        token = agent.T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={"cmp-a": True}), "display": {}})
        try:
            with self.assertRaises(KeyError):
                compare(sid="cmp-a")
            doc = compare(ws=WS)
            self.assertNotIn("cmp-a", str(doc))
            self.assertEqual(doc["data"]["after"]["pin"], 20)
            self.assertEqual(doc["meta"]["scope"]["matched_sessions"], 1)
        finally:
            agent.T.PUBLIC_VIEW.reset(token)

    def synthetic(self, d):
        original = deepcopy(d)
        with patch.object(agent.T.STORE, "sessions", return_value=[d["s"]]), \
                patch.object(retrieval, "content", return_value=(d["ctx"], d["calls"], d["meta"], [])) as read:
            doc = compare(sid=d["s"]["id"])
            self.assertEqual(read.call_count, 1)
        self.assertEqual(original, d)
        return doc

    def test_zero_usage_and_unknown_status(self):
        d = sample(shell("go test", None), shell("go test", "unconfirmed"),
                   shell("", None), shell("undated", "FAIL", 1), skipped=2)
        for b in d["ctx"]:
            b["ts"] = ms("2024-03-01") if b.get("c") != "undated" else 0
        d["calls"] = [dict(ts=0, pin=500, hit=0), dict(ts=ms("2024-02-29"), pin=10, hit=0),
                      dict(ts=ms("2024-03-01"), pin=0, hit=0)]
        doc = self.synthetic(d)
        scope = doc["meta"]["scope"]
        self.assertEqual((scope["skipped_lines"], scope["undated_calls"], scope["undated_tool_calls"],
                          scope["fallback_sessions"]), (2, 1, 1, 1))
        a, delta = doc["data"]["after"], doc["data"]["delta"]
        self.assertEqual((a["commands"], a["first_commands"], a["unknown_status"], a["unknown_previous"],
                          a["unidentified_commands"], a["retries"]), (3, 1, 3, 1, 1, 0))
        self.assertEqual((a["calls"], a["usage_calls"], a["missing_usage"]), (1, 0, 1))
        for key in ("miss_rate", "pin_per_call", "miss_per_call"):
            self.assertIsNone(a[key])
        for key in ("pin", "miss", "miss_rate", "retries"):
            self.assertIsNone(delta[key])

    def test_async_exit_and_overlapping_commands(self):
        header = "Wall time: 0.1 seconds\nProcess %s\nOutput:\n"
        poll = ("write_stdin", {"session_id": 41, "chars": ""}, header % "exited with code 1")
        first = shell("pytest", header % "running with session ID 41")
        second = shell("pytest", None)
        for steps, expected in (((first, poll, second), 1), ((first, second, poll), 0)):
            d = sample(*steps)
            for b in d["ctx"]:
                b["ts"] = ms("2024-03-02")
            a = self.synthetic(d)["data"]["after"]
            self.assertEqual((a["commands"], a["retries"]), (2, expected))
            if expected:
                row, = a["retry_evidence"]
                self.assertEqual((row["failed_result_idx"], row["retry_idx"], row["retry_status"]),
                                 (3, 4, "unknown"))

    def test_only_previous_attempt_of_same_command_counts(self):
        d = sample(shell("pytest a", "failed", 1), shell("pytest b", "ok", 0),
                   shell("pytest a", None), shell("pytest a", "ok", 0), shell("pytest a", "ok", 0))
        for b in d["ctx"]:
            b["ts"] = ms("2024-03-01")
        a = self.synthetic(d)["data"]["after"]
        self.assertEqual((a["commands"], a["first_commands"], a["unknown_previous"], a["retries"]),
                         (5, 2, 1, 1))
        self.assertEqual(a["retry_evidence"][0]["retry_idx"], 4)

    def test_long_commands_and_evidence_limit(self):
        prefix = "pytest " + SECRET * 6
        d = sample(shell(prefix + "a", "1 failed"), shell(prefix + "b", "2 passed"),
                   *[shell("pytest foo", "1 failed") for _ in range(23)], src="zcode")
        for b in d["ctx"]:
            b["c"] = b["c"][:120]
            b["ts"] = ms("2024-03-01")
        doc = self.synthetic(d)
        a = doc["data"]["after"]
        self.assertEqual((a["first_commands"], a["retries"], a["heuristic_retries"]), (3, 22, 22))
        self.assertEqual(len(a["retry_evidence"]), doc["meta"]["retry_evidence_limit"])
        self.assertTrue(a["retry_evidence_truncated"])
        self.assertNotIn(SECRET, str(doc))

    def test_index_only_and_missing_file(self):
        agent.T.STORE.sessions(refresh=True)
        with patch.object(retrieval, "content", side_effect=AssertionError("unexpected parse")):
            doc = compare(sid="cmp-a", **{"from": "2024-03-04", "to": "2024-03-04"})
            self.assertEqual(doc["data"]["before"]["pin"], 999)
            self.assertTrue(all(v is None for v in doc["data"]["delta"].values()))
        with patch.object(retrieval, "content", side_effect=FileNotFoundError(SECRET)):
            doc = compare(sid="cmp-a")
            self.assertNotIn(SECRET, str(doc))
            self.assertEqual(doc["data"]["before"]["pin"], 400)
            self.assertEqual(doc["meta"]["scope"]["unreadable_sessions"], 1)
            self.assertIsNone(doc["data"]["delta"]["retries"])


if __name__ == "__main__":
    unittest.main()
