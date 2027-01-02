"""模拟接手方只执行一次 tt wait。实际 CLI + HTTP 服务，历史均在临时 HOME。"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import desktop
from core.privacy import PrivacyRules
from scripts.test_codex_turns import event, message, rollout
from scripts.test_turn_status import begin, done


SID = "codex-sample"


class WaitProcess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.home = home = Path(work.name)
        cls.source = home/"codex"/"sessions"/"2026"/"12"/"27"/"rollout-sample.jsonl"
        cls.source.parent.mkdir(parents=True)
        cls.source.write_bytes(rollout(begin("A")))
        cls.log = home/"service.log"
        cls.privacy = home/"visibility.json"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        cls.env = dict(os.environ, HOME=str(home), TRACE_VERBOSE="1", TRACE_PORT=str(cls.port),
                       TRACE_TOKEN="test-令牌", TRACE_NO_WARM_BG="1", TRACE_NO_LIGHT_INDEX="1",
                       TRACE_NO_BROWSER="1", TRACE_INDEX_CACHE="", TRACE_NO_PARALLEL="1",
                       TRACE_MONITOR_URL=" ", TRACE_PRIVACY_FILE=str(cls.privacy),
                       TRACE_PERF_FILE=str(home/"prefs.json"), TRACE_IDLE_TIMEOUT="60",
                       WORKBUDDY_HOME=str(home/"wb"), CODEX_HOME=str(home/"codex"),
                       DSH_HOME=str(home/"dsh"), ZCODE_HOME=str(home/"zcode"), AG_HOME=str(home/"ag"),
                       OPENCODE_HOME=str(home/"opencode"),
                       XDG_CONFIG_HOME=str(home/"config"), PYTHONUTF8="1")
        with cls.log.open("wb") as log:
            cls.server = subprocess.Popen([sys.executable, "-B", "-u", str(ROOT/"trace_server.py"),
                                           "--port", str(cls.port)], cwd=home, env=cls.env,
                                          stdout=log, stderr=log)
        cls.addClassCleanup(cls.stop, cls.server)
        for _ in range(200):
            if cls.server.poll() is not None:
                raise AssertionError(cls.log.read_text()[-800:])
            if desktop.probe(cls.port, cls.env["TRACE_TOKEN"], allow_reset=True) is not None:
                return
            time.sleep(.05)
        raise AssertionError("临时服务启动超时")

    @staticmethod
    def stop(p):
        if p.poll() is None:
            p.terminate()
        p.wait(timeout=10)

    def append(self, rows):
        with self.source.open("ab") as f:
            for row in rows:
                f.write((json.dumps(row)+"\n").encode())

    def launch(self, *flags, on_read=None):
        start = self.log.stat().st_size
        command = ([str(ROOT/"start.sh"), "q"] if os.name == "posix" else
                   [sys.executable, "-B", str(ROOT/"core/cli.py")])
        with subprocess.Popen(command+["wait", SID, "--json", *flags], env=self.env, cwd=self.home,
                              encoding="utf8", stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            try:
                if on_read:
                    # 只认本次响应头之前的访问日志。上一请求的耗时日志可能在
                    # 客户端收到正文后才出现，同样含 /turn-status，不能据此追加下一轮。
                    marker = ('"GET /api/s/%s/turn-status" 200 ' % SID).encode()
                    for _ in range(400):
                        if marker in self.log.read_bytes()[start:]:
                            on_read()
                            break
                        if p.poll() is not None:
                            self.fail("初次状态读取前提前退出")
                        time.sleep(.025)
                    else:
                        self.fail("未读到初始状态")
                out, err = p.communicate(timeout=22)
            finally:
                self.stop(p)
        self.assertEqual(len(out.splitlines()), 1, err)
        self.assertNotIn(self.env["TRACE_TOKEN"], out+err)
        return p.returncode, json.loads(out)

    def test_round_trip(self):
        # 正式消息和事件分两次到达，单看最后一条 assistant 不能证明结束。
        self.append([message("progress", phase="commentary")])
        code, doc = self.launch("--timeout", "0.6", "--allow-idle", "0.1", "--reply")
        self.assertEqual((code, doc["data"]["status"]), (4, "timeout"))
        self.assertNotIn("progress", str(doc))
        self.append(done("A")[:1])
        code, doc = self.launch("--reply", on_read=lambda: self.append(done("A")[1:]))
        self.assertEqual((code, doc["data"]["final_reply"]), (0, "answer-A"))
        self.assertFalse(doc["data"]["already_finished"])
        self.assertEqual(doc["meta"]["polls"], 2)
        self.assertIn("ended_at", doc["data"])
        self.assertTrue(self.launch()[1]["data"]["already_finished"])
        code, doc = self.launch("--next", "--reply", on_read=lambda:
                                self.append(begin("B")+done("B")+begin("C")+done("C")))
        self.assertEqual((code, doc["data"]["final_reply"]), (0, "answer-B"))
        self.assertNotIn("answer-C", str(doc))
        self.append(begin("D")+[event("turn_aborted", "D")])
        self.assertEqual(self.launch("--reply")[0], 3)
        self.append(begin("E")+[event("task_complete", "E", error={"message": "private detail"})])
        code, doc = self.launch("--reply")
        self.assertEqual(code, 1)
        self.assertNotIn("private detail", str(doc))
        self.append(begin("F")+[message("not confirmed", phase="final_answer")])
        code, doc = self.launch("--reply", "--allow-idle", "0.1")
        self.assertEqual((code, doc["data"]["candidate_reply"]), (5, "not confirmed"))
        self.assertIsNone(doc["data"]["ended_at"])
        self.assertNotIn("final_reply", doc["data"])

    def test_visibility(self):
        self.append(begin("private"))
        def revoke():
            PrivacyRules(sessions={SID: True}).save(self.privacy)
            self.append(done("private"))
        try:
            code, doc = self.launch("--reply", on_read=revoke)
            self.assertEqual(code, 7)
            self.assertFalse(doc["ok"])
            self.assertNotIn("answer-private", str(doc))
        finally:
            PrivacyRules().save(self.privacy)

    def test_windows_bundle(self):
        from scripts import build_win_bat
        from scripts.test_windows import package
        bat = package(self.home/"TokenTrace.bat", (ROOT/"scripts/VERSION").read_text().strip())
        # 独立样本，避免其他用例产生的终态影响验证。
        other = self.source.with_name("rollout-bat.jsonl")
        other.write_bytes(rollout(begin("bat")+done("bat"), sid="bat"))
        proc = subprocess.run([sys.executable, "-B", "-I", "-X", "utf8", "-c", build_win_bat.BOOTSTRAP,
                               str(bat), "q", "wait", "codex-bat", "--reply", "--json", "--timeout", "12"],
                              cwd=self.home, env=dict(self.env, LOCALAPPDATA=str(self.home)),
                              capture_output=True, encoding="utf8", timeout=20, check=True)
        data = json.loads(proc.stdout)["data"]
        self.assertEqual((data["status"], data["final_reply"]), ("completed", "answer-bat"))


if __name__ == "__main__":
    unittest.main()
