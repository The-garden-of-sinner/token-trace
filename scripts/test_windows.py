"""Windows 发行包回归。在临时目录中构建、查询、更新和关闭独立测试服务。"""
import base64
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import build_win_bat as builder
from core import desktop, windows_app as app


def package(path, version):
    with patch.object(builder, "DIST", str(path.parent)), patch.object(builder, "OUT", str(path)), \
            patch.object(sys, "argv", ["build_win_bat.py", version]), contextlib.redirect_stdout(io.StringIO()):
        builder.main()
    return path


class Deployment(unittest.TestCase):
    def test_bundled_demo(self):
        with tempfile.TemporaryDirectory() as folder:
            version = (ROOT/"scripts/VERSION").read_text(encoding="ascii").strip()
            bat = package(Path(folder)/"TokenTrace.bat", version)
            self.assertIn('set "VER=%s"' % version, bat.read_text(encoding="ascii"))
            proc = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c", builder.BOOTSTRAP,
                                   str(bat), "q", "demo", "--json"], cwd=folder, timeout=15,
                                  env=dict(os.environ, TRACE_PORT="invalid", LOCALAPPDATA=folder),
                                  capture_output=True, encoding="utf-8")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["data"]["peak"]["usage_carry_tokens"], 55040)
            sheet = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c", builder.BOOTSTRAP,
                                    str(bat), "q", "demo", "--handoff", "--json"], cwd=folder, timeout=15,
                                   env=dict(os.environ, TRACE_PORT="invalid", LOCALAPPDATA=folder),
                                   capture_output=True, encoding="utf-8", check=True)
            self.assertEqual(json.loads(sheet.stdout)["data"]["next"]["refs"], [72, 73])
            en = subprocess.check_output([sys.executable, "-I", "-X", "utf8", "-B", "-c", builder.BOOTSTRAP,
                                          str(bat), "q", "demo", "--handoff", "--lang", "en"],
                                         cwd=folder, timeout=15, encoding="utf-8",
                                         env=dict(os.environ, TRACE_PORT="invalid", LOCALAPPDATA=folder))
            self.assertIn("CI run 18427", en)
            replay = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c", builder.BOOTSTRAP,
                                     str(bat), "q", "demo", "--relay", "--json"], cwd=folder, timeout=15,
                                    env=dict(os.environ, TRACE_PORT="invalid", LOCALAPPDATA=folder),
                                    capture_output=True, encoding="utf-8", check=True)
            self.assertEqual(json.loads(replay.stdout)["data"]["user_first"]["review"], "user-update")
            from scripts.test_mcp import handshake, message
            lines = handshake()+[message("tools/call", 2, name="tt_handoff")]
            wire = "".join(json.dumps(r)+"\n" for r in lines)
            service = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c", builder.BOOTSTRAP,
                                      str(bat), "q", "mcp", "--demo"], cwd=folder, timeout=15,
                                     env=dict(os.environ, TRACE_PORT="invalid", LOCALAPPDATA=folder),
                                     input=wire, capture_output=True, encoding="utf-8", check=True)
            init, tool = map(json.loads, service.stdout.splitlines())
            self.assertEqual(init["result"]["serverInfo"]["version"], version)
            self.assertEqual(json.loads(tool["result"]["content"][0]["text"])["data"]["next"]["refs"], [72, 73])
            self.assertEqual(list(Path(folder).iterdir()), [bat])

    def test_cmd_encoding(self):
        for script in ("windows/start.cmd", "windows/bin/tt.cmd"):
            self.assertTrue((ROOT/script).read_bytes().isascii(), script)

    def test_migration_and_repair(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "register") as register:
            root = Path(folder)
            (root/".shortcut-done").write_bytes(b"")
            (root/"launcher.py").write_bytes(b"old")
            (root/"session-privacy.json").write_bytes(b"keep")
            params = root, b"bat", b"loader", "2.10.0", "id", b"icon"
            self.assertTrue(app.install(*params))
            self.assertEqual((root/"TokenTrace.bat").read_bytes(), b"bat")
            self.assertIn(b'"%~dp0TokenTrace.bat" q %*', (root/"tt.cmd").read_bytes())
            self.assertEqual((root/"session-privacy.json").read_bytes(), b"keep")
            before = {p: p.stat().st_mtime_ns for p in root.iterdir()}
            self.assertFalse(app.install(*params))
            register.assert_called_once_with(root)
            self.assertEqual({p: p.stat().st_mtime_ns for p in root.iterdir()}, before)
            self.assertTrue(app.install(*params, force=True))
            self.assertEqual(register.call_count, 2)
            with self.assertRaises(RuntimeError):
                app.install(root, b"old", b"old", "2.9.9", "old", b"old")
            self.assertEqual((root/"TokenTrace.bat").read_bytes(), b"bat")

    def test_retry_registration(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "register") as register:
            params = Path(folder), b"bat", b"loader", "2.3.0", "id", b"icon"
            register.side_effect = [RuntimeError("failed"), None]
            with self.assertRaises(RuntimeError):
                app.install(*params)
            self.assertTrue(app.install(*params))
            self.assertEqual(register.call_count, 2)

    def test_activation(self):
        with patch.object(desktop, "request") as probe, patch.object(desktop, "stop_previous") as stop, \
                patch.object(app.cli, "ready") as ready:
            for live in [("2.3.0", "new"), ("2.3.1", "newer")]:
                probe.return_value = live
                app.activate(8765, "key", "2.3.0", "new")
            stop.assert_not_called()
            ready.assert_not_called()
            from types import SimpleNamespace
            module = SimpleNamespace(SOURCE_DIGEST="new", APP_VERSION="2.3.0")
            for live in [("2.2.0", ""), ("2.3.0", ""), ("2.3.0", "old")]:
                probe.return_value = live
                with patch.dict(sys.modules, trace_server=module):
                    app.activate(8765, "key", "2.3.0", "new")
                stop.assert_called_once_with(8765, "key")
                ready.assert_called_once_with(8765, "key")
                stop.reset_mock()
                ready.reset_mock()
            probe.side_effect = http.client.RemoteDisconnected()
            with self.assertRaisesRegex(RuntimeError, "TRACE_TOKEN"):
                app.activate(8765, "中文", "2.3.0", "new")
            probe.side_effect = RuntimeError("unverified")
            with self.assertRaises(RuntimeError):
                app.activate(8765, "key", "2.3.0", "new")
            stop.assert_not_called()
            ready.assert_not_called()

    def test_registration_script(self):
        script = (ROOT/"windows/install-shortcut.ps1").read_text(encoding="utf-8-sig")
        with patch.dict(os.environ, SystemRoot="C:\\Windows"), \
                patch.object(sys, "_tt_bundle_files", {"windows/install-shortcut.ps1": script}, create=True), \
                patch.object(app.subprocess, "run") as run:
            run.return_value.returncode = 0
            location = Path("D:/资料 & O'Brien (1)")
            app.register(location)
            call = run.call_args
            command = base64.b64decode(call.args[0][-1]).decode("utf-16-le")
            self.assertNotIn(str(location), command)
            self.assertEqual(call.kwargs["env"]["TT_PACKAGE_ROOT"], str(location))
            self.assertIn("Token Trace.lnk", command)
            self.assertIn("Join-Path $PackageRoot 'TokenTrace.bat'", command)
            self.assertIn("::CurrentUser", command)
            self.assertIn("DoNotExpandEnvironmentNames", command)
            self.assertNotIn("::LocalMachine", command)
            self.assertLess(len(subprocess.list2cmdline(call.args[0])), 32767)


@unittest.skipUnless(os.name == "nt", "需要 Windows 原生 cmd、PowerShell 和 Shell COM")
class NativeShortcuts(unittest.TestCase):
    def test_native_links_and_command(self):
        # 真实 COM 和 cmd，快捷方式、PATH 存储只用临时目录，不接触用户的注册表或桌面。
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "中文 O'Brien (1)"
            root.mkdir()
            src = package(root/"TokenTrace.bat", "2.3.0")
            (root/"tt.cmd").write_bytes(app.ALIAS)
            (root/"TokenTrace.ico").write_bytes(Path(builder.ICON).read_bytes())
            script = (ROOT/"windows/install-shortcut.ps1").read_text(encoding="utf-8-sig")
            script = script.replace("[Environment]::GetFolderPath('Desktop')", "(Join-Path $PackageRoot 'Desktop')")
            script = script.replace("[Environment]::GetFolderPath('Programs')", "(Join-Path $PackageRoot 'Programs')")
            fake_key = r"""
    $key = New-Object PSObject
    $key | Add-Member ScriptMethod GetValue { Get-Content -LiteralPath $env:TEST_STORE -Raw }
    $key | Add-Member ScriptMethod GetValueKind { [Microsoft.Win32.RegistryValueKind]::ExpandString }
    $key | Add-Member ScriptMethod SetValue { Set-Content -LiteralPath $env:TEST_STORE -Value $args[1] -NoNewline -Encoding UTF8 }
    $key | Add-Member ScriptMethod Close {}
"""
            script = script.replace("$key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')",
                                    fake_key).replace("# 让 Explorer", "return # 让 Explorer")
            self.assertNotIn("::CurrentUser", script)
            self.assertNotIn("::GetFolderPath", script)
            store = root/"test-path.txt"
            store.write_text(r"%SystemRoot%\System32", encoding="ascii")
            with patch.dict(os.environ, TEST_STORE=str(store)), \
                    patch.object(sys, "_tt_bundle_files", {"windows/install-shortcut.ps1": script}, create=True):
                app.register(root)
                app.register(root)
            self.assertEqual(store.read_text(encoding="utf-8-sig"), r"%SystemRoot%\System32;" + str(root))
            for location in ("Desktop", "Programs"):
                link = root/location/"Token Trace.lnk"
                # 快捷方式会把 8.3 短路径展开为长路径；按文件身份比较，不比较原始字符串。
                # WScript.Shell 读不了含非 ANSI 字符的 .lnk 路径，改用 ShellLinkObject。
                check = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                         "$s = New-Object -ComObject Shell.Application; "
                         "$f = Split-Path -Parent $env:TEST_LINK; "
                         "$item = $s.NameSpace($f).ParseName((Split-Path -Leaf $env:TEST_LINK)); "
                         "$item.GetLink.Path")
                target = subprocess.check_output(["powershell.exe", "-NoProfile", "-Command", check],
                                                 env=dict(os.environ, TEST_LINK=str(link)),
                                                 text=True, encoding="utf-8").strip().lstrip("\ufeff")
                self.assertTrue(os.path.samefile(target, src), (target, src))
            result = subprocess.run(["cmd.exe", "/d", "/c", "tt --help"], cwd=folder,
                                    env=dict(os.environ, PATH=str(root)+";"+os.environ["PATH"],
                                             TRACE_PYTHON=sys.executable),
                                    stdout=subprocess.PIPE, timeout=30, check=True)
            self.assertIn(b"brief", result.stdout)


class PackagedServer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="tt-win-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.app = self.home/"中文 & O'Brien (1)"/"TokenTrace"
        self.old = package(self.home/"TokenTrace.bat", "2.2.0")
        self.new = package(self.home/"TokenTrace (1).bat", "2.3.0")
        self.registration = self.home/"registered.txt"
        ps = self.home/"System32/WindowsPowerShell/v1.0/powershell.exe"
        ps.parent.mkdir(parents=True)
        ps.write_text("#!" + sys.executable + "\n" +
                      "import sys, os, base64\n"
                      "assert sys.argv[-2] == '-EncodedCommand'\n"
                      "assert 'Token Trace.lnk' in base64.b64decode(sys.argv[-1]).decode('utf-16-le')\n"
                      "with open(os.environ['TEST_REGISTER'], 'a') as f:\n"
                      "    print(os.environ['TT_PACKAGE_ROOT'], file=f)\n")
        ps.chmod(0o700)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.token = "中文 & key"
        self.env = dict(os.environ, HOME=str(self.home), LOCALAPPDATA=str(self.app.parent),
                        TEST_REGISTER=str(self.registration),
                        TRACE_TOKEN=self.token, TRACE_PORT=str(self.port), TRACE_IDLE_TIMEOUT="40",
                        TRACE_NO_BROWSER="1", TRACE_NO_PARALLEL="1", TRACE_NO_WARM_BG="1",
                        TRACE_PERF_FILE=str(self.home/"perf"), TRACE_PRIVACY_FILE=str(self.home/"privacy"),
                        TRACE_MONITOR_URL=" ", TRACE_INDEX_CACHE="", XDG_CONFIG_HOME=str(self.home))
        if os.name != "nt":
            self.env["SystemRoot"] = str(self.home)
        else:
            self.env["TRACE_TEST_SKIP_REGISTER"] = "1"
        for name in ("CODEX_HOME", "DSH_HOME", "WORKBUDDY_HOME", "ZCODE_HOME", "AG_HOME", "OPENCODE_HOME"):
            self.env[name] = str(self.home/name)
        self.addCleanup(self.stop)

    def bat(self, path, *args, expected=0, **env):
        # 按构建产物中的实际 -c 字符串运行，模拟 cmd.exe 已完成的 argv 展开。
        data = path.read_bytes()
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        cmd = data.decode("ascii").split('-I -X utf8 -B -c "', 1)[1].split('" "%~f0"', 1)[0]
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c", cmd, str(path), *args],
                                cwd=self.home, env=dict(self.env, **env), timeout=25,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr if expected else result.stdout

    def stop(self):
        try:
            desktop.stop_previous(self.port, self.token)
        except ConnectionRefusedError:
            pass

    def live(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            path, headers = desktop._auth_req("/api/health", self.token)
            conn.request("GET", path, headers=headers)
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            data = json.loads(r.read())["data"]
            return data["pid"], data["version"]
        finally:
            conn.close()

    def test_update_and_query(self):
        self.app.mkdir(parents=True)
        (self.app/".shortcut-done").write_bytes(b"")
        (self.app/"launcher.py").write_bytes(b"legacy")
        self.bat(self.old)
        installed = self.app/"TokenTrace.bat"
        pid, ver = self.live()
        self.assertEqual(ver, "2.2.0")
        if os.name != "nt":
            self.assertEqual(self.registration.read_text().splitlines(), [str(self.app)])
        stamps = {p: p.stat().st_mtime_ns for p in self.app.iterdir()}
        self.bat(installed)
        self.bat(self.new, "start")
        self.bat(self.new, "q", "sessions", "--json", TRACE_TOKEN="wrong", expected=1)
        self.assertTrue(json.loads(self.bat(self.new, "q", "sessions", "--json"))["ok"])
        self.assertEqual(self.live(), (pid, ver))
        self.assertEqual(stamps, {p: p.stat().st_mtime_ns for p in self.app.iterdir()})
        self.bat(self.new)
        new_pid, new_ver = self.live()
        self.assertNotEqual(pid, new_pid)
        self.assertEqual(new_ver, "2.3.0")
        if os.name != "nt":
            self.assertEqual(self.registration.read_text().splitlines(), [str(self.app)] * 2)
        self.assertEqual(installed.read_bytes(), self.new.read_bytes())
        self.new.unlink()
        self.bat(installed, "q", "sessions", "--json")
        self.bat(installed)
        self.assertEqual(self.live(), (new_pid, new_ver))
        self.bat(self.old, expected=1)
        self.assertEqual(self.live(), (new_pid, new_ver))
        self.bat(installed, "shortcut")
        self.assertEqual(self.live(), (new_pid, new_ver))
        if os.name != "nt":
            self.assertEqual(len(self.registration.read_text().splitlines()), 3)

    def test_portable_query(self):
        self.assertTrue(json.loads(self.bat(self.new, "q", "sessions", "--json"))["ok"])
        self.assertFalse(self.registration.exists())
        self.assertFalse((self.app/"tt.cmd").exists())
        pid, ver = self.live()
        self.assertEqual(ver, "2.3.0")
        (self.home/"http.py").write_text("raise ImportError('local http.py')\n")
        self.assertEqual(json.loads(self.bat(self.new, "status"))["data"]["pid"], pid)
        self.bat(self.new, "status", TRACE_TOKEN="wrong", expected=1)
        self.bat(self.old, "q", "sessions", "--json")
        self.assertEqual(self.live(), (pid, ver))

    def test_invalid_port(self):
        for action in ("stop", "status"):
            for port in ("abc", "0", "-1", "65536"):
                error = self.bat(self.new, action, TRACE_PORT=port, expected=1)
                self.assertIn("TRACE_PORT", error)
                self.assertIn("65535", error)
        self.assertFalse(self.app.exists())


if __name__ == "__main__":
    unittest.main()
