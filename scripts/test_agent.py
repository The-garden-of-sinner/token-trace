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
