"""Agent 路径回归。只在临时目录内生成五源样本，不访问用户数据。"""
import base64
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlencode
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def query(path, expected=200, **params):
    code, _, body = T.api_route(path, parse_qs(urlencode(params)))
    if code != expected:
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
                      OPENCODE_HOME=str(home/"opencode"),
                      XDG_CONFIG_HOME=str(home/"config"), TRACE_NO_PARALLEL="1", TRACE_NO_LIGHT_INDEX="1",
                      TRACE_PRIVACY_FILE=str(home/"privacy.json"), TRACE_PERF_FILE=str(home/"perf.json"),
                      TRACE_INDEX_CACHE="", TRACE_MONITOR_URL=" ", TRACE_TOKEN="")
    subprocess.run([sys.executable, "-X", "utf8", "-B", str(ROOT/"scripts/make_demo.py"), str(home)],
                   check=True, stdout=subprocess.DEVNULL)
    import trace_server as T
    T.PUBLIC_VIEW.set({"rules": T.STORE.current_privacy(), "display": {}})


class AgentTests(unittest.TestCase):
    def test_offline_demo(self):
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            env = dict(os.environ, TRACE_PORT="not-a-port", TRACE_INDEX_CACHE=str(dest/"never.sqlite"),
                       TRACE_PRIVACY_FILE=str(dest/"invalid.json"), PYTHONUTF8="1")
            (dest/"invalid.json").write_text("not json", encoding="ascii")

            def demo(*args, expected=0):
                result = subprocess.run([sys.executable, "-B", str(ROOT/"core/cli.py"), "demo", *args],
                                        env=env, cwd=folder, capture_output=True, encoding="utf-8", timeout=10)
                self.assertEqual(result.returncode, expected, result.stderr)
                return result.stdout

            doc = json.loads(demo("--json"))
            self.assertTrue(doc["meta"]["demo"])
            self.assertIn("tt demo --block 73", demo("--handoff"))
            self.assertEqual((doc["data"]["pre_compaction_user_idx"], doc["data"]["last_compaction"],
                              doc["data"]["post_compaction_user_idx"]), (53, 60, 61))
            self.assertIn("singleflight", demo("--block", "53"))
            self.assertIn("跑全量", demo("--block", "61"))
            self.assertIn("go test ./... -race -count=1", demo("--block", "62"))
            self.assertIn("order-service/internal/cache", demo("--block", "63"))
            sheet = json.loads(demo("--handoff", "--json"))
            self.assertTrue(sheet["meta"]["demo"])
            self.assertEqual(sheet["data"]["next"]["refs"], [72, 73])
            self.assertEqual(json.loads(demo("--handoff", "--lang", "en", "--json")), sheet)
            translated = demo("--handoff", "--lang", "en")
            for label in ("Fictional session", "CI run 18427", "lru.go", "before #53 · after #61",
                          "singleflight", "unit tests", "on-call team", "#79 → #80",
                          "inferred from output", "Needs verification", "tt demo --block 73"):
                self.assertIn(label, translated)
            replay = json.loads(demo("--relay", "--json"))
            self.assertEqual(replay, dict(ok=True, meta=dict(demo=True, offline=True), data=dict(
                workbuddy=dict(local_test=[62, 63], pending=sheet["data"]["next"]["refs"],
                               next_kind="ci_log"),
                boundary="ready",
                receipt_first=dict(during="timeout", status="confirmed", turn="receipt",
                                   following="user-update"),
                user_first=dict(status="stopped", reason="ack_unconfirmed", review="user-update"),
                before_send=dict(status="stopped", reason="ready_not_current", review="user-update"))))
            self.assertIn("tt demo --block 73", demo("--relay"))
            english_relay = demo("--relay", "--lang", "en")
            for label in ("fictional", "Do not send", "timeout → confirmed", "next_cursor", "stopped", "review_cursor"):
                self.assertIn(label, english_relay)
            for extra in (("--block", "0"), ("--handoff",), ("--svg", "never.svg")):
                demo("--relay", *extra, expected=2)
            demo("--handoff", "--block", "73", expected=2)
            demo("--handoff", "--svg", str(dest/"never.svg"), expected=2)
            self.assertEqual([(r["idx"], r["result_idx"], r["status"]) for r in doc["data"]["steps"]],
                             [(54, 55, "failed"), (57, 58, "unknown"), (62, 63, "ok"), (72, 73, "unknown")])
            self.assertTrue(doc["data"]["steps"][-1]["result_has_failure"])
            self.assertEqual(doc["data"]["last_compaction"], 60)
            english = demo("--lang", "en")
            self.assertIn("55,040", english)
            self.assertIn("tt demo --block 53", english)
            self.assertIn("tt demo --block 61", english)
            self.assertIn("TestBatchGetConcurrent", demo("--block", "55"))
            self.assertIn("kubectl", json.loads(demo("--block", "3", "--json"))["data"]["text"])
            demo("--block", "-1", expected=1)
            demo("--svg", "unused.svg", "--json", expected=2)
            for extra in (("--json",), ("--block", "0"), ("--handoff",), ("--relay",), ("--svg", "x.svg")):
                demo("--html", "never.html", *extra, expected=2)
            self.assertEqual(list(dest.iterdir()), [dest/"invalid.json"])
            demo("--html", "invalid.json", expected=1)
            page = dest/"case.html"
            demo("--html", page.name, "--lang", "en")
            self.assertIn("Local tests passed", page.read_text(encoding="utf-8"))
            demo("--html", page.name, expected=1)
            self.assertIn('lang="en"', page.read_text(encoding="utf-8"))
            for lang, name in (("zh", "demo-carry.svg"), ("en", "demo-carry.en.svg")):
                demo("--lang", lang, "--svg", name)
                self.assertEqual((dest/name).read_text(encoding="utf-8"),
                                 (ROOT/"docs"/"figure"/name).read_text(encoding="utf-8"))
            demo("--svg", "invalid.json", expected=1)
            self.assertEqual((dest/"invalid.json").read_text(), "not json")

    def test_readme_trace_matches_the_sample(self):
        from scripts.render_readme import diagram
        handoff_doc = (ROOT/"docs"/"guide"/"handoff-example.md").read_text(encoding="utf-8")
        for en, path in ((False, "demo-trace.svg"), (True, "demo-trace.en.svg")):
            svg = diagram(en)
            self.assertEqual(svg, (ROOT/"docs"/"figure"/path).read_text(encoding="utf-8"))
            self.assertIn("../figure/"+path, handoff_doc)
            content = " ".join(ET.fromstring(svg).itertext())
            for label in ("#54 → #55", "#57 → #58", "#62 → #63", "#72 → #73", "#79 → #80",
                          "go test ./...", "l.group.Do", "gh run view 18427", "TestBatchGetConcurrent"):
                self.assertIn(label, content)

    def test_skill_examples_use_supported_query_interfaces(self):
        """解析技能中的命令，不执行其内容，不向真实服务发请求。"""
        from core import cli

        skill = (ROOT / "skills/token-trace/SKILL.md").read_text(encoding="utf-8")
        parser = cli.parser()
        commands = set()
        for example in re.findall(r"`(tt [^`\n]+)`", skill):
            if example == "tt --help":
                continue
            with self.subTest(example=example):
                argv = shlex.split(example)[1:]
                args = parser.parse_args(["after:" + "a" * 32 if t == "CURSOR" else t for t in argv])
                commands.add(args.cmd)
                if args.cmd != "wait":
                    path, _ = cli.build_request(args)
                    self.assertTrue(path.startswith("/api/"))
        self.assertTrue({"handoff", "actions", "wait"} <= commands)

    def test_readme_commands_find_the_illustrated_records(self):
        """只把手册中的查询参数交给本地解析器和隔离 API，不启动 shell。"""
        from core import cli

        session = sid("workbuddy")
        workspace = T.STORE.by_id(session)["ws"]
        parser = cli.parser()
        for filename in ("docs/guide/handoff-example.md",):
            with self.subTest(filename=filename):
                md = (ROOT/filename).read_text(encoding="utf-8")
                results = {}
                for block in re.findall(r"```bash\n(.*?)\n```", md, re.S):
                    for line in block.splitlines():
                        if not line.startswith("tt "):
                            continue
                        tokens = shlex.split(line, comments=True)[1:]
                        args = parser.parse_args([session if t == "SID" else t for t in tokens])
                        if args.cmd not in ("handoff", "actions", "commands", "around", "timeline", "block"):
                            continue
                        with patch.object(os, "getcwd", return_value=workspace):
                            path, params = cli.build_request(args)
                        results[args.cmd] = get(path, **params)
                self.assertEqual(results["handoff"]["mode"], "candidates")
                self.assertTrue(any(r["idx"] == 57 and r["result_idx"] == 58 for r in results["actions"]))
                checks = {(r["idx"], r["result_idx"], r["status"]) for r in results["commands"]}
                self.assertTrue({(54, 55, "failed"), (62, 63, "ok")} <= checks)
                ctx_rows = results["timeline"] if "timeline" in results else results["around"]
                self.assertEqual([r["idx"] for r in ctx_rows], [62, 63])
                self.assertIn("FAIL: TestBatchGetConcurrent", results["block"]["text"])

    def test_demo_page_is_self_contained(self):
        from core import demo, demo_page

        with patch.object(T.STORE, "sessions", side_effect=AssertionError("unexpected index read")), \
                patch.object(T.STORE, "get", side_effect=AssertionError("unexpected history read")):
            for lang in ("en", "zh"):
                page = demo_page.render(lang == "en")
                filename = "demo-handoff.en.html" if lang == "en" else "demo-handoff.html"
                self.assertEqual(page, (ROOT/"docs"/"demo"/filename).read_text(encoding="utf-8"))
                self.assertIn("Fictional exercise" if lang == "en" else "虚构演示", page)
                self.assertNotRegex(page.lower(), r"<(?:script|link|iframe|form)\b|(?:src|href)=|url\(|javascript:")
                self.assertNotIn(demo.sample()["s"]["id"], page)
                self.assertNotIn(str(ROOT), page)
                self.assertEqual(page.count("<details>"), 10)
                self.assertIn("#79 → #80", page)
                self.assertIn("#76 → #77", page)
                self.assertIn("#75", page)
                choices = re.findall(r'<input [^>]*id="([^"]+)"', page)
                self.assertEqual(len(choices), 5)
                self.assertEqual(choices, re.findall(r'<label for="([^"]+)"', page))
                for key in choices:
                    self.assertIn("#"+key+":checked~."+key, page)
                for label in ("#62 → #63", "#72 → #73", "TestBatchGetConcurrent", "18427", "55,040",
                              "75.2%", "ready_not_current", "ack_unconfirmed", "timeout → confirmed"):
                    self.assertIn(label, page)
        fixture = demo.sample()
        fixture["ctx"][53]["t"] += " <script>test</script>"
        with patch.object(demo, "sample", return_value=fixture):
            page = demo_page.render()
            self.assertIn("&lt;script&gt;test&lt;/script&gt;", page)
            self.assertNotIn("<script>", page)

    def test_share_card(self):
        from core.share import carry_svg
        from server.views import _share_panel
        page = T.v_session({}, sid("workbuddy"))
        encoded = re.search('download="token-trace.svg" href="data:image/svg\\+xml;base64,([^"]+)"', page)
        self.assertIsNotNone(encoded)
        svg = base64.b64decode(encoded[1], validate=True).decode("utf-8")
        self.assertIn(svg, page)
        self.assertIn("75.2%", svg)
        self.assertNotIn("虚构样本", svg)
        self.assertIn("55,040", svg)
        self.assertNotIn(sid("workbuddy"), svg)
        self.assertNotIn("Bash", svg)
        for el in ET.fromstring(svg).iter():
            self.assertIn(el.tag.split("}")[-1], ("svg", "title", "g", "rect", "path", "text"))
            self.assertFalse(any(k.startswith("on") or "href" in k for k in el.attrib))
        # 多个工具同名与异名的结果中，找累计携带量最大的单块。分母只含同一工具。
        secret = "private-tool<&>"
        ctx = [{"k": "tool_result", "tool": t, "e": e, "t": secret}
               for t, e in [(secret, 10), (secret, 16), ("other", 19)]]
        calls = [{"pin": pin, "ctxN": n} for pin, n in [(1, 1), (0, 2), (1, 3)]]
        peak = T.G.peak_tool_result(ctx, calls)
        self.assertEqual((peak["idx"], peak["usage_carry_tokens"], peak["tool_usage_carry_tokens"]),
                         (0, 20, 36))
        self.assertNotIn(secret, _share_panel({"s": {"id": "public"}, "ctx": ctx, "calls": calls}))
        self.assertFalse(_share_panel({"ctx": ctx, "calls": [{"pin": 0, "ctxN": 3}]}))
        self.assertFalse(_share_panel({"ctx": [], "calls": []}))
        with self.assertRaises(ValueError):
            carry_svg("<script>", 1, 2)

    @unittest.skipUnless(os.name == "posix", "Linux 启动器")
    def test_cli(self):
        # 独立临时目录和空闲端口。只停止测试自己拉起的服务。
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        env = dict(os.environ, TRACE_PORT=port, TRACE_TOKEN="中文权限", TRACE_IDLE_TIMEOUT="45",
                   TRACE_NO_WARM_BG="1", TRACE_NO_BROWSER="1", TRACE_LOG=str(HOME/"service.log"))
        exe = [str(ROOT/"start.sh"), "q"]
        def run(*args, prefix=exe):
            return subprocess.run([*prefix, *args], env=env, cwd=HOME, timeout=35, check=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8").stdout
        try:
            records_doc = json.loads(run("sessions", "--json"))
            self.assertEqual(records_doc["meta"]["ts_unit"], "unix_s")
            records = records_doc["data"]
            self.assertGreaterEqual(len(records), 6)
            health = json.loads(run("sessions", "--no-start", "--json"))
            self.assertEqual(len(health["data"]), len(records))
            with socket.socket() as unused_sock:
                unused_sock.bind(("127.0.0.1", 0))
                unused_port = str(unused_sock.getsockname()[1])
            no_start_env = dict(env, TRACE_PORT=unused_port)
            ns_res = subprocess.run([*exe, "sessions", "--no-start"], env=no_start_env, cwd=HOME,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(ns_res.returncode, 1)
            self.assertIn("--no-start", ns_res.stderr)
            ns_root = subprocess.run([*exe, "--no-start", "sessions"], env=no_start_env, cwd=HOME,
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual(ns_root.returncode, 1)
            self.assertIn("--no-start", ns_root.stderr)
            from core import cli as _cli, desktop as _desktop
            import io as _io
            from contextlib import redirect_stderr as _redir_err
            err_buf = _io.StringIO()
            with patch.object(_desktop, "source_digest", return_value="local-new"), _redir_err(err_buf):
                _cli._check_stale_source(int(port), "server-old")
            self.assertIn("源码指纹", err_buf.getvalue())
            err_same = _io.StringIO()
            with patch.object(_desktop, "source_digest", return_value="same"), _redir_err(err_same):
                _cli._check_stale_source(int(port), "same")
            self.assertEqual(err_same.getvalue(), "")
            hl = _cli.fetch("/api/health", {}, int(port), "中文权限", no_start=True)["data"]
            self.assertIn("source_digest", hl)
            self.assertIsInstance(hl["child_count"], int)
            self.assertGreaterEqual(hl["child_count"], 0)
            self.assertTrue(hl["tree_pss_mb"] is None or isinstance(hl["tree_pss_mb"], (int, float)))
            # 自动启动且索引为空时，在 stderr 和 meta 中显式提示（响应走 _loopback_response）。
            calls = [0]

            class _EmptyResp:
                status = 200
                headers = {"server": "TokenTrace/2.3.1", "content-type": "application/json"}
                def read(self):
                    return b'{"ok":true,"data":[],"meta":{"total":0}}'
                def close(self):
                    pass

            def _empty_open(port, url, headers, timeout):
                calls[0] += 1
                if calls[0] == 1:
                    raise ConnectionRefusedError()
                return _EmptyResp()

            err_empty = _io.StringIO()
            with patch.object(_cli, "ready", return_value=True) as mock_ready, \
                    patch.object(_cli, "_loopback_response", _empty_open), \
                    _redir_err(err_empty):
                empty_doc = _cli.fetch("/api/sessions", {}, int(port), "")
            self.assertEqual(mock_ready.call_count, 1)
            self.assertTrue(empty_doc["meta"]["auto_started"])
            self.assertIn("索引为空", err_empty.getvalue())
            # 热态直接请求成功时不再预发 /health 探活（mock_ready 不被调用）
            with patch.object(_cli, "ready", side_effect=AssertionError("should not probe")) as mock_ready_warm, \
                    patch.object(_cli, "_loopback_response", _empty_open):
                warm_doc = _cli.fetch("/api/sessions", {}, int(port), "")
            self.assertEqual(mock_ready_warm.call_count, 0)
            self.assertNotIn("auto_started", warm_doc.get("meta", {}))
            self.assertFalse(json.loads(run("sessions", "--here", "--json"))["data"])
            s = sid("workbuddy")
            self.assertEqual(json.loads(run("handoff", "--here", "--json"))["data"]["mode"], "empty")
            self.assertIn("CI 运行 18427", run("handoff", s))
            for flags in ([], ["--lang", "en"]):
                full = json.loads(run("handoff", s, "--json", *flags))
                self.assertTrue(full["data"]["context"]["user_requests"])
                self.assertTrue(full["data"]["context"]["last_reply"]["text"])
                plain = json.loads(run("handoff", s, "--json", "--evidence-only", *flags))
                self.assertNotIn("last_reply", plain["data"]["context"])
                self.assertNotIn("user_requests", plain["data"]["context"])
            self.assertIn("每次未命中 token", run("compare", "--sid", s, "--days", "7"))
            periods = json.loads(run("compare", "--here", "--json"))
            self.assertIsNone(periods["data"]["delta"]["pin"])
            from scripts.test_mcp import exchange, handshake, message
            replies = exchange(["--sid", s], env, handshake() + [
                message("tools/call", 2, name="tt_handoff"),
                message("tools/call", 3, name="tt_priority")])
            sheet, priority_rows = (json.loads(r["result"]["content"][0]["text"])["data"] for r in replies[1:])
            self.assertEqual(sheet["next"]["refs"], [72, 73])
            self.assertEqual(priority_rows[0]["usage_carry_tokens"], 55040)
            self.assertNotIn("target", priority_rows[0])
            self.assertNotIn("tool", priority_rows[0])
            self.assertIn("singleflight", run("brief", s))
            slim = json.loads(run("brief", s, "--no-actions", "--no-background", "--kind", "assistant", "--per-turn", "--json"))
            self.assertEqual(slim["data"]["actions"], [])
            self.assertEqual(slim["data"]["background"], [])
            self.assertTrue(slim["data"]["dialogue"])
            self.assertTrue(all(r["kind"] == "assistant" for r in slim["data"]["dialogue"]))
            self.assertFalse(slim["meta"]["actions_included"])
            self.assertFalse(slim["meta"]["background_included"])
            self.assertTrue(slim["meta"]["per_turn"])
            self.assertIn("go test", run("around", s, "62"))
            self.assertIn("连接池", run("search", "连接池", "--src", "workbuddy"))
            grouped = json.loads(run("search", "singleflight", "--group", "--json"))
            self.assertTrue(grouped["data"])
            self.assertEqual(grouped["meta"]["per_session"], 2)
            # 摘要 #60 和后续请求 #61 也命中，默认单会话检索仍应能找到原始请求 #53。
            query = ("search", "singleflight", "--sid", s, "--kind", "user")
            matches = json.loads(run(*query, "--json"))
            self.assertEqual([r["idx"] for r in matches["data"]], [61, 60, 53])
            self.assertEqual(matches["meta"]["per_session"], 0)
            self.assertEqual(len(json.loads(run(*query, "--limit", "1", "--json"))["data"]), 1)
            self.assertEqual(len(json.loads(run(*query, "--per", "2", "--json"))["data"]), 2)
            self.assertIn("--per", run(*query, "--per", "2"))
            self.assertEqual(len(json.loads(run(*query, "--group", "--json"))["data"][0]["matches"]), 2)
            listed = json.loads(run("search", "--sid", s, "--kind", "user", "--after", "50", "--before", "65", "--json"))
            self.assertEqual(listed["meta"]["mode"], "list")
            self.assertTrue(listed["data"])
            self.assertTrue(all(r["btype"] == "user" and 50 <= r["idx"] <= 65 for r in listed["data"]))
            self.assertIn("go test", run("commands", "--failed"))
            self.assertIn("go test", run("commands", "--q", "go test"))
            self.assertNotIn("--file", run("commands", "--help"))
            bad = subprocess.run([*exe, "commands", "--file", "lru.go"], env=env, cwd=HOME,
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("--file", bad.stderr)
            self.assertIn("lru.go", run("actions", "--file", "lru.go"))
            page = json.loads(run("actions", "--limit", "1", "--json"))
            self.assertNotIn("token=", page["meta"]["next"])
            self.assertIn("lru.go", run("actions", "--operation", "write"))
            self.assertIn("large_result", run("waste", "--sid", s))
            priority = run("waste", "--sid", s, "--priority")
            self.assertIn("55,040 token·次", priority)
            self.assertIn("tt around " + s + " 3", priority)
            self.assertNotIn("kubectl", priority)
            self.assertEqual(json.loads(run("waste", "--priority", "--sid", s, "--json"))["meta"]["view"],
                             "priority")
            scan = ["waste", "--priority", "--max-sessions", "0", "--json"]
            measured = subprocess.run([*exe, *scan, "--progress"], env=env, cwd=HOME,
                                      timeout=35, check=True, capture_output=True, text=True)
            self.assertIn("Ctrl+C", measured.stderr)
            self.assertIn("已处理", measured.stderr)
            self.assertEqual(measured.stdout, run(*scan, "--no-progress"))
            self.assertNotIn("progress", json.loads(measured.stdout)["meta"].get("next", ""))
            invalid = subprocess.run([*exe, "commands", "--progress", "--max-sessions", "-1"],
                                     env=env, cwd=HOME, timeout=35, capture_output=True, text=True)
            self.assertEqual((invalid.returncode, invalid.stdout), (1, ""))
            self.assertIn("HTTP 400", invalid.stderr)
            self.assertIn("Bash", run("carry"))
            self.assertIn("合计", run("tree", s))
            self.assertIn("go test", run("block", s, "62"))
            batch_txt = run("block", s, "62", "57", "--decode")
            self.assertIn("=== #62 ", batch_txt)
            self.assertIn("=== #57 ", batch_txt)
            self.assertIn("file_path:", batch_txt)
            batch_doc = json.loads(run("block", s, "62,57,62", "--decode", "--json"))
            self.assertEqual([r["idx"] for r in batch_doc["data"]], [62, 57])
            self.assertEqual(batch_doc["meta"]["ts_unit"], "unix_ms")
            self.assertIsInstance(batch_doc["data"][1].get("decoded"), dict)
            self.assertIn("下一次", run("timeline", s, "--after-idx", "65"))
            from scripts import build_win_bat as bat
            import zlib
            modules = {path: (ROOT/path).read_text(encoding="utf-8") for path in bat.SOURCES}
            blob = base64.b64encode(zlib.compress(json.dumps(modules).encode())).decode()
            launcher = HOME/"launcher.py"
            launcher.write_text(bat.LOADER_HEAD+blob+"\n"+bat.LOADER_TAIL, encoding="ascii")
            prefix = [sys.executable, "-B", str(launcher), "q"]
            self.assertIn("singleflight", run("brief", s, prefix=prefix))
            self.assertEqual(json.loads(run("handoff", s, "--json", prefix=prefix))["data"]["sid"], s)
        finally:
            subprocess.run([str(ROOT/"start.sh"), "stop"], env=env, cwd=HOME,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)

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
            if n >= 600:
                log = next(r for r in data["actions"] if r["idx"] == 72)
                self.assertTrue(log["result_has_failure"])
                self.assertIn("FAIL", log["text"])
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
        slim = query(p + "/brief", actions=0, background=0, kind="assistant", budget_chars=4000)
        self.assertEqual((slim["data"]["actions"], slim["data"]["background"]), ([], []))
        self.assertTrue(slim["data"]["dialogue"])
        self.assertTrue(all(r["kind"] == "assistant" for r in slim["data"]["dialogue"]))
        self.assertFalse(slim["meta"]["actions_included"])
        self.assertFalse(slim["meta"]["background_included"])
        query(p + "/brief", actions="maybe", expected=400)
        query(p + "/brief", kind="tool_call", expected=400)
        # per_turn 每轮仅保留最后一条助手回复，避免中间进度播报挤占 --last 窗口。
        fake_ctx = [
            {"k": "user", "t": "q1", "n": 2, "ts": 1, "turn": 1},
            {"k": "assistant", "t": "prog1", "n": 5, "ts": 2, "turn": 1},
            {"k": "assistant", "t": "final1", "n": 6, "ts": 3, "turn": 1},
            {"k": "user", "t": "q2", "n": 2, "ts": 4, "turn": 2},
            {"k": "assistant", "t": "prog2", "n": 5, "ts": 5, "turn": 2},
            {"k": "assistant", "t": "final2", "n": 6, "ts": 6, "turn": 2},
        ]
        from server import history as _hist
        pt = _hist.brief(T, {"ctx": fake_ctx, "calls": [], "compacts": [],
                             "s": {"id": "pt", "src": "workbuddy", "title": "t", "ws": "/w"}},
                         {"last": ["2"], "kind": ["assistant"], "per_turn": ["1"],
                          "actions": ["0"], "background": ["0"]})
        self.assertEqual([r["text"] for r in pt["data"]["dialogue"]], ["final1", "final2"])
        self.assertTrue(pt["meta"]["per_turn"])

    def test_actions(self):
        sid_wb = sid("workbuddy")
        failed = get("/api/actions", sid=sid_wb, status="failed")
        self.assertEqual([(x["idx"], x["result_idx"], x["status_basis"]) for x in failed],
                         [(54, 55, "heuristic")])
        edit = get("/api/actions", file="internal/cache/lru.go", operation="write", sid=sid_wb)
        self.assertEqual([x["idx"] for x in edit], [57])
        self.assertIn("l.group.Do", get(edit[0]["result_url"])["text"])
        self.assertEqual(get("/api/actions", file="deploy/prod/values.yaml")[0]["tool"], "apply_patch")
        self.assertTrue(query("/api/actions", max_sessions=1)["meta"]["scope"]["partial"])
        self.assertEqual(get("/api/actions", src="antigravity")[0]["status_basis"], "none")
        with patch.object(T.STORE, "get", side_effect=AssertionError("unexpected full parse")):
            carry = get("/api/tools", sid=sid_wb, view="carry")
        self.assertGreater(carry[0]["uses"], carry[0]["usage_uses"])
        self.assertEqual(carry[0]["idx"], 3)
        stats = get("/api/s/"+sid_wb+"/diagnose")["costly_blocks"][0]
        self.assertEqual(stats["usage_uses"], 16)
        users = query("/api/s/"+sid_wb+"/blocks/3/users", limit=1)
        self.assertEqual((users["meta"]["uses"], users["meta"]["usage_uses"]), (33, 16))
        largest = get("/api/waste", sid=sid_wb)[0]
        self.assertEqual((largest["idx"], largest["uses"], largest["usage_uses"]), (3, 33, 16))

    def test_action_file_paths(self):
        # 会话来源决定路径规则，运行测试的操作系统不影响结果。
        folder = HOME/"codex/sessions/2026/12/26"
        folder.mkdir(parents=True, exist_ok=True)
        for name, ws, path in (("drive", r"C:\Repo", r"C:\Repo\src\ui\App.tsx"),
                               ("share", r"\\Server\Share\Repo", r"src\ui\App.tsx"),
                               ("posix", "/repo", "/repo/src/ui/App.tsx")):
            rows = [{"type": "session_meta", "payload": {"session_id": name, "cwd": ws}},
                    {"type": "response_item", "payload": {"type": "function_call", "name": "read_file",
                     "arguments": json.dumps({"path": path})}},
                    {"type": "token_usage_record", "payload": {"usage": {"input_tokens": 12}}}]
            (folder/("rollout-" + name + ".jsonl")).write_text("".join(json.dumps(r)+"\n" for r in rows))
            sid_path = "codex-" + name
            self.assertEqual(len(get("/api/actions", sid=sid_path, fresh=1)), 1)
            for file in ("App.tsx", "./src/ui/App.tsx", "ui/App.tsx", ws + "/src/ui/App.tsx"):
                self.assertTrue(get("/api/actions", sid=sid_path, file=file), (name, file))
            for file in ("app.tsx", "./APP.tsx", r"UI\App.tsx"):
                self.assertEqual(bool(get("/api/actions", sid=sid_path, file=file)),
                                 name != "posix", (name, file))
            for file in ("pp.tsx", "/ui/App.tsx", "D:/Repo/src/ui/App.tsx"):
                self.assertFalse(get("/api/actions", sid=sid_path, file=file), (name, file))

    def test_command_outcomes(self):
        from server.history import outcome

        def check(cmd, text, expected, code=None):
            result = {"t": text, "exit_code": code}
            self.assertEqual(outcome({"tool": "exec_command"}, result, cmd), expected, cmd)

        failed = "FAILED tests/test_demo.py\n1 failed"
        header = "Chunk ID: abc\nWall time: 0.2 seconds\nProcess exited with code 1\nOutput:\n"
        for cmd in ("pytest --log-cli-level=INFO", "pytest tests/logs/test_demo.py",
                    "pytest -q > logs/result.txt", "pytest -q | tail -20"):
            check(cmd, header + failed, ("failed", "exit_code", 1))
            check(cmd, failed, ("failed", "heuristic", None))
        check("pytest --log-file=test.log", "2 passed", ("ok", "heuristic", None))
        check("pytest", header + failed, ("ok", "exit_code", 0), code=0)
        for cmd in ("gh run view 123 --log-failed | tail -40", "cd repo && cat test.log",
                    "git log --grep=test", "rg test logs/ci.log", "kubectl logs test"):
            check(cmd, "Exit code: 1\n" + failed, ("unknown", "none", None))
            check(cmd, "Wall time: 1s\nOutput:\nExit code: 1\n" + failed, ("unknown", "none", None))
            check(cmd, header.replace("code 1", "code 0") + failed, ("ok", "exit_code", 0))

    def test_repeat(self):
        p = HOME/"projects/demo/repeat.jsonl"
        p.parent.mkdir(exist_ok=True)
        rows = []
        for i, name in enumerate(["Read", "Read", "Edit", "Read", "Read", "Bash", "Bash"]):
            if i == 4:
                rows.append({"type": "message", "role": "user", "content": [{"text": "summary"}],
                             "providerData": {"isCompacted": True}})
            rows.extend([{"type": "function_call", "name": name, "callId": str(i),
                          "arguments": '{"command":"go test"}' if name == "Bash" else '{"file_path":"foo.py"}'},
                         {"type": "function_call_result", "name": name, "callId": str(i),
                          "output": {"text": "same", "exit_code": int(name == "Bash")}}])
        p.write_text("".join(json.dumps(x) + "\n" for x in rows))
        r = get("/api/waste", sid="repeat", fresh=1)
        self.assertEqual([(x["idx"], x["reason"], x["after_compaction"]) for x in r],
                         [(3, "repeated_read", False), (14, "repeated_failure", False),
                          (10, "repeated_read", True)])
        self.assertEqual(get("/api/actions", sid="repeat", status="failed")[0]["status_basis"], "exit_code")

    def test_tree(self):
        folder = HOME/"codex/sessions/2026/12/26"
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            source = {"subagent": {"thread_spawn": {"parent_thread_id": "branch%d" % (i-1)}}} if i else "cli"
            rows = [{"type": "session_meta", "payload": {"session_id": "branch%d" % i, "source": source}},
                    {"type": "token_usage_record", "payload": {"usage": {"input_tokens": i+1}}}]
            (folder/("rollout-branch%d.jsonl" % i)).write_text("".join(json.dumps(x)+"\n" for x in rows))
        s = "codex-branch0"
        tree = query("/api/s/"+s+"/tree", fresh=1)
        self.assertEqual([r["depth"] for r in tree["data"]], [0,1,2])
        self.assertEqual(tree["meta"]["totals"]["pin"], 6)
        p = "/api/analytics/aggregate"
        self.assertEqual(query(p, by="src", sid=s)["meta"]["totals"]["pin"], 1)
        self.assertEqual(query(p, by="src", sid=s, include_children=1)["meta"]["totals"]["pin"], 6)
        query(p, by="src", include_children=1, expected=400)
        from core.privacy import PrivacyRules
        token = T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={"codex-branch1": True}), "display": {}})
        try:
            self.assertEqual(query("/api/s/"+s+"/tree")["meta"]["totals"]["pin"], 1)
            self.assertEqual(query(p, by="src", sid=s, include_children=1)["meta"]["totals"]["pin"], 1)
            for path in ("/api/actions", "/api/waste", "/api/tools"):
                query(path, sid="codex-branch1", view="carry", expected=404)
            for suffix in ("/brief", "/tree", "/timeline"):
                query("/api/s/codex-branch1"+suffix, expected=404)
        finally:
            T.PUBLIC_VIEW.reset(token)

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
        self.assertEqual(query(p + "/blocks/3", limit=50)["meta"]["ts_unit"], "unix_ms")
        batch = query(p + "/blocks", idxs="62,57,62", decode=1)
        self.assertEqual([r["idx"] for r in batch["data"]], [62, 57])
        self.assertEqual(batch["meta"]["ts_unit"], "unix_ms")
        self.assertIsInstance(batch["data"][1]["decoded"], dict)
        query(p + "/blocks", expected=400)
        query(p + "/blocks", idxs="62,bad", expected=400)
        query(p + "/blocks", idxs=",".join(str(i) for i in range(51)), expected=400)
        query(p + "/blocks", idxs="62,57", around_pos=0, expected=400)
        query(p + "/blocks", idxs="62,99999", expected=404)
        query(p + "/timeline", around=99999, expected=404)
        query(p + "/timeline", around=5, after_idx=2, expected=400)
        query(p + "/brief", budget_chars=-2, expected=400)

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
        with patch.object(T.STORE, "get", side_effect=AssertionError("unexpected warm parse")):
            self.assertEqual(get("/api/search", **args), result)
        self.assertEqual(get("/api/search", refresh=1, **args), result)
        grouped = get("/api/search", group="session", exclude_sid=s, **args)
        self.assertTrue(grouped and all(r["sid"] != s and r["matches"] for r in grouped))
        self.assertFalse(get("/api/search", q="checkout", ws=ws+"-other"))
        day = T.G.day_key(first["ts"])
        self.assertTrue(get("/api/find", time_by="event", **dict(args, **{"from": day, "to": day})))
        self.assertFalse(get("/api/find", time_by="event", to="1999-01-01", **args))
        query("/api/find", q="checkout", expected=400, **{"from": "invalid"})
        query("/api/search", q="checkout", expected=400, kind="bogus")
        listed = query("/api/search", sid=s, kind="user", after=50, before=65, sort="latest")
        self.assertEqual(listed["meta"]["mode"], "list")
        self.assertEqual(listed["meta"]["ts_unit"], "unix_ms")
        self.assertTrue(listed["data"] and all(r["btype"] == "user" and 50 <= r["idx"] <= 65 for r in listed["data"]))
        self.assertEqual([r["idx"] for r in listed["data"]], sorted((r["idx"] for r in listed["data"]), reverse=True))
        paged_list = query("/api/search", sid=s, after=0, before=10, offset=1, limit=2)
        self.assertEqual(len(paged_list["data"]), 2)
        self.assertEqual(paged_list["meta"]["offset"], 1)
        plain_list = query("/api/search", sid=s, limit=3)
        self.assertEqual((plain_list["meta"]["mode"], len(plain_list["data"])), ("list", 3))
        ranged_q = query("/api/search", q="singleflight", sid=s, after=55, before=65, sort="latest")
        self.assertTrue(ranged_q["data"] and all(55 <= r["idx"] <= 65 for r in ranged_q["data"]))
        query("/api/search", q="s", sid=s, kind="assistant", expected=400)
        query("/api/search", q="s", sid=s, expected=200)
        query("/api/search", kind="assistant", expected=400)
        query("/api/search", sid=s, after=65, before=50, expected=400)
        query("/api/search", q="singleflight", after=10, expected=400)
        query("/api/search", q="singleflight", sid=s, scope="outputs", after=10, expected=400)
        query("/api/search", sid=s, group="session", expected=400)
        p = "/api/s/" + s
        query(p + "/outputs/2", seg=99, expected=404)
        query(p + "/turns/999", expected=404)
        query(p + "/calls/1/context", state="invalid", strict=1, expected=400)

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

    def test_workspace_exclusion(self):
        from server.retrieval import selected
        base = [{"id": "a", "src": "codex", "ws": "/root/demo"},
                {"id": "b", "src": "workbuddy", "ws": "/root"}]
        q = {"ws_mode": ["here"], "ws": ["/root/demo/sub"]}
        self.assertEqual(selected(T, q, base), [base[0]])
        q["exclude_sid"] = ["a"]
        self.assertEqual(selected(T, q, base), [])

    def test_cached_privacy(self):
        from core.privacy import PrivacyRules
        s = sid("workbuddy")
        args = dict(q="singleflight", sort="latest", scope="blocks")
        self.assertTrue(any(row["sid"] == s for row in get("/api/search", **args)))
        token = T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={s: True}), "display": {}})
        try:
            self.assertFalse(any(row["sid"] == s for row in get("/api/search", **args)))
        finally:
            T.PUBLIC_VIEW.reset(token)

    def test_workspaces(self):
        from core.events import workspace_key, workspace_matches
        s = {"ws": "/tmp/%E4%B8%AD%E6%96%87%20test", "src": "antigravity"}
        self.assertTrue(workspace_matches(s, "/tmp/中文 test"))
        self.assertEqual(workspace_key("/C:/Foo/"), workspace_key("c:\\foo"))
        self.assertFalse(workspace_matches({"ws": "/tmp/foobar"}, "/tmp/foo", "tree"))
        self.assertFalse(workspace_matches({"ws": "/tmp/Foo"}, "/tmp/foo"))
        self.assertFalse(workspace_matches({"ws": "/tmp/Foo"}, r"tmp\Foo", "contains"))
        self.assertTrue(workspace_matches({"ws": r"\\Server\Share\Demo"}, r"share\demo", "contains"))

    def test_windows_workspace_views(self):
        # 使用各源真实的演示摘要，仅替换目录。保留独立快照，避免污染其他测试。
        native = r"D:\项目\Demo Repo"
        ag = "/d:/%E9%A1%B9%E7%9B%AE/Demo%20Repo"
        paths = {"workbuddy": native, "codex": "d:/项目/demo repo", "antigravity": ag,
                 "zcode": native, "dsh": native}
        stats = []
        for s in T.STORE.sessions().stats:
            src = s.get("src") or "workbuddy"
            if src in paths and s.get("calls"):
                stats.append(dict(deepcopy(s), ws=paths.pop(src)))
        self.assertFalse(set(paths) - {"dsh"})
        stats.sort(key=lambda s: s["ws"] != native)
        index = T.G.SessionIndex(stats, {}, True)
        ids = {s["id"] for s in index}
        store = T.Store(settings_path=HOME/"windows-privacy.json")
        with patch.object(T.G, "scan_all", return_value=index):
            store.sessions()
        with patch.object(T, "STORE", store):
            for path in (native, "d:/项目/demo repo", "/D:/项目/Demo Repo"):
                sessions = get("/api/sessions", ws=path)
                self.assertEqual({r["id"] for r in sessions}, ids)
                self.assertEqual({r["ws"] for r in sessions}, {native})
                self.assertFalse(any("_raw_ws" in r for r in sessions))
                page = T.v_index({"ws": [path]})
                self.assertEqual(page.count('class="workspace-group"'), 1)
                self.assertTrue(all('href="/s/%s"' % i in page for i in ids))
                self.assertIn('name="workspace" value="%s"' % ag, page)
                self.assertIn('name="workspace" value="%s"' % native, page)
            for part in ("项目/Demo", r"项目\demo"):
                rows = get("/api/sessions", ws=part, ws_mode="contains")
                self.assertEqual({r["id"] for r in rows}, ids)
                calls = get("/api/analytics/calls", ws=part, limit=500)
                self.assertEqual({c["sid"] for c in calls}, ids)
                groups = get("/api/analytics/aggregate", by="ws", ws=part)
                self.assertEqual([(g["ws"], g["calls"]) for g in groups], [(native, len(calls))])
            self.assertEqual(get("/api/stats")["workspaces"], 1)

        # 原始 AGY 工作区规则只隐藏自己的会话，同名 Windows 路径的其他来源仍可用。
        store.set_privacy("workspace", ag, True)
        self.assertEqual(store.privacy.workspaces, {ag})
        token = T.PUBLIC_VIEW.set({"rules": store.privacy, "display": {}})
        try:
            with patch.object(T, "STORE", store):
                self.assertFalse(get("/api/sessions", ws=native, src="antigravity"))
                self.assertEqual(len(get("/api/sessions", ws=native)), len(ids) - 1)
        finally:
            T.PUBLIC_VIEW.reset(token)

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
        self.assertNotIn("_parts", get(prefix)["session"])
        self.assertEqual(query(prefix + "/handoff")["meta"]["parts"], 2)

    def test_zcode_change(self):
        db_path = HOME/"zcode/cli/db/db.sqlite"
        # Connection 的上下文管理只结束事务。Windows 删除临时库前还要关闭文件句柄。
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("alter table part add column time_updated integer default 0")
        p = "/api/s/" + sid("zcode")
        term = "UpdatedTailExampleXYZ"
        self.assertEqual(get(p)["stats"]["blocks"], 10)
        for path in ("/api/search", "/api/find"):
            self.assertFalse(get(path, q=term))
        with closing(sqlite3.connect(db_path)) as db, db:
            rawsid, ts = db.execute("select id,time_created from session").fetchone()
            db.execute("insert into part(id,message_id,session_id,time_created,sequence,data) values(?,?,?,?,?,?)",
                       ("p-f3", "m-f2", rawsid, ts + 20000, 0, json.dumps({"type": "text", "text": term})))
        self.assertEqual(get(p + "/blocks/10", fresh=1)["text"], term)
        for path in ("/api/search", "/api/find"):
            self.assertTrue(get(path, q=term))
        updated = "ZcodeChangedInPlace"
        self.assertTrue(get("/api/search", q=term, sort="latest"))
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("update part set data=?, time_updated=1234 where id='p-f3'",
                       (json.dumps({"type": "text", "text": updated}),))
        self.assertEqual(get(p + "/blocks/10", fresh=1)["text"], updated)
        self.assertFalse(get("/api/search", q=term, sort="latest"))
        self.assertTrue(get("/api/find", q=updated, sort="latest"))

    def test_live(self):
        s = sid("workbuddy")
        before = get("/api/s/" + s)["stats"]["blocks"]
        with patch.object(T.G, "scan_all", side_effect=AssertionError("unnecessary scan")):
            get("/api/s/" + s, fresh=1)
        with open(T.STORE.by_id(s)["path"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "message", "role": "user",
                                "content": [{"text": "FreshTailExample"}]}) + "\n")
        self.assertEqual(get("/api/find", q="FreshTailExample", sid=s, refresh=1)[0]["idx"], before)


class CodexRunTests(unittest.TestCase):
    """合成回执只含虚构的编号和正文。用真实适配器走一次 API，其余直接测试配对边界。"""
    cell = "Script running with cell ID g1:8\nWall time 1.0 seconds\nOutput:\n"
    poll = "text(await tools.write_stdin({session_id:42,chars:'',yield_time_ms:100}))"
    native = "Chunk ID: abc\nWall time: 0.1 seconds\nProcess %s\nOutput:\n%s"

    @staticmethod
    def wrapped(*parts):
        header = "Script completed\nWall time 0.1 seconds\nOutput:\n"
        return json.dumps([dict(type="input_text", text=t) for t in (header, *parts)])

    @staticmethod
    def receipt(**fields):
        return json.dumps(dict(chunk_id="fff", wall_time_seconds=0.1, output="done", **fields))

    @staticmethod
    def records(*pairs, src="codex"):
        from core.events import link_tools
        from server.history import actions
        ctx = []
        for i, (name, args, result) in enumerate(pairs):
            for kind, text in (("tool_call", args), ("tool_result", result)):
                if text is not None:
                    t = text if isinstance(text, str) else json.dumps(text)
                    ctx.append(dict(k=kind, tool=name, cid=str(i), t=t, n=len(t), c="", src=src))
        link_tools(ctx)
        original = deepcopy(ctx)
        rows = list(actions({"id": "sample", "src": src}, ctx))
        if original != ctx:
            raise AssertionError("evidence changed source blocks")
        return rows

    def test_async_api(self):
        from core.cli import execution_label
        from core.privacy import PrivacyRules
        folder = HOME/"codex/sessions/2026/12/27"
        folder.mkdir(parents=True, exist_ok=True)
        rows = [("session_meta", {"session_id": "async-test"}),
                ("response_item", {"type": "message", "role": "user", "content": "检查这次修改"})]
        final = json.dumps(dict(chunk_id="abc", wall_time_seconds=0.2, exit_code=0,
                                output="."*800 + "\n共 123 项检查，失败 0 项\n" + "cleanup\n"*110))
        pairs = [
            ("exec", 'await run("check")', self.cell),
            ("exec", 'await run("unrelated")', self.cell.replace("g1:8", "g1:9")),
            ("wait", '{"cell_id":"g1:9"}', self.wrapped("unrelated")),
            ("wait", '{"cell_id":"g1:8"}', self.wrapped("...", '{"session":42}')),
            ("exec", self.poll, self.wrapped(final)),
            ("exec", 'view()', self.wrapped("last")),
            ("exec", 'view()', self.wrapped("last")),
            ("exec_command", '{"cmd":"pytest"}', self.native % ("running with session ID 50", "2 passed")),
            ("write_stdin", '{"session_id":50,"chars":""}', self.native % ("exited with code 1", "FAIL"))]
        # 比测试更晚的普通异步查询不能把验证记录挤掉。
        for k in range(6):
            pairs.extend([("exec_command", '{"cmd":"pwd"}', self.native % (
                "running with session ID %d" % (100+k), "")),
                ("write_stdin", json.dumps({"session_id": 100+k, "chars": ""}),
                 self.native % ("exited with code 0", "example"))])
        for i, (tool, args, result) in enumerate(pairs):
            rows.extend([("response_item", {"type": "custom_tool_call", "call_id": str(i),
                                            "name": tool, "input": args}),
                         ("response_item", {"type": "custom_tool_call_output", "call_id": str(i),
                                            "output": result})])
        rows.append(("token_usage_record", {"usage": {"input_tokens": 10}}))
        (folder/"rollout-async-test.jsonl").write_text("".join(
            json.dumps(dict(timestamp=1797800000000+i*1000, type=t, payload=p))+"\n"
            for i, (t, p) in enumerate(rows)), encoding="utf-8")
        s = "codex-async-test"
        p = "/api/s/" + s
        actions = get("/api/actions", sid=s, fresh=1, limit=50)
        self.assertEqual(len(actions), len(pairs))
        failed = get("/api/actions", sid=s, operation="shell", status="failed", snippet_chars=0)
        self.assertEqual([(a["command"], a["execution"]["final_idx"]) for a in failed], [("pytest", 18)])
        self.assertEqual(failed[0]["execution"]["final_snippet"], "")
        root = next(a for a in actions if a["idx"] == 1)
        self.assertEqual((root["result_idx"], root["status"], root["exit_code"]), (2, "unknown", None))
        run = root["execution"]
        self.assertEqual([(x["idx"], x["result_idx"], x.get("via")) for x in run["steps"]],
                         [(1, 2, None), (7, 8, "cell_id"), (9, 10, "session_hint")])
        self.assertTrue(all(x["link_basis"] == "id" for x in run["steps"]))
        self.assertEqual((run["state"], run["exit_code"], run["final_idx"]), ("exited", 0, 10))
        self.assertIn("123 项检查", run["final_snippet"])
        self.assertNotIn(".....", run["final_snippet"])
        self.assertIn("123", get(run["final_url"])["text"])
        self.assertIn("cell ID", get(root["result_url"])["text"])
        self.assertIn(1, [a["idx"] for a in get("/api/actions", sid=s, q="123 项检查")])
        for n in (100, 900, 4000):
            doc = query(p + "/brief", budget_chars=n)
            chars = sum(len(a["text"]) for group in ("dialogue", "actions", "background")
                        for a in doc["data"][group])
            self.assertEqual(doc["meta"]["used_chars"], chars)
            self.assertLessEqual(doc["meta"]["used_chars"], n)
            a = next(x for x in doc["data"]["actions"] if x["idx"] == 1)
            self.assertTrue(next(x for x in doc["data"]["actions"] if x["idx"] == 15)["result_has_failure"])
            self.assertNotIn("final_snippet", a["execution"])
            self.assertIn("#7 → #8 → #9 → #10", execution_label(a))
            if n >= 900:
                self.assertIn("123 项检查", a["text"])
                self.assertNotIn(".....", a["text"])
        token = T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={s: True}), "display": {}})
        try:
            query("/api/actions", sid=s, expected=404)
            query(p + "/brief", expected=404)
            query(run["final_url"], expected=404)
            self.assertFalse(get("/api/actions", q="123 项检查"))
        finally:
            T.PUBLIC_VIEW.reset(token)

    def test_native_parallel(self):
        def launch(n):
            return "exec_command", {"cmd": "pytest"}, self.native % ("running with session ID %d" % n, "3 passed")

        def poll(n, result):
            return "write_stdin", {"session_id": n, "chars": ""}, result

        rows = self.records(launch(4), launch(5), poll(4, launch(4)[2]),
                            poll(5, self.native % ("exited with code 1", "FAIL")),
                            poll(4, self.native % ("exited with code 0", "test.log: FAIL")))
        self.assertEqual([(a["status"], a["exit_code"], a["execution"]["final_idx"]) for a in rows[:2]],
                         [("ok", 0, 9), ("failed", 1, 7)])
        self.assertEqual([s["idx"] for s in rows[0]["execution"]["steps"]], [0, 4, 8])
        self.assertEqual(rows[0]["status_basis"], "exit_code")
        pending = self.records(launch(4))[0]
        self.assertEqual((pending["status"], pending["execution"]["state"]), ("unknown", "pending"))
        self.assertNotIn("execution", self.records(poll(4, rows[0]["command"]))[0])
        self.assertNotIn("execution", self.records(launch(4), src="workbuddy")[0])
        reused = self.records(launch(4), poll(4, self.native % ("exited with code 0", "")),
                              launch(4), poll(4, self.native % ("exited with code 1", "")))
        self.assertEqual([reused[i]["status"] for i in (0, 2)], ["ok", "failed"])
        mismatch = self.records(launch(4), poll(4, launch(5)[2]))
        self.assertEqual(mismatch[0]["execution"]["state"], "ambiguous")

    def test_overlapping_polls(self):
        from server.codex_runs import executions
        ctx = [
            dict(k="tool_call", tool="exec_command", t="{}", result_idx=1),
            dict(k="tool_result", t=self.native % ("running with session ID 42", "")),
            dict(k="tool_call", tool="write_stdin", t='{"session_id":42,"chars":""}', result_idx=5),
            dict(k="tool_call", tool="write_stdin", t='{"session_id":42,"chars":""}', result_idx=4),
            dict(k="tool_result", t=self.native % ("exited with code 1", "FAIL")),
            dict(k="tool_result", t=self.native % ("exited with code 0", "PASS"))]
        run, final = executions(ctx)[0]
        self.assertEqual((run["state"], run["exit_code"], run["final_idx"], final),
                         ("ambiguous", None, None, None))

    def test_missing_conflicting_and_untrusted(self):
        start = ("exec", "run()", self.cell)
        wait = ("wait", {"cell_id": "g1:8"}, self.wrapped('{"session":42}'))
        end = ("exec", self.poll, self.wrapped(self.receipt(exit_code=0)))
        for pairs in ((start, start, wait, end), (start, wait, ("exec", "other()", wait[2]), end)):
            rows = self.records(*pairs)
            self.assertEqual(rows[0]["execution"]["state"], "ambiguous")
            self.assertFalse(any(r.get("execution", {}).get("exit_code") is not None for r in rows))
        for fake in (None, "exit_code: 0", self.wrapped('{"exit_code":0}'), self.wrapped('{"exit":0}'),
                     self.wrapped(self.receipt(exit_code=True)), self.wrapped(self.receipt(exit_code="0")),
                     self.wrapped(self.receipt(exit_code=0), "more"),
                     self.wrapped(self.receipt(exit_code=0)[:-1]+',"exit_code":1}'),
                     self.wrapped('{"exit_code":0,"output":"ok"}'), "["*2000, "["*300000):
            run = self.records(start, wait, ("exec", self.poll, fake))[0]["execution"]
            self.assertEqual((run["state"], run["exit_code"]), ("unknown", None))
        for script in ("// "+self.poll, self.poll+"; other()", self.poll.replace("42", "43"),
                       self.poll.replace("''", "'yes'"), self.poll.replace("42", "x")):
            run = self.records(start, wait, ("exec", script, end[2]))[0]["execution"]
            self.assertEqual((run["state"], run["exit_code"]), ("pending", None))
        done = self.records(start, ("wait", wait[1], end[2]))[0]["execution"]
        self.assertEqual((done["state"], done["exit_code"]), ("unknown", None))

    def test_repeated_wait(self):
        args = {"cell_id": "g1:8"}
        rows = self.records(("exec", "run()", self.cell), ("wait", args, self.cell),
                            ("wait", args, self.wrapped(self.receipt(session_id=42))),
                            ("exec", self.poll, self.wrapped(self.receipt(session_id=42))),
                            ("exec", self.poll, self.wrapped(self.receipt(exit_code=2))))
        run = rows[0]["execution"]
        self.assertEqual((run["exit_code"], run["final_idx"]), (2, 9))
        self.assertEqual([s.get("via") for s in run["steps"]],
                         [None, "cell_id", "cell_id", "session_id", "session_id"])

    @staticmethod
    def _img_fixtures():
        import random
        import struct
        import zlib

        rng = random.Random(20261231)

        def png_b64(w, h):
            sig = b"\x89PNG\r\n\x1a\n"

            def ck(t, d):
                return (struct.pack(">I", len(d)) + t + d
                        + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))

            ihdr = struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00"
            return base64.b64encode(sig + ck(b"IHDR", ihdr)
                                    + ck(b"IDAT", rng.getrandbits(150000 * 8).to_bytes(150000, "little"))
                                    + ck(b"IEND", b"")).decode("ascii")

        def data_url(w, h):
            return "data:image/png;base64," + png_b64(w, h)

        urls = [data_url(1024, 800), data_url(640, 480), data_url(800, 600), data_url(1200, 900)]
        frag = urls[0].split(",", 1)[1][8000:8024]
        return urls, frag

    def test_codex_image_strip_units(self):
        from core.bloom import bloom_from_raw_bytes, may_contain, query_checks
        from core.text import strip_image_payloads

        urls, frag = self._img_fixtures()
        u0 = urls[0]
        field = ('{"type":"input_image","image_url":"' + u0 + '","detail":"original"}').encode()
        raw = b'{"type":"response_item","payload":{"type":"custom_tool_call_output","output":[' + field + b"]}}"
        stripped = strip_image_payloads(raw)
        self.assertIsNot(stripped, raw)
        self.assertNotIn(frag.encode(), stripped)
        self.assertNotIn(b'"image_url"', stripped)
        self.assertIn(b'"_tt_img"', stripped)
        self.assertIn(b"png 1024x800", stripped)
        self.assertIn(b"KB", stripped)
        obj = json.loads(stripped)
        self.assertEqual(obj["payload"]["output"][0]["_tt_img"].split()[0], "png")

        plain = b'{"output":"normal log mentioning base64, and a short b64 aGVsbG8= only"}'
        self.assertIs(strip_image_payloads(plain), plain)

        # 日志文本内嵌 data:image 长 base64：保留前缀、削掉连续编码主体，外层 JSON 仍合法。
        log_txt = "prefix data:image/png;base64," + ("A1b2C3d4" * 80) + " suffix-end"
        log_row = json.dumps({"output": [{"type": "input_text", "text": log_txt}]}, ensure_ascii=False).encode()
        log_clean = strip_image_payloads(log_row)
        self.assertNotIn(b"A1b2C3d4A1b2C3d4", log_clean)
        self.assertIn(b"suffix-end", log_clean)
        self.assertIn("data:image/png;base64,", json.loads(log_clean)["output"][0]["text"])

        # Anthropic source base64：只清空 data 值，其余字段不动。
        ant = json.dumps({"content": [{"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": u0.split(",", 1)[1]}}]}).encode()
        ant_clean = strip_image_payloads(ant)
        self.assertNotIn(frag.encode(), ant_clean)
        self.assertEqual(json.loads(ant_clean)["content"][0]["source"]["media_type"], "image/png")

        # scope='all' 原始字节 Bloom：不因图片 base64 饱和，也不丢倒排 grams，文本词仍可预筛。
        raw_blob = (b"\n".join([raw, ant, json.dumps({"text": "needleword_zqxwv_visible"}).encode()]) * 12)
        bf, grams = bloom_from_raw_bytes(raw_blob, keep_grams=True)
        self.assertIsNotNone(grams)
        self.assertNotEqual(bf, b"\xff" * 16384)
        self.assertTrue(may_contain(bf, query_checks("needleword_zqxwv_visible")))

    def test_codex_image_payloads_in_rollout(self):
        from core.bloom import BloomBuilder
        import gen_trace as G
        from sources import codex

        urls, frag = self._img_fixtures()

        def t_item(s):
            return {"type": "input_text", "text": s}

        def i_item(u):
            return {"type": "input_image", "image_url": u, "detail": "original"}

        hdr = "Script completed\nWall time 0.2 seconds\nOutput:\n"
        final = json.dumps({"chunk_id": "abc", "wall_time_seconds": 0.2, "exit_code": 0,
                            "output": "image-payload-run-ok 共 5 项检查，失败 0 项"})
        pairs = [
            ("exec", 'await run("check")', self.cell),
            ("wait", json.dumps({"cell_id": "g1:8"}),
             [t_item(hdr), t_item("..."), t_item('{"session":42}'), i_item(urls[2])]),
            ("exec", self.poll, [t_item(hdr), t_item(final), i_item(urls[3]), i_item(urls[0])]),
            ("other_tool", "plain()", [t_item("pure plain alpha"), t_item("pure plain beta")]),
        ]
        rows = [
            {"timestamp": "2026-12-31T10:00:00Z", "type": "session_meta",
             "payload": {"session_id": "img-payload-test", "id": "img-payload-test", "cwd": "/work/imgtest"}},
            {"timestamp": "2026-12-31T10:00:00.5Z", "type": "turn_context", "payload": {"model": "gpt-img-test"}},
            {"timestamp": "2026-12-31T10:00:01Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [t_item("用户附图说明甲乙丙"), i_item(urls[0])]}},
            {"timestamp": "2026-12-31T10:00:02Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": [i_item(urls[1])]}},
        ]
        for i, (tool, args, result) in enumerate(pairs):
            rows.append({"timestamp": "2026-12-31T10:00:0%dZ" % (3 + i), "type": "response_item",
                         "payload": {"type": "custom_tool_call", "call_id": "ic%d" % i, "name": tool, "input": args}})
            rows.append({"timestamp": "2026-12-31T10:00:1%dZ" % i, "type": "response_item",
                         "payload": {"type": "custom_tool_call_output", "call_id": "ic%d" % i, "output": result}})
        rows.append({"timestamp": "2026-12-31T10:00:20Z", "type": "token_usage_record",
                     "payload": {"turn_id": "t1", "usage": {"input_tokens": 3210, "cached_input_tokens": 1200,
                                                           "output_tokens": 45, "total_tokens": 3255}}})

        folder = HOME/"codex/sessions/2026/12/31"
        folder.mkdir(parents=True, exist_ok=True)
        raw_bytes = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows).encode("utf-8")
        self.assertGreater(len(raw_bytes), 600000)
        path = folder/"rollout-img-payload-test.jsonl"
        path.write_bytes(raw_bytes)

        # 探针验证：图片 base64 在进入 JSON 解码器之前已被剥离（不以 str 形式驻留进程内存）。
        decoded_inputs_with_frag = []
        orig_jdec = codex._JDEC
        orig_loads = json.loads

        def spy_jdec(s, *a, **kw):
            if frag in s:
                decoded_inputs_with_frag.append("str")
            return orig_jdec(s, *a, **kw)

        def spy_loads(s, *a, **kw):
            b = s.encode("utf-8") if isinstance(s, str) else s
            if isinstance(b, bytes) and frag.encode() in b:
                decoded_inputs_with_frag.append("loads")
            return orig_loads(s, *a, **kw)

        with patch.object(codex, "_JDEC", spy_jdec), patch("json.loads", spy_loads):
            full = codex.parse(str(path), keep_ctx=True, tokens=True, lean=False)
            list(codex.candidate_blocks(str(path), [b"png"], True))
        self.assertEqual(decoded_inputs_with_frag, [])
        lean = codex.parse(str(path), keep_ctx=True, tokens=True, lean=True)
        ctx, lctx = full["ctx"], lean["ctx"]
        self.assertEqual([(b["k"], b["n"], b["e"]) for b in ctx], [(b["k"], b["n"], b["e"]) for b in lctx])

        t_results = [b["t"] for b in ctx if b["k"] == "tool_result"]
        self.assertTrue(all(frag not in t and '"image_url"' not in t for t in t_results))
        img_tr = [b for b in ctx if b["k"] == "tool_result" and '"input_image"' in b["t"]]
        self.assertEqual(len(img_tr), 2)
        self.assertLess(sum(len(b["t"]) for b in img_tr), 20000)
        self.assertTrue(all("_tt_img" in b["t"] and "KB" in b["t"] for b in img_tr))

        # 纯 input_text 列表保持原有 json.dumps 形态，文本段边界不变。
        pure_tr = [b for b in ctx if b["k"] == "tool_result" and "pure plain alpha" in b["t"]]
        self.assertEqual(len(pure_tr), 1)
        self.assertEqual([x["text"] for x in json.loads(pure_tr[0]["t"])], ["pure plain alpha", "pure plain beta"])

        # 用户附图保留占位语义，不再静默丢弃或产生空块。
        u_blocks = [b["t"] for b in ctx if b["k"] == "user" and not b["t"].startswith("<")]
        self.assertTrue(any("用户附图说明甲乙丙" in t and "[图片 " in t for t in u_blocks))
        self.assertTrue(any(t.startswith("[图片 ") for t in u_blocks))

        # 扫描缓存通道（keep_ctx=False）的标题/摘要也不含 base64。
        summary_r = codex.parse(str(path), keep_ctx=False)
        self.assertNotIn(frag, summary_r["title"])
        self.assertNotIn("base64", summary_r["title"])

        # candidate_blocks 在列式块表与流式两条路径下：块号与 len(txt) 与 rows.n 严格对齐，结果与真值一致。
        rb = G.BlockRows([b["k"] for b in lctx], [b["l"] for b in lctx], [b.get("c") or "" for b in lctx],
                         [""] * len(lctx), [max(0, b["n"]) for b in lctx],
                         [b["e"] for b in lctx], [b["ts"] for b in lctx])
        for term in (frag, "_tt_img", "1024x800", "pure plain alpha"):
            needles = [term.encode().lower()]
            for table in (rb, None):
                cands = list(codex.candidate_blocks(str(path), needles, True, rows=table, need_ts=False))
                exact = {i for i, b in cands if term.lower() in b["t"].lower()}
                gt = {i for i, b in enumerate(ctx) if term.lower() in b["t"].lower()}
                self.assertEqual(exact, gt, (term, table is not None))

        def hit_fn(txt, term, cap):
            hay, nd, pos, start = txt.lower(), term.lower(), [], 0
            while True:
                i = hay.find(nd, start)
                if i < 0:
                    break
                pos.append(i)
                if cap and len(pos) >= cap:
                    return pos, True
                start = i + len(nd)
            return pos, False

        _, early = codex.search_blocks_early(str(path), frag, [frag.encode()], True, 10, hit_fn)
        self.assertEqual(early, [])
        self.assertEqual(codex.find_blocks_fast(str(path), frag, [frag.encode()], True, 50, 5, 12000, "",
                                               full["sid"], "", hit_fn), [])
        _, found_canary = codex.search_blocks_early(str(path), "image-payload-run-ok",
                                                     [b"image-payload-run-ok"], True, 10, hit_fn)
        self.assertTrue(found_canary)
        self.assertTrue(all(frag not in r[4] for r in found_canary))

        # 非 mmap 流式分支同样先剥后解。
        with patch("mmap.mmap", side_effect=OSError("forced stream")):
            streamed = codex.parse(str(path), keep_ctx=True, tokens=True, lean=False)
        self.assertEqual([b["n"] for b in streamed["ctx"]], [b["n"] for b in ctx])
        self.assertTrue(all(frag not in (b.get("t") or "") for b in streamed["ctx"]))

        # API 级：统计、搜索、块详情与异步执行证据链。
        sid_s = "codex-img-payload-test"
        stats = get("/api/s/" + sid_s, fresh=1)["stats"]
        self.assertEqual(stats["pin"], 3210)
        self.assertLess(stats["chars"], 100000)
        self.assertLess(stats["compose"]["tool_result"], 20000)
        self.assertEqual(get("/api/search", q=frag, sid=sid_s, fresh=1), [])
        self.assertEqual(get("/api/find", q=frag, sid=sid_s, refresh=1), [])
        hits = get("/api/search", q="image-payload-run-ok", sid=sid_s, fresh=1)
        self.assertTrue(hits)
        self.assertNotIn(frag, json.dumps(hits, ensure_ascii=False))

        acts = get("/api/actions", sid=sid_s, fresh=1, limit=50)
        root = next(a for a in acts if a["idx"] == 2 and a["tool"] == "exec")
        self.assertEqual((root["execution"]["state"], root["execution"]["exit_code"]),
                         ("exited", 0))
        fin_idx = root["execution"]["final_idx"]
        fin_block = get("/api/s/%s/blocks/%d" % (sid_s, fin_idx), limit=10000)
        self.assertNotIn(frag, fin_block["text"])
        self.assertIn("_tt_img", fin_block["text"])

        # deep 路径 BloomBuilder(keep_grams=True) 不再被 base64 打满或退出倒排。
        bb = BloomBuilder(keep_grams=True)
        codex.parse(str(path), keep_ctx=True, tokens=True, lean=True, bloom=bb)
        self.assertIsNotNone(bb.grams_u32())
        self.assertNotEqual(bb.finish(), b"\xff" * 16384)

    def test_codex_block_images_api(self):
        import io
        import struct
        from contextlib import redirect_stdout
        from core import cli
        from core.privacy import PrivacyRules
        from sources import codex as cx

        png1 = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
        png_url = "data:image/png;base64," + base64.b64encode(png1).decode("ascii")
        gif_b = b"GIF89a" + struct.pack("<HH", 320, 240) + b"\x00" * 16
        gif_url = "data:image/gif;base64," + base64.b64encode(gif_b).decode("ascii")
        jpeg_b = b"\xff\xd8\xff\xc0" + struct.pack(">HBHH", 11, 8, 120, 160) + b"\x01\x01\x11\x00\xff\xd9"
        bad_url = "data:image/png;base64," + base64.b64encode(b"plain-text-not-image").decode("ascii")
        ext_url = "https://example.com/pic.png"

        def t_item(s):
            return {"type": "input_text", "text": s}

        def i_item(u, detail="original"):
            return {"type": "input_image", "image_url": u, "detail": detail}

        payloads = [
            {"type": "message", "role": "user", "content": [t_item("看看这张图"), i_item(png_url)]},
            {"type": "message", "role": "user", "content": [i_item(ext_url)]},
            {"type": "custom_tool_call", "call_id": "ci0", "name": "exec", "input": "run()"},
            {"type": "custom_tool_call_output", "call_id": "ci0",
             "output": [t_item("captured"), i_item(png_url), i_item(gif_url, "high")]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
            {"type": "function_call_output", "call_id": "f1", "name": "view_image",
             "output": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.b64encode(jpeg_b).decode("ascii")}}]},
            {"type": "custom_tool_call_output", "call_id": "ci1", "output": [t_item("bad"), i_item(bad_url)]},
        ]
        rows = [
            {"timestamp": "2026-12-31T12:00:00Z", "type": "session_meta",
             "payload": {"session_id": "img-api-test", "id": "img-api-test", "cwd": "/work/imgapi"}},
            {"timestamp": "2026-12-31T12:00:00.5Z", "type": "turn_context", "payload": {"model": "gpt-img-api"}},
        ]
        for i, pl in enumerate(payloads):
            rows.append({"timestamp": "2026-12-31T12:00:0%dZ" % (i + 1), "type": "response_item", "payload": pl})
        folder = HOME/"codex/sessions/2026/12/31"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder/"rollout-img-api-test.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows),
                        encoding="utf-8")

        parsed = cx.parse(str(path), keep_ctx=True, tokens=False)
        self.assertEqual([b["k"] for b in parsed["ctx"]],
                         ["user", "user", "tool_call", "tool_result", "assistant", "tool_result", "tool_result"])
        sid_s = "codex-img-api-test"
        query("/api/s/" + sid_s, fresh=1)

        def route(path_, **params):
            res = T.api_route(path_, parse_qs(urlencode(params)))
            return res if len(res) == 4 else res + ((),)

        # 0: 用户消息里的 base64 PNG，元信息与 /blocks 占位一致
        doc = query("/api/s/%s/blocks/0/images" % sid_s)
        data = doc["data"]
        self.assertEqual((data["idx"], data["kind"], data["label"], data["count"], data["truncated"]),
                         (0, "user", "用户输入", 1, False))
        self.assertEqual((doc["meta"]["sid"], doc["meta"]["part"], doc["meta"]["ts_unit"]),
                         (sid_s, "main", "unix_ms"))
        im0 = data["images"][0]
        self.assertEqual(im0, {
            "i": 0, "kind": "base64", "type": "input_image", "detail": "original",
            "bytes": len(png1), "sha256": __import__("hashlib").sha256(png1).hexdigest(),
            "mime": "image/png", "format": "png", "meta": "png 1x1 1KB",
            "downloadable": True, "width": 1, "height": 1,
            "url": "/api/s/%s/blocks/0/images?raw=1&i=0" % sid_s,
        })
        self.assertIn("[图片 %s]" % im0["meta"], get("/api/s/%s/blocks/0" % sid_s)["text"])
        code, ctype, body, headers = route("/api/s/%s/blocks/0/images" % sid_s, raw=1, i=0)
        self.assertEqual((code, ctype, body), (200, "image/png", png1))
        hdrs = dict(headers)
        self.assertEqual(hdrs["X-Image-Sha256"], im0["sha256"])
        self.assertIn('filename="codex-img-api-test-b0-i0.png"', hdrs["Content-Disposition"])

        # 1: 外链 URL 图只给链接，不代下
        urlimg = query("/api/s/%s/blocks/1/images" % sid_s)["data"]["images"][0]
        self.assertEqual((urlimg["kind"], urlimg["url"], urlimg["downloadable"], urlimg["type"]),
                         ("url", ext_url, False, "input_image"))
        code, ctype, body, *_ = route("/api/s/%s/blocks/1/images" % sid_s, raw=1, i=0)
        self.assertEqual(code, 400)
        self.assertIn("external URL", json.loads(body)["error"])

        # 2: 工具调用块无图；3: 工具返回 2 张图（PNG + GIF）
        self.assertEqual(query("/api/s/%s/blocks/2/images" % sid_s)["data"]["count"], 0)
        d3 = query("/api/s/%s/blocks/3/images" % sid_s)["data"]
        self.assertEqual([(im["i"], im["format"], im["width"], im["height"], im["detail"], im["meta"])
                          for im in d3["images"]],
                         [(0, "png", 1, 1, "original", "png 1x1 1KB"),
                          (1, "gif", 320, 240, "high", "gif 320x240 1KB")])
        self.assertEqual(d3["label"], get("/api/s/%s/blocks/3" % sid_s)["label"])
        code, ctype, body, headers = route("/api/s/%s/blocks/3/images" % sid_s, raw=1, i=1)
        self.assertEqual((code, ctype, body), (200, "image/gif", gif_b))
        self.assertEqual(dict(headers)["X-Image-Sha256"], d3["images"][1]["sha256"])

        # 4: 纯文本助手块无图；5: Anthropic source base64 图片
        self.assertEqual(query("/api/s/%s/blocks/4/images" % sid_s)["data"]["count"], 0)
        d5 = query("/api/s/%s/blocks/5/images" % sid_s)["data"]
        self.assertEqual((d5["count"], d5["images"][0]["format"], d5["images"][0]["mime"],
                          d5["images"][0]["width"], d5["images"][0]["height"]),
                         (1, "jpeg", "image/jpeg", 160, 120))
        code, ctype, body, _ = route("/api/s/%s/blocks/5/images" % sid_s, raw=1, i=0)
        self.assertEqual((code, ctype, body), (200, "image/jpeg", jpeg_b))

        # 6: 不可识别的“图片数据”不提供下载
        d6 = query("/api/s/%s/blocks/6/images" % sid_s)["data"]["images"][0]
        self.assertEqual((d6["kind"], d6["downloadable"], d6["note"]), ("base64", False, "unsupported image data"))
        code, ctype, body = T.api_route("/api/s/%s/blocks/6/images" % sid_s, {"raw": ["1"], "i": ["0"]})
        self.assertEqual(code, 422)
        self.assertIn("supported", json.loads(body)["error"])

        # 参数越界、非 Codex 会话与公开视图隐藏会话
        for path_, q, status in (
                ("/api/s/%s/blocks/9/images" % sid_s, {}, 404),
                ("/api/s/%s/blocks/0/images" % sid_s, {"raw": ["1"], "i": ["5"]}, 404),
                ("/api/s/%s/blocks/0/images" % sid_s, {"raw": ["1"], "i": ["abc"]}, 400),
                ("/api/s/%s/blocks/0/images" % sid_s, {"raw": ["1"]}, 400),
                ("/api/s/%s/blocks/0/images" % sid_s, {"raw": ["1"], "i": ["0"]}, 200)):
            code, ctype, body = T.api_route(path_, q)[:3]
            self.assertEqual(code, status, (path_, body[:120]))
        other = query("/api/s/%s/blocks/0/images" % sid("workbuddy"))
        self.assertEqual((other["data"]["count"], other["data"]["images"]), (0, []))
        self.assertIn("codex", other["meta"]["note"])
        code, _, body = T.api_route("/api/s/%s/blocks/0/images" % sid("workbuddy"),
                                    {"raw": ["1"], "i": ["0"]})
        self.assertEqual(code, 400)
        token = T.PUBLIC_VIEW.set({"rules": PrivacyRules(sessions={sid_s: True}), "display": {}})
        try:
            code, _, body = T.api_route("/api/s/%s/blocks/0/images" % sid_s, {})
            self.assertEqual(code, 404)
        finally:
            T.PUBLIC_VIEW.reset(token)

        # CLI：--json、--save 落盘并核对字节，终端绝不打印 base64
        def fake_fetch(path_, params, port, tok, **kw):
            from urllib.parse import urlencode
            code, _, body = T.api_route(path_, parse_qs(urlencode(params)))
            self.assertEqual(code, 200, body[:200])
            return json.loads(body)

        def fake_image(path_, port, tok, **kw):
            from urllib.parse import urlsplit
            u = urlsplit(path_)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            code, ctype, body, *_ = route(u.path, **q)
            self.assertEqual((code, ctype.split("/")[0]), (200, "image"), body[:200])
            return body

        with patch.object(cli, "fetch", fake_fetch):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["images", sid_s, "0,3", "--json"]), 0)
            merged = json.loads(buf.getvalue())
            self.assertEqual([d["idx"] for d in merged["data"]], [0, 3])
            self.assertEqual(merged["meta"]["total"], 3)
        with tempfile.TemporaryDirectory(prefix="tt-img-save-") as td, \
                patch.object(cli, "fetch", fake_fetch), \
                patch.object(cli, "_fetch_image", fake_image):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["images", sid_s, "0", "--save", td]), 0)
            out = buf.getvalue()
            saved = Path(td)/"codex-img-api-test-b0-i0.png"
            self.assertEqual(saved.read_bytes(), png1)
            self.assertIn(str(saved), out)
            self.assertIn("png 1x1 1KB", out)
            self.assertNotIn(base64.b64encode(png1).decode("ascii"), out)
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["images", sid_s, "3", "--image", "1", "--save", td]), 0)
            self.assertEqual((Path(td)/"codex-img-api-test-b3-i1.gif").read_bytes(), gif_b)
            # --json 与 --image / --save 组合时也按序号筛选并真实落盘
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["images", sid_s, "3", "--image", "1", "--save", td, "--json"]), 0)
            j_img = json.loads(buf.getvalue())
            self.assertEqual(j_img["data"]["count"], 1)
            self.assertEqual(j_img["data"]["images"][0]["i"], 1)
            self.assertEqual(Path(j_img["data"]["images"][0]["saved_path"]),
                             Path(td)/"codex-img-api-test-b3-i1.gif")
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["images", sid_s, "1"]), 0)
            self.assertIn("链接 " + ext_url, buf.getvalue())

        # 源文件被改写后旧索引块号不再对齐：返回 409，--fresh 刷新后恢复
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace('"2026-12-31T12:00:01Z"', '"2026-12-31T12:00:01.500Z"'), encoding="utf-8")
        code, _, body = T.api_route("/api/s/%s/blocks/0/images" % sid_s, {})
        self.assertEqual(code, 409)
        self.assertIn("refresh", json.loads(body)["error"])
        self.assertEqual(query("/api/s/%s/blocks/0/images" % sid_s, fresh=1)["data"]["count"], 1)

    def test_codex_image_payloads_zst(self):
        import ctypes
        urls, frag = self._img_fixtures()
        rows = [
            {"timestamp": "2026-12-31T11:00:00Z", "type": "session_meta",
             "payload": {"session_id": "img-zst-test", "id": "img-zst-test", "cwd": "/work/zst"}},
            {"timestamp": "2026-12-31T11:00:01Z", "type": "response_item",
             "payload": {"type": "custom_tool_call_output", "call_id": "z1",
                         "output": [{"type": "input_text", "text": "zst-marker-text"},
                                    {"type": "input_image", "image_url": urls[0], "detail": "original"}]}},
        ]
        raw = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows).encode("utf-8")
        comp = None
        for name in ("libzstd.so.1", "libzstd.so", ctypes.util.find_library("zstd") or ""):
            if not name:
                continue
            try:
                lib = ctypes.CDLL(name)
            except OSError:
                continue
            try:
                lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
                lib.ZSTD_compressBound.restype = ctypes.c_size_t
                lib.ZSTD_compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
                lib.ZSTD_compress.restype = ctypes.c_size_t
                lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
                lib.ZSTD_isError.restype = ctypes.c_uint
                cap = lib.ZSTD_compressBound(len(raw))
                buf = ctypes.create_string_buffer(cap)
                n = lib.ZSTD_compress(buf, cap, raw, len(raw), 3)
                if not lib.ZSTD_isError(n):
                    comp = buf.raw[:n]
                    break
            except Exception:
                continue
        if comp is None:
            try:
                import zstandard
                comp = zstandard.ZstdCompressor().compress(raw)
            except Exception:
                self.skipTest("no libzstd/zstandard compressor available")

        from sources import codex
        with tempfile.TemporaryDirectory(prefix="tt-img-zst-") as tmp:
            zp = str(Path(tmp)/"rollout-img.jsonl.zst")
            Path(zp).write_bytes(comp)
            r = codex.parse(zp, keep_ctx=True, tokens=True, lean=False)
            self.assertTrue(any("zst-marker-text" in (b.get("t") or "") for b in r["ctx"]))
            self.assertTrue(all(frag not in (b.get("t") or "") and '"image_url"' not in (b.get("t") or "")
                                for b in r["ctx"] if b["k"] == "tool_result"))
            needles = [b"zst-marker-text"]
            cands = list(codex.candidate_blocks(zp, needles, True))
            self.assertTrue(any("zst-marker-text" in b["t"] for _, b in cands))
            self.assertTrue(all(frag not in b["t"] for _, b in cands))

    def test_codex_main_thread_summary_and_reasoning_summary(self):
        from scripts.test_codex_turns import event, message, record
        folder = HOME/"codex/sessions/2027/01/01"
        folder.mkdir(parents=True, exist_ok=True)
        root_sid = "01234567-aaaa-7000-8000-000000000001"
        cwd = "/work/mt-summary"

        def meta_row(tid, extra):
            p = dict(session_id=root_sid, id=tid, cwd=cwd, **extra)
            return record("session_meta", **p)

        # 1) 主线程：两轮真实提问与回答，合计 pin=2200、2 次调用
        root_rows = [
            meta_row(root_sid, dict(thread_source="user", source="vscode")),
            event("task_started", "rt1"),
            message("Root unique prompt alpha", role="user"),
            record("response_item", type="reasoning", summary=[
                {"type": "summary_text", "text": "ThinkSumZq9Xv7Unique2027 visible summary"}],
                encrypted_content="ENCB64SECRET" + "iVBORw0KGgoAAAAA" * 800),
            message("Root answer one", phase="final_answer", turn_id="rt1"),
            record("token_usage_record", turn_id="rt1", usage=dict(
                input_tokens=1000, cached_input_tokens=0, output_tokens=10)),
            event("task_complete", "rt1", last_agent_message="Root answer one"),
            event("task_started", "rt2"),
            message("Root second question", role="user"),
            message("Root final reply", phase="final_answer", turn_id="rt2"),
            record("token_usage_record", turn_id="rt2", usage=dict(
                input_tokens=1200, cached_input_tokens=0, output_tokens=20)),
            event("task_complete", "rt2", last_agent_message="Root final reply"),
        ]
        main_path = folder/"rollout-mt-main.jsonl"
        main_path.write_text("".join(json.dumps(r) + "\n" for r in root_rows), encoding="utf-8")

        # 2) Guardian 审查文件：调用数比主线程多（5 > 2），旧逻辑会把它的 ctx 和 pin 抢进主会话
        guardian_id = "01234567-bbbb-7000-8000-000000000002"  # 前 8 位 UUID 与主线程相同
        g_rows = [meta_row(guardian_id, dict(
            thread_source="guardian_review", parent_thread_id=root_sid,
            source={"subagent": {"other": "guardian"}}))]
        replay = "The following is the Codex agent history whose request action is audit. " + "seg " * 3000
        for k in range(5):
            g_rows.append(message(replay if k == 0 else "guardian follow %d" % k, role="user"))
            g_rows.append(message("guardian verdict %d" % k, phase="final_answer", turn_id="gt%d" % k))
            g_rows.append(record("token_usage_record", turn_id="gt%d" % k,
                                 usage=dict(input_tokens=5000 + k)))
        g_path = folder/"rollout-mt-guardian.jsonl"
        g_path.write_text("".join(json.dumps(r) + "\n" for r in g_rows), encoding="utf-8")

        # 3) thread_spawn 子代理文件：独立 pin=21000
        child_id = "01234567-cccc-7000-8000-000000000003"
        c_rows = [meta_row(child_id, dict(
            thread_source="subagent", parent_thread_id=root_sid,
            source={"subagent": {"thread_spawn": {"parent_thread_id": root_sid}}}))]
        for k in range(3):
            c_rows.append(message("child task %d" % k, role="user"))
            c_rows.append(record("token_usage_record", turn_id="ct%d" % k,
                                 usage=dict(input_tokens=7000 + k)))
        c_path = folder/"rollout-mt-child.jsonl"
        c_path.write_text("".join(json.dumps(r) + "\n" for r in c_rows), encoding="utf-8")

        s = "codex-" + root_sid
        # 直接适配器层验证 Guardian 回放被标为 injected 而不是 user
        from sources import codex as C
        gr = C.parse(str(g_path), keep_ctx=True, tokens=True, lean=False)
        gkinds = {b["k"] for b in gr["ctx"] if b["n"] >= len(replay)}
        self.assertEqual(gkinds, {"injected"})

        listed = get("/api/sessions", src="codex", fresh=1)
        item = next(x for x in listed if x["id"] == s)
        self.assertEqual((item["pin"], item["calls"], item["is_sub"]), (2200, 2, 0))

        d = get("/api/s/" + s, fresh=1)
        st = d["stats"]
        self.assertEqual((st["pin"], st["calls"]), (2200, 2))
        self.assertEqual((d["session"]["pin"], d["session"]["calls"], d["session"]["turns"]),
                         (st["pin"], st["calls"], st["turns"]))
        self.assertEqual(st["turns"], 2)

        ctx_dump = json.dumps(d.get("turns"), ensure_ascii=False)
        self.assertNotIn("ENCB64SECRET", ctx_dump)
        # 详情 ctx 必须来自主文件，不是调用更多的 Guardian 文件
        listed_blocks = get("/api/s/%s/blocks" % s, idxs=",".join(str(i) for i in range(st["blocks"])), full=1)
        all_text = "\n".join(b["text"] for b in listed_blocks)
        self.assertIn("Root unique prompt alpha", all_text)
        self.assertNotIn("The following is the Codex agent history", all_text)
        self.assertNotIn("ENCB64SECRET", all_text)
        self.assertNotIn("encrypted_content", all_text)

        # 可见 reasoning summary 出现在调用 out 段，encrypted_content 绝不出现
        out_seq = None
        for seq in range(1, st["calls"] + 1):
            o = get("/api/s/%s/outputs/%d" % (s, seq))
            for seg_info in o["segments"]:
                seg_doc = get("/api/s/%s/outputs/%d" % (s, seq), seg=seg_info["seg"], full=1)
                self.assertNotIn("ENCB64SECRET", seg_doc["text"])
                self.assertNotIn("iVBORw0KGgo", seg_doc["text"])
                if seg_info["label"] == "思考摘要":
                    self.assertEqual(seg_info["kind"], "reasoning")
                    self.assertIn("ThinkSumZq9Xv7Unique2027", seg_doc["text"])
                    out_seq = seq
        self.assertIsNotNone(out_seq)

        # scope=all（含未缓存跨会话快路径与指定 sid）都能搜到可见思考摘要，但搜密文片段为 0
        # 先清出详情 LRU，强制走 retrieval.search 的未缓存快路径（覆盖块 bloom 误否决与 reasoning 预筛回退）
        with T.STORE.lock:
            T.STORE._cache.pop(s, None)
        cross = get("/api/search", q="ThinkSumZq9Xv7Unique2027", scope="all", src="codex")
        self.assertTrue(any(r.get("kind") == "output" and "思考摘要" in r.get("label", "")
                            for r in cross), cross)
        one = get("/api/search", q="ThinkSumZq9Xv7Unique2027", sid=s, scope="all")
        self.assertTrue(any(r.get("kind") == "output" for r in one))
        enc_hits = get("/api/search", q="ENCB64SECRET", sid=s, scope="all")
        self.assertEqual(enc_hits, [])
        out_only = get("/api/search", q="ThinkSumZq9Xv7Unique2027", sid=s, scope="outputs")
        self.assertTrue(out_only)

        # 方案 B：Guardian 与 thread_spawn 独立作为 is_sub=1 子会话保留真实用量，并在 /tree 与首页默认折叠中挂载
        g_sid = "codex-" + guardian_id
        c_sid = "codex-" + child_id
        g_item = next(x for x in listed if x["id"] == g_sid)
        c_item = next(x for x in listed if x["id"] == c_sid)
        self.assertEqual((g_item["is_sub"], g_item["root"], g_item["agent"]), (1, root_sid, "codex-guardian"))
        self.assertEqual((c_item["is_sub"], c_item["root"], c_item["agent"]), (1, root_sid, "codex-subagent"))
        self.assertEqual((g_item["pin"], g_item["calls"]), (25010, 5))
        self.assertEqual((c_item["pin"], c_item["calls"]), (21003, 3))
        g_det = get("/api/s/" + g_sid, fresh=1)
        c_det = get("/api/s/" + c_sid, fresh=1)
        self.assertEqual((g_det["stats"]["pin"], g_det["stats"]["calls"]), (25010, 5))
        self.assertEqual((c_det["stats"]["pin"], c_det["stats"]["calls"]), (21003, 3))
        tree = query("/api/s/" + s + "/tree")
        self.assertEqual(len(tree["data"]), 3)
        self.assertEqual(tree["meta"]["totals"]["pin"], 2200 + 25010 + 21003)
        agg_inc = query("/api/analytics/aggregate", by="src", sid=s, include_children=1)
        self.assertEqual(agg_inc["meta"]["totals"]["pin"], 2200 + 25010 + 21003)
        idx_html = T.v_index({"src": ["codex"]})
        self.assertIn('<details class="subtree">', idx_html)
        self.assertNotIn('<details class="subtree" open', idx_html)
        self.assertIn("子代理 · 审查", idx_html)
        self.assertIn("子代理 · Codex", idx_html)

        # 方案 B 收口：peek_deep_key 跳过 Guardian、为 thread_spawn 分配独立单遍键；
        # Guardian 默认不进 warm_pick 与跨会话 search/find，但显式 sid / include_guardian=1 可搜，且 /stats 沿用 light 账单计数
        self.assertTrue(C.peek_deep_key(str(g_path)) is None)
        self.assertEqual(C.peek_deep_key(str(c_path)), "sub:" + child_id)
        main_p = next(p for p in folder.glob("rollout-*.jsonl") if p not in (g_path, c_path))
        self.assertEqual(C.peek_deep_key(str(main_p)), "main:" + root_sid)
        warm_ids = {x["id"] for x in T.warm_pick(listed, 50, False, include_ext=True)}
        self.assertNotIn(g_sid, warm_ids)
        self.assertIn(c_sid, warm_ids)
        self.assertEqual(get("/api/search", q="guardian verdict 2", scope="all", src="codex"), [])
        self.assertTrue(get("/api/search", q="guardian verdict 2", scope="all", src="codex", include_guardian=1))
        self.assertTrue(get("/api/search", q="guardian verdict 2", sid=g_sid, scope="all"))
        self.assertTrue(get("/api/search", q="child task 1", scope="all", src="codex"))
        self.assertEqual(T.find_blocks("guardian verdict 2", src="codex")[0], [])
        self.assertTrue(T.find_blocks("guardian verdict 2", src="codex", include_guardian=True)[0])
        self.assertTrue(T.find_blocks("guardian verdict 2", sid=g_sid)[0])
        # 开启可选 skip_subagents 后，codex-subagent 与 Guardian 同口径跳过深索引与默认跨会话检索
        T.G.set_skip_subagents(True)
        T.SEARCH_CACHE.clear()
        T.FIND_CACHE.clear()
        try:
            self.assertIsNone(C.peek_deep_key(str(c_path)))
            self.assertTrue(T.G.skip_codex_deep({"agent": "codex-subagent"}))
            self.assertNotIn(c_sid, {x["id"] for x in T.warm_pick(listed, 50, False, include_ext=True)})
            self.assertEqual(get("/api/search", q="child task 1", scope="all", src="codex"), [])
            self.assertTrue(get("/api/search", q="child task 1", scope="all", src="codex", include_guardian=1))
            self.assertTrue(get("/api/search", q="child task 1", sid=c_sid, scope="all"))
            self.assertEqual(T.find_blocks("child task 1", src="codex")[0], [])
            self.assertTrue(T.find_blocks("child task 1", src="codex", include_guardian=True)[0])
            self.assertTrue(T.find_blocks("child task 1", sid=c_sid)[0])
        finally:
            T.G.set_skip_subagents(False)
            T.SEARCH_CACHE.clear()
            T.FIND_CACHE.clear()
        # global_stats 不得对无 digest 的 Guardian 触发同步 STORE.digest_of，且仍保留其 light 账单口径
        gs_base = [dict(x) for x in T.STORE.sessions() if x["id"] in (s, g_sid, c_sid)]
        for x in gs_base:
            if x["id"] == g_sid:
                x.pop("digest", None)
        with T.STORE.lock:
            T.STORE._digests.pop(g_sid, None)
        called_dig = []
        orig_dig_of = T.STORE.digest_of
        def _spy_dig_of(sid_arg):
            called_dig.append(sid_arg)
            return orig_dig_of(sid_arg)
        with patch.object(T.STORE, "digest_of", side_effect=_spy_dig_of):
            gs = T.global_stats(gs_base, tag="codex-guard-test", base=gs_base)
        self.assertNotIn(g_sid, called_dig)
        self.assertEqual(gs["pin"], 2200 + 25010 + 21003)
        # 校验 Guardian 无 digest 时仍通过 _light_cost 保留精确刊例成本（不误标 unpriced）
        g_full_dig = orig_dig_of(g_sid)
        gs_ref_base = [dict(x) for x in gs_base]
        for x in gs_ref_base:
            if x["id"] == g_sid:
                x["digest"] = g_full_dig
        gs_ref = T.global_stats(gs_ref_base, tag="codex-guard-ref", base=gs_ref_base)
        self.assertIsNotNone(next(x for x in gs_base if x["id"] == g_sid).get("_light_cost"))
        self.assertAlmostEqual(gs["cost"], gs_ref["cost"], places=6)
        self.assertAlmostEqual(gs["cost_fresh"], gs_ref["cost_fresh"], places=6)
        self.assertAlmostEqual(gs["cost_cache"], gs_ref["cost_cache"], places=6)
        self.assertAlmostEqual(gs["cost_out"], gs_ref["cost_out"], places=6)
        self.assertEqual(gs["unpriced"], gs_ref["unpriced"])
        self.assertNotIn("_light_cost", g_item)

        # turn-status 仍把同 session_id 的全部文件计入 parts 核验，但原生轮次只取主线程
        res_ts = query("/api/s/%s/turn-status" % s, reply=1, fresh=1)
        ts = res_ts["data"]
        self.assertEqual(ts["status"], "completed", ts)
        self.assertEqual(ts["turn_id"], "rt2")
        self.assertEqual(res_ts["meta"]["parts"], 3)
        self.assertEqual(res_ts["meta"]["thread_parts"], 1)

    def test_workbuddy_compact_summary_compose(self):
        folder = HOME/"projects/wb-comp-test"
        folder.mkdir(parents=True, exist_ok=True)
        p = folder/"wbcompuniq01.jsonl"
        comp_text = "<cb_summary>历史压缩摘要 CompactOnlyPhraseZq8 " + "长摘要句" * 4000 + "</cb_summary>"
        human_text = "<user_query>真实人类提问Alpha</user_query>"
        rows = [
            dict(type="message", role="user", timestamp=1798000000000,
                 content=[{"type": "text", "text": human_text}],
                 providerData={"conversationRequestId": "req-h1", "startsNewUserRequest": True}),
            dict(type="function_call", name="Bash", callId="c1", timestamp=1798000001000,
                 arguments='{"command":"ls"}',
                 providerData={"rawUsage": {"prompt_tokens": 20000, "prompt_cache_hit_tokens": 100,
                                            "completion_tokens": 20}}),
            dict(type="function_call_result", name="Bash", callId="c1", timestamp=1798000002000,
                 output={"text": "ok"}),
            dict(type="message", role="user", timestamp=1798000003000,
                 content=[{"type": "text", "text": comp_text}],
                 providerData={"isCompacted": True, "compactType": "auto", "isSummary": True}),
            dict(type="function_call", name="Bash", callId="c2", timestamp=1798000004000,
                 arguments='{"command":"pwd"}',
                 providerData={"rawUsage": {"prompt_tokens": 6000, "prompt_cache_hit_tokens": 2000,
                                            "completion_tokens": 10}}),
        ]
        p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

        d = get("/api/s/wbcompuniq01", fresh=1)
        st = d["stats"]
        self.assertEqual(sum(st["compose"].values()), st["chars"])
        self.assertEqual(st["compose"]["user"], len(human_text))
        self.assertGreaterEqual(st["compose"]["injected"], len(comp_text))
        # 5 个键契约保持不变
        self.assertEqual(set(st["compose"]), {"tool_result", "injected", "user", "tool_call", "assistant"})

        ctx = T.STORE.get("wbcompuniq01")["ctx"]
        cb = next(b for b in ctx if b["l"] == "压缩摘要")
        self.assertEqual((cb["k"], cb.get("origin"), cb["n"]), ("user", "compact", len(comp_text)))
        # 块分类仍为 user，故 --kind user 的既定检索契约不变（仍能找到摘要与原请求）；
        # 只有 compose / 趋势 comp 把摘要算进 injected。
        as_user = get("/api/search", q="CompactOnlyPhraseZq8", sid="wbcompuniq01", kind="user")
        self.assertTrue(as_user and all(r.get("btype") == "user" for r in as_user))
        trend = get("/api/s/wbcompuniq01/trend", limit=10)
        self.assertTrue(trend)
        for row in trend:
            self.assertEqual(set(row["comp"]), set(st["compose"]))
        # 最后一次压缩后的调用：comp 里 user 只含压缩后新提问/工具等，不含上一轮的 8 万字摘要块（lo>=vf）
        last_comp = trend[-1]["comp"]
        self.assertLess(last_comp["injected"], len(comp_text) + 1000)

    def test_strip_image_payloads_edge_cases(self):
        import base64
        import struct
        from core.bloom import bloom_from_raw_bytes, may_contain, query_checks
        from core.text import strip_image_payloads
        from sources import codex as cx

        # 1. 嵌套 OpenAI Chat Completions 格式保留 _tt_img 占位元信息
        png_1x1 = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        nested = json.dumps({"type": "image_url", "image_url": {"url": "data:image/png;base64," + png_1x1}}).encode()
        obj = json.loads(strip_image_payloads(nested))
        self.assertIn("_tt_img", obj["image_url"])
        self.assertEqual(cx._img_placeholder(obj), "[图片 %s]" % obj["image_url"]["_tt_img"])

        # 2. JSON 转义斜杠 \/ 在 base64 开头或中段都完整剥离
        esc1 = b'{"type":"input_image","image_url":"data:image/png;base64,iVBORw0KGgo\\/AAA' + b"A" * 600 + b'"}'
        self.assertNotIn(b"A" * 40, strip_image_payloads(esc1))
        esc2 = b'{"type":"input_image","image_url":"data:image/png;base64,' + b"B" * 260 + b"\\/" + b"C" * 600 + b'"}'
        s2 = strip_image_payloads(esc2)
        self.assertNotIn(b"B" * 40, s2)
        self.assertNotIn(b"C" * 40, s2)

        # 3. Anthropic source 键序打乱、带附加键、以及 ;charset=utf-8;base64,
        ant_re = b'{"source":{"media_type":"image/png","type":"base64","extra":1,"data":"' + b"D" * 600 + b'"}}'
        self.assertNotIn(b"D" * 40, strip_image_payloads(ant_re))
        charset = b'{"type":"input_image","image_url":"data:image/png;charset=utf-8;base64,' + b"E" * 600 + b'"}'
        self.assertNotIn(b"E" * 40, strip_image_payloads(charset))

        # 4. GIF / WebP (VP8L) / JPEG (SOF0) 尺寸解析
        gif_b = b"GIF89a" + struct.pack("<HH", 320, 240) + b"\x00" * 16
        gif_row = b'{"image_url":"data:image/gif;base64,' + base64.b64encode(gif_b) + b'"}'
        self.assertIn(b"gif 320x240 ", strip_image_payloads(gif_row))

        bits = (640 - 1) | ((480 - 1) << 14)
        vp8l = b"RIFF" + struct.pack("<I", 20) + b"WEBPVP8L" + struct.pack("<I", 5) + b"\x2f" + struct.pack("<I", bits)
        webp_row = b'{"image_url":"data:image/webp;base64,' + base64.b64encode(vp8l) + b'"}'
        self.assertIn(b"webp 640x480 ", strip_image_payloads(webp_row))

        jpeg_b = b"\xff\xd8\xff\xc0" + struct.pack(">HBHH", 11, 8, 120, 160) + b"\x01\x01\x11\x00\xff\xd9"
        jpeg_row = b'{"image_url":"data:image/jpeg;base64,' + base64.b64encode(jpeg_b) + b'"}'
        self.assertIn(b"jpeg 160x120 ", strip_image_payloads(jpeg_row))

        # 5. 流式分块 Bloom 不丢失文本 token 且剔除高熵图片编码
        big_img = b'{"image_url":"data:image/png;base64,' + b"Q" * 12000 + b'","note":"BeforeNeedle"}\n'
        tail = b'{"text":"AfterChunkNeedle"}\n'
        blob = big_img + b'{"pad":"' + b"x" * (8 * 1024 * 1024) + b'"}\n' + tail
        bf = bloom_from_raw_bytes(blob)
        self.assertTrue(may_contain(bf, query_checks("BeforeNeedle")))
        self.assertTrue(may_contain(bf, query_checks("AfterChunkNeedle")))

    def test_codex_reasoning_stats_prescan_and_index_cache(self):
        from core import bloom as blm, index_cache as ic
        from scripts.test_codex_turns import message, record
        from server import views as V
        from sources import codex as cx

        sid = "01a3c0de-aaaa-bbbb-cccc-1234567890ab"
        sub_id = "01a3c0de-dddd-eeee-ffff-999999999999"
        folder = HOME/"codex/sessions/2026/12/31"
        folder.mkdir(parents=True, exist_ok=True)
        enc_secret = "ENCONLY_GIT_TODO_HTTP_" + "Z" * 1200
        png_1x1 = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        main_p = folder/("rollout-2026-12-31T01-00-00-" + sid + ".jsonl")
        sub_p = folder/("rollout-2026-12-31T01-00-01-" + sub_id + ".jsonl")

        rows = [
            record("session_meta", id=sid, session_id=sid, cwd="/tmp/proj", thread_source="user"),
            record("response_item", type="message", role="user",
                   content=[{"type": "input_text", "text": "hello img"},
                            {"type": "input_image", "image_url": "data:image/png;base64," + png_1x1}]),
            record("response_item", type="reasoning", id="rs1", summary=[], encrypted_content=enc_secret),
            record("response_item", type="reasoning", id="rs2",
                   summary=[{"type": "summary_text", "text": "VisibleOnlySummaryToken99"}],
                   encrypted_content=enc_secret),
            message("done reply", "assistant"),
            record("token_usage_record", turn_id="t1",
                   usage={"input_tokens": 500, "cached_input_tokens": 100,
                          "output_tokens": 80, "reasoning_output_tokens": 35}),
        ]
        # 故意混入一条带空格的 JSON 格式 reasoning 行验证 _REASONING_TYPE_RX 兼容性
        spaced = json.dumps(
            record("response_item", type="reasoning", id="rs3",
                   summary=[{"type": "summary_text", "text": "SpacedSummaryToken77"}],
                   encrypted_content=enc_secret),
            separators=(", ", ": "),
        )
        main_p.write_text(
            "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows) + spaced + "\n",
            encoding="utf-8",
        )
        sub_rows = [
            record("session_meta", id=sub_id, session_id=sid, cwd="/tmp/proj", thread_source="subagent"),
            message("sub prompt", "user"),
            message("sub reply", "assistant"),
            record("token_usage_record", turn_id="st1", usage={"input_tokens": 10, "output_tokens": 5}),
            record("token_usage_record", turn_id="st2", usage={"input_tokens": 10, "output_tokens": 5}),
        ]
        sub_p.write_text("".join(json.dumps(r) + "\n" for r in sub_rows), encoding="utf-8")

        # 1. 验证空 summary 不进 JSON 解码器，且密文字符串绝不传给 JSON 解码器
        seen_json = []
        orig_jdec = cx._JDEC
        try:
            def _probe(s):
                seen_json.append(s)
                return orig_jdec(s)
            cx._JDEC = _probe
            parsed = cx.parse(str(main_p), tokens=True, lean=False)
        finally:
            cx._JDEC = orig_jdec
        self.assertFalse(any("rs1" in s for s in seen_json), "空 summary reasoning 不应进入 JSON 解码")
        self.assertFalse(any("ENCONLY_GIT_TODO_HTTP_" in s for s in seen_json), "密文不应进入 JSON 解码")
        self.assertEqual(parsed["meta"]["_enc_reasoning_count"], 3)
        self.assertEqual(parsed["meta"]["_enc_reasoning_bytes"], len(enc_secret) * 3)
        self.assertEqual(parsed["meta"]["_reasoning_summary_count"], 2)
        self.assertEqual(parsed["meta"]["_reasoning_tokens"], 35)

        # 2. reasoning_summaries_may_match 不被密文误触发，且能识别带空格 JSON 的非空摘要
        self.assertFalse(cx.reasoning_summaries_may_match(str(main_p), [b"enconly_git_todo_http"], True))
        self.assertTrue(cx.reasoning_summaries_may_match(str(main_p), [b"visibleonlysummarytoken99"], True))
        self.assertTrue(cx.reasoning_summaries_may_match(str(main_p), [b"spacedsummarytoken77"], True))

        # 3. _block_rows_ext 保留图片占位放行语义
        s_stub = {"path": "codex://" + sid, "file": str(main_p), "src": "codex", "id": "codex-" + sid}
        self.assertIsNone(T._block_rows_ext(s_stub, "1x1", [b"1x1"], True, None))

        # 4. build() 遇到子线程 file_hint 时仍优先选主线程分片
        orig_sf = cx.session_files
        try:
            cx.session_files = lambda: [str(main_p), str(sub_p)]
            ctx_b, calls_b, meta_b, _ = cx.build("codex://" + sid, file_hint=str(sub_p), lean=False)
        finally:
            cx.session_files = orig_sf
        self.assertEqual(len(calls_b), 1)
        self.assertEqual(meta_b["_enc_reasoning_count"], 3)
        self.assertTrue(any("1x1" in b["t"] for b in ctx_b))

        # 5. Store._detail stats 与 v_session 展示加密思考口径说明
        s_full = "codex-" + sid
        detail = T.STORE._derive(dict(s_stub, ws="/tmp/proj"), ctx_b, calls_b, meta_b, [])
        detail["parse_ms"] = 1
        self.assertEqual(detail["stats"]["enc_reasoning_count"], 3)
        self.assertEqual(detail["stats"]["enc_reasoning_bytes"], len(enc_secret) * 3)
        self.assertEqual(detail["stats"]["reasoning_summary_count"], 2)
        self.assertEqual(detail["stats"]["reasoning_tokens"], 35)
        orig_get = T.STORE.get
        T.STORE.get = lambda _s: detail
        try:
            html = V.v_session({}, s_full)
        finally:
            T.STORE.get = orig_get
        self.assertIn("服务端加密思考记录", html)
        self.assertIn("35 tok", html)

        # 6. index_cache 按 scope="blocks" 存储 Codex grams 时，scope="all" 不漏检思考摘要
        db_p = HOME/"ic_codex_scope.sqlite"
        bb = blm.BloomBuilder(keep_grams=True)
        cx.parse(str(main_p), tokens=True, lean=True, bloom=bb)
        gbytes = bb.grams_u32()
        fp = (10, 20, 30, 40)
        prev_cfg = (ic._STATE["enabled"], ic._STATE["path"], ic._STATE["save_ngrams"])
        try:
            ic.configure(mode="on", path=str(db_p), save_ngrams=True)
            ic.update_ngrams([(s_full, fp, "blocks", gbytes)], explicit=True)
            res_all = ic.candidate_sids("VisibleOnlySummaryToken99", {s_full: fp}, require_all_scope=True)
            self.assertIsNone(res_all)
            m_blk, syn_blk = ic.candidate_sids("VisibleOnlySummaryToken99", {s_full: fp}, require_all_scope=False)
            self.assertIn(s_full, syn_blk)
            self.assertNotIn(s_full, m_blk)
        finally:
            ic.close()
            if prev_cfg[0]:
                ic.configure(mode="on", path=prev_cfg[1], save_ngrams=prev_cfg[2])
            else:
                ic.configure(mode="off")


_HOME_TMP = None


def setUpModule():
    global HOME, _HOME_TMP
    _HOME_TMP = tempfile.TemporaryDirectory(prefix="tt-agent-")
    HOME = Path(_HOME_TMP.name)
    setup(HOME)


def tearDownModule():
    _HOME_TMP.cleanup()


if __name__ == "__main__":
    unittest.main()
