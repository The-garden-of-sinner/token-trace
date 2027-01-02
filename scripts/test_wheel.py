"""仅用标准库在临时目录验证本地 wheel 和命令入口。"""
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import desktop
from scripts import build_wheel as wheel


class WheelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="tt-wheel-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.dest = self.home / "packages"
        self.path = self.home / wheel.build_wheel(tmp.name)

    def test_allowlist_and_integrity(self):
        data = self.path.read_bytes()
        self.assertEqual(self.path.name, wheel.build_wheel(str(self.home)))
        self.assertEqual(self.path.read_bytes(), data)
        with ZipFile(self.path) as z:
            info = self.path.name.partition("-py3-")[0] + ".dist-info/"
            record = list(csv.reader(io.StringIO(z.read(info+"RECORD").decode())))
            self.assertEqual(sorted(name for name, _, _ in record), sorted(z.namelist()))
            for name, digest, size in record:
                if name == info+"RECORD":
                    self.assertEqual((digest, size), ("", ""))
                    continue
                raw = z.read(name)
                expected = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
                self.assertEqual((digest, size), ("sha256="+expected, str(len(raw))))
            prefix = wheel.PACKAGE + "/"
            payload = {p[len(prefix):] for p in z.namelist() if p.startswith(prefix)}
            self.assertEqual(payload, set(wheel.SOURCES) | {"VERSION", "__init__.py", "skills/token-trace/SKILL.md"})
            self.assertTrue(all(p.startswith((prefix, info)) for p in z.namelist()))
            self.assertEqual(z.read(info+"licenses/LICENSE"), (ROOT/"LICENSE").read_bytes())
            # 构建按规范写 LF；源码在 Windows 检出时可能是 CRLF。
            self.assertEqual(z.read(prefix+"VERSION"), (wheel._version() + "\n").encode("ascii"))
            self.assertIn(b"tt = token_trace_local:main", z.read(info+"entry_points.txt"))
            self.assertNotIn(b"Requires-Dist:", z.read(info+"METADATA"))

    @unittest.skipUnless(os.name == "posix", "符号链接需要宿主机支持")
    def test_symlink_is_not_bundled(self):
        (self.home/"unexpected").symlink_to(ROOT/"LICENSE")
        with patch.object(wheel, "ROOT", self.home), self.assertRaises(ValueError):
            wheel._read("unexpected")

    def test_entry(self):
        with ZipFile(self.path) as z:
            z.extractall(self.dest)
        launcher = ("import sys;sys.path.insert(0,sys.argv.pop(1));import token_trace_local;"
                    "sys.exit(token_trace_local.main())")
        env = dict(os.environ, HOME=str(self.home), TRACE_NO_BROWSER="1", TRACE_NO_WARM_BG="1",
                   XDG_CONFIG_HOME=str(self.home/"config"), TRACE_TOKEN="", TRACE_INDEX_CACHE="",
                   TRACE_PRIVACY_FILE=str(self.home/"privacy.json"), TRACE_PERF_FILE=str(self.home/"perf.json"),
                   TRACE_MONITOR_URL=" ", TRACE_LOG=str(self.home/"service.log"), TRACE_IDLE_TIMEOUT="30")
        for k in ("WORKBUDDY_HOME", "DSH_HOME", "CODEX_HOME", "ZCODE_HOME", "AG_HOME", "OPENCODE_HOME"):
            env[k] = str(self.home/k)

        def query(*args):
            proc = subprocess.run([sys.executable, "-I", "-B", "-c", launcher, str(self.dest), *args],
                                  cwd=self.home, env=env, timeout=40, check=True,
                                  capture_output=True, encoding="utf-8")
            return json.loads(proc.stdout)

        env["TRACE_PORT"] = "no-service"
        sample = query("demo", "--handoff", "--json")
        self.assertEqual(sample["data"]["next"]["refs"], [72, 73])
        en = subprocess.check_output([sys.executable, "-I", "-B", "-c", launcher, str(self.dest),
                                      "demo", "--handoff", "--lang", "en"], cwd=self.home, env=env,
                                     timeout=15, encoding="utf-8")
        self.assertIn("CI run 18427", en)
        self.assertRegex(query("relay", "new", "--json")["nonce"], r"^[0-9a-f]{24}$")
        replay = query("demo", "--relay", "--json")
        self.assertEqual(replay["data"]["receipt_first"]["following"], "user-update")
        from scripts.test_codex_turns import rollout
        from scripts.test_turn_status import begin, done
        source = Path(env["CODEX_HOME"])/"sessions"/"2026"/"12"/"27"/"rollout-sample.jsonl"
        source.parent.mkdir(parents=True)
        source.write_bytes(rollout(begin("wheel")+done("wheel")))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            env["TRACE_PORT"] = str(sock.getsockname()[1])
        process = subprocess.Popen([sys.executable, "-B", str(self.dest/wheel.PACKAGE/"trace_server.py"),
                                    "--port", env["TRACE_PORT"]], env=env, cwd=self.home,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                self.assertIsNone(process.poll())
                if desktop.probe(int(env["TRACE_PORT"]), "") is not None:
                    break
                time.sleep(.1)
            else:
                self.fail("临时服务未就绪")
            self.assertEqual(query("handoff", "--here", "--json")["data"]["mode"], "empty")
            self.assertIsNone(query("compare", "--here", "--json")["data"]["delta"]["miss"])
            result = query("wait", "codex-sample", "--reply", "--json", "--timeout", "12")
            self.assertEqual(result["data"]["final_reply"], "answer-wheel")
            self.assertTrue(result["data"]["already_finished"])
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
