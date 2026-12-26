"""Agent 路径回归。只在临时目录内生成五源样本，不访问用户数据。"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlencode
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def query(path, status=200, **params):
    code, _, body = T.api_route(path, parse_qs(urlencode(params)))
    if code != status:
        raise AssertionError((path, code, body[:200]))
    return json.loads(body)


def get(path, **params):
    return query(path, **params)["data"]


def sid(src):
    return max(get("/api/sessions", src=src), key=lambda s: s["calls"])["id"]


def setup(home):
    global T
    os.environ.update(HOME=str(home), WORKBUDDY_HOME=str(home), CODEX_HOME=str(home/"codex"),
                      ZCODE_HOME=str(home/"zcode"), DSH_HOME=str(home/"dsh"), AG_HOME=str(home/"ag"),
                      XDG_CONFIG_HOME=str(home/"config"), TRACE_NO_PARALLEL="1", TRACE_NO_LIGHT_INDEX="1",
                      TRACE_PRIVACY_FILE=str(home/"privacy.json"), TRACE_PERF_FILE=str(home/"perf.json"),
                      TRACE_INDEX_CACHE="", TRACE_MONITOR_URL=" ", TRACE_TOKEN="")
    subprocess.run([sys.executable, "-B", str(ROOT/"scripts/make_demo.py"), str(home)],
                   check=True, stdout=subprocess.DEVNULL)
    import trace_server as T
    T.PUBLIC_VIEW.set({"rules": T.STORE.current_privacy(), "display": {}})


class AgentTests(unittest.TestCase):
    def test_commands(self):
        for src, prog in (("codex", "kubectl"), ("dsh", "psql"), ("zcode", "psql")):
            if not get("/api/sessions", src=src) and src == "dsh":
                continue
            self.assertIn(prog, {x["prog"] for x in get("/api/tools", view="progs", src=src)})
        s = next(s["id"] for s in get("/api/sessions", src="codex") if s["title"].startswith("复核"))
        p = "/api/s/" + s
        self.assertEqual(get(p + "/outputs/1")["kind"], "assistant")
        self.assertEqual(len(get(p + "/calls/1/context")), 1)
        self.assertNotIn(1, [c["seq"] for c in get(p + "/blocks/3/users")])

    def test_codex_marker(self):
        folder = HOME/"codex/sessions/2026/12/25"
        folder.mkdir(parents=True, exist_ok=True)
        s = "codex-marker"
        rows = [("session_meta", {"session_id": "marker"}),
                ("response_item", {"type": "message", "role": "user", "content": "first"}),
                ("token_usage_record", {"usage": {"input_tokens": 100, "cached_input_tokens": 99}}),
                ("compacted", {"message": "summary"}),
                ("token_usage_record", {"usage": {"input_tokens": 100, "cached_input_tokens": 5}})]
        (folder/"rollout-marker.jsonl").write_text("".join(
            json.dumps(dict(timestamp=1797800000000 + i*1000, type=t, payload=p)) + "\n"
            for i, (t, p) in enumerate(rows)), encoding="utf-8")
        p = "/api/s/" + s
        self.assertTrue(get(p + "/compact", fresh=1)["events"][0]["marker_only"])
        self.assertEqual(get(p + "/diagnose")["cold_total"], 0)
        self.assertEqual(get(p + "/calls")[1]["vf"], 0)
        self.assertIn("仅展示日志", T.v_compact({}, s))

    def test_brief(self):
        p = "/api/s/" + sid("workbuddy")
        for n in (100, 600, 4000):
            doc = query(p + "/brief", budget_chars=n)
            data = doc["data"]
            text = "".join(r["text"] for k in ("actions", "background", "dialogue") for r in data[k])
            self.assertLessEqual(len(text), n)
            self.assertEqual(len(text), doc["meta"]["used_chars"])
        self.assertIn("FAIL: TestBatchGetConcurrent", text)
        self.assertIn("go test ./...", text)
        self.assertEqual(next(r for r in data["actions"] if r["idx"] == 72)["status"], "unknown")
        self.assertEqual(next(r for r in data["actions"] if r["idx"] == 62)["status"], "ok")
        self.assertEqual(doc["meta"]["last_compaction"], 60)
        self.assertEqual(get(p + "/turns/1")["turn"]["first_idx"], 0)
        for s in get("/api/sessions"):
            doc = query("/api/s/"+s["id"]+"/brief")
            for row in doc["data"]["dialogue"]:
                self.assertEqual(get(row["url"])["kind"], row["kind"])
        ag = query("/api/s/"+sid("antigravity")+"/brief")
        self.assertFalse(ag["meta"]["tool_results"])
        self.assertIn("DROP INDEX", str(ag["data"]["dialogue"]))

    def test_timeline(self):
        p = "/api/s/" + sid("workbuddy")
        doc = query(p + "/timeline", around=59, before=2, after=6, budget_chars=350)
        self.assertEqual([r["idx"] for r in doc["data"]], list(range(57, 66)))
        self.assertLessEqual(sum(len(r["text"]) for r in doc["data"]), 350)
        self.assertEqual(doc["meta"]["compaction_boundaries"], [60])
        nxt = query(p + "/timeline", after_idx=doc["meta"]["next_after_idx"], limit=2)
        self.assertEqual([r["idx"] for r in nxt["data"]], [66, 67])
        self.assertTrue(nxt["meta"]["has_more"])
        self.assertEqual(get(p + "/calls", after_seq=33)[0]["seq"], 34)
        self.assertEqual(get(p + "/blocks/3", around_pos=1000, limit=100)["offset"], 950)
        query(p + "/timeline", around=99999, status=404)
        query(p + "/timeline", around=5, after_idx=2, status=400)
        query(p + "/brief", budget_chars=-2, status=400)

    def test_filtered_search(self):
        s = sid("workbuddy")
        ws = T.STORE.by_id(s)["ws"]
        args = dict(q="singleflight", src="workbuddy", ws=ws+"/internal", ws_mode="here",
                    sort="latest", kind="user,assistant", snippet_chars=40, per=2)
        T.STORE._cache.clear()
        with patch.object(T, "_EARLY_LINE_CHUNK", 256):
            result = get("/api/search", **args)
        first = next(x for x in result if x["sid"] == s)
        self.assertEqual(first["idx"], 81)
        self.assertLessEqual(len(first["snippet"]), 40)
        T.STORE.get(s)
        self.assertEqual(get("/api/search", **args), result)
        grouped = get("/api/search", group="session", exclude_sid=s, **args)
        self.assertTrue(grouped and all(r["sid"] != s and r["matches"] for r in grouped))
        self.assertFalse(get("/api/search", q="checkout", ws=ws+"-other"))
        day = T.G.day_key(first["ts"])
        self.assertTrue(get("/api/find", time_by="event", **dict(args, **{"from": day, "to": day})))
        self.assertFalse(get("/api/find", time_by="event", to="1999-01-01", **args))
        query("/api/find", q="checkout", status=400, **{"from": "invalid"})
        query("/api/search", q="checkout", status=400, kind="bogus")
        p = "/api/s/" + s
        query(p + "/outputs/2", seg=99, status=404)
        query(p + "/turns/999", status=404)
        query(p + "/calls/1/context", state="invalid", strict=1, status=400)

    def test_unlocked_search(self):
        s = sid("workbuddy")
        T.STORE.get(s)
        original = T._block_rows_for

        def checked(*args, **kwargs):
            self.assertFalse(T.SEARCH_LOCK._is_owned())
            return original(*args, **kwargs)

        with patch.object(T, "_block_rows_for", checked):
            self.assertTrue(get("/api/find", q="checkout", sid=s, refresh=1))

    def test_long_question(self):
        p = HOME/"projects/demo/long-question.jsonl"
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps({"type": "message", "role": "user",
                                 "content": [{"text": "需求" * 90 + "EndMarker123"}]}) + "\n")
        hit = get("/api/search", scope="turns", q="EndMarker123", fresh=1)[0]
        self.assertEqual((hit["block_idx"], hit["pos"]), (0, 180))
        self.assertEqual(len(get("/api/search", q="EndMarker123")), 1)
        self.assertEqual(len(get("/api/search", q="先看索引命中", src="codex", per=0)), 4)

    def test_workspaces(self):
        from core.events import workspace_key, workspace_matches
        s = {"ws": "/tmp/%E4%B8%AD%E6%96%87%20test", "src": "antigravity"}
        self.assertTrue(workspace_matches(s, "/tmp/中文 test"))
        self.assertEqual(workspace_key("/C:/Foo/"), workspace_key("c:\\foo"))
        self.assertFalse(workspace_matches({"ws": "/tmp/foobar"}, "/tmp/foo", "tree"))
        self.assertFalse(workspace_matches({"ws": "/tmp/Foo"}, "/tmp/foo"))

    def test_resume(self):
        folder = HOME/"codex/sessions/2026/12/25"
        folder.mkdir(parents=True, exist_ok=True)
        s = "01aa0000-resume"
        rows = [("session_meta", {"session_id": s, "cwd": "/demo"}),
                ("response_item", {"type": "message", "role": "user", "content": "question"}),
                ("token_usage_record", {"turn_id": "turn1", "usage": {"input_tokens": 10}})]
        for name in (s, "another-uuid"):
            (folder/("rollout-" + name + ".jsonl")).write_text("".join(
                json.dumps(dict(timestamp=1797800000000 + i*1000, type=t, payload=p)) + "\n"
                for i, (t, p) in enumerate(rows)), encoding="utf-8")
            rows += [("response_item", {"type": "message", "role": "assistant", "content": "ResumedHit897"}),
                     ("token_usage_record", {"turn_id": "turn2", "usage": {"input_tokens": 20}})]
        r = get("/api/search", q="ResumedHit897", scope="blocks", fresh=1)[0]
        prefix = "/api/s/" + r["sid"]
        self.assertEqual(get(prefix + "/blocks/%d" % r["idx"])["text"], "ResumedHit897")
        self.assertEqual(len(get(prefix + "/calls")), 2)
        self.assertNotIn("_rev", get(prefix)["session"])

    def test_zcode_change(self):
        p = "/api/s/" + sid("zcode")
        term = "UpdatedTailExampleXYZ"
        self.assertEqual(get(p)["stats"]["blocks"], 10)
        for path in ("/api/search", "/api/find"):
            self.assertFalse(get(path, q=term))
        with sqlite3.connect(str(HOME/"zcode/cli/db/db.sqlite")) as db:
            rawsid, ts = db.execute("select id,time_created from session").fetchone()
            db.execute("insert into part values(?,?,?,?,?,?)",
                       ("p-f3", "m-f2", rawsid, ts + 20000, 0, json.dumps({"type": "text", "text": term})))
        self.assertEqual(get(p + "/blocks/10", fresh=1)["text"], term)
        for path in ("/api/search", "/api/find"):
            self.assertTrue(get(path, q=term))

    def test_live(self):
        s = sid("workbuddy")
        before = get("/api/s/" + s)["stats"]["blocks"]
        with patch.object(T.G, "scan_all", side_effect=AssertionError("unnecessary scan")):
            get("/api/s/" + s, fresh=1)
        with open(T.STORE.by_id(s)["path"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "message", "role": "user",
                                "content": [{"text": "FreshTailExample"}]}) + "\n")
        self.assertEqual(get("/api/find", q="FreshTailExample", sid=s, refresh=1)[0]["idx"], before)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="tt-agent-") as directory:
        HOME = Path(directory)
        setup(HOME)
        unittest.main()
