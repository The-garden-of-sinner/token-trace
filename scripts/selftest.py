#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""token-trace 一键回归：静态一致性 + 起临时服务跑全部路由与 API。

    python3 scripts/selftest.py
    TRACE_TEST_PORT=8901 python3 scripts/selftest.py
    TRACE_SELFTEST_DEMO=1 python3 scripts/selftest.py   # 强制合成数据，不读本机会话

不写任何文件（服务以 -B 启动，脚本自身也关掉字节码）；
退出码 0 = 全通过，1 = 有失败项。
"""

import datetime
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote, urlencode
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import trace_server as T  # noqa: E402

PORT = int(os.environ.get("TRACE_TEST_PORT", "8899"))
BASE = "http://127.0.0.1:%d" % PORT
MAX_HTML = 200 * 1024
RESULTS = []


def check(ok, msg):
    RESULTS.append(bool(ok))
    print("  %s %s" % ("OK  " if ok else "FAIL", msg))


def get(path, timeout=120, method="GET"):
    try:
        req = urllib.request.Request(
            BASE + path, data=b"" if method == "POST" else None, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode("utf-8", "replace")


def get_noredirect(path, timeout=120, headers=None):
    """不跟随 303，用来核验 /check 的 Location 与状态码。"""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    req = urllib.request.Request(BASE + path, headers=headers or {})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except Exception as e:
        return 0, {}, str(e).encode("utf-8", "replace")


def wait_for_test_server(proc, timeout):
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        status, body = get("/api/health", timeout=1)
        if status == 200:
            try:
                return json.loads(body)["data"]["pid"] == proc.pid
            except (KeyError, TypeError, ValueError):
                return False
        time.sleep(0.1)
    return False


def test_session_privacy():
    from core import privacy

    print("== 会话与工作区隐私模式 ==")
    with tempfile.TemporaryDirectory(prefix="tt-privacy-test-") as tmp:
        root = Path(tmp)
        state = root / "session-privacy.json"
        env = dict(os.environ, WORKBUDDY_HOME=tmp, TRACE_PRIVACY_FILE=str(state), TRACE_TOKEN="",
                   TRACE_MONITOR_URL=" ", TRACE_VERBOSE="1")
        log_path = root / "server.log"
        password = "临时 &+ " + secrets.token_hex(16)
        new_password = secrets.token_urlsafe(24)
        verifier = privacy.verifier_path(state)
        for name in ("CODEX_HOME", "ZCODE_HOME", "DSH_HOME", "AG_HOME", "OPENCODE_HOME"):
            env[name] = str(root / name)

        def write_session(workspace, sid, text):
            folder = root / "projects" / workspace
            folder.mkdir(parents=True, exist_ok=True)
            rows = [
                {"type": "ai-title", "aiTitle": text},
                {"type": "message", "role": "user", "content": [{"text": text}]},
                {"type": "function_call", "name": "Bash", "arguments": '{"command":"ls"}',
                 "timestamp": 1780000000000, "providerData": {"rawUsage": {"prompt_tokens": 42}}},
                {"type": "message", "role": "assistant", "content": [{"text": text}]},
            ]
            (folder / (sid + ".jsonl")).write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

        @contextmanager
        def service():
            args = [sys.executable, "-B", "trace_server.py", "--port", str(PORT), "--no-update-check", "--warm"]
            with log_path.open("ab") as log, subprocess.Popen(args, cwd=ROOT, env=env, stdout=log, stderr=log) as proc:
                try:
                    if not wait_for_test_server(proc, 10):
                        raise RuntimeError("隐私测试服务未就绪，请检查 TRACE_TEST_PORT=%d" % PORT)
                    yield
                finally:
                    if proc.poll() is None:
                        proc.terminate()

        def toggle(target, value, enabled, password=None, **headers):
            conn = HTTPConnection("127.0.0.1", PORT, timeout=3)
            try:
                req_headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": BASE}
                req_headers.update(headers)
                fields = {target: value, "enabled": str(int(enabled))}
                if password is not None:
                    fields["password"] = password
                conn.request("POST", "/session-privacy?src=workbuddy&sort=calls&p=1",
                             urlencode(fields, doseq=True), req_headers)
                response = conn.getresponse()
                return response.status, response.getheader("Location"), response.read()
            finally:
                conn.close()

        def configure(*answers):
            with patch.object(sys.stdin, "isatty", return_value=True), patch("getpass.getpass", side_effect=answers):
                privacy.configure_password(state)

        sid = "privacy-sample"
        marker = b"private-content-sentinel"
        write_session("shared", sid, marker.decode())
        write_session("shared", "workspace-peer", "second session")
        write_session("other", "public-peer", "public session")
        with service():
            start_status, start_page = get("/")
            check(start_status == 200 and marker in start_page and b'aria-checked="false"' in start_page
                  and b'name="workspace" value="shared"' in start_page and not state.exists(),
                  "首次启动默认公开，首页提供两种开关，浏览不创建设置文件")
            api_list = ("/api/sessions", "/api/sessions?compact=1&limit=2",
                        "/api/sessions?fields=id,title&limit=2", "/api/stats",
                        "/api/find?q=private-content", "/api/search?q=private-content",
                        "/api/tools", "/api/tools?tool=Bash", "/api/analytics/calls")
            for route in api_list:
                get(route)  # 先填满公开状态下的缓存，再验证切换后是否泄露。
            check(toggle("session", sid, True, Origin="https://other.example")[0] == 403
                  and toggle("session", sid, True, **{"X-Forwarded-For": "192.0.2.1"})[0] == 403,
                  "跨站和代理请求不能修改本机隐私设置")
            status, location, _ = toggle("session", sid, True)
            check((status, location) == (303, "/?src=workbuddy&sort=calls&p=1&_privacy_changed=1"),
                  "会话开关提交后保留首页筛选及分页")
            status, private_page = get(location)
            check(status == 200 and marker not in private_page and b"@view-transition{navigation:none}" in private_page,
                  "隐私回跳立即显示新状态，禁用旧页面快照")
            check(get("/api/s/workspace-peer")[0] == 200 and get("/api/s/public-peer")[0] == 200,
                  "单个会话开关不影响其他会话")
            for route in ("/api/s/" + sid, "/api/s/" + sid + "/blocks/0?full=1",
                          "/api/s/" + sid + "/outputs/2", "/api/search?sid=" + sid,
                          "/api/find?sid=" + sid, "/api/tools?sid=" + sid,
                          "/api/s/" + sid + "/brief", "/api/s/" + sid + "/timeline",
                          "/api/s/" + sid + "/handoff",
                          "/api/s/" + sid + "/audit",
                          "/s/" + sid + "?view=handoff",
                          "/s/" + sid + "?view=cost",
                          "/s/" + sid + "?view=compare",
                          "/api/compare?sid=" + sid + "&from=2026-12-20&to=2026-12-26",
                          "/api/s/" + sid + "/tree", "/api/actions?sid=" + sid,
                          "/api/waste?sid=" + sid, "/api/tools?view=carry&sid=" + sid,
                          "/api/search?sort=latest&sid=" + sid + "&q=private",
                          "/api/s/" + sid + "/diagnose",
                          "/api/s/" + sid + "/diagnose?detail=1",
                          "/api/analytics/calls?sid=" + sid):
                status, body = get(route)
                check(status == 404 and marker not in body and get(route, method="HEAD")[0] == 404,
                      "GET / HEAD 都屏蔽 %s" % route.partition("?")[0])
            for route in api_list:
                status, body = get(route)
                check(status == 200 and sid.encode() not in body and marker not in body,
                      "聚合排除隐私会话 %s" % route.partition("?")[0])
            stats = json.loads(get("/api/stats")[1])["data"]
            tools = json.loads(get("/api/tools")[1])["meta"]
            health = json.loads(get("/api/health")[1])["data"]
            check(stats["sessions"] == tools["sessions"] == health["sessions"] == 2 and stats["pin"] == 84,
                  "JSON 聚合的计数和 token 总量也排除隐私会话")
            # 同一日、同一份索引来回切换，只读公开视图不得沿用本机完整画像。
            day = time.strftime("%Y-%m-%d", time.localtime(1780000000))
            url = "/?from=%s&to=%s" % (day, day)
            def index_totals(route):
                status, raw = get(route)
                assert status == 200
                values = re.findall(rb'<b class="kpi-value"[^>]*>([^<]*)</b>', raw)
                return values[0], values[-2], raw
            count, pin, whole = index_totals(url)
            pc, pp, public = index_totals(url + "&public=1")
            check((count, pin, pc, pp) == (b"3", b"126", b"2", b"84")
                  and index_totals(url)[:2] == (count, pin)
                  and index_totals(url + "&public=1")[:2] == (pc, pp)
                  and b"126 token" in whole and b"84 token" in public
                  and b"126 token" not in public and sid.encode() not in public and marker not in public,
                  "首页完整与仅公开的单日用量、月历和会话数分别对齐，切换范围不串缓存")
            public_stats = get("/stats?public=1")[1]
            check("隐私会话统计".encode() not in public_stats and b'href="/?public=1"' in public_stats
                  and marker not in public_stats and sid.encode() not in public_stats,
                  "公开统计页不带隐私汇总，回索引保留公开范围")
            for subpath in ("/calls", "/t/1", "/c/1", "/b/0?raw=1", "/o/2?raw=1", "/search?q=private-content"):
                status, body = get("/s/" + sid + subpath)
                check(status == 404 and marker not in body, "网页详情屏蔽 %s" % subpath.partition("?")[0])
            status, summary = get("/s/" + sid + "?details=1")
            check(status == 200 and marker not in summary and "累计输入 token".encode() in summary,
                  "隐私会话入口仅有统计，附加查询参数不能打开详情")
            check("隐私会话统计".encode() in get("/stats")[1]
                  and all(marker not in get(url)[1] for url in ("/", "/rank", "/search?q=private-content",
                                                                "/find?q=private-content", "/tools")),
                  "网页保留统计且跨会话详情、搜索和排行跳过隐私会话")
            check(toggle("workspace", "shared", True)[0] == 303 and get("/api/s/workspace-peer")[0] == 404,
                  "工作区默认规则立即应用到已有会话")
            write_session("shared", "future-peer", "future session")
            get("/?refresh=1")
            check(get("/s/future-peer")[0] == 200 and get("/api/s/future-peer")[0] == 404,
                  "同一工作区的新增会话自动开启隐私模式")
            # 模拟另一个使用同一配置的服务，仍持有旧的规则对象。
            peer = T.Store(settings_path=state)
            peer_index = [{"id": "public-peer", "ws": "other"}]
            check(toggle("session", "public-peer", True)[0] == 303, "当前服务开启第二条独立规则")
            with patch.object(T.G, "scan_all", return_value=peer_index):
                peer.set_privacy("workspace", "other", True)
            check(json.loads(state.read_bytes())["sessions"]["public-peer"]
                  and get("/api/s/public-peer")[0] == 404,
                  "另一实例写入时保留并发更新的规则")
            write_session("other", "late-other", "late peer")
            get("/?refresh=1")
            check(get("/api/s/late-other")[0] == 404, "运行中的服务立即采用另一实例的工作区规则")
            before = state.read_bytes()
            backup = root / "backup.json"
            state.replace(backup)
            try:
                check(get("/api/s/" + sid)[0] == 503 and marker not in get("/s/" + sid)[1],
                      "运行中规则文件缺失时暂停读取，不会把所有会话恢复公开")
            finally:
                backup.replace(state)
            status, _, body = toggle("session", sid, False)
            check(status == 403 and b"--set-privacy-password" in body and not verifier.exists()
                  and toggle("workspace", "shared", False, password)[0] == 403
                  and state.read_bytes() == before and get("/api/s/" + sid)[0] == 404,
                  "未配置密码时，单会话和工作区都保持隐私，页面给出本机配置命令")
            configure(password, password)
            stored = verifier.read_bytes()
            check(password.encode() not in stored and new_password.encode() not in stored
                  and (os.name == "nt" or verifier.stat().st_mode & 0o077 == 0),
                  "校验文件不含明文，POSIX 权限仅限当前用户")
            status, location, body = toggle("session", "workspace-peer", False)
            check(status == 403 and location is None and b'type="password"' in body
                  and b'method="post"' in body and b'name="enabled" value="0"' in body
                  and b'name="session" value="workspace-peer"' in body
                  and b'src=workbuddy&amp;sort=calls&amp;p=1' in body and marker not in body,
                  "关闭继承隐私的会话时展示独立密码表单，保留目标和首页筛选")
            status, _, body = toggle("session", "workspace-peer", False, new_password)
            check(status == 403 and new_password.encode() not in body
                  and toggle("workspace", "shared", False, "")[0] == 403
                  and toggle("session", sid, False, [password, password])[0] == 400
                  and toggle("session", sid, False, password, Origin="https://other.example")[0] == 403
                  and state.read_bytes() == before,
                  "空密码、错误密码、重复字段和跨站提交均不修改设置或回显密码")
            verifier.write_bytes(b"{}")
            check(toggle("workspace", "shared", False, password)[0] == 403 and state.read_bytes() == before,
                  "校验文件损坏时保持隐私")
            verifier.write_bytes(stored)
            check(toggle("session", "workspace-peer", False, password)[:2] == (
                    303, "/?src=workbuddy&sort=calls&p=1&_privacy_changed=1")
                  and get("/api/s/workspace-peer")[0] == 200 and get("/api/s/future-peer")[0] == 404,
                  "正确密码只解除指定会话，保留同组其他会话的默认隐私")
            rules = json.loads(state.read_text(encoding="utf-8"))
            check(rules["workspaces"] == ["other", "shared"] and rules["sessions"]["workspace-peer"] is False,
                  "只将开关状态写入本机设置文件")
        with service():
            check(get("/api/s/" + sid)[0] == 404 and get("/api/s/future-peer")[0] == 404
                  and get("/api/s/workspace-peer")[0] == 200,
                  "重启后会话规则、工作区默认值与覆盖项继续生效")
            try:
                configure(new_password)
            except privacy.PasswordRequired:
                pass
            check(verifier.read_bytes() == stored, "改密时旧密码错误，原校验值保持有效")
            configure(password, new_password, new_password)
            check(toggle("workspace", "shared", False, password)[0] == 403
                  and toggle("workspace", "shared", False, new_password)[0] == 303
                  and get("/api/s/future-peer")[0] == 200 and get("/api/s/" + sid)[0] == 404,
                  "改密立即生效，解除工作区默认值保留单独开启的隐私规则")
            check(toggle("session", sid, False)[0] == 403 and toggle("session", sid, False, new_password)[0] == 303
                  and marker in get("/s/" + sid + "/b/0?raw=1")[1],
                  "每次关闭都重新验证密码，成功后恢复网页详情和 API 读取")
        check(all(p.encode() not in state.read_bytes() + log_path.read_bytes() for p in (password, new_password)),
              "隐私规则和详细访问日志中均无明文密码")


def test_session_data():
    from sources.bridge import _turn_objects

    with tempfile.TemporaryDirectory(prefix="tt-session-data-") as tmp:
        path = Path(tmp) / "sample.jsonl"
        lines = [json.dumps({"type": "message", "role": "user", "content": [{"text": "hello"}]}),
                 "null", "[]", '{"type":"session-meta","aiTitle":"first"}', "42", '{"truncated":',
                 '{"type":"session-meta","aiTitle":"second"}']
        path.write_text("\n".join(lines), encoding="utf-8")
        summary = T.G.scan_file(str(path))
        ctx, _, meta, turns = T.G.build(str(path), full=True)
        check(summary["skipped"] == meta["_skipped_lines"] == 4 and meta["aiTitle"] == "first"
              and len(ctx) == len(turns) == 1,
              "流式读取保留首条元数据，索引和详情一致跳过截断行与非对象 JSON")
        from sources import codex
        rollout = Path(tmp) / "rollout-stream.jsonl"
        message = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "first\u2028second"}}
        usage = {"type": "token_usage_record", "payload": {"usage": {"input_tokens": 17}}}
        rollout.write_text("\n".join([json.dumps(message, ensure_ascii=False), "null", "[" * 2000 + "]" * 2000,
                                     json.dumps(usage)]), encoding="utf-8")
        brief, full = [codex.parse(str(rollout), keep_ctx=keep) for keep in (False, True)]
        check(brief["bad"] == full["bad"] == 2 and brief["calls"] == full["calls"]
              and brief["title"] == full["title"] == "first second" and brief["calls"][0]["ctxN"] == 1,
              "Codex 摘要与详情保留 JSON 字符串内的分隔符，跳过单条过深或非对象的记录")
        skip_rollout = Path(tmp) / "rollout-skip.jsonl"
        skip_lines = [
            json.dumps({"type": "session_meta", "timestamp": "2026-03-01T00:00:00.000Z",
                        "payload": {"session_id": "sid-skip", "cwd": "/tmp"}}),
            json.dumps({"type": "world_state", "payload": {"full": True, "state": {"k": 1}}}),
            json.dumps({"type": "compacted", "payload": {"message": "x"}}),
            json.dumps({"type": "event_msg", "payload": {"item": {"a": 1}, "type": "item_completed"}}),
            json.dumps({"type": "event_msg", "payload": {"type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 5, "output_tokens": 1}}}}),
            json.dumps({"type": "token_usage_record", "timestamp": "2026-03-01T00:00:01.000Z",
                        "payload": {"usage": {"input_tokens": 7, "output_tokens": 2}}}),
            json.dumps({"type": "event_msg", "payload": {"type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 99, "output_tokens": 9}}}}),
        ]
        skip_rollout.write_text("\n".join(skip_lines), encoding="utf-8")
        skip_brief, skip_full = [codex.parse(str(skip_rollout), keep_ctx=keep) for keep in (False, True)]
        check(skip_brief["calls"] == skip_full["calls"] and len(skip_brief["calls"]) == 1
              and skip_brief["calls"][0]["pin"] == 7 and skip_brief["bad"] == 0
              and skip_brief["title"] == skip_full["title"],
              "Codex 零解析跳过未使用的顶层事件（world_state/compacted）与已有逐次用量后的 token_count")
        # 回归测试：长 payload（>512 B）内嵌 "type" 且外层 "type":"token_count" 在 512 B 之后时不可误跳，
        # 以及 "payload" 之前含嵌套 "type" 对象时不可误跳顶层 token_usage_record。
        edge_rollout = Path(tmp) / "rollout-edge.jsonl"
        edge_rollout.write_text("\n".join([
            json.dumps({"type": "session_meta", "timestamp": "2026-03-01T00:00:00.000Z",
                        "payload": {"session_id": "sid-edge-tc", "cwd": "/tmp"}}),
            json.dumps({"timestamp": "2026-03-01T00:00:01.000Z", "type": "event_msg",
                        "payload": {"rate_limits": {"type": "primary_window", "pad": "x" * 520},
                                    "info": {"total_token_usage": {"input_tokens": 1234, "output_tokens": 56}},
                                    "type": "token_count"}}),
        ]), encoding="utf-8")
        edge_b, edge_f = [codex.parse(str(edge_rollout), keep_ctx=k) for k in (False, True)]
        check(len(edge_b["calls"]) == len(edge_f["calls"]) == 1 and edge_f["calls"][0]["pin"] == 1234,
              "Codex 长 event_msg 中超过 512 B 的老格式 token_count 不被快路径误跳")
        edge_top = Path(tmp) / "rollout-edge-top.jsonl"
        edge_top.write_text("\n".join([
            json.dumps({"type": "session_meta", "timestamp": "2026-03-01T00:00:00.000Z",
                        "payload": {"session_id": "sid-edge-top", "cwd": "/tmp"}}),
            json.dumps({"meta": {"type": "envelope_v2"}, "type": "token_usage_record",
                        "timestamp": "2026-03-01T00:00:02.000Z",
                        "payload": {"usage": {"input_tokens": 432, "output_tokens": 21}}}),
        ]), encoding="utf-8")
        top_b, top_f = [codex.parse(str(edge_top), keep_ctx=k) for k in (False, True)]
        check(len(top_b["calls"]) == len(top_f["calls"]) == 1 and top_f["calls"][0]["pin"] == 432,
              "Codex 顶层 payload 前出现嵌套 type 对象时不误跳 token_usage_record")
        # 活跃外部会话增量刷新：仅 1 个 Codex 文件追加写入时，其余未变文件不重扫、其余会话不重算 digest
        inc_cx = Path(tmp) / "inc_codex" / "sessions" / "2026" / "03" / "01"
        inc_cx.mkdir(parents=True)
        inc_f1 = inc_cx / "rollout-inc-1.jsonl"
        inc_f2 = inc_cx / "rollout-inc-2.jsonl"
        for f_p, sid_v, tok_v in ((inc_f1, "inc-s1", 111), (inc_f2, "inc-s2", 222)):
            f_p.write_text("\n".join([
                json.dumps({"type": "session_meta", "timestamp": "2026-03-01T00:00:00.000Z",
                            "payload": {"session_id": sid_v, "cwd": "/tmp"}}),
                json.dumps({"type": "response_item", "timestamp": "2026-03-01T00:00:01.000Z",
                            "payload": {"type": "message", "role": "user", "content": "hi " + sid_v}}),
                json.dumps({"type": "token_usage_record", "timestamp": "2026-03-01T00:00:02.000Z",
                            "payload": {"usage": {"input_tokens": tok_v, "output_tokens": 10}}}),
            ]) + "\n", encoding="utf-8")
        from sources import antigravity as _ag_inc, dsh as _dsh_inc, opencode as _oc_inc, zcode as _zc_inc
        from sources import bridge as _br_inc
        old_cx_home = codex.CODEX_HOME
        old_ag_home = _ag_inc.AG_HOME
        old_dsh_home = _dsh_inc.DSH_HOME
        old_zc_home = _zc_inc.ZCODE_HOME
        old_oc_home = _oc_inc.OPENCODE_HOME
        saved_inc = (dict(T.G._EXT_DEEP_CACHE), dict(T.G._EXT_CODEX_FILES),
                     dict(T.G._EXT_CODEX_MERGED), dict(T.G._EXT_DIGEST_CACHE),
                     dict(_br_inc._CACHE), dict(T.G._EXT_AGY_FILES),
                     dict(T.G._EXT_DSH_FILES), dict(T.G._EXT_SRC_CACHE))
        try:
            # 只隔离本用例要验证的 Codex 源；其余外部源指向空目录，
            # 否则本机真实历史会话会混进 _scan_sources 使 len(ext1)==2 失准。
            empty_inc = str(Path(tmp) / "empty_inc")
            os.makedirs(empty_inc, exist_ok=True)
            codex.CODEX_HOME = str(Path(tmp) / "inc_codex")
            _ag_inc.AG_HOME = empty_inc
            _dsh_inc.DSH_HOME = empty_inc
            _zc_inc.ZCODE_HOME = empty_inc
            _oc_inc.OPENCODE_HOME = empty_inc
            T.G._EXT_DEEP_CACHE.update(sig=None, no_rows=None, out=None)
            T.G._EXT_CODEX_FILES.clear()
            T.G._EXT_CODEX_MERGED.clear()
            T.G._EXT_AGY_FILES.clear()
            T.G._EXT_DSH_FILES.clear()
            T.G._EXT_SRC_CACHE.clear()
            T.G._EXT_DIGEST_CACHE.clear()
            _br_inc._CACHE.update(sig=None, out=[])
            ext1, _ = T.G._scan_sources([], force=False, light=False)
            with inc_f2.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "token_usage_record", "timestamp": "2026-03-01T00:00:03.000Z",
                                     "payload": {"usage": {"input_tokens": 333, "output_tokens": 12}}}) + "\n")
            parsed_paths, merged_paths, digested_sids = [], [], []
            orig_parse_one = codex.parse_one
            orig_merge = codex.merge_parsed
            orig_dig = T.G._ext_digest_worker
            def _spy_parse_one(p):
                parsed_paths.append(p)
                return orig_parse_one(p)
            def _spy_merge(items, mtime_map=None):
                merged_paths.extend(p for p, _ in items)
                return orig_merge(items, mtime_map=mtime_map)
            def _spy_dig(s):
                digested_sids.append(s.get("id"))
                return orig_dig(s)
            with patch.object(codex, "parse_one", side_effect=_spy_parse_one), \
                 patch.object(codex, "merge_parsed", side_effect=_spy_merge), \
                 patch.object(T.G, "_ext_digest_worker", side_effect=_spy_dig):
                ext2, _ = T.G._scan_sources([], force=False, light=False)
            by_id2 = {s["id"]: s for s in ext2}
            check(len(ext1) == 2 and len(ext2) == 2
                  and parsed_paths == [str(inc_f2)]
                  and merged_paths == [str(inc_f2)]
                  and digested_sids == ["codex-inc-s2"]
                  and by_id2["codex-inc-s1"]["pin"] == 111
                  and by_id2["codex-inc-s2"]["pin"] == 555
                  and bool(by_id2["codex-inc-s1"].get("digest"))
                  and bool(by_id2["codex-inc-s2"].get("digest")),
                  "活跃 Codex 会话追加写入时仅增量重扫、重合并并重算该 1 个文件与会话，未变历史零重扫")
        finally:
            codex.CODEX_HOME = old_cx_home
            _ag_inc.AG_HOME = old_ag_home
            _dsh_inc.DSH_HOME = old_dsh_home
            _zc_inc.ZCODE_HOME = old_zc_home
            _oc_inc.OPENCODE_HOME = old_oc_home
            T.G._EXT_DEEP_CACHE.clear()
            T.G._EXT_DEEP_CACHE.update(saved_inc[0])
            T.G._EXT_CODEX_FILES.clear()
            T.G._EXT_CODEX_FILES.update(saved_inc[1])
            T.G._EXT_CODEX_MERGED.clear()
            T.G._EXT_CODEX_MERGED.update(saved_inc[2])
            T.G._EXT_DIGEST_CACHE.clear()
            T.G._EXT_DIGEST_CACHE.update(saved_inc[3])
            _br_inc._CACHE.clear()
            _br_inc._CACHE.update(saved_inc[4])
            T.G._EXT_AGY_FILES.clear()
            T.G._EXT_AGY_FILES.update(saved_inc[5])
            T.G._EXT_DSH_FILES.clear()
            T.G._EXT_DSH_FILES.update(saved_inc[6])
            T.G._EXT_SRC_CACHE.clear()
            T.G._EXT_SRC_CACHE.update(saved_inc[7])
        entry = dict(id="sample", ws="fixture", path=str(path), mtime=0)
        store = T.Store()
        with patch.object(T.G, "scan_all", side_effect=[[entry], []]):
            store.get("sample")
            store._index_at = 0  # 模拟下一个自动刷新周期
            try:
                store.get("sample")
            except KeyError:
                missing = True
            else:
                missing = False
            check(missing and "sample" not in store._cache, "索引自动移除会话后，旧详情从缓存淘汰")
        summary["mtime"] = 0
        indexes = [T.G.SessionIndex([summary], {"sample": {"cwd": ws}}, True) for ws in ("public", "private")]
        rules = T.PrivacyRules(["private"])
        store = T.Store()
        scope = T.PUBLIC_VIEW.set({"rules": rules, "display": {}})
        try:
            with patch.object(T.G, "scan_all", side_effect=indexes):
                initial = store.by_id("sample", all_sessions=True)
                store._index_at = 0
                try:
                    store.get("sample")
                except KeyError:
                    hidden = True
                else:
                    hidden = False
                check(not rules.enabled(initial) and hidden, "读取详情前会话移入隐私工作区，公开索引拒绝旧请求")
        finally:
            T.PUBLIC_VIEW.reset(scope)
    blocks = [{"k": "user", "t": "first"}, {"k": "assistant", "t": "reply"}, {"k": "user", "t": "last"}]
    calls = [{"turn": i, "ctxN": n} for i, n in [(3, 0), (1, 3), (2, 2), (1, 1)]]
    turns = _turn_objects(blocks, calls, {})[3]
    check([t["q"] for t in turns] == ["", "last", "first"] and [c["turn"] for c in calls] == [1, 2, 3, 2]
          and turns[1]["n"] == 2, "外部源轮次查找保持上下文边界、乱序调用和重复轮次的语义")


@contextmanager
def _stub_http_server(status_code, server_header="TokenTrace/2.1.19", body=b"ok"):
    """纯标准库本地 HTTP 桩，用于无 curl 环境下实测 start.sh stop / status。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _StubHandler(BaseHTTPRequestHandler):
        def _reply(self):
            self.send_response(status_code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def version_string(self):
            return server_header

        def do_GET(self):
            self._reply()

        def do_POST(self):
            self._reply()

        def log_message(self, fmt, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _StubHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2)


def _unused_local_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_stop_launcher():
    if os.name != "posix":
        return
    with tempfile.TemporaryDirectory(prefix="tt-stop-test-") as tmp:
        root = Path(tmp)
        # 注入 pkill 哨兵与坏 curl，验证停止仅走纯 Python HTTP 请求且不按进程名发信号。
        for name, script in (("pkill", 'touch "$TEST_SIGNAL"'),
                             ("curl", 'exit 99')):
            path = root / name
            path.write_text("#!/bin/sh\n" + script + "\n", encoding="ascii")
            path.chmod(0o700)
        signal = root / "signal"
        base_env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                        TEST_SIGNAL=str(signal), TRACE_TOKEN="",
                        TRACE_PYTHON=sys.executable)
        cases = (("000", None, 0), ("403", 403, 1), ("200", 200, 0))
        for label, http_code, expected in cases:
            if http_code is None:
                env = dict(base_env, TRACE_PORT=str(_unused_local_port()))
                result = subprocess.run(["bash", os.path.join(ROOT, "start.sh"), "stop"], env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            else:
                with _stub_http_server(http_code) as p:
                    env = dict(base_env, TRACE_PORT=str(p))
                    result = subprocess.run(["bash", os.path.join(ROOT, "start.sh"), "stop"], env=env,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            check(result.returncode == expected and not signal.exists(),
                  "指定端口停止请求返回 %s 时，启动器反馈正确且不按进程名发送信号" % label)


def test_status_launcher():
    if os.name != "posix":
        return
    with tempfile.TemporaryDirectory(prefix="tt-status-test-") as tmp:
        root = Path(tmp)
        # 屏蔽 curl，验证无 curl 环境下 start.sh status 仍可通过 Python 准确探活。
        bad_curl = root / "curl"
        bad_curl.write_text("#!/bin/sh\nexit 99\n", encoding="ascii")
        bad_curl.chmod(0o700)
        base_env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                        TRACE_TOKEN="", TRACE_PYTHON=sys.executable)
        cases = (
            ("ok", (200, "TokenTrace/2.1.19"), 0, "正在运行"),
            ("foreign", (200, "nginx"), 1, "其它服务"),
            ("token", (403, "TokenTrace/2.1.19"), 1, "TRACE_TOKEN"),
            ("down", None, 1, "未连接"),
        )
        for mode, stub, expected, keyword in cases:
            if stub is None:
                env = dict(base_env, TRACE_PORT=str(_unused_local_port()))
                result = subprocess.run(["bash", os.path.join(ROOT, "start.sh"), "status"], env=env,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
            else:
                with _stub_http_server(stub[0], stub[1]) as p:
                    env = dict(base_env, TRACE_PORT=str(p))
                    result = subprocess.run(["bash", os.path.join(ROOT, "start.sh"), "status"], env=env,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
            out = result.stdout.decode("utf-8", "replace")
            check(result.returncode == expected and keyword in out,
                  "start.sh status 在 %s 情形返回 %d 并给出对应提示（实际 %d：%s）"
                  % (mode, expected, result.returncode, out.strip()))


def test_light_index():
    """轻索引（首页两段式）与全量解析的索引字段必须逐项一致。

    轻量通道跳过 function_call_result / reasoning / file-history-snapshot，
    只解对首页有贡献的行；一旦两边口径漂移，首页的轮次 / 调用 / token / 图表
    就会与统计页对不上，所以用一份包含全部行型的固件逐字段比。
    """
    print("== 轻索引与全量索引同口径 ==")
    with tempfile.TemporaryDirectory(prefix="tt-light-") as tmp:
        rows = [
            {"type": "session-meta", "timestamp": 1780000000000},
            {"type": "ai-title", "aiTitle": "轻索引固件"},
            {"type": "message", "role": "user", "timestamp": 1780000001000,
             "content": [{"text": "第一个问题"}],
             "providerData": {"agent": "cli"}},
            {"type": "function_call", "name": "Bash", "callId": "c1",
             "arguments": '{"command":"ls -l | sort"}', "timestamp": 1780000002000,
             "providerData": {"agent": "cli", "rawUsage": {
                 "prompt_tokens": 1000, "completion_tokens": 50,
                 "prompt_cache_hit_tokens": 800, "credit": 0.5},
                 "requestModelName": "Claude Sonnet 4.5"}},
            {"type": "function_call_result", "name": "Bash", "callId": "c1",
             "timestamp": 1780000003000,
             "content": [{"text": "很长的工具输出" * 400}]},
            {"type": "reasoning", "timestamp": 1780000004000,
             "content": [{"text": "思考" * 100}]},
            {"type": "file-history-snapshot", "timestamp": 1780000005000},
            {"type": "message", "role": "assistant", "timestamp": 1780000006000,
             "content": [{"text": "回答"}],
             "providerData": {"requestModelName": "Claude Sonnet 4.5"}},
            {"type": "function_call", "name": "Agent", "callId": "c2",
             "arguments": '{"x":1}', "timestamp": 1780000007000,
             "providerData": {"agent": "cli", "isSubAgent": True,
                              "rootRequestId": "root-1",
                              "conversationRequestId": "conv-1",
                              "rawUsage": {"prompt_tokens": 2000,
                                            "completion_tokens": 80,
                                            "prompt_cache_hit_tokens": 0,
                                            "credit": 0.9}}},
            {"type": "message", "role": "user", "timestamp": 1780000008000,
             "content": [{"text": "第二个问题"}],
             "providerData": {"agent": "cli"}},
        ]
        path = os.path.join(tmp, "abcd1234-0000-0000-0000-000000000000.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
        light = T.G.scan_light(path)
        full = T.G.build(path, full=True, lean=True, scan=True)[2]["_scan"]
        diff = [k for k in sorted(set(light) | set(full))
                if k != "agent_votes" and light.get(k) != full.get(k)]
        check(not diff, "轻索引与全量扫描逐字段一致（%d 项%s）"
              % (len(light), "" if not diff else "，差异：" + "/".join(diff)))
        check(light["turns"] == 2 and light["calls"] == 2 and light["pin"] == 3000
              and light["hit"] == 800 and light["is_sub"] is True
              and light["root"] == "root-1",
              "轻索引覆盖轮次 / 调用 / token / 子代理字段（turns=%d calls=%d pin=%d）"
              % (light["turns"], light["calls"], light["pin"]))


def test_desktop_launcher():
    if not sys.platform.startswith("linux"):
        return
    from core import desktop
    with tempfile.TemporaryDirectory(prefix="tt-source-access-") as home:
        with patch.dict(os.environ, WORKBUDDY_HOME=home):
            desktop._check_replacement_access()
            (Path(home) / "projects").mkdir()
            desktop._check_replacement_access()
            with patch.object(desktop, "probe", return_value="old"), \
                    patch.object(desktop, "source_digest", return_value="new"), \
                    patch.object(desktop.os, "access", return_value=False), \
                    patch.object(desktop, "stop_previous") as stop:
                blocked = False
                try:
                    desktop.ensure_service(1, "fixture")
                except RuntimeError as ex:
                    blocked = "WorkBuddy" in str(ex)
                reused = desktop.ensure_service(1, "fixture", reuse_running=True)
                check(blocked and not stop.called and not reused,
                      "受限环境可复用旧服务，但无权读取 WorkBuddy 时不能停掉原进程")
    with patch.object(desktop, "request") as http, patch.object(socket, "create_connection",
            side_effect=[socket.socket(), ConnectionResetError(), ConnectionRefusedError()]) as tcp:
        desktop.stop_previous(1, "fixture")
        check(http.call_count == 1 and http.call_args[0][2:] == ("POST", "/shutdown") and tcp.call_count == 3,
              "旧实例收到关停回执后只等待 TCP 端口释放，退出中途断连也能完成重启")
    with tempfile.TemporaryDirectory(prefix="tt-desktop-test-") as tmp:
        app = Path(tmp) / "app"
        src = Path(ROOT)
        files = [src / name for name in ("start.sh", "trace_server.py", "gen_trace.py", "pricing.py", "scripts/VERSION")]
        for folder in ("core", "server", "sources"):
            files.extend((src / folder).glob("*.py"))
        for file in files:
            dest = app / file.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(file), str(dest))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = secrets.token_hex(16)
        env = dict(os.environ, TRACE_TOKEN=token, TRACE_PORT=str(port), TRACE_NO_BROWSER="1",
                   TRACE_LOG=tmp + "/service.log", TRACE_NO_UPDATE_CHECK="1", TRACE_MONITOR_URL=" ",
                   TRACE_PRIVACY_FILE=tmp + "/privacy.json", PYTHONUNBUFFERED="1")
        for var in ("WORKBUDDY_HOME", "CODEX_HOME", "ZCODE_HOME", "DSH_HOME", "AG_HOME", "OPENCODE_HOME"):
            env[var] = tmp + "/fixtures"
        cmd = [str(app / "start.sh"), "desktop"]

        def request(path, method="GET"):
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, path, headers={"Authorization": "Bearer " + token})
                res = conn.getresponse()
                assert res.status == 200
                return res.read(), res.getheader("X-Token-Trace-Source")
            finally:
                conn.close()

        def pid():
            return json.loads(request("/api/health")[0])["data"]["pid"]

        try:
            subprocess.run(cmd, env=env, check=True, stdout=subprocess.DEVNULL, timeout=20)
            initial_pid = pid()
            body, digest = request("/health")
            check(body == b"ok" and digest and len(digest) == 64, "运行实例通过已认证的探活返回源码指纹")
            source = app / "pricing.py"
            source.touch()
            (app / "README.md").write_text("docs", encoding="utf-8")
            subprocess.run(cmd[:1], env=env, check=True, stdout=subprocess.DEVNULL, timeout=20)
            check(pid() == initial_pid, "只改文档和源码 mtime 时桌面入口复用进程")
            good = source.read_bytes()
            source.write_bytes(good + b"\nif :\n")
            broken = subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            check(broken.returncode != 0 and pid() == initial_pid, "更新源码含语法错误时仍保留可用的旧实例")
            source.write_bytes(good)
            with source.open("a", encoding="utf-8") as f:
                f.write("\n# desktop test\n")
            check(request("/health")[1] == digest, "磁盘源码变化后，旧进程仍报告启动时的指纹")
            denied = subprocess.run(cmd, env=dict(env, TRACE_TOKEN=""), stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=10)
            check(denied.returncode != 0 and pid() == initial_pid, "令牌不匹配时旧进程继续运行")
            bad_log = subprocess.run(cmd, env=dict(env, TRACE_LOG=tmp), stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, timeout=10)
            check(bad_log.returncode != 0 and pid() == initial_pid, "无法打开指定启动日志时仍保留旧实例")
            clicks = [subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL) for _ in range(3)]
            exits = [p.wait(timeout=20) for p in clicks]
            starts = Path(env["TRACE_LOG"]).read_text(encoding="utf-8").count("服务已启动:")
            check(exits == [0, 0, 0] and pid() != initial_pid and starts == 2 and request("/health")[1] != digest,
                  "源码更新后的三次并发点击只启动一个新实例")
            home = request("/")[0]
            check(b'class="boot"' not in home and home == request("/?_desktop=1")[0],
                  "普通首页和旧版桌面链接都直接显示内容")
        finally:
            try:
                request("/shutdown", "POST")
            except OSError:
                pass


def main():
    demo_dir = None
    # 是否需要合成数据：只看 WorkBuddy 主源有没有 jsonl。不要在这里调
    # STORE.sessions()——它会连带触发外部源 import，把开发机上真实的
    # codex / antigravity 日志读进来，导致演示库被真实会话污染。
    import glob as _glob
    _wb = T.G.data_dir()
    has_wb = bool(_glob.glob(os.path.join(str(_wb), "projects", "*", "*.jsonl")))
    if not has_wb or os.environ.get("TRACE_SELFTEST_DEMO") == "1":
        import tempfile
        import atexit
        demo_dir = tempfile.mkdtemp(prefix="tt-selftest-demo-")
        # 双保险：正常路径在末尾 finally 清理；若在此之前抛异常，交给 atexit。
        atexit.register(lambda d=demo_dir: __import__("shutil").rmtree(d, ignore_errors=True))
        demo_wb = os.path.join(demo_dir, "workbuddy")  # Codex / DSH 演示源写在它的同级目录
        subprocess.run([sys.executable, "-B", os.path.join(ROOT, "scripts", "make_demo.py"), demo_wb],
                       check=True, timeout=60)
        os.environ["WORKBUDDY_HOME"] = demo_wb
        # 外部源模块在首次 scan 时才把 HOME 固化成模块常量，必须在第一次
        # STORE.sessions() 之前把它们指向演示目录下的空子目录。变量名以源码为准：
        # antigravity 读的是 AG_HOME（不是 ANTIGRAVITY_HOME）。
        for _var in ("CODEX_HOME", "ZCODE_HOME", "DSH_HOME", "AG_HOME", "OPENCODE_HOME"):
            _empty = os.path.join(demo_dir, "_empty_" + _var.lower())
            os.makedirs(_empty, exist_ok=True)
            os.environ[_var] = _empty
        T.STORE.sessions(refresh=True)

    print("== 静态一致性 ==")
    html_items = [r for r in T.ROUTE_SPEC if r["kind"] == "html"]
    api_items = [r for r in T.ROUTE_SPEC if r["kind"] == "api"]
    pats = [r["pattern"] for r in html_items]
    check(len(pats) == len(set(pats)), "ROUTE_SPEC 无重复 pattern")
    check([p for p, _ in T.HTML_ROUTES] == pats,
          "HTML_ROUTES 与声明逐条一致（%d 条）" % len(pats))
    check(all(callable(r["view"]) for r in html_items), "所有 view 可调用")
    check(len({r["sample"] for r in T.ROUTE_SPEC}) == len(T.ROUTE_SPEC),
          "sample 无重复（%d 项）" % len(T.ROUTE_SPEC))
    test_session_privacy()
    test_light_index()
    test_session_data()
    test_stop_launcher()
    test_status_launcher()
    test_desktop_launcher()

    print("== 发行脚本：版本号校验 ==")
    bad = subprocess.run([sys.executable, "-B", "scripts/build_deb.py", "../evil"],
                         cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         timeout=60)
    check(bad.returncode != 0,
          "build_deb.py 拒绝带路径的版本号，不会写出 dist/（exit=%d）" % bad.returncode)
    check(all("skills/token-trace" in open(os.path.join(ROOT, name), encoding="utf-8").read()
              for name in ("scripts/build_deb.sh", "scripts/build_deb.py")),
          "deb 两条构建路径（dpkg-deb / 纯 Python）都会打包 agent 技能")
    win_app = open(os.path.join(ROOT, "core", "windows_app.py"), encoding="utf-8").read()
    check('if action == "start":' in win_app and "cli.ready(port, token)" in win_app,
          "Windows 单文件 bat 支持无头 start")
    check('".shortcut-done"' in win_app and 'target = root / "TokenTrace.bat"' in win_app
          and 'root / "tt.cmd"' in win_app and 'register(root)' in win_app,
          "Windows 单文件首次双击自动创建桌面快捷方式（仅一次）")

    print("== 时间戳跨平台（Windows CRT 越界保护）==")
    check(T.fmt_ts(1780000000000).startswith("2026-"),
          "毫秒时间戳归一为 2026 年（修复前 Windows 抛 Errno 22）")
    check(T.fmt_ts(1780000000).startswith("2026-"),
          "秒级时间戳按同一口径渲染")
    check(all(T.fmt_ts(v) == "时间未知" for v in (0, -1, 1e15, 1.78e17, None, "x")),
          "零值 / 负值 / 越界 / 非数字退回「时间未知」")
    sessions_all = T.STORE.sessions()
    if sessions_all:
        ts_sid = max(sessions_all, key=lambda x: x["calls"])["id"]
        ts_views = [T.v_call({}, ts_sid, 1), T.v_compact({}, ts_sid), T.v_stats({})]
        check(all("58375" not in h for h in ts_views),
              "调用详情 / 压缩页 / 全局统计均无荒谬年份")
        check(bool(re.search(r"20\d{2}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", ts_views[0])),
              "调用详情渲染真实本地时间戳")
    else:
        check(False, "无可用会话进行时间戳渲染测试")

    print("== DSH 源：多帧 zstd 事件流 ==")
    try:
        import ctypes
        import shutil
        import tempfile
        from sources import dsh as D
        import sources._zstd as Z

        def _zpack(chunk):
            """压一帧 zstd：优先 CLI，退回 libzstd ctypes（无 zstd 命令的机器也能测）。"""
            try:
                return subprocess.run(["zstd", "-q", "-c"], input=chunk,
                                      stdout=subprocess.PIPE, check=True).stdout
            except FileNotFoundError:
                pass
            for cand in Z._candidates():
                try:
                    lib = ctypes.CDLL(cand)
                    lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
                    lib.ZSTD_compressBound.restype = ctypes.c_size_t
                    lib.ZSTD_compress.argtypes = [
                        ctypes.c_void_p, ctypes.c_size_t,
                        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
                    lib.ZSTD_compress.restype = ctypes.c_size_t
                    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
                    lib.ZSTD_isError.restype = ctypes.c_uint
                    dst = ctypes.create_string_buffer(lib.ZSTD_compressBound(len(chunk)))
                    n = lib.ZSTD_compress(dst, len(dst), chunk, len(chunk), 3)
                    if not lib.ZSTD_isError(n):
                        return dst.raw[:n]
                except (OSError, AttributeError):
                    continue
            raise FileNotFoundError("zstd")

        root = tempfile.mkdtemp(prefix="tt-dsh-")

        def _write(sid, events, ws="--ws--"):
            d = os.path.join(root, "sessions", ws, "session-" + sid)
            os.makedirs(d)
            lines = [json.dumps(e, ensure_ascii=False).encode() for e in events]
            # 两段各自压缩再拼接 = 两个独立 zstd 帧，复现「追加写入」
            blob = b"".join(_zpack(b"\n".join(c) + b"\n")
                            for c in (lines[:3], lines[3:]) if c)
            with open(os.path.join(d, "session.v4.jsonl.zstd"), "wb") as fh:
                fh.write(blob)

        ev = [
            {"type": "session", "version": 4, "id": "session-t1",
             "cwd": "/w", "delegationDepth": 0},
            {"type": "turn/start", "seq": 1, "time": 1780000000100, "data": {}},
            {"type": "user/message", "seq": 2, "time": 1780000000200,
             "data": {"content": "第一问"}},
            {"type": "assistant/message", "seq": 3, "time": 1780000001000,
             "data": {"message": {"source": {"model": "m1"},
                                  "content": [{"type": "thinking", "text": "想一下"},
                                              {"type": "text", "text": "答一"}]},
                      "usage": {"inputTokens": 10, "outputTokens": 5,
                                "cacheReadTokens": 100, "cacheWriteTokens": 0}}},
            {"type": "tool/call", "seq": 4, "time": 1780000001100,
             "data": {"name": "bash", "callId": "c1",
                      "arguments": "{\"cmd\":\"ls\"}"}},
            # 真实 DSH 的 tool/result：正文在 data.message.content，
            # callId 在 message.toolCallId / message.source.callId（data 顶层没有）
            {"type": "tool/result", "seq": 5, "time": 1780000001200,
             "data": {"turn": 1, "step": 1,
                      "message": {"role": "tool", "toolCallId": "c1",
                                  "source": {"kind": "tool", "callId": "c1"},
                                  "content": [{"type": "text", "text": "ok"}]}}},
            {"type": "turn/start", "seq": 6, "time": 1780000002000, "data": {}},
            {"type": "user/message", "seq": 7, "time": 1780000002100,
             "data": {"content": "第二问"}},
            {"type": "assistant/message", "seq": 8, "time": 1780000003000,
             "data": {"message": {"source": {"model": "m1"}, "content": "答二"},
                      "usage": {"inputTokens": 20, "outputTokens": 7,
                                "cacheReadTokens": 200, "cacheWriteTokens": 0}}},
        ]
        _write("t1", ev)
        sub_ev = [
            {"type": "session", "id": "session-t2", "cwd": "/w",
             "delegationDepth": 1, "parentSessionId": "session-t1"},
            {"type": "user/message", "time": 1780000000500,
             "data": {"content": "子代理问"}},
            {"type": "assistant/message", "time": 1780000000900,
             "data": {"message": {"source": {"model": "m2"}, "content": "子代理答"},
                      "usage": {"inputTokens": 3, "outputTokens": 2}}},
        ]
        _write("t2", sub_ev)
        _write("other", [{"type": "session", "id": "other", "cwd": "/x",
                          "delegationDepth": 0},
                         {"type": "user/message", "time": 1780000000100,
                          "data": {"content": "无关会话"}}], ws="--other--")
        old_home = D.DSH_HOME
        D.DSH_HOME = root
        D._PARSED.clear()
        try:
            ss = D.scan()
            check(len(ss) == 3, "dsh 多会话扫描：主 / 子代理 / 无关会话各一条")
            s = next(x for x in ss if x["id"] == "dsh-session-t1")
            check(s["pin"] == 330 and s["hit"] == 300 and s["pout"] == 12,
                  "dsh 用量映射：pin=input+cacheRead+cacheWrite、hit=cacheRead（%d/%d/%d）"
                  % (s["pin"], s["hit"], s["pout"]))
            check(s["turns"] == 2 and s["ai"] == "第一问",
                  "dsh 轮次按 turn/start 计数、标题取首条用户消息")
            check(sum(1 for _ in D.rows(os.path.join(
                root, "sessions", "--ws--", "session-t1", "session.v4.jsonl.zstd")))
                  == len(ev), "dsh 多帧文件完整解析（2 帧拼接，不是只解首帧）")
            ctx, calls, meta, turns = D.build("dsh://session-t1")
            check(len(calls) == 2 and calls[0]["tool"] == "bash",
                  "dsh build 的调用数与工具归属正确")
            check([b["k"] for b in ctx][:4] == ["user", "assistant", "tool_call", "tool_result"],
                  "dsh 块序列按事件顺序还原")
            check(len(calls[0]["out"]) == 2
                  and calls[0]["out"][0]["kind"] == "thinking"
                  and calls[0]["out"][-1]["text"] == "答一",
                  "dsh 助手回复写入 out（思考 + 回答），输出全文与搜索可用")
            check(any(b["l"] == "工具返回 · bash" for b in ctx),
                  "dsh tool/result 块标签带工具名，与 Codex / ZCode 一致")
            check(any(b["k"] == "tool_result" and b["t"] == "ok" for b in ctx),
                  "dsh tool/result 正文取 data.message.content（真实格式），不是空 {}")
            check(any(b["k"] == "tool_call" and b["t"] == '{"cmd":"ls"}' for b in ctx),
                  "dsh tool/call 参数取 data.arguments（真实格式），不是空 {}")
            rel, unmatched = T.subagent_relations(ss)
            check(any(x["id"] == "dsh-session-t2" for x in rel.get("dsh-session-t1", []))
                  and not unmatched,
                  "dsh 子代理 root/agent_reqs 建立父子关联，首页可自动折叠")
            seen = []
            orig_parse = D.parse

            def _spy(p, keep_ctx=True):
                seen.append(p)
                return orig_parse(p, keep_ctx=keep_ctx)

            D.parse = _spy
            try:
                sub_ctx, sub_calls, _m, _t = D.build("dsh://session-t2")
            finally:
                D.parse = orig_parse
            check(len(seen) == 1 and "session-t2" in seen[0],
                  "dsh build 只解压命中的会话，不扫全库（实际 %d 个）" % len(seen))
            check(bool(sub_calls) and bool(sub_calls[0]["out"])
                  and sub_calls[0]["out"][0]["text"] == "子代理答",
                  "dsh 子会话 build 的 out 非空")
        finally:
            D.DSH_HOME = old_home
            D._PARSED.clear()
            shutil.rmtree(root, ignore_errors=True)
    except FileNotFoundError:
        print("  SKIP 本机没有可用的 zstd 压缩器，跳过 DSH 多帧用例")

    print("== 启动临时服务 ==")
    # 跨重启偏好文件 perf-cache.json 必须始终隔离：真实目录模式下若沿用用户
    # ~/.config/token-trace/perf-cache.json，一旦用户曾开启磁盘缓存，零写盘断言
    # 就会失败，而 /perf 用例还会覆写用户真实偏好。用独立临时路径（文件不存在即
    # 默认零写盘），结束时统一清理。
    _perf_iso_dir = tempfile.mkdtemp(prefix="tt-perf-iso-")
    _test_perf_file = os.path.join(_perf_iso_dir, "perf-cache.json")
    _srv_env = dict(os.environ, TRACE_PERF_FILE=_test_perf_file)
    proc = subprocess.Popen(
        [sys.executable, "-B", "trace_server.py", "--port", str(PORT),
         "--no-update-check"],   # 自测不联网：同时验证这个开关确实生效
        cwd=ROOT, env=_srv_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ready = wait_for_test_server(proc, 60)
        check(ready, "端口 %d 服务就绪" % PORT)
        if not ready:
            return

        launcher = (["cmd.exe", "/d", "/c", r"windows\start.cmd"] if os.name == "nt"
                    else ["bash", "start.sh"])
        for port, expected in ((PORT, 0), (_unused_local_port(), 1)):
            status_proc = subprocess.run(launcher + ["status"], cwd=ROOT,
                                         env=dict(os.environ, TRACE_PORT=str(port), TRACE_TOKEN=""),
                                         capture_output=True, timeout=15)
            check(status_proc.returncode == expected,
                  "%s status 在%s端口返回 %d" %
                  (launcher[-1], "服务" if expected == 0 else "未监听", expected))
            if os.name == "nt":
                check(not status_proc.stderr.strip(), "Windows 源码启动器 status 无异常输出")

        st, body = get("/api/sessions")
        sessions = json.loads(body)["data"]
        sid = max(sessions, key=lambda s: s["calls"])["id"]
        print("  会话 %d 个，取最大会话 %s… 作样例" % (len(sessions), sid[:8]))

        print("== HTML 路由（状态码 / 体积 / 零脚本）==")
        # 零脚本按严格口径：除了 <script>，还要没有内联事件、javascript: URL、
        # 外链资源与非同源 <link>（避免靠 CDN 偷偷引入脚本或样式）；
        # 仅放行「性能优化」开启时的同源内容哈希样式表 /static/*.css 与纯页内锚点 rel="expect"。
        RE_EVENT = re.compile(rb"<[^>]+\son[a-z]+\s*=", re.I)
        RE_EXT = re.compile(rb"""(?:src|href)\s*=\s*["'](?:https?:)?//""", re.I)
        RE_LOCAL_CSS = re.compile(
            rb'<link\s+(?:rel="stylesheet"\s+href="/static/[a-z0-9_-]+\.css"'
            rb'|rel="expect"\s+blocking="render"\s+href="#[a-z0-9_-]+")>', re.I)
        RE_LINK = re.compile(rb"<link\b", re.I)
        for r in html_items:
            path = r["sample"].replace("{sid}", sid)
            st, body = get(path)
            sc = body.count(b"<script")
            # 同机工具互链与「检查更新」的 GitHub releases 都是用户主动点的
            # 导航链接，不属于「依赖外部资源」；抹掉再扫，避免误判成 CDN。
            scan = body.replace(b"http://127.0.0.1", b"loopback") \
                       .replace(b"http://localhost", b"loopback") \
                       .replace(T.RELEASES_URL.encode(), b"releases") \
                       .replace(T.ISSUES_URL.encode(), b"issues") \
                       .replace(T.ZHIHU_URL.encode(), b"zhihu") \
                       .replace(T.GITHUB_URL.encode(), b"github")
            scan_link = RE_LOCAL_CSS.sub(b"", scan)
            ev = len(RE_EVENT.findall(scan))
            ext = len(RE_EXT.findall(scan)) + len(RE_LINK.findall(scan_link))
            jsu = scan.lower().count(b"javascript:")
            m = re.search(rb"HTML ([\d.]+) KB", body)
            kb_ok = bool(m) and abs(float(m.group(1)) - len(body) / 1024.0) <= 0.15
            check(st == 200 and sc == 0 and ev == 0 and ext == 0 and jsu == 0
                  and len(body) <= MAX_HTML and kb_ok,
                  "%-34s %d %6.1f KB script=%d 事件=%d 外链=%d 页脚口径=%s" %
                  (path[:34], st, len(body) / 1024, sc, ev, ext,
                   "一致" if kb_ok else "偏差"))

        from core.demo_page import render as demo_page
        for lang in ("zh", "en"):
            st, body = get("/demo?lang=" + lang + "&sid=" + sid + "&q=ignore-test-marker")
            check(st == 200 and body == demo_page(lang == "en").encode("utf-8")
                  and b"ignore-test-marker" not in body and sid.encode() not in body,
                  "交接练习 %s 与离线文件相同，不混入实际会话或请求参数" % lang)

        print("== JSON API（统一信封）==")
        for r in api_items:
            path = r["sample"].replace("{sid}", sid)
            st, body = get(path)
            try:
                good = st == 200 and json.loads(body).get("ok") is True
            except Exception:
                good = False
            check(good, "%-48s %d" % (path[:48], st))

        print("== /api 文档与声明同步 ==")
        st, doc = get("/api")
        page = doc.decode("utf-8", "replace")
        missing = [r["route"] for r in T.ROUTE_SPEC
                   if html.escape(r["route"], quote=True) not in page]
        check(not missing, "%d 条路由/端点全部出现在 /api 文档页（缺失 %d）" %
              (len(T.ROUTE_SPEC), len(missing)))
        if missing:
            print("     缺失:", missing[:4])

        print("== /api/sessions 筛选 / 分页 / 投影 ==")
        st, all_body = get("/api/sessions")
        all_j = json.loads(all_body)
        all_rows = all_j["data"]
        n_all = len(all_rows)
        check(st == 200 and isinstance(all_rows, list) and n_all > 0
              and all_j["meta"]["total"] == n_all
              and all_j["meta"]["offset"] == 0 and all_j["meta"]["limit"] == 0
              and all_j["meta"]["has_more"] is False,
              "默认全量返回（data 仍为 list），分页元信息在 meta")
        wb_rows = [x for x in all_rows if (x.get("src") or "workbuddy") == "workbuddy"]
        check(bool(wb_rows) and any((x.get("cost") or 0) > 0 for x in wb_rows),
              "WorkBuddy 会话 cost 按刊例价估算非零（与文档口径一致）")
        st_g, body_g = get("/api/stats")
        gs_d = json.loads(body_g)["data"]
        s_cost = sum((x.get("cost") or 0.0) for x in all_rows)
        check(st_g == 200 and gs_d.get("cost", 0) > 0
              and abs(s_cost - gs_d["cost"])
              <= max(1e-9, abs(gs_d["cost"]) * 1e-9),
              "会话级 cost 求和与 /api/stats cost 同口径一致（¥%.4f）"
              % gs_d.get("cost", 0))
        meta_g = json.loads(body_g)["meta"]
        check(isinstance(meta_g.get("units"), dict)
              and "CNY (list-price estimate)" in meta_g["units"].get("cost", "")
              and meta_g["units"].get("pin") == "tokens"
              and "NOT CNY" in meta_g["units"].get("costly_blocks[].cost", "")
              and meta_g.get("scope", {}).get("call_time_filtered") is False,
              "/api/stats meta.units 给出字段量纲，meta.scope 明确不含调用时间筛选")
        ws_groups = {}
        for _x in all_rows:
            ws_groups.setdefault(_x.get("ws") or "", []).append(_x)
        ws_pick = min(ws_groups, key=lambda w: len(ws_groups[w]))
        exp_ws = ws_groups[ws_pick]
        st_ws, b_ws = get("/api/stats?ws=" + quote(ws_pick, safe=""))
        j_ws = json.loads(b_ws)
        _exp_ws_cost = sum((x.get("cost") or 0.0) for x in exp_ws)
        check(st_ws == 200
              and j_ws["meta"]["scope"]["session_filters"]["ws"] == ws_pick
              and j_ws["data"]["sessions"] == len(exp_ws)
              and abs(j_ws["data"]["cost"] - _exp_ws_cost)
              <= max(1e-9, abs(_exp_ws_cost) * 1e-9),
              "/api/stats?ws= 精确筛选工作区并与 /api/sessions 金额对账（%d/%d 会话）"
              % (len(exp_ws), n_all))
        st_none, b_none = get("/api/stats?ws=__no_such_ws__")
        j_none = json.loads(b_none)
        check(st_none == 200 and j_none["data"]["sessions"] == 0
              and j_none["data"]["pin"] == 0 and j_none["data"]["cost"] == 0,
              "/api/stats?ws=不存在工作区返回 0 会话且不串用全库缓存")
        _pick = max(all_rows, key=lambda x: x.get("mtime") or 0)
        _day = time.strftime("%Y-%m-%d", time.localtime(_pick.get("mtime") or 0))
        _lo, _hi = T._date_bounds_sec(_day, _day)
        exp_day = [x for x in all_rows
                   if _lo <= (x.get("mtime") or 0) < _hi]
        st_day, b_day = get("/api/stats?from=%s&to=%s" % (_day, _day))
        j_day = json.loads(b_day)
        _exp_day_cost = sum((x.get("cost") or 0.0) for x in exp_day)
        check(st_day == 200 and j_day["data"]["sessions"] == len(exp_day)
              and abs(j_day["data"]["cost"] - _exp_day_cost)
              <= max(1e-9, abs(_exp_day_cost) * 1e-9)
              and j_day["meta"]["scope"]["session_filters"]["from"] == _day
              and j_day["meta"]["scope"]["call_time_filtered"] is False,
              "/api/stats?from/to= 按会话 mtime 筛选整段会话（%s，%d 会话）"
              % (_day, len(exp_day)))
        # 同一索引先后切换筛选口径，防止复用上一个范围的统计缓存。
        def stats_html_matches(params, expected):
            query = urlencode(params)
            status, body = get("/stats?" + query)
            values = re.findall(r'<b class="kpi-value"[^>]*>([^<]+)</b>', body.decode())
            return (status == 200 and len(values) >= 9 and values[0] == T.nfmt(expected["sessions"])
                    and values[2] == T.nfmt(expected["calls"]) and values[8] == T.nfmt(expected["pin"])
                    and ('href="/api/stats?' + html.escape(query) + '"') in body.decode()
                    and 'name="stats-cal"' in body.decode())
        check(stats_html_matches({"from": _day, "to": _day}, j_day["data"])
              and stats_html_matches({"ws": "__no_such_ws__"}, j_none["data"])
              and stats_html_matches({"from": _day, "to": _day}, j_day["data"]),
              "全局统计网页与 JSON 按同一日期和工作区计算，切换范围不会串用缓存")
        st_bd1, _ = get("/api/stats?from=not-a-date")
        st_bd2, _ = get("/api/stats?from=2026-12-02&to=2026-12-01")
        check(st_bd1 == 400 and st_bd2 == 400,
              "/api/stats 非法日期与 from > to 返回 400（不静默忽略筛选）")
        wb0 = next((x for x in wb_rows if (x.get("cost") or 0) > 0), None)
        if wb0:
            sd0 = T.STORE.get(wb0["id"])
            direct0 = sum((T.pricing.cost_cny(c.get("model"), c.get("pin"),
                                              c.get("hit"), c.get("pout"),
                                              c.get("ts")) or 0.0)
                          for c in sd0["calls"])
            check(abs((wb0.get("cost") or 0.0) - direct0)
                  <= max(1e-9, abs(direct0) * 1e-9),
                  "WorkBuddy 会话 cost 等于逐调用 pricing.cost_cny 汇总（¥%.6f）"
                  % direct0)
        check(set(all_rows[0]) == set(T._PUBLIC_SESSION_FIELDS),
              "公开会话字段与 fields 投影白名单逐字段一致（%d 项）"
              % len(T._PUBLIC_SESSION_FIELDS))
        if n_all >= 2:
            st1, b1 = get("/api/sessions?limit=1&offset=0")
            st2, b2 = get("/api/sessions?limit=1&offset=1")
            j1, j2 = json.loads(b1), json.loads(b2)
            check(st1 == st2 == 200 and len(j1["data"]) == len(j2["data"]) == 1
                  and j1["data"][0]["id"] != j2["data"][0]["id"]
                  and j1["meta"]["total"] == n_all and j1["meta"]["has_more"] is True
                  and j1["meta"]["offset"] == 0 and j1["meta"]["limit"] == 1
                  and j2["meta"]["offset"] == 1,
                  "limit/offset 分页与 meta(total/offset/limit/has_more) 正确")
        first = max(all_rows, key=lambda x: x.get("mtime") or 0)
        ws_val = first.get("ws") or ""
        if ws_val:
            st, b = get("/api/sessions?" + urlencode({"ws": ws_val}))
            j = json.loads(b)
            check(st == 200 and j["data"] and all(x["ws"] == ws_val for x in j["data"])
                  and first["id"] in [x["id"] for x in j["data"]],
                  "ws 精确筛选生效")
        day = time.strftime("%Y-%m-%d", time.localtime(first["mtime"]))
        st, b = get("/api/sessions?" + urlencode({"from": day, "to": day}))
        j = json.loads(b)
        check(st == 200 and first["id"] in [x["id"] for x in j["data"]]
              and all(time.strftime("%Y-%m-%d", time.localtime(x["mtime"])) == day
                      for x in j["data"]),
              "from/to 按会话 mtime 的本地日期闭区间筛选")
        ms = next((x for x in all_rows if x.get("model")), None)
        if ms:
            st, b = get("/api/sessions?" + urlencode({"model": ms["model"]}))
            j = json.loads(b)
            check(st == 200 and ms["id"] in [x["id"] for x in j["data"]]
                  and all(T.G.canon_model(x.get("model") or "")
                          == T.G.canon_model(ms["model"]) for x in j["data"]),
                  "model 按主模型归一键筛选")
        st, b = get("/api/sessions?compact=1")
        j = json.loads(b)
        check(st == 200 and j["meta"]["compact"] is True
              and j["meta"]["total"] == n_all
              and all("days" not in x and "day_models" not in x for x in j["data"])
              and all("days" in x for x in all_rows[:1]),
              "compact=1 去掉 days/day_models，total 不变")
        st, b = get("/api/sessions?fields=id,calls&limit=2")
        j = json.loads(b)
        check(st == 200 and len(j["data"]) <= 2
              and all(set(x) == {"id", "calls"} and isinstance(x["calls"], int)
                      for x in j["data"]),
              "fields 投影只返回请求字段（id 恒保留）")
        st, b = get("/api/sessions?fields=id,not_a_field")
        check(st == 400 and json.loads(b).get("ok") is False
              and b"not_a_field" in b,
              "fields 白名单拒绝未知字段（400，不静默忽略）")
        st, b = get("/api/sessions?from=2026-13-99")
        st2, b2 = get("/api/sessions?from=2026-12-02&to=2026-12-01")
        check(st == 400 and st2 == 400
              and json.loads(b).get("ok") is False and json.loads(b2).get("ok") is False,
              "非法日期与 from > to 返回 400（不静默忽略筛选）")
        for badq in ("limit=-1", "limit=abc"):
            st, b = get("/api/sessions?" + badq)
            check(st == 400 and json.loads(b).get("ok") is False,
                  "非法 %s 返回 400（不静默夹成全量）" % badq)

        print("== /api/s/<sid>/diagnose ==")
        st, body = get("/api/s/%s/diagnose" % sid)
        dj = json.loads(body)
        ddat = dj.get("data") or {}
        dq = ddat.get("data_quality") or {}
        check(st == 200 and dj.get("ok") is True
              and dj.get("meta", {}).get("detail") == 0
              and dq.get("store_get") == 0 and dq.get("full") is False
              and dq.get("degraded") is False,
              "detail=0 默认纯内存（store_get=0），不触发全文解析")
        st_s, body_s = get("/api/s/%s" % sid)
        sj = json.loads(body_s)["data"]
        check(st_s == 200 and all(
                  ddat.get("stats", {}).get(k) == sj["stats"].get(k)
                  for k in ("calls", "pin", "hit", "pout", "credit")),
              "detail=0 stats 与 /api/s/<sid> 同口径（calls/pin/hit/pout/credit）")
        cache_d = ddat.get("cache") or {}
        last_r, prev_r = cache_d.get("last_rate"), cache_d.get("prev_rate")
        check(dq.get("rows_c") is True and isinstance(last_r, (int, float))
              and 0.0 <= last_r <= 1.0
              and (prev_r is None or 0.0 <= prev_r <= 1.0)
              and (cache_d.get("delta") is None
                   or abs(cache_d["delta"] - (last_r - prev_r)) < 1e-9),
              "rows_c 给出最近两次计费调用的 last_rate / prev_rate / delta")
        st1, body1 = get("/api/s/%s/diagnose?detail=1" % sid)
        dj1 = json.loads(body1)
        d1 = dj1.get("data") or {}
        check(st1 == 200 and dj1.get("ok") is True
              and dj1.get("meta", {}).get("detail") == 1
              and (d1.get("data_quality") or {}).get("store_get") == 1
              and (d1.get("data_quality") or {}).get("full") is True
              and isinstance(d1.get("compaction_view"), list)
              and d1.get("stats", {}).get("pin") == ddat.get("stats", {}).get("pin"),
              "detail=1 才解析全文，返回压缩校验表且 stats 与 detail=0 一致")
        drop = d1.get("drop") or {}
        check(drop.get("estimated") is True
              and isinstance(drop.get("new_blocks"), list)
              and len(drop["new_blocks"]) <= 3
              and all("idx" in x and "est" in x and "est_basis" in x
                      for x in drop["new_blocks"]),
              "骤降点新增块按块估算并标注 estimated / est_basis（最多 3 个）")

        print("== 压缩感知统计（方向性 / 不变式）==")
        compact_sessions = [s for s in sessions if T.STORE.get(s["id"])["compacts"]]
        plain = [s for s in sessions if not T.STORE.get(s["id"])["compacts"]]
        check(bool(compact_sessions), "存在发生压缩的会话（%d 个）" % len(compact_sessions))
        if compact_sessions:
            cd = T.STORE.get(compact_sessions[0]["id"])
            rows = T.compact_rows(cd)
            check(bool(rows) and all(r.get("consistent") for r in rows),
                  "压缩点可见字数与真实 pin 同方向（%d/%d 一致）" %
                  (sum(1 for r in rows if r.get("consistent")), len(rows)))
            check(all(r["after"]["chars_new"] < r["after"]["chars_old"] for r in rows
                      if r.get("after")),
                  "压缩后可见字数低于修正前旧口径")
            # 旧口径在压缩点必须反向（这是修复前的 bug）
            check(all(r.get("chars_old_delta_pct", 0) > 0 for r in rows),
                  "修正前旧口径确实在压缩点上涨（复现原缺陷）")
            # 块不删、索引不变、全文仍可达
            c0 = cd["compacts"][0]["at"]
            check(c0 < len(cd["ctx"]) and all(b["n"] >= 0 for b in cd["ctx"]),
                  "旧块未删除，块索引连续（%d 块）" % len(cd["ctx"]))
            st, body = get("/s/%s/b/%d" % (compact_sessions[0]["id"], c0 - 1))
            check(st == 200, "压缩前的旧块 #%d 全文仍可打开 %d" % (c0 - 1, st))
            # 可见区间外块不计入任何状态
            seq_after = rows[0]["after_seq"]
            o = T.call_outline(cd, seq_after - 1)
            check(o["lo"] > 0 and o["n"] < o["hi"],
                  "压缩后调用 #%d 区间 [%d,%d) 生效" % (seq_after, o["lo"], o["hi"]))
            check(T.call_state(cd, seq_after - 1, 0) is None,
                  "退役块在该次调用返回 None（不计 hit/miss）")
            # 真实 usage 未被改动
            st, body = get("/api/s/%s/compact" % compact_sessions[0]["id"])
            j = json.loads(body)
            check(st == 200 and j["ok"] and j["data"]["consistent"] == len(rows),
                  "/api/s/<sid>/compact 信封与一致数正确")
            # 同进程独立累加 rawUsage 原值：既真正验证「账单没被压缩修正改动」，
            # 也避免服务子进程与主进程在会话文件仍被写入时解析出不同快照而偶发误报。
            # DSH 等来源的 path 是 dsh://<sid> 伪路径；优先当前会话，否则换一个本地文件来源。
            src_cd = cd if os.path.isfile(cd["s"].get("path") or "") else next(
                (d for d in (T.STORE.get(s["id"]) for s in compact_sessions)
                 if os.path.isfile(d["s"].get("path") or "")), None)
            if src_cd:
                raw_pin = 0
                with open(src_cd["s"]["path"], encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        tp = rec.get("type")
                        if tp != "function_call" and not (
                                tp == "message" and rec.get("role") == "assistant"):
                            continue
                        prov = rec.get("providerData") or {}
                        ru, u = prov.get("rawUsage") or {}, prov.get("usage") or {}
                        raw_pin += ru.get("prompt_tokens") or u.get("inputTokens") or 0
                check(raw_pin == src_cd["stats"]["pin"],
                      "真实累计输入 token 等于 rawUsage 原值累加（未被统计修正影响）")
            else:
                print("  SKIP 无本地 JSONL 压缩会话，跳过 rawUsage 原值累加核对")
        if plain:
            pd = T.STORE.get(plain[0]["id"])
            check(all(c.get("vf", 0) == 0 for c in pd["calls"]),
                  "未压缩会话 vf 全为 0（口径完全不变）")

        print("== 分页越界一致性 ==")
        # 越界检索词从样例会话正文里现取，保证真实库与合成演示库都必定命中：
        # 写死 "token" 时演示数据讲的是 checkout 排查、不含该词，第 1 页即 0 行，
        # 会把「越界不空表」误判成失败。
        probe_term = ""
        for _b in T.STORE.get(sid)["ctx"]:
            _m = re.search(r"[A-Za-z]{4,}", _b.get("t") or "")
            if _m:
                probe_term = _m.group(0)
                break
        if not probe_term:   # 纯中文会话退而求其次：取一个双字词，find 下限是 2 字
            _m = re.search(r"[\u4e00-\u9fff]{2,}", " ".join(
                (_b.get("t") or "") for _b in T.STORE.get(sid)["ctx"]))
            probe_term = _m.group(0)[:4] if _m else ""
        check(bool(probe_term), "从样例会话正文取到越界检索词（%s）" % probe_term)
        paged = ["/s/{sid}?view=calls&p=999", "/s/{sid}/c/1?p=999",
                 "/s/{sid}/t/1?p=999",
                 "/find?q=%s&p=999" % probe_term, "/tools?p=999",
                 "/s/{sid}/trend?p=999", "/?p=999"]
        for path in paged:
            st, body = get(path.replace("{sid}", sid))
            rows = body.count(b'class="row') + body.count(b'class="trow')
            check(st == 200 and rows > 0,
                  "%-40s %d 数据行=%d（越界不空表）" %
                  (path[:40], st, rows))

        print("== 首页：放大索引 / 空库 / 缓存自适应 ==")
        orig_store = T.STORE

        class _FakeStore(object):
            """只实现 v_index 需要的最小接口，用来放大索引而不碰真实数据。"""
            def __init__(self, ss):
                self._ss = ss
                self.cap = 32
                self.privacy = T.PrivacyRules()

            def sessions(self, refresh=False, light_ok=False, stale_ok=False):
                return self._ss

            def get(self, sid):
                raise KeyError(sid)

        def _sess(i):
            return {"id": "sid-%04d-abcd" % i, "path": "p",
                    "ws": "D:/ws/g%d/p%d" % (i % 3, i % 5), "title": "会话 %d" % i,
                    "model": "m%d" % (i % 3), "models": {"m%d" % (i % 3): 1000 + i},
                    "mtime": time.time() - i * 3600, "calls": 10, "turns": 5,
                    "pin": 1000 + i, "pout": 500, "credit": 1.5, "meta_ok": True,
                    "is_sub": False, "agent": "", "agent_calls": 0,
                    "first_ts": 0, "root": ""}

        try:
            for n in (33, 132, 400):
                T.STORE = _FakeStore([_sess(i) for i in range(n)])
                h = T.v_index({}).encode("utf-8")
                rows = h.count(b'class="row')
                has_pager = b'class="pager"' in h
                check(len(h) <= MAX_HTML and has_pager == (n > T.PAGE_SESSIONS)
                      and rows <= T.PAGE_SESSIONS and h.count(b'class="session-list"') == 1
                      and b'<div class="session-list"><div class="workspace-group">' in h,
                      "放大索引 %3d 会话：首页 %5.1f KB / 本页 %d 行 / 分页=%s"
                      % (n, len(h) / 1024.0, rows, "有" if has_pager else "单页隐藏"))

            # 长分组（32 个会话同工作区）：不再输出无效的 .workspace-group 内联 contain-intrinsic-size。
            T.STORE = _FakeStore([dict(_sess(i), ws="D:/ws/big") for i in range(32)])
            h_big = T.v_index({})
            check('<div class="workspace-group">' in h_big
                  and 'workspace-group" style="contain-intrinsic-size' not in h_big
                  and h_big.count('class="session-row"') == 32,
                  "长分组（32 会话）正常渲染且不带无效内联 contain-intrinsic-size")

            T.STORE = _FakeStore([])
            h = T.v_index({})
            h_css = h + "".join(
                T._STATIC_CSS_FILES[u][0].decode("utf-8")
                for u in re.findall(r'<link rel="stylesheet" href="(/static/[^"]+)"', h)
                if u in T._STATIC_CSS_FILES)
            check(".hero{" in h_css and ".toolbar{display" in h_css and ".kpi{" in h_css
                  and 'class="session-list"' not in h,
                  "空库首页仍注入 CSS_INDEX（hero / toolbar / kpi 不裸样式）")

            # 缓存自适应：cap 必须覆盖全部会话（否则全库统计每轮都被 LRU 冲掉）
            st = T.Store(0)
            st._index = [{"id": "s%d" % i, "path": "p", "ws": "w", "mtime": 0}
                         for i in range(33)]
            st._index_at = time.time() + 9999
            st.sessions()
            check(st.cap >= 33, "自适应缓存覆盖全部会话（cap=%d / 33）" % st.cap)
            check(T.CACHE_SESSIONS == 0,
                  "默认 --cache 为自适应（0），不是写死的固定值")

            # 分组标题必须用全量统计：60 个会话同一工作区分两页，
            # 两页的标题都应写 60 个会话 / 90.0 分，只有「本页 N」不同。
            same = []
            for i in range(60):
                s = _sess(i)
                s["ws"] = "D:/ws/same/p1"
                s["credit"] = 1.5
                same.append(s)
            T.STORE = _FakeStore(same)
            p0 = T.v_index({"p": ["0"]})
            p1 = T.v_index({"p": ["1"]})
            n1 = min(T.PAGE_SESSIONS, 60)
            n2 = 60 - n1
            check(n2 > 0 and "60 个会话 · 90.0 分" in p0 and "本页 %d" % n1 in p0,
                  "分页第 1 页：分组标题用全量（60 个会话 · 90.0 分 · 本页 %d）" % n1)
            check(n2 > 0 and "60 个会话 · 90.0 分" in p1 and "本页 %d" % n2 in p1,
                  "分页第 2 页：标题口径一致（60 个会话 · 90.0 分 · 本页 %d）" % n2)

            # 首页时间范围筛选：默认「全部」控件 + 自定义起止日历；筛选后 KPI / 列表跟随
            _td = datetime.date.today()
            _mon0 = _td.replace(day=1).isoformat()
            _all = T.v_index({})
            check('class="timebar"' in _all and 'name="index-cal"' in _all
                  and "全部" in _all and "起始日期" in _all and "结束日期" in _all,
                  "首页页眉提供时间范围控件（默认全部 + 自定义起止日历，零脚本）")
            future = T.v_index({"from": ["2099-01-01"], "to": ["2099-12-31"]})
            check("会话数0" in future
                  and 'class="session-list"' not in future,
                  "首页自定义范围按调用日筛选，范围外无会话时 KPI 归零")
            kept = T.v_index({"from": [_mon0], "to": [_td.isoformat()]})
            check("from=" + _mon0 in kept and "to=" + _td.isoformat() in kept,
                  "首页时间范围在排序 / 平台 / 清除链接中保留")
        finally:
            T.STORE = orig_store

        print("== 全库画像：按平台拼接环 ==")
        import gen_trace as G
        k1, _ = G.model_bucket({"model": "deepseek-v4.1-flash",
                                "requestModelName": "DeepSeek-V4.1-Flash"})
        k2, _ = G.model_bucket({"model": "deepseek-v4.1-flash",
                                "requestModelName": "Deepseek-V4.1-Flash"})
        k3, _ = G.model_bucket({"requestModelName": "deepseek-v4.1-flash"})
        check(k1 == k2 == k3 == "deepseek-v4.1-flash",
              "model_bucket 按底层 ID 分组，三种展示名写法同组")
        merged = G.merge_model_counter({"DeepSeek-V4.1-Flash": 500,
                                        "Deepseek-V4.1-Flash": 200,
                                        "deepseek-v4.1-flash": 50,
                                        "Hy4": 200, "Hy4 preview": 50})
        check(len(merged) == 3 and merged.get("DeepSeek-V4.1-Flash") == 750,
              "merge 合并为 750 token 并保留得票最多的展示名（%d 组）" % len(merged))

        def _plat(sid, src, pin, day):
            return {"id": sid, "ws": "D:/x/y", "title": "t", "model": "m",
                    "mtime": time.time(), "calls": 1, "turns": 1,
                    "pin": pin, "pout": 1, "credit": 0.1, "src": src,
                    "days": {day: [pin, 1]}}

        today = time.strftime("%Y-%m-%d", time.localtime())
        tri = [_plat("a", "workbuddy", 600, today),
               _plat("b", "zcode", 300, today),
               _plat("c", "codex", 100, today)]
        ov = T.index_overview(tri)
        names = re.findall(r'<span class="g">(.*?)</span>', ov)
        check(names == ["WorkBuddy", "ZCode", "Codex"],
              "构成环改为按平台拼接三段，不再按跨平台模型聚合（%s）" % names)
        shuffled = T.index_overview(list(reversed(tri)))
        names_shuf = re.findall(r'<span class="g">(.*?)</span>', shuffled)
        check(names_shuf == ["WorkBuddy", "ZCode", "Codex"],
              "平台环图例按输入 token 降序，与单平台按模型环一致（%s）" % names_shuf)
        pcts = [float(x) for x in re.findall(r"<em>([\d.]+)%</em>", ov)]
        check(len(pcts) == 3 and abs(sum(pcts) - 100) < 0.15
              and abs(pcts[0] - 60) < 0.15,
              "平台环图例合计 100%% 且按输入 token 占比（%s）" % pcts)
        ovx = T.index_overview(tri + [_plat("d", "mystery", 200, today)])
        pctsx = [float(x) for x in re.findall(r"<em>([\d.]+)%</em>", ovx)]
        check("其他" in ovx and len(pctsx) == 4 and abs(sum(pctsx) - 100) < 0.15,
              "未知来源归「其他」，环仍闭合到 100%%（%s）" % pctsx)
        names_x = re.findall(r'<span class="g">(.*?)</span>', ovx)
        check(names_x[-1] == "其他",
              "「其他」固定排在末尾，与单平台环的合并尾部一致（%s）" % names_x)
        ovm = T.index_overview(tri, focus="zcode")
        check("按模型 · 输入 token" in ovm and "近 3 个月" in ovm
              and "按平台 · 输入 token" not in ovm and "ZCode 平台内" in ovm,
              "单平台视图回到按模型环 + 平台色月历，不再做平台拼接")
        wb_models = {"DeepSeek-V4.1-Flash": 1621600, "Hy4 flash": 1076900,
                     "Hy4": 686200, "Ling-3.2-flash": 91400, "Hy3": 45800,
                     "model-a": 5100, "model-b": 4100, "model-c": 3300}
        wb_session = _plat("wb-ring", "workbuddy", sum(wb_models.values()), today)
        wb_session["models"] = wb_models
        wb_overview = T.index_overview([wb_session], focus="workbuddy")
        wb_svg = re.search(r'<div class="donut".*?</div></div>', wb_overview).group()
        check("conic-gradient(" in wb_svg
              and len(re.findall(r'var\(--p\d+\)|#[0-9a-fA-F]{3,8}', wb_svg)) == 5
              and "<path " not in wb_svg and "stroke-dasharray" not in wb_svg
              and "dmask" not in wb_overview
              and "其他 4 个模型" in wb_overview
              and "45.9%" in wb_overview and "1.6%" in wb_overview,
              "模型数超 5 时合并尾部为「其他 N 个模型」，图例固定 <=5 行、纯 conic-gradient 无 SVG 弧线粘连且保留真实占比")
        wb_five = {"m1": 5000, "m2": 3000, "m3": 1500, "m4": 450, "m5": 50}
        s_five = _plat("wb-five", "workbuddy", sum(wb_five.values()), today)
        s_five["models"] = wb_five
        ov_five = T.index_overview([s_five], focus="workbuddy")
        check("其他" not in ov_five and "m5" in ov_five,
              "模型数 <=5 时全部直接展示，不无谓折出「其他 1 个模型」")
        check(T.kpi_cols(15) == 5
              and 'grid-column:span 2' in T.kpi([("k%d" % i, str(i)) for i in range(17)]),
              "KPI 网格对齐：15 项排 5×3，17 项尾格自动跨 2 列不留空洞")

        print("== 全库画像：月历热力图（连续色） ==")
        check("<polyline" not in ov and "<svg class=\"spark\"" not in ov,
              "折线图已整体换成热力图，不再输出 polyline")
        check(ov.count('<div class="cal-m">') == T.CAL_MONTHS
              and len(re.findall(r'<div class="cal-c', ov)) == 42 * T.CAL_MONTHS,
              "按自然月分块、每月 7×6 方格（%d 块 / %d 格）"
              % (ov.count('<div class="cal-m">'),
                 len(re.findall(r'<div class="cal-c', ov))))
        tips = re.findall(r'<div class="cal-c" data-tip="([^"]+)"', ov)
        check(all("&#10;" in t for t in tips) and
              any(t.startswith(today) and "WorkBuddy" in t for t in tips),
              "每格都有「日期 + 合计 + 平台拆分」气泡（%d 格）" % len(tips))
        check(any(t.endswith("无记录") for t in tips),
              "没有会话的那天留空格（--track 底），不写成 0 token")
        _today_d = datetime.date(*time.localtime()[:3])
        _has_future = (_today_d + datetime.timedelta(days=1)).month == _today_d.month
        check('class="cal-c pad"' in ov and (not _has_future or 'class="cal-c fut"' in ov)
              and '.cal-c.pad,.cal-c.fut{background:transparent}' in T.CSS_VIZ,
              "本月未到与月初补位都只占位、不显示任何底色或边框")
        check('.cal-c.fut{background:transparent;box-shadow' not in T.CSS_VIZ,
              "未来日期不再画细边空心框，月末不会多出一片空心格")
        # 自定义时间范围：月历恒为 CAL_MONTHS 个自然月（保持格子定宽 14px 不缩放），
        # 范围外日期用 .cal-c.out 棋盘马赛克区分；完全无交集时窗口平移到范围右端。
        _td = datetime.date.today()
        _mon0 = _td.replace(day=1).strftime("%Y-%m")
        _mon1 = (_td.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")
        _mon2 = (_td.replace(day=1) - datetime.timedelta(days=32)).replace(day=1).strftime("%Y-%m")
        ov_r = T.index_overview(tri, dfrom=_mon0 + "-01", dto=_td.isoformat())
        check(ov_r.count('<div class="cal-m">') == T.CAL_MONTHS
              and len(re.findall(r'<div class="cal-c', ov_r)) == 42 * T.CAL_MONTHS
              and 'class="cal-c out"' in ov_r,
              "索引页月历在自定义范围下保持固定 %d 个月并以马赛克标示范围外日期"
              % T.CAL_MONTHS)
        ov_m = T.index_overview(tri, focus="zcode", dfrom=_mon1 + "-01", dto=_td.isoformat())
        check(ov_m.count('<div class="cal-m">') == T.CAL_MONTHS
              and 'class="cal-c out"' in ov_m,
              "单平台月历同样保持固定 %d 个月并标示范围外日期" % T.CAL_MONTHS)
        ov_old = T.index_overview(tri, dfrom="2020-01-01", dto="2020-01-31")
        check(ov_old.count('<div class="cal-m">') == T.CAL_MONTHS
              and "2019年11月起" in ov_old and ">1月<em>" in ov_old,
              "筛选范围与近 3 个月无交集时，月历窗口平移到范围右端")
        fold = T._workspace_cell(tri, sum(s["pin"] for s in tri))
        check(fold.count('<span class="wsl l') == 3
              and '个 parent 目录' in fold and '个工作区' in fold
              and '个会话' in fold and '<span class="wsfold-t">' not in fold,
              "工作区折叠摘要分三行树状展示（parent → 工作区 → 会话），不再挤成一行")
        check(ov.count('<div class="ovbody">') == 3
              and 'class="wsdist"' in ov and 'class="wsband"' in ov
              and '.ovbody{flex:1' in T.CSS_INDEX,
              "三列从标题下方对齐，右列按 parent 目录显示会话分布带")
        check('wspeek' not in ov and 'wspk' not in fold,
              "折叠态不再塞截断目录名的紧凑树预览")
        segs = re.findall(r'data-tip="[^"]*&#10;(\d+) 个会话"', fold)
        check(segs and all(int(n) > 0 for n in segs),
              "分布带每段都给绝对会话数（%d 段）" % len(segs))
        index = T.page("会话索引", [("索引", "")], wb_overview, need=("index",))
        check('class="boot"' not in index and '<script' not in index and '服务端渲染' in index,
              "单平台首页直接展示内容，渲染保持零脚本")
        check('<div class="donut-arcs"' in wb_svg and "animation-delay" not in wb_svg
              and "stroke-dasharray" not in wb_svg and "stroke-dashoffset" not in wb_svg
              and "@property --tt-sweep" in T.CSS_VIZ
              and "animation:tt-ring-sweep" in T.CSS_VIZ,
              "环图改纯 CSS conic-gradient + @property --tt-sweep 扫圈动画，彻底消除 SVG 大圆弧粘连线风险")
        check(":root{view-transition-name:none}" in T.CSS
              and "html{scrollbar-gutter:stable}" in T.CSS
              and "::view-transition-old(trace-overview){animation:tt-overview-out .18s" in T.CSS
              and "::view-transition-new(trace-overview){animation:tt-overview-in .52s .08s" in T.CSS
              and "::view-transition-old(.metric-value):only-child{animation:tt-value-out .18s" in T.CSS
              and "::view-transition-new(.metric-value):only-child{animation:tt-value-in .48s .1s" in T.CSS
              and ":root:active-view-transition .ovgrid .donut-arcs" not in T.CSS
              and "@keyframes tt-ring-sweep{from{--tt-sweep:0deg}to{--tt-sweep:360deg}}" in T.CSS_VIZ
              and "clip-path:polygon" not in T.CSS_VIZ
              and "#ttboot.now~.wrap .ovgrid .donut-arcs{animation:tt-ring-sweep .62s .24s" in T.BOOT_OFF
              and "#ttboot.now~.wrap .hero .kpi b.kpi-value{animation:tt-kpi-in" in T.BOOT_OFF
              and "#ttboot.now~.wrap .ovgrid .cal-m{animation:tt-kpi-in" in T.BOOT_OFF
              and "@starting-style{.hero{opacity:.52;" in T.CSS_INDEX
              and ".session-row{display:grid;" in T.CSS_INDEX
              and "contain:layout style paint;content-visibility:auto;contain-intrinsic-size:auto 54px" in T._squeeze_css(T.CSS_INDEX)
              and ".row.srow{display:block;padding:9px 12px;content-visibility:visible}" in T.CSS
              and ".row:hover{border-color:var(--accent);background:var(--panel);color:var(--fg);box-shadow:none}" in T.CSS
              and ".subtree{contain:layout style}" in T.CSS_INDEX
              and "var(--page-motion-duration)" in T.CSS_INDEX
              and "dmask" not in T.CSS_INDEX
              and "animation-trigger:" not in T.CSS_INDEX
              and "::view-transition-new(root)" not in T.CSS,
              "跨文档视图过渡与环图扫圈同拍起步收尾（无延迟重扫）、冷启动环图同步收尾、首页行离屏跳过 54px 对齐实高且悬停无阴影重绘")
        boot_h = T.boot_page_head("会话索引", [("索引", "")], "加载中")
        stream_h = T.page_head_block("会话详情", [("索引", "/"), ("详情", "")], "加载中")
        from_hd = T.page_from_header(index)
        check('<link rel="expect" blocking="render" href="#tt-ready">' in index
              and index.index('rel="expect"') < index.index("</title>")
              and '<span id="tt-ready" hidden></span><footer>' in index
              and 'rel="expect"' not in boot_h
              and 'rel="expect"' not in stream_h
              and 'rel="expect"' not in from_hd,
              "整页声明 rel=expect 渲染阻塞锚点防大页半截绘制闪屏，且不进入流式加载骨架")
        before_values = T.kpi([("会话", "200"), ("工作区", "28"), ("WB 积分", "62.6")],
                              animate_values=True)
        next_values = T.kpi([("会话", "199"), ("工作区", "28"), ("累计积分", "62.6")],
                            animate_values=True)
        old_keys, new_keys = (re.findall(r'--metric-name:(stat-[0-9a-f]+)', h)
                              for h in (before_values, next_values))
        check(len(old_keys) == len(new_keys) == 3 and old_keys[0] != new_keys[0]
              and old_keys[1:] == new_keys[1:] and ">199</b><span>会话</span>" in next_values,
              "数值快照按标签和值匹配，变化的数值可独立切换，DOM 使用最终读数")

        print("== 版本与更新提示（L1） ==")
        ver_file = open("scripts/VERSION", encoding="utf-8").read().strip()
        check(T.APP_VERSION == ver_file,
              "版本号取自 scripts/VERSION（%s），代码里不另存常量" % T.APP_VERSION)
        check(T._ver_key("1.4.10") > T._ver_key("1.4.9")
              and T._ver_key("v1.5.0") > T._ver_key("1.4.99")
              and T._ver_key("1.4") == T._ver_key("1.4.0")
              and T._ver_key("dev") is None,
              "版本按数字段比较：1.4.10 > 1.4.9；dev 不参与比较")
        check(T._ver_key("2.1.0") == T._ver_key("2.1.0.0")
              and T._ver_key("2.1.0") > T._ver_key("2.1.0-exp")
              and T._ver_key("2.1.0") > T._ver_key("2.0.0.3-exp")
              and T._ver_key("2.0.0") > T._ver_key("2.0.0-exp"),
              "预发布比较：同数字正式版严格大于 -exp，四段与三段归一")
        check(T.UPDATE["state"] == "off",
              "导入模块不联网：更新只在页眉开关开启后或 /check 时才查")
        check(T.UPDATE["auto"] is False,
              "新安装默认关闭自动检查更新（零写盘，不记住上次选择）")
        saved = dict(T.UPDATE)
        try:
            T.UPDATE.update(state="ok", latest="", url="", at=0.0, error="",
                            auto=True)
            quiet = T.page("索引", [("索引", "")], "<p>x</p>")
            check('class="upd"' not in quiet and not T.update_newer(),
                  "没查到新版本时不出现提示条")
            check('class="updbox"' in quiet
                  and '<span class="sw-t">自动检查更新</span>' in quiet
                  and 'action="/update-toggle"' in quiet
                  and 'name="on" value="0"' in quiet
                  and 'aria-checked="true"' in quiet,
                  "开启态点一下即关，零脚本 POST 表单")
            check('class="hd-top"' in quiet
                  and quiet.index('class="updbox"') < quiet.index('class="hdrow"')
                  and 'class="hdrow"' in quiet,
                  "更新控件独占页眉右上角（面包屑行），与平台切换分行")
            css = T._squeeze_css(T.CSS)
            check('<form class="act-form" method="post" action="/check">'
                  '<button class="upd-ver" type="submit" '
                  'title="主动比对版本：检查后在本页弹出结果浮窗">检查更新</button></form>' in quiet
                  and "版本检查 ↗" not in quiet,
                  "「检查更新」无箭头，同窗口走 POST /check 检查并弹出结果浮窗")
            check('id="upd-result"' in quiet
                  and ".upd-result:target{display:flex}" in css
                  and "已是最新版本" in quiet
                  and 'class="upd-scrim" href="#"' in quiet,
                  "结果浮窗复用 :target 显隐与确认层皮肤，无脚本、可点遮罩关闭")
            check("calc(100% - 20px)" in T._squeeze_css(".box { width: calc(100% - 20px); }")
                  and "calc(100% + 20px)" in T._squeeze_css(".box { width: calc(100% + 20px); }"),
                  "_squeeze_css 保留 calc() 运算符两侧空格")
            check('id="upd-confirm"' in quiet
                  and "可能消耗少量流量（每次约几KB）" in quiet
                  and "不会上传任何本地数据" in quiet
                  and "是否确定开启？" in quiet
                  and '.upd-modal:target{display:flex}' in css,
                  "开启前弹确认层：说明流量与隐私，纯 CSS :target 显隐")
            check('class="upd-scrim" href="#"' in quiet
                  and 'class="upd-eyebrow"' in quiet
                  and 'class="upd-title"' in quiet
                  and ".upd-scrim{position:absolute;inset:0;background:#0009;" in css
                  and "backdrop-filter:blur(4px)" in css
                  and "@keyframes updRise" in css
                  and ".upd-scrim,.upd-card{animation:none}" in css,
                  "确认层重做：可点遮罩关闭、轻模糊与克制上浮，减弱动态偏好下停动画")
            check(quiet.index('href="#">取消</a>')
                  < quiet.index('action="/update-toggle"><input type="hidden" name="on" value="1"><button class="btn on" type="submit">确定开启</button>')
                  and ".upd-acts .btn{font-size:12px;padding:6px 16px;" in css,
                  "确认层按钮分层：取消在前，实心主按钮「确定开启」在右")
            check('<details class="cfg">' in quiet
                  and 'class="hd-ver"' in quiet
                  and ('>v%s</span>' % T.APP_VERSION) in quiet
                  and quiet.index('class="hd-ver"') < quiet.index('<details class="cfg">')
                  and 'class="cfg-btn"' in quiet
                  and 'class="cfg-gear"' in quiet
                  and 'class="cfg-pop"' in quiet
                  and quiet.index('class="cfg-item perf-ctl"') < quiet.index('href="/perf"')
                  and quiet.index('href="/perf"') < quiet.index('自动检查更新')
                  and quiet.index('自动检查更新') < quiet.index('class="upd-ver"')
                  and 'class="upd-cur" title="当前运行的版本">当前版本 '
                      '<code>v%s</code></span>' % T.APP_VERSION in quiet
                  and T.ISSUES_URL in quiet and ">使用反馈</span>" in quiet
                  and 'standalone=1&amp;download=1' in quiet
                  and ">导出当前页离线 HTML</span>" in quiet
                  and ">重新扫描本地会话</span>" in quiet
                  and "清空缓存全量重建" in quiet
                  and 'href="/?refresh=1"' in quiet
                  and T.RELEASES_URL in quiet and ">更新日志与发布页</span>" in quiet
                  and ".upd-cur code{background:var(--track);color:var(--accent-d);"
                      "padding:0 4px; border:1px solid var(--upd-bd);"
                      "border-radius:2px}" in css
                  and ">检查更新</button>" in quiet,
                  "页眉收纳为齿轮设置菜单（<details class=cfg>）：含性能、更新、离线导出、重扫与 GitHub Issue 反馈")
            check(".upd-ver{display:inline-flex;align-items:center;flex:none;padding:3px 10px; "
                  "border:1px solid var(--upd-bd);border-radius:6px;background:var(--track); " in css
                  and ".upd-ver:hover{background:var(--accent);color:var(--bg);"
                      "border-color:var(--accent)}" in css
                  and ".sw-tg{position:relative;display:inline-block;flex:none;width:36px;height:20px;border-radius:5px;" in css
                  and ".sw-tg i::after{" in css
                  and "--upd-bg:#E8EEE8;--upd-bd:#C9D6CB;--sw-knob:#fff;--sw-bar-on:#2E7D74;" in css
                  and "--upd-bg:#2A3731;--upd-bd:#41524A;--sw-knob:#E4E6E8;--sw-bar-on:#1E5550;" in css,
                  "开关采用有竖柄的方块风格（双主题配色），齿轮菜单与检查更新按钮沿用莫兰迪色系")
            check('class="foot-brand"' in quiet
                  and '<b>token-trace</b><i>v%s</i>' % T.APP_VERSION in quiet
                  and ".foot-brand{display:inline-flex;align-items:center;gap:9px;"
                      "margin-left:auto;" in css
                  and "border-left:1px solid var(--border)" in css,
                  "页脚品牌签名：项目名加粗 + 版本徽章，细竖线与左侧说明隔离")
            check('<a href="/">索引</a>' not in quiet
                  and '<a href="/stats">全局统计</a>' not in quiet
                  and '<a href="/rank">筛选与排序</a>' not in quiet
                  and 'href="/api">API</a>' not in quiet
                  and 'action="/check"' not in quiet[quiet.index("<footer>"):]
                  and "· 检查更新" not in quiet
                  and "© 大晋帝国之谶" in quiet
                  and T.ZHIHU_URL in quiet and T.GITHUB_URL in quiet
                  and ">知乎 ↗</a>" in quiet and ">GitHub ↗</a>" in quiet,
                  "页脚不再重复目录导航；版权保留 © 与知乎/GitHub 双链接")
            T.UPDATE.update(state="ok", latest="9.9.9",
                            url="https://github.com/x/y/releases/tag/v9.9.9")
            upd = T.page("索引", [("索引", "")], "<p>x</p>")
            check('class="upd"' in upd and "新版本 9.9.9" in upd
                  and "releases/tag/v9.9.9" in upd
                  and ("当前 v%s" % T.APP_VERSION) in upd,
                  "查到更新时出一条提示，带当前版本与 release 链接")
            check('class="upd-ver upd-new"' in upd
                  and 'class="cfg-dot"' in upd
                  and '<a class="upd-ver upd-new" href="#upd-result"' in upd
                  and ">有可用更新 v9.9.9</a>" in upd
                  and ">打开 Release ↗</a>" in upd,
                  "发现新版本时齿轮按钮亮提示点，菜单内按钮变成「有可用更新」，点击就地弹结果浮窗")
            check("<script" not in upd, "更新提示不引入任何脚本")
            T.UPDATE.update(latest=T.APP_VERSION)
            check(not T.update_newer()
                  and 'class="upd"' not in T.page("索引", [("索引", "")], "<p>x</p>"),
                  "最新版等于当前版时不提示（不制造假更新）")
            T.UPDATE.update(latest="0.1.0", state="ok")
            check(not T.update_newer(), "更旧的 release 不提示（拒绝降级提示）")
            T.UPDATE.update(state="error", error="URLError: timed out", latest="", url="")
            err = T.page("索引", [("索引", "")], "<p>x</p>")
            check("检查未完成" in err and "URLError: timed out" in err
                  and 'action="/check"><button class="btn on" type="submit">重新检查</button>' in err,
                  "检查失败时浮窗显示原因并给重试入口")
            T.UPDATE.update(auto=False, state="off", latest="", url="")
            off = T.page("索引", [("索引", "")], "<p>x</p>")
            check('href="#upd-confirm"' in off
                  and 'aria-checked="false"' in off,
                  "关闭态点开关才走确认层")
            check(not T.check_update() and T.UPDATE["state"] == "off",
                  "关掉后 check_update 直接返回，不产生任何网络请求")
            # 代理不通 / api.github.com 失败时，自动绕过代理通过镜像 releases.atom 查到新版本
            class _FakeResp(object):
                def __init__(self, url, body):
                    self._url = url
                    self._body = body.encode("utf-8")
                def geturl(self):
                    return self._url
                def read(self, n=-1):
                    return self._body if n < 0 else self._body[:n]
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            seen_calls = []
            def _fake_open(req, timeout=5.0, direct=False):
                u = req.full_url
                seen_calls.append((u, direct))
                if "api.github.com" in u:
                    raise urllib.error.URLError("proxy connection refused")
                if "ghfast.top" in u and u.endswith("releases.atom"):
                    return _FakeResp(u, '<feed><link href="https://github.com/%s/releases/tag/v9.8.7"/></feed>' % T.REPO_SLUG)
                raise urllib.error.URLError("unreachable")

            with patch.object(T, "_open_url", side_effect=_fake_open), \
                 patch.object(T, "MIRROR", ""):
                ok_m = T.check_update(timeout=3.0, force=True)
            check(ok_m and T.UPDATE["state"] == "ok" and T.UPDATE["latest"] == "9.8.7"
                  and T.UPDATE["via"] == "ghfast.top"
                  and T.UPDATE["url"] == "https://github.com/%s/releases/tag/v9.8.7" % T.REPO_SLUG
                  and any("ghfast.top" in u and d is True for u, d in seen_calls),
                  "代理/GitHub 不通时自动绕过失效代理经镜像查到新版本，且发布页链接固定指向官方 github.com")
            check("经镜像 ghfast.top 获取" in T.page("索引", [("索引", "")], "<p>x</p>"),
                  "经镜像查到更新时浮窗标明来源镜像")
            check(T._parse_release_tag("<html>no version here</html>") == ""
                  and T._parse_release_tag("/releases/tag/v2.1.19") == "v2.1.19",
                  "镜像响应严格校验版本标签，拒绝异常页面内容")
            was_off = T.UPDATE_OFF
            try:
                T.UPDATE_OFF = True
                dis = T.page("索引", [("索引", "")], "<p>x</p>")
                check("检查已禁用" in dis and "--no-update-check" in dis,
                      "禁用自动检查时浮窗说明原因，不制造假更新")
            finally:
                T.UPDATE_OFF = was_off
        finally:
            T.UPDATE.clear()
            T.UPDATE.update(saved)
        check("只读" in T.page("索引", [("索引", "")], "<p>x</p>"),
              "更新检查不改变「数据只读」口径：只查版本号，不下载、不安装")

        print("== 更新下载（可选 L2）：只下载校验，不自动安装 ==")
        T.UPDATE.update(state="ok", latest="9.9.9", url="https://x/y",
                        download={"ok": True, "path": "/tmp/x.deb",
                                  "info": "/tmp/x.deb", "at": 1.0})
        dlh = T.page("索引", [("索引", "")], "<p>x</p>")
        # Windows 上提示替换 TokenTrace.bat，Linux 上提示 dpkg 安装；
        # 断言按当前平台取对应的安装指引，两边都要求给出路径与操作命令。
        hint = "TokenTrace.bat" if os.name == "nt" else "sudo dpkg -i"
        check("更新包已就绪" in dlh and hint in dlh
              and "x.deb" in dlh,
              "下载成功后浮窗给出本地路径与安装命令，不自动执行")
        T.UPDATE.update(download={"ok": False, "info": "URLError: timed out",
                                  "at": 1.0})
        dlf = T.page("索引", [("索引", "")], "<p>x</p>")
        check("下载未完成" in dlf and "TRACE_MIRROR" in dlf
              and 'action="/download"><button class="btn" type="submit">重试下载</button>' in dlf,
              "下载失败时给出原因、镜像提示与重试入口")
        T.UPDATE.update(state="off", latest="", url="")
        T.UPDATE.pop("download", None)
        was_off2 = T.UPDATE_OFF
        try:
            T.UPDATE_OFF = False
            ok0, why0 = T.download_update()
        finally:
            T.UPDATE_OFF = was_off2
        check(not ok0 and "最新" in why0,
              "无新版本时 download_update 直接返回，不发起网络请求")

        print("== 翻页 / 排序 / 停止服务 / 空闲退出 ==")
        pg = T.pager("/s/x", {"p": ["5"], "kind": ["all"]}, 5, 10, 300, "次调用")
        check("« 首页" in pg and "尾页 »" in pg and 'class="pg on"' in pg
              and 'class="pgjump"' in pg and 'name="p1"' in pg,
              "分页条有首页 / 尾页 / 当前页页码 / 跳页表单")
        check(T.clamp_p({"p1": ["3"]}, 100, 10) == 2
              and T.clamp_p({"p": ["99"]}, 100, 10) == 9,
              "跳页 p1 按 1 基换算，越界仍夹到最后一页")
        check(T.pager("/x", {}, 0, 40, 40) == "" and T.pager("/x", {}, 0, 40, 41),
              "只有一页时不渲染分页条：会话页最多挂五个，不留禁用按钮与跳页表单")
        wide = T.pager("/", {}, 15, 10, 300)
        check(wide.count('class="pg-gap"') >= 1
              and wide.count('class="pg"') + wide.count('class="pg on"') <= 7,
              "页数多时页码窗口收敛到首尾 + 当前左右，空档显示省略号")
        asc_h = T.v_index({"sort": ["calls"], "order": ["asc"]})
        desc_h = T.v_index({"sort": ["calls"], "order": ["desc"]})
        rows_of = lambda h: re.findall(r'<a class="row" href="/s/([^"?]+)"', h)
        check("调用数 ↑" in asc_h and "调用数 ↓" in desc_h
              and "order=asc" in desc_h
              and (rows_of(asc_h) != rows_of(desc_h) or len(rows_of(asc_h)) < 2),
              "会话排序支持正序 / 倒序，当前字段带方向箭头且行序随之变化")
        stop_h = T.page("索引", [("索引", "")], "<p>x</p>")
        check('id="stop-confirm"' in stop_h and 'action="/shutdown"' in stop_h
              and '<form method="post"' in stop_h,
              "页脚停止服务走确认浮窗 + 同源 POST 表单")
        T.touch_activity()
        check(T.idle_seconds() < 1 and T.IDLE_SECONDS == 10 * 3600,
              "请求活动重置空闲计时，默认 10 小时")

        # 连续色：同一平台三天给 100 / 400 / 1600，opacity 必须是三个不同值
        d1 = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        d2 = time.strftime("%Y-%m-%d", time.localtime(time.time() - 2 * 86400))
        cont = [_plat("h1", "workbuddy", 100, today),
                _plat("h2", "workbuddy", 400, d1),
                _plat("h3", "workbuddy", 1600, d2)]
        ovc = T.index_overview(cont)
        # 只认月历格子的 <i>：分布色带同样用 var(--accent)+opacity，
        # 但它的 style 后面还跟着 data-tip，用 "></i> 收尾才不会误抓进来。
        ops = re.findall(r'<i style="opacity:([\d.]+)"></i>',
                         ovc)
        vals = sorted(set(float(o) for o in ops))
        check(len(vals) == 3 and 'style="--cal-c:var(--accent)"' in ovc
              and vals[0] > 0.1 and abs(vals[-1] - 1.0) < .01,
              "同色色深按值连续变化，不是分档（%s）" % vals)
        check(all(0.10 < v <= 1.0 for v in vals),
              "最浅不早于 10%% 不透明，0 值才用空底，浅色仍可辨")
        ovm2 = T.index_overview(tri, focus="zcode")
        check(len(re.findall(r'<div class="cal-c', ovm2)) == 42 * T.CAL_MONTHS
              and 'style="--cal-c:var(--p1)"' in ovm2
              and "近 3 个月" in ovm2 and "按平台拆分" not in ovm2,
              "单平台视图同一套月历，格子改用该平台色")
        check("<polyline" not in ovm2, "单平台视图也不再画折线")
        # 「全部」视图：当天只有一家平台时，气泡不能只剩裸 token
        solo_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 3 * 86400))
        solo = T.index_overview([_plat("solo", "zcode", 700, solo_day)])
        check("ZCode 700 token" in solo,
              "全部热力图单平台日：token 旁标出平台名，不再只显示裸数字")
        # 单平台视图（如 src=codex）：热力图气泡按模型拆分（单模型 / 多模型 / 跨天换模型 / 超 4 折叠 / 无模型名）
        d4 = time.strftime("%Y-%m-%d", time.localtime(time.time() - 4 * 86400))
        codex_mix = [
            {"id": "cx1", "ws": "D:/x/y", "title": "t", "model": "gpt-6.2-sol",
             "models": {"gpt-6.2-sol": 1300, "gpt-6.2-astra": 400, "codex-auto-review": 300},
             "mtime": time.time(), "calls": 4, "turns": 2, "pin": 2000, "pout": 1,
             "credit": 0.0, "src": "codex",
             "days": {today: [1000, 2], d1: [700, 1], d2: [300, 1]},
             "day_models": {today: {"gpt-6.2-sol": 600, "gpt-6.2-astra": 400},
                            d1: {"gpt-6.2-sol": 700},
                            d2: {"codex-auto-review": 300}}},
            {"id": "cx2", "ws": "D:/x/y", "title": "t2", "model": "m1",
             "models": {"m1": 600, "m2": 500, "m3": 400, "m4": 300, "m5": 200, "m6": 100},
             "mtime": time.time(), "calls": 6, "turns": 1, "pin": 2100, "pout": 1,
             "credit": 0.0, "src": "codex",
             "days": {d4: [2100, 6]},
             "day_models": {d4: {"m1": 600, "m2": 500, "m3": 400, "m4": 300, "m5": 200, "m6": 100}}},
        ]
        ov_cx = T.index_overview(codex_mix, focus="codex")
        check('data-tip="%s&#10;1,000 token&#10;　gpt-6.2-sol 600&#10;　gpt-6.2-astra 400"' % today in ov_cx,
              "单平台热力图多模型日：气泡显示当日合计并按模型降序拆分")
        check('data-tip="%s&#10;gpt-6.2-sol 700 token"' % d1 in ov_cx
              and 'data-tip="%s&#10;codex-auto-review 300 token"' % d2 in ov_cx,
              "单平台热力图单模型日与跨天换模型：各归真实日期与模型，不串桶")
        check('data-tip="%s&#10;2,100 token&#10;　m1 600&#10;　m2 500&#10;　m3 400&#10;　m4 300&#10;　其余 2 个模型"' % d4 in ov_cx,
              "单平台热力图超 4 模型日：列出前 4 个并折叠「其余 N 个模型」")
        # 模型名变体合并与 HTML 转义
        cx_var = [
            {"id": "cv1", "ws": "D:/x/y", "title": "t", "model": "DeepSeek-V4.1-Flash",
             "models": {"DeepSeek-V4.1-Flash": 600}, "mtime": time.time(), "calls": 1,
             "turns": 1, "pin": 600, "pout": 1, "credit": 0.0, "src": "codex",
             "days": {today: [600, 1]}, "day_models": {today: {"DeepSeek-V4.1-Flash": 600}}},
            {"id": "cv2", "ws": "D:/x/y", "title": "t", "model": "deepseek-v4.1-flash",
             "models": {"deepseek-v4.1-flash": 200}, "mtime": time.time(), "calls": 1,
             "turns": 1, "pin": 200, "pout": 1, "credit": 0.0, "src": "codex",
             "days": {today: [200, 1]}, "day_models": {today: {"deepseek-v4.1-flash": 200}}},
        ]
        ov_var = T.index_overview(cx_var, focus="codex")
        check('data-tip="%s&#10;DeepSeek-V4.1-Flash 800 token"' % today in ov_var,
              "单平台热力图按与环图一致的展示名合并模型变体")
        cx_nomodel = [{"id": "cn1", "ws": "D:/x/y", "title": "t", "model": "", "models": {},
                       "mtime": time.time(), "calls": 1, "turns": 1, "pin": 500, "pout": 1,
                       "credit": 0.0, "src": "codex", "days": {today: [500, 1]}, "day_models": {}}]
        ov_nm = T.index_overview(cx_nomodel, focus="codex")
        check('data-tip="%s&#10;500 token"' % today in ov_nm and "未知模型" not in ov_nm,
              "全平台无模型记录时热力图气泡只给合计，不刷「未知模型」")

        print("== 非 WorkBuddy 平台：不摆积分，只给金额估算 ==")
        orig_store = T.STORE
        try:
            ext = []
            for i in range(3):
                s = _sess(i)
                s["src"] = "codex"
                s["credit"] = 0.0
                s["cost"] = 0.29
                s["ws"] = "D:/ws/codex"
                ext.append(s)
            T.STORE = _FakeStore(ext)
            p = T.v_index({"src": ["codex"]})
            check("0.0 分" not in p and "积分" not in p,
                  "非 WB 首页的分组标题与列表不再出现 0.0 分 / 积分")
            check("≈¥" in p, "非 WB 首页改用金额估算口径")
            # P2 收口：首页金额（KPI / 会话行 / 分组标题）一律走 sc 快速扫口径，
            # 不受 digest 的 s["cost"] 影响，避免一排 KPI 混两本账。
            for _s in ext:
                _s["cost"] = 999.0
            p_fast = T.v_index({"src": ["codex"]})
            exp_fast = sum(T.G.session_cost(_s) for _s in ext)
            check("¥999" not in p_fast and ("¥%.2f" % exp_fast) in p_fast
                  and ("≈¥%.2f" % (exp_fast / 3)) in p_fast,
                  "首页金额走 sc 快速扫口径、与 digest cost 解耦（¥%.2f）" % exp_fast)
            check(T.money_label(1.5, None) == "1.50 分"
                  and T.money_label(0, 0.29) == "≈¥0.29"
                  and T.money_label(0, 0) == "—",
                  "money_label：有积分显示分，无积分显示 ¥，都没有留破折号")
            import pricing
            fx = pricing.FX_USD_CNY
            check(fx == 6.70
                  and pricing.rates_for("deepseek-v4.1-flash")[:3] == (1.0, 0.02, 4.0)
                  and pricing.rates_for("deepseek-v4-pro")[:3] == (4.5, 0.15, 13.5)
                  and pricing.rates_for("glm-5.4")[:3] == (8.0, 2.0, 28.0)
                  and pricing.rates_for("hy4.1-flash")[:3] == (0.5, 0.02, 2.0)
                  and pricing.rates_for("kimi-k3.2-flash")[:3] == (2.0, 0.04, 8.0)
                  and pricing.rates_for("ling-3.2-flash")[:3] == (2.0, 0.4, 6.0)
                  and pricing.rates_for("glm-5.3-flashx")[:3] == (2.0, 0.57, 7.0)
                  and pricing.rates_for("claude-opus-5-6")[:3]
                  == (4.0 * fx, 0.20 * fx, 20.0 * fx)
                  and pricing.price_src("glm-5.2") == "approx"
                  and pricing.price_src("unknown-model") == "fallback",
                  "价目表：汇率 6.70、DeepSeek/GLM/Hy4.1/Kimi3.2/Ling3.2 更新、近似档与未收录分开标记")
            check(pricing.rates_for("gemini-4-neon")[:3]
                  == (3.00 * fx, 0.15 * fx, 15.0 * fx)
                  and pricing.rates_for("gemini-helium")[:3]
                  == (1.50 * fx, 0.075 * fx, 7.50 * fx)
                  and pricing.rates_for("gemini-4-carbon")[:3]
                  == (4.00 * fx, 0.20 * fx, 20.0 * fx)
                  and pricing.rates_for("gemini-3.8-flash")[:3]
                  == (1.50 * fx, 0.15 * fx, 7.50 * fx)
                  and pricing.price_src("gemini-3.8-flash-tiered") == "approx"
                  and pricing.price_src("claude-sonnet-5-5-medium") == "list"
                  and pricing.rates_for("claude-opus-5-5")[:3]
                  == (4.00 * fx, 0.20 * fx, 20.0 * fx)
                  and pricing.rates_for("claude-fable-5-2")[:3]
                  == (8.00 * fx, 0.20 * fx, 40.0 * fx)
                  and pricing.rates_for("claude-haiku-5-5")[:3]
                  == (0.10 * fx, 0.01 * fx, 0.50 * fx),
                  "价目表：Gemini 3.8/4/Helium 按刊例价，Antigravity 变体标近似，Claude 5.5/5.2 已收录")
            check(pricing.rates_for("hy4-flash")[:3] == (0.5, 0.02, 2.0)
                  and pricing.rates_for("hy3")[:3] == (1.0, 0.25, 4.0)
                  and pricing.rates_for("gpt-6.3-astra")[:3]
                  == (8.0 * fx, 0.40 * fx, 40.0 * fx)
                  and pricing.rates_for("gpt-6.2-sol")[:3]
                  == (2.0 * fx, 0.10 * fx, 10.0 * fx)
                  and pricing.rates_for("gpt-6.2-astra")[:3]
                  == (8.0 * fx, 0.40 * fx, 40.0 * fx)
                  and pricing.rates_for("gpt-5.6-sol")[:3]
                  == (5.0 * fx, 0.50 * fx, 30.0 * fx)
                  and pricing.rates_for("step-5")[:3] == (7.0, 0.7, 20.0)
                  and pricing.rates_for("minimax-m4")[:3] == (5.0, 0.3, 20.0)
                  and pricing.rates_for("minimax-m4-highspeed")[:3] == (10.0, 0.6, 40.0)
                  and pricing.rates_for("qwen4-max")[:3] == (10.0, 0.5, 30.0)
                  and pricing.rates_for("claude-sonnet-5.5-medium")[:3]
                  == pricing.rates_for("claude-sonnet-5-5-medium")[:3],
                  "价目表：hy4-flash/m4-highspeed 不被前缀吃掉，GPT-6.3/Step5/MiniMax/Qwen4 已收录")
            check(pricing.price_src("hy40") == "fallback"
                  and pricing.price_src("kimi-k3.2") == "fallback"
                  and pricing.price_src("minimax-m3.5") == "fallback"
                  and pricing.price_src("claude-sonnet-50") == "fallback"
                  and pricing.price_src("hy4-20261201") == "list"
                  and pricing.price_src("kimi-k3-turbo") == "list",
                  "价目表：前缀匹配必须带 '-' 分隔符，新代模型不误标官方价")
            _peak_ts = 1798682400000   # 2026-12-31 10:00 北京时间（周四，峰段）
            _off_ts = 1798689600000    # 2026-12-31 12:00 北京时间（峰段边界）
            check(pricing.deepseek_is_peak(_peak_ts)
                  and not pricing.deepseek_is_peak(_off_ts)
                  and not pricing.deepseek_is_peak(1798768800000)  # 2027-01-01 元旦
                  and not pricing.deepseek_is_peak(1799460000000)  # 2027-01-09 周六
                  and abs(pricing.cost_cny("DeepSeek-V4.1-Flash", 1_000_000, 0, 0,
                                           _peak_ts) - 2.0) < 1e-9
                  and abs(pricing.cost_cny("DeepSeek-V4.1-Flash", 1_000_000, 0, 0,
                                           _off_ts) - 1.0) < 1e-9
                  and abs(pricing.cost_cny("Gemini-3.8-Flash", 1_000_000, 0, 0,
                                           _peak_ts) - 0.75 * fx) < 1e-9
                  and abs(pricing.cost_cny("Gemini-3.8-Flash", 1_000_000, 0, 0,
                                           1798732800000) - 1.50 * fx) < 1e-9,
                  "价目表：DeepSeek 工作日峰段 ×2（跳过法定节假日与周末），Gemini 3.8 Flash 元旦切标准价")
        finally:
            T.STORE = orig_store
        # 平台切换：没有会话的平台置灰并写明原因，有数据的可点
        sw = T.plat_switch(tri, "", "/stats")
        check('class="off"' in sw and "无 DeepSeek Harness 会话记录" in sw,
              "平台切换：本机没有 DeepSeek Harness 时该项置灰并给出原因")
        sw2 = T.plat_switch(tri, "zcode", "/stats")
        check('href="/stats?src=zcode"' in sw2 and 'class="on"' in sw2,
              "平台切换：有数据的平台可点，当前平台高亮")
        # 平台注册表与切换栏：全称给宽屏、短名留给窄屏，无数据的新平台置灰
        sw = T.plat_switch(tri, "", "/stats")
        check(len(T.PLATFORMS) == 6
              and T.PLAT_NAME["dsh"] == "DeepSeek Harness"
              and T.PLAT_SHORT["antigravity"] == "AG"
              and T.PLAT_NAME["opencode"] == "OpenCode"
              and T.PLAT_SHORT["opencode"] == "OC"
              and '<span class="pfull">DeepSeek Harness</span>' in sw
              and '<span class="pshort">DSH</span>' in sw
              and "无 Antigravity 会话记录" in sw
              and "无 OpenCode 会话记录" in sw,
              "平台注册表：DSH 全称、Antigravity/OpenCode 短名，新平台无数据置灰")
        big = 10340000000
        fake_big = [{"id": "c", "ws": "D:/x/y", "title": "t", "model": "m",
                     "models": {"m": big}, "mtime": time.time(), "calls": 1,
                     "turns": 1, "pin": big, "pout": 1, "credit": 0.1}]
        ov3 = T.index_overview(fake_big)
        ctr = re.search(r'<div class="ctr"><b style="font-size:([\d.]+)px">([^<]*)</b>', ov3)
        check(ctr is not None and float(ctr.group(1)) < 12.0
              and len(ctr.group(2)) >= 8,
              "环心 8 字符数字收到 %s px，不压环" % (ctr.group(1) if ctr else "缺失"))
        try:
            idx = G.scan_all()
            prim = set(s["model"] for s in idx if s.get("model"))
            keys = set()
            for s in idx:
                keys.update(s.get("models") or {})
            check(len(prim) == len(set(G.canon_model(x) for x in prim))
                  and len(keys) == len(set(G.canon_model(x) for x in keys)),
                  "scan_all 索引层全库同名：%d 个主模型 / %d 个 models 键无变体"
                  % (len(prim), len(keys)))
        except Exception as e:
            check(False, "scan_all 索引层全库同名（异常 %s）" % type(e).__name__)

        print("== 按调用真实日期分桶（days）==")
        try:
            idx = G.scan_all()
            bad = [s["id"] for s in idx
                   if "days" in s and (
                       sum(b[0] for b in s["days"].values()) != s["pin"]
                       or sum(b[1] for b in s["days"].values()) != s["calls"])]
            check(all("days" in s for s in idx) and not bad,
                  "scan_all 每个会话 days 的 token/调用数与 pin/calls 自洽（%d 会话，%d 异常）"
                  % (len(idx), len(bad)))
            bad_dm = [s["id"] for s in idx
                      if "day_models" not in s
                      or any(sum(mm.values()) > (s["days"].get(d) or [0])[0]
                             for d, mm in s["day_models"].items())
                      or sum(v for mm in s["day_models"].values() for v in mm.values())
                         != sum(s.get("models", {}).values())]
            check(not bad_dm,
                  "scan_all 每个会话 day_models 与 days / models 自洽（%d 会话，%d 异常）"
                  % (len(idx), len(bad_dm)))
            bad_usage = [s["id"] for s in idx
                         if set(s.get("_day_usage", {})) != set(s["days"])
                         or any(abs(sum(row[i] for row in s["_day_usage"].values()) - s[key]) > 1e-6
                                for i, key in enumerate(("hit", "pout", "credit")))]
            check(not bad_usage, "五源逐日命中、输出和积分与整段用量一致（%d 异常）" % len(bad_usage))
            spanning = [s for s in idx if len(s.get("days") or {}) > 1]
            check(bool(spanning),
                  "真实库存在跨天会话，days 确实把调用分散到多天（%d 个）" % len(spanning))
        except Exception as e:
            check(False, "days 口径自洽（异常 %s）" % type(e).__name__)

        # 构造：mtime 是今天，但调用全部发生在 9 天前 / 3 天前。
        # 旧口径会把整个会话压到今天；新口径应按 days 分散到真实那两天。
        today = T.datetime.date.today()
        d9 = (today - T.datetime.timedelta(days=9)).strftime("%Y-%m-%d")
        d3 = (today - T.datetime.timedelta(days=3)).strftime("%Y-%m-%d")
        d0 = today.strftime("%Y-%m-%d")
        fake_days = dict(_sess(0))
        fake_days.update({"mtime": time.time(), "calls": 105, "pin": 105000,
                          "days": {d9: [100000, 100], d3: [5000, 5]}})
        hm = T.activity_heatmap([fake_days])
        check(("%s · 100 次调用" % d9) in hm and ("%s · 5 次调用" % d3) in hm,
              "活动日历按 days 分色：9 天前 100 次 / 3 天前 5 次各归其日")
        check(d0 not in hm,
              "活动日历不再把整段会话压到 mtime（今天）那一天")
        # 窗口外的历史活动日进 agg 但不进热力图：「N 天有活动」只数有色格子
        old = (today - T.datetime.timedelta(days=400)).strftime("%Y-%m-%d")
        fake_days2 = dict(fake_days)
        fake_days2["days"] = {d9: [100000, 100], d3: [5000, 5], old: [9, 1]}
        hm3 = T.activity_heatmap([fake_days2])
        n_tip = len(re.findall(r'data-tip="[\d-]+ · [\d,]+ 次调用"', hm3))
        n_label = int(re.search(r'(\d+) 天有活动', hm3).group(1))
        check(n_tip == 2 and n_label == 2,
              "窗口外活动日不计入「N 天有活动」（格子 %d / 标注 %d）" % (n_tip, n_label))
        # 排版：7 行 = 周一..周日、26 列 = 26 周，星期标签占第一列，无补位格
        check('class="hmw"' in hm3 and "--hmc:26" in hm3
              and hm3.count('<i') == 26 * 7 + 5        # 182 格 + 5 个图例色块
              and hm3.count('<b class="wk">') == 7
              and 'class="pad"' not in hm3
              and "最近 26 周" in hm3
              and 'grid-column:2/span' in hm3,
              "活动日历 7 行 × 26 列周对齐，星期标签占首列、无补位格")
        # 无 days 的旧索引 / 外部数据必须回退 mtime，不抛异常
        try:
            hm2 = T.activity_heatmap([_sess(0)])
            ov2 = T.index_overview([_sess(0)])
            check("会话活动日历" in hm2 and "全库画像" in ov2,
                  "无 days 字段时回退 mtime 兜底，首页与日历正常渲染")
        except Exception as e:
            check(False, "无 days 回退不抛异常（异常 %s）" % type(e).__name__)

        print("== 文案口径：token / 输入 / 输出 / 两栏布局 ==")
        src = open(os.path.join(ROOT, "trace_server.py"), encoding="utf-8").read() + "".join(
            open(os.path.join(ROOT, "server", fn), encoding="utf-8").read()
            for fn in sorted(os.listdir(os.path.join(ROOT, "server"))) if fn.endswith(".py"))
        check('class="num">in %s' not in src and 'class="num">out %s' not in src,
              "列表行不再用 in/out 简写，统一为「输入」「输出」")
        check('"累计输入 tok"' not in src and '"输出 tok"' not in src
              and "<span>tok</span>" not in src,
              "KPI 与环心不再用 tok 简写，统一为 token")
        ss = T.STORE.sessions()
        st_html = T.v_stats({})
        st_css = st_html + "".join(
            T._STATIC_CSS_FILES[u][0].decode("utf-8")
            for u in re.findall(r'<link rel="stylesheet" href="(/static/[^"]+)"', st_html)
            if u in T._STATIC_CSS_FILES)
        check('class="viz2"' in st_html and st_html.count('class="viz"') >= 2,
              "全局统计两张卡片并排为左右两栏（viz2 容器）")
        check("@media(max-width:900px){.viz2{grid-template-columns:1fr}}" in st_css,
              "窄屏单列回退随 CSS_VIZ 注入 /stats（不只在首页的 CSS_INDEX 里）")
        ov = T.index_overview(ss)
        check('class="fine ovnote"' not in ov
              and "按模型 ID 分组" not in ov
              and "按每次调用实际发生日" not in ov
              and "右侧数字为会话数" not in ov,
              "首页三栏下方的小字脚注已移除")
        check(re.search(r"<b>\d+</b> 个 parent 目录", ov)
              and re.search(r"<b>\d+</b> 个工作区", ov)
              and re.search(r"<b>\d+</b> 个会话", ov)
              and ov.count('<span class="wsl l') == 3,
              "递归关系摘要分三行树状展示 parent 目录 / 工作区 / 会话")

        print("== 子代理关系推断 ==")

        def _sm(sid, **kw):
            """造一个最小会话条目；agent-* 视为子代理。"""
            d = {"id": sid, "is_sub": sid.startswith("agent-"), "root": "",
                 "first_ts": 0, "agent_calls": [], "agent_reqs": []}
            d.update(kw)
            return d

        m1 = _sm("main-1", agent_reqs=["req-a"], agent_calls=[1780000000000],
                 first_ts=1779999999000)
        m2 = _sm("main-2", agent_reqs=["req-b"], agent_calls=[1780000600000])
        s1 = _sm("agent-1", root="req-a", first_ts="1794062198000")  # 字符串时间 + 远：靠 root
        s2 = _sm("agent-2", first_ts="1780000000500")                 # 无 root：时间窗兜底
        s3 = _sm("agent-3", root="missing", first_ts="0")             # 0 不参与匹配
        s4 = _sm("agent-4", root="req-b", first_ts=None)
        rel, un = T.subagent_relations([m1, m2, s1, s2, s3, s4])
        check([x["id"] for x in rel.get("main-1", [])] == ["agent-1", "agent-2"],
              "rootRequestId 精确命中优先，字符串时间戳不再抛 TypeError（原首页 500）")
        check([x["id"] for x in rel.get("main-2", [])] == ["agent-4"],
              "第二个父会话按 root 命中")
        check([x["id"] for x in un] == ["agent-3"],
              "时间戳为 0 的子代理既不误挂载、也不混进已匹配")
        s5 = _sm("agent-5", agent_reqs=["req-c"], agent_calls=[1780000001000])
        s6 = _sm("agent-6", root="req-c")
        rel2, _ = T.subagent_relations([s5, s6])
        check(bool(rel2.get("agent-5")) and rel2["agent-5"][0]["id"] == "agent-6",
              "嵌套子代理挂到直接父级（子会话也可作为父）")

        print("== 首页：子代理树状隶属 ==")
        _b = _sess(0)
        _p = dict(_b, id="main-tree", ws="D:/ws/main", title="主会话",
                  agent_reqs=["req-t"], agent_calls=[], is_sub=False,
                  mtime=time.time())
        _k = dict(_b, id="agent-tree", ws="subagents", title="(无标题)",
                  is_sub=True, root="req-t", agent="general-purpose",
                  first_ts=0, agent_reqs=[], agent_calls=[],
                  mtime=time.time() - 60)
        try:
            T.STORE = _FakeStore([_p, _k])
            h = T.v_index({})
            check('<details class="subtree"' in h
                  and h.count('class="row subagent child"') == 1,
                  "同页父子收编为可折叠子树，子代理行缩进挂载")
            check("派生自「主会话」" in h and "由本会话派生" in h,
                  "子树与子行双向标明隶属关系")
            check("含 1 个子代理" in h and "1 个子代理" in h,
                  "分组标题与父行 chip 都标出子代理数量")
            check("<summary>subagents" not in h,
                  "子代理不再单独占一个工作区分组")
            check("<script" not in h and len(h.encode("utf-8")) <= MAX_HTML,
                  "子树仍是零脚本且未越过 200 KB")
            h2 = T.v_index({"ws": ["subagents"]})
            check("未能定位父级" not in h2
                  and "派生自「主会话」（父级不在本页）" in h2,
                  "筛选掉父会话后，子代理仍按全量公开索引关联到父标题（不误标孤立）")
            h3 = T.v_index({"ws": ["D:/ws/main"]})
            check("1 个子代理" in h3 and "未能定位父级" not in h3,
                  "筛选只保留父会话时仍显示子代理计数（全量索引关系）")
            T._SUBAGENT_REL_CACHE.clear()
            n_rel = {"n": 0}
            _orig_rel = T.subagent_relations

            def _spy_rel(ss):
                n_rel["n"] += 1
                return _orig_rel(ss)

            T.subagent_relations = _spy_rel
            try:
                T.v_index({})
                T.v_index({"ws": ["subagents"]})
                T.v_index({"sort": ["calls"]})
            finally:
                T.subagent_relations = _orig_rel
            check(n_rel["n"] == 1,
                  "子代理关系按全量公开索引只算一次（切 ws/sort 复用缓存）")
        finally:
            T.STORE = orig_store

        print("== 首页：脏时间戳不再 500 ==")
        dirty = [dict(x) for x in T.STORE.sessions()[:3]]
        dirty[0] = dict(dirty[0], agent_calls=["1780000000000"], agent_reqs=[],
                        first_ts="1780000000000")
        dirty.append(dict(dirty[0], id="agent-dirty", is_sub=True, root="",
                          first_ts="1794062198000"))
        class _DirtyStore(_FakeStore):
            def get(self, sid):
                raise KeyError(sid)
        T.STORE = _DirtyStore(dirty)
        try:
            h = T.v_index({})
            check('class="hero"' in h and 'class="kpi"' in h,
                  "首页遇字符串时间戳正常渲染（修复前 subagent_relations 抛 TypeError → 500）")
        finally:
            T.STORE = orig_store

        print("== /stats 不重复解析 ==")
        T.v_stats({})                       # 预热全部会话
        orig_build = T.G.build
        n_build = {"n": 0}

        def _count_build(*a, **k):
            n_build["n"] += 1
            return orig_build(*a, **k)

        T.G.build = _count_build
        try:
            # 清空会话缓存与汇总缓存：第一次渲染必须把全部会话各解析一遍（且只一遍），
            # 第二次应当全部命中缓存 —— 只断言 cap 大小不足以证明这一点。
            # 摘要也一起清：否则 /stats 直接读摘要，一次解析都不会发生（那是正常的
            # 快路径，下面单独断言）。
            with T.STORE.lock:
                T.STORE._cache.clear()
                T.STORE._digests.clear()
            # 索引条目上随扫描带下来的摘要也要清：否则 /stats 直接读它，
            # 一次解析都不会发生（那是正常快路径，另用一条断言验证）。
            for _s in T.STORE.sessions():
                _s.pop("digest", None)
            T._GS_CACHE.clear()
            T.v_stats({})
            first = n_build["n"]
            T.v_stats({})
            again = n_build["n"] - first
            # 测试进程直调 v_stats 时没有 PUBLIC_VIEW，遍历的是全量会话；
            # /api/sessions 返回的是隐私过滤后的列表，两者在有工作区隐私规则
            # 时必然不相等（本机 8 条规则就差了 71 个）。这里按全量口径比。
            total = len(T.STORE.sessions(all_sessions=True))
            check(first == total and again == 0,
                  "/stats 首次解析 %d/%d 个会话、连刷第二次 %d 次（不重复解析）"
                  % (first, total, again))
            # 摘要常驻（上面刚算好）后，/stats 只累加摘要，不该再解析任何会话
            T._GS_CACHE.clear()
            before = n_build["n"]
            T.v_stats({})
            check(n_build["n"] == before,
                  "/stats 读摘要时零解析（%d 次）" % (n_build["n"] - before))
        finally:
            T.G.build = orig_build

        print("== 检索字节预筛：只跳过、不改结果 ==")
        spec = T._prefilter_needles("计划")
        check(spec is not None and len(spec[0]) >= 2 and spec[1] is False,
              "中文词落盘形态齐全（原文 + 两种转义，无需折叠 haystack）")
        spec = T._prefilter_needles("Token")
        check(spec is not None and spec[1] is True,
              "含 ASCII 字母的词要求折叠 haystack（避开 re.I 的 38 MB/s 慢路径）")
        check(T._prefilter_needles("<user_query>") is None,
              "含 <>&/ 的词不预筛（额外转义形态无法穷举）")
        check(T._prefilter_needles("İstanbul") is None,
              "含非 ASCII 且有大写的词不预筛（bytes.lower 折不了）")
        subset = list(T.STORE.sessions())[:40]
        keep, pruned = T._prefilter(subset, "计划")
        kept = {s["id"] for s in keep}
        miss = 0
        for s in subset:
            if s["id"] in kept or "://" in (s.get("path") or ""):
                continue
            d = T.STORE.get(s["id"])
            if any("计划" in b["t"] for b in d["ctx"]):
                miss += 1
        check(miss == 0, "预筛跳过的会话里没有真命中（假阴性 %d，跳过 %d 个）" % (miss, pruned))

        print("== 行级检索：只解命中行，块号由前缀和推出 ==")
        _G = T.G
        pool = [s for s in T.STORE.sessions() if "://" not in (s.get("path") or "")]
        pool.sort(key=lambda s: -(s.get("mtime") or 0))
        taken = pool[:6]
        same_blocks = True
        for s in taken:
            pre = _G.line_prefix(s["path"])
            if pre is None:
                same_blocks = False
                break
            starts, cum = pre
            ctx = _G.build(s["path"], full=True, tokens=False)[0]
            seen = {}
            for i, b in enumerate(ctx):
                ln = b.get("ln") or 0
                seen[ln] = seen.get(ln, 0) + 1
                if ln < 1 or cum[ln - 1] + seen[ln] - 1 != i:
                    same_blocks = False
                    break
            if not same_blocks:
                break
        check(same_blocks,
              "行前缀和推出的块号与 build() 的 ctx 下标逐块一致（%d 个会话）" % len(taken))

        # 折叠定位与 re.I 必须等价：大小写混排也要一致，否则检索会漏行
        probes = ["Stdout", "stdout", "STDOUT", "sTdOut", "计划", "Token"]
        drift = 0
        for s in taken[:3]:
            ctx = _G.build(s["path"], full=True, tokens=False)[0]
            for term in probes:
                _rx = re.compile(re.escape(term), re.I)
                for b in ctx[:120]:
                    m = _rx.search(b["t"])
                    pos, _cap = T._hit_positions(b["t"], term, 1)
                    if bool(m) != bool(pos) or (m and m.start() != pos[0]):
                        drift += 1
        check(drift == 0, "折叠定位与 re.I 等价（大小写混排，差异 %d）" % drift)

        term = "tool"
        needles, fold = T._prefilter_needles(term)
        _rx = re.compile(re.escape(term), re.I)
        diff = []
        for s in taken:
            fast = T._block_rows_line(s, term, needles, fold, _rx)
            slow = T._block_rows_for(s, _rx, term)
            if fast != slow:
                diff.append(s["id"])
        check(not diff, "行级检索与整份解析逐字段一致（idx/href/片段/命中数，%d 个会话）"
              % len(taken))
        check(T._block_rows_line({"id": "x", "ws": "w", "path": "codex://y"},
                                 term, needles, fold, _rx) is None,
              "外部源伪路径不走行级（返回 None 让调用方整份解析）")

        print("== 外部源字节预筛：只跳过、不改结果 ==")
        ext = [s for s in T.STORE.sessions()
               if (s.get("path") or "").startswith("codex://")]
        probed = bad = 0
        for s in ext:
            if probed >= 3:
                break
            if T._ext_files(s["path"]) is None:
                continue
            d = T.STORE.get(s["id"])
            need = None
            for b in d["ctx"]:
                m = re.search(r"[A-Za-z][A-Za-z0-9_]{11,}", b["t"])
                if m:
                    need = m.group(0)
                    break
            if not need:
                continue
            spec = T._prefilter_needles(need)
            if spec is None:
                continue
            probed += 1
            if T._block_rows_ext(s, need, spec[0], spec[1], None) == []:
                bad += 1
        check(bad == 0,
              "Codex 预筛不会误跳过真命中的会话（探测 %d 个，误跳过 %d）" % (probed, bad))
        check(T._ext_files("zcode://x") is None and T._ext_files("antigravity://x") is None
              and T._ext_files("opencode://x") is None,
              "sqlite 源不做字节预筛（protobuf/JSON 正文跨页会被切段，宁可整份解析）")

        print("== 堆裁剪与预热策略 ==")
        from core import memory as memmod
        real_sys = memmod.sys

        class _FakeSys(object):
            platform = "win32"

        try:
            memmod.sys = _FakeSys()
            off_ok = memmod.trim()
            off_sup = memmod.trim_supported()
        finally:
            memmod.sys = real_sys
        check(off_ok is False and off_sup is False,
              "非 Linux 平台不调 malloc_trim（模拟 win32 双双返回 False）")
        if sys.platform.startswith("linux"):
            check(memmod.trim_supported(), "本机 Linux 上支持 malloc_trim")
        else:
            check(not memmod.trim_supported() and not memmod.trim(),
                  "本机非 Linux 平台跳过 malloc_trim")

        fake = [{"id": "loc-a", "mtime": 10, "path": "/p/a.jsonl"},
                {"id": "loc-b", "mtime": 30, "path": "/p/b.jsonl"},
                {"id": "ext-c", "mtime": 99, "path": "codex://c"},
                {"id": "ext-d", "mtime": 98, "path": "antigravity://d"}]
        picked = [s["id"] for s in T.warm_pick(fake, 100, True, include_ext=False)]
        check(picked == ["loc-a", "loc-b"],
              "TRACE_WARM_LOCAL 省内存模式只选本地会话（选 %s）" % picked)
        check(len(T.warm_pick(fake, 100, True)) == 4,
              "默认预热包含外部源（旧行为）")
        tight = [s["id"] for s in T.warm_pick(fake, 9, True, include_ext=False)]
        check(tight == ["loc-b"],
              "省内存模式下按预算收敛且优先最近改动（cap=9 只选 %s）" % tight)
        tight_all = [s["id"] for s in T.warm_pick(fake, 9, True)]
        check(tight_all == ["ext-c"],
              "含外部源时同样按 mtime 收敛（cap=9 只选 %s）" % tight_all)
        saved_off = T.TRIM_OFF
        try:
            T.TRIM_OFF = True
            check(T.trim_heap() is False, "TRACE_NO_TRIM 生效（trim_heap 直接返回 False）")
        finally:
            T.TRIM_OFF = saved_off

        print("== 缓存容量按设备内存自适应 ==")
        plan = T.STORE.plan
        total_sessions = len(T.STORE.sessions(all_sessions=True))
        check(T.STORE.auto, "默认走自适应容量（auto=True）")
        check(plan.get("cap", 0) >= T.CACHE_MIN,
              "自动容量不低于下限（cap=%s, CACHE_MIN=%d）" % (plan.get("cap"), T.CACHE_MIN))
        cap_upper = max(T.CACHE_MIN, total_sessions + 8)
        check(plan.get("cap", 0) <= cap_upper,
              "自动容量不超过 max(CACHE_MIN, 会话数 + 8)（%s <= %d）" % (plan.get("cap"), cap_upper))
        check(T.STORE.cap == plan.get("cap"),
              "运行期 cap 与规划一致（%d）" % T.STORE.cap)
        budget = plan.get("budget_mb")
        check(budget is None or budget > 0,
              "内存预算可探测（%s MB，探测失败时为 None 退回固定上限）" % budget)
        if budget:
            expect = max(T.CACHE_MIN, min(total_sessions + 8, int(budget / T.SESSION_MB)))
            check(T.STORE.cap == expect,
                  "容量 = min(会话数+8, 预算/%.1fMB)（%d == %d）"
                  % (T.SESSION_MB, T.STORE.cap, expect))

        print("== 检索缓存：会话签名增量 ==")
        term = "tool"
        r1 = T.find_blocks(term)
        entry = T.FIND_CACHE.get((term, "", ""))
        check(entry is not None, "块检索结果进入进程内缓存")
        check(len(entry["fp"]) == total_sessions,
              "缓存指纹覆盖全部会话（%d/%d）" % (len(entry["fp"]), total_sessions))
        sid0 = next(iter(entry["by_sid"]), None)
        if sid0:
            entry["fp"][sid0] = ("bogus", 0)
            r2 = T.find_blocks(term)
            check(len(r2[0]) == len(r1[0]),
                  "单个会话变动只重扫它，结果行数不变（%d）" % len(r2[0]))
        T.search(term)
        check(("tool", "all", "", "", T.SEARCH_MAX) in T.SEARCH_CACHE,
              "跨会话全文检索结果进入缓存")
        # 数据没变、索引对象被 60 秒 TTL 换掉：不该重扫全库
        T.STORE.sessions(refresh=True)
        t0 = time.time()
        r3 = T.find_blocks(term)
        dt = time.time() - t0
        check(len(r3[0]) == len(r1[0]) and dt < 1.0,
              "索引重建但会话签名未变：检索直接命中（%.2fs）" % dt)

        print("== 同机工具互链（用量监视）==")
        st, body = get("/api/health")
        hd = json.loads(body)["data"]
        check(hd.get("monitor") in ("up", "down", "disabled") and "monitor_url" in hd,
              "/api/health 自报 monitor=%s（%s）" % (hd.get("monitor"), hd.get("monitor_url")))
        orig_mon = T.monitor_url
        try:
            T.monitor_url = lambda: "http://127.0.0.1:8791/"
            h = T.v_index({})
            check('href="http://127.0.0.1:8791/"' in h and "实时用量" in h
                  and 'rel="noopener"' in h,
                  "监视器在跑时：首页工具条出现「实时用量」外链（noopener）")
            deep = T.v_stats({})
            check("实时用量" in deep, "深页页脚也有同一入口（不必回首页）")
            T.monitor_url = lambda: ""
            h = T.v_index({})
            check("实时用量" not in h, "监视器没在跑时不渲染死链")
        finally:
            T.monitor_url = orig_mon

        print("== 轮来源筛选：非法值 / 分页 / 转义 ==")
        st, body = get("/s/%s?kind=%%3Cscript%%3Ealert(1)%%3C%%2Fscript%%3E" % sid)
        check(st == 200 and b"<script" not in body and b"alert(1)" not in body,
              "?kind= 注入串按非法值丢弃，不回显、不破坏页面（%d）" % st)
        st, body = get("/s/%s?kind=user&p=999" % sid)
        check(st == 200 and body.count(b'class="row') > 0,
              "?kind=user 越界分页仍有数据行（%d / %d 行）"
              % (st, body.count(b'class="row')))

        print("== 会话页：模型切换提示 ==")

        def _real_models(s0):
            out = set()
            for c in T.STORE.get(s0["id"])["calls"]:
                nm = T.display_model(c.get("model") or "").strip()
                if nm and nm.lower() not in ("unknown", "?", "none", "default", "n/a"):
                    out.add(nm.lower())
            return out

        multis = [s0 for s0 in T.STORE.sessions() if len(_real_models(s0)) > 1]
        singles = [s0 for s0 in T.STORE.sessions() if len(_real_models(s0)) <= 1]
        if multis:
            hm = T.v_session({}, multis[0]["id"])
            check("本会话切换过 <b>%d 个模型</b>" % len(_real_models(multis[0])) in hm
                  and "换模型会重建提示缓存" in hm,
                  "多模型会话一行提示「切换过 N 个模型 + 换模型重建缓存 + 命中率」（%d 个会话）"
                  % len(multis))
            # 提示要短：一条 warn 不该再写三句解释，超出即视为文案回涨
            seg = hm[hm.find("本会话切换过"):]
            seg = seg[:seg.find("</div>")] if "</div>" in seg else seg
            check(len(seg) < 220, "模型切换提示保持一行（%d 字符，阈值 220）" % len(seg))
        if singles:
            hs = T.v_session({}, singles[0]["id"])
            check("本会话切换过" not in hs,
                  "单模型会话不出现模型切换提示，不制造噪音")

        print("== 命中块折叠不丢块行 ==")
        cd0 = T.STORE.get(sid)
        checked_fold = False
        for n in range(1, min(20, len(cd0["calls"])) + 1):
            st, body = get("/s/%s/c/%d" % (sid, n))
            txt = body.decode("utf-8", "replace")
            if "块缓存命中" not in txt:
                continue
            o = T.call_outline(cd0, n - 1)
            rows = len(re.findall(r'href="/s/%s/b/\d+' % re.escape(sid), txt))
            check(rows == o["n"],
                  "调用 #%d 折叠后块行完整（%d / %d 块，块号区间与明细一致）"
                  % (n, rows, o["n"]))
            checked_fold = True
            break
        if not checked_fold:
            print("  SKIP 样例会话没有连续命中块，跳过折叠完整性检查")

        print("== 分析宽表 /api/analytics/calls ==")
        st, body = get("/api/analytics/calls?limit=3")
        d = json.loads(body)
        check(st == 200 and d.get("ok") is True and len(d["data"]) == 3
              and d["meta"]["total"] > 3,
              "宽表端点返回统一信封、3 行与全库 total=%s"
              % d.get("meta", {}).get("total"))
        check(d["meta"].get("ts_unit") == "unix_ms"
              and len(d["meta"]["fields"]) == 18,
              "meta 声明毫秒时间戳单位与 18 列字段字典")
        check(all(set(r) == set(T.ANALYTICS_FIELDS) for r in d["data"]),
              "默认每行字段完整（18 列宽表，含 cost / src / is_sub / root）")
        check(all(isinstance(r["is_sub"], bool) and isinstance(r["root"], str)
                  and isinstance(r["src"], str) and isinstance(r["cost"], (int, float))
                  for r in d["data"]),
              "新增 cost / src / is_sub / root 类型正确（bool / str / num）")
        st_src, b_src = get("/api/analytics/calls?src=workbuddy&limit=3")
        d_src = json.loads(b_src)
        check(st_src == 200 and all(r["src"] == "workbuddy" for r in d_src["data"]),
              "宽表支持 ?src= 平台筛选")

        allrows = T.analytics_calls({"limit": ["500"]})[0]["data"]
        sess_names = set(k for s in T.STORE.sessions()
                         for k in (s.get("models") or {}))
        api_names = set(r["model"] for r in allrows)
        check(all(not n or n in sess_names for n in api_names),
              "调用级模型名与会话索引展示名一致（%d 种）" % len(api_names))
        check("?" not in api_names,
              "缺模型名的调用收敛为空串，不产生假类别")
        # 按 canon_model 分组：同一模型的大小写变体必须各自收敛成 1 个展示名。
        # 真实库里可能同时存在带日期后缀的独立模型（如 -1214-Event，canon 不同），
        # 不能要求所有含 deepseek 的写法全局收敛为单一展示名。
        by_canon = {}
        for s in T.STORE.sessions():
            # 多平台接入后各源有各自的模型命名（如 DSH 的 deepseek-v4 与
            # WorkBuddy 的 DeepSeek-V4.1-Flash 是不同模型），只验主源的写法变体
            if (s.get("src") or "workbuddy") != "workbuddy":
                continue
            for c in T.STORE.get(s["id"])["calls"]:
                m = c.get("model") or ""
                if "deepseek" in m.lower():
                    raw, disp = by_canon.setdefault(T.G.canon_model(m), (set(), set()))
                    raw.add(m)
                    disp.add(T.call_brief(c)["model"])
        # 至少有一组确实存在多种大小写写法，且每组都收敛为唯一展示名
        _has_variants = any(len(raw) > 1 for raw, _ in by_canon.values())
        _all_converged = all(len(disp) == 1 for _, disp in by_canon.values())
        check(bool(by_canon) and _has_variants and _all_converged,
              "call_brief 把 %d 组大小写变体各自收敛成 1 个展示名（%d 种原始写法）"
              % (sum(1 for raw, _ in by_canon.values() if len(raw) > 1),
                 sum(len(raw) for raw, _ in by_canon.values())))

        st2, b2 = get("/api/analytics/calls?fields=ts,model,pin&limit=2")
        check(st2 == 200 and all(set(r) == {"ts", "model", "pin"}
                                 for r in json.loads(b2)["data"]),
              "fields 投影只返回指定列")
        st3, b3 = get("/api/analytics/calls?fields=nope")
        check(st3 == 400 and json.loads(b3).get("ok") is False,
              "非法 fields 返回 400 + 错误信封，不静默忽略")
        st4, b4 = get("/api/analytics/calls?from=abc")
        check(st4 == 400, "非法 from 返回 400")
        any_date = T.analytics_calls({"limit": ["1"]})[0]["data"][0]["date"]
        st5, b5 = get("/api/analytics/calls?from=%s&to=%s&limit=500"
                      % (any_date, any_date))
        d5 = json.loads(b5)
        expected = 0
        for s in T.STORE.sessions():
            for c in T.STORE.get(s["id"])["calls"]:
                if T.fmt_ts(c.get("ts"), "%Y-%m-%d", "") == any_date:
                    expected += 1
        check(st5 == 200 and d5["meta"]["total"] == expected
              and all(r["date"] == any_date for r in d5["data"]),
              "from/to 单日过滤生效且会话级粗筛不漏算（%s：%d 条）"
              % (any_date, expected))
        st6, b6 = get("/api/analytics/calls?offset=99999999&limit=3")
        d6 = json.loads(b6)
        check(st6 == 200 and d6["data"] == []
              and d6["meta"]["total"] == d["meta"]["total"],
              "offset 越界返回空页但 total 不变")
        check("offset=3" in (d["meta"].get("next") or "")
              and "limit=3" in (d["meta"].get("next") or ""),
              "meta.next 保留分页参数")
        st7, b7 = get("/api/analytics/calls?limit=99999")
        check(st7 == 200
              and len(json.loads(b7)["data"]) <= T.ANALYTICS_MAX_LIMIT,
              "limit 超上限被夹到 %d" % T.ANALYTICS_MAX_LIMIT)

        print("== 宽表排序 sort / order ==")
        st_so, b_so = get("/api/analytics/calls?sort=cost&limit=10")
        d_so = json.loads(b_so)
        _costs = [r["cost"] for r in d_so["data"]]
        check(st_so == 200 and d_so["meta"]["sort"] == "cost"
              and d_so["meta"]["order"] == "desc"
              and d_so["meta"]["total"] == d["meta"]["total"]
              and len(_costs) == min(10, d["meta"]["total"])
              and all(_costs[i] >= _costs[i + 1] for i in range(len(_costs) - 1)),
              "sort=cost 默认降序、total 不变且结果有序")
        st_sa, b_sa = get("/api/analytics/calls?sort=pin&order=asc&limit=200"
                          "&fields=seq,pin")
        d_sa = json.loads(b_sa)
        _pins = [r["pin"] for r in d_sa["data"]]
        check(st_sa == 200 and d_sa["meta"]["order"] == "asc"
              and all(set(r) == {"seq", "pin"} for r in d_sa["data"])
              and all(_pins[i] <= _pins[i + 1] for i in range(len(_pins) - 1)),
              "sort=pin&order=asc 正序且与 fields 投影兼容")
        st_sp1, b_sp1 = get("/api/analytics/calls?sort=ts&order=asc&limit=5")
        st_sp2, b_sp2 = get("/api/analytics/calls?sort=ts&order=asc&offset=5&limit=5")
        d_sp1, d_sp2 = json.loads(b_sp1), json.loads(b_sp2)
        _ts12 = [r["ts"] for r in d_sp1["data"]] + [r["ts"] for r in d_sp2["data"]]
        _next_ok = (d_sp1["meta"]["total"] <= 5
                    or ("sort=ts" in (d_sp1["meta"].get("next") or "")
                        and "order=asc" in (d_sp1["meta"].get("next") or "")))
        check(st_sp1 == 200 and st_sp2 == 200 and _next_ok
              and all(_ts12[i] <= _ts12[i + 1] for i in range(len(_ts12) - 1)),
              "排序结果分页连续且 meta.next 保留 sort/order")
        st_sn, b_sn = get("/api/analytics/calls?sort=rate&limit=500&fields=rate,pin")
        d_sn = json.loads(b_sn)
        _rates = [r["rate"] for r in d_sn["data"]]
        _seen_null = False
        _null_last = True
        for _v in _rates:
            if _v is None:
                _seen_null = True
            elif _seen_null:
                _null_last = False
        check(st_sn == 200 and d_sn["meta"]["sort_nulls"] == "last"
              and _null_last,
              "rate 为 null 的行始终排在非 null 之后（sort_nulls=last）")
        _bad_sorts = [
            "/api/analytics/calls?sort=no_such_col",
            "/api/analytics/calls?sort=cost&order=sideways",
            "/api/analytics/calls?order=asc",
        ]
        _bad_sorts_ok = True
        for _u in _bad_sorts:
            _s, _b = get(_u)
            _obj = json.loads(_b)
            if not (_s == 400 and _obj.get("ok") is False
                    and isinstance(_obj.get("error"), str)):
                _bad_sorts_ok = False
        check(_bad_sorts_ok, "非法 sort / order 与缺 sort 的 order 返回 400 + 错误信封")

        print("== 宽表导出 format=csv|jsonl ==")
        import csv as _csv
        import io as _io
        _exp_fields = "sid,seq,ts,model,is_sub"
        st_csv, h_csv, b_csv = get_noredirect(
            "/api/analytics/calls?format=csv&sort=ts&order=asc&limit=5&fields=" + _exp_fields)
        _js_exp = json.loads(get("/api/analytics/calls?sort=ts&order=asc&limit=5&fields="
                                 + _exp_fields)[1])["data"]
        _csv_rows = list(_csv.reader(_io.StringIO(b_csv.decode("utf-8-sig"))))
        _csv_ok = (st_csv == 200
                   and h_csv.get("Content-Type", "").startswith("text/csv")
                   and "attachment" in h_csv.get("Content-Disposition", "")
                   and ".csv" in h_csv.get("Content-Disposition", "")
                   and b_csv.startswith(b"\xef\xbb\xbf")
                   and h_csv.get("X-Export-Truncated") == "true"
                   and int(h_csv.get("X-Export-Count") or -1) == len(_js_exp) == 5
                   and int(h_csv.get("X-Total-Count") or -1) == d["meta"]["total"]
                   and _csv_rows and _csv_rows[0] == _exp_fields.split(",")
                   and len(_csv_rows) == len(_js_exp) + 1)
        if _csv_ok:
            for _cr, _jr in zip(_csv_rows[1:], _js_exp):
                _want = [str(_jr["sid"]), str(_jr["seq"]), str(_jr["ts"]),
                         str(_jr["model"]),
                         "true" if _jr["is_sub"] else "false"]
                if _cr != _want:
                    _csv_ok = False
                    break
        check(_csv_ok, "CSV 导出：BOM + 表头 + 与 JSON 行逐格一致，响应头给出计数/截断")

        st_jl, h_jl, b_jl = get_noredirect(
            "/api/analytics/calls?format=jsonl&sort=cost&limit=5&fields=seq,cost,rate,is_sub")
        _jl_rows = [json.loads(x) for x in b_jl.decode("utf-8").splitlines() if x.strip()]
        _js_jl = json.loads(get("/api/analytics/calls?sort=cost&limit=5"
                                "&fields=seq,cost,rate,is_sub")[1])["data"]
        check(st_jl == 200
              and h_jl.get("Content-Type", "").startswith("application/x-ndjson")
              and "attachment" in h_jl.get("Content-Disposition", "")
              and ".jsonl" in h_jl.get("Content-Disposition", "")
              and h_jl.get("X-Export-Count") == "5"
              and h_jl.get("X-Export-Truncated") == "true"
              and _jl_rows == _js_jl
              and all(set(r) == {"seq", "cost", "rate", "is_sub"} for r in _jl_rows),
              "JSONL 导出：每行一个 JSON 对象且与 JSON 行一致")

        _st_ex, _b_ex = get("/api/sessions")
        _ex_list = json.loads(_b_ex)["data"] if _st_ex == 200 else []
        _exp_sid = (sorted(_ex_list, key=lambda x: x.get("calls") or 0)[0]["id"]
                    if _ex_list else sid)
        st_ej, h_ej, b_ej = get_noredirect(
            "/api/analytics/calls?format=jsonl&sid=%s" % quote(_exp_sid, safe=""))
        _e_lines = [x for x in b_ej.decode("utf-8").splitlines() if x.strip()]
        _exp_total = int(h_ej.get("X-Total-Count") or -1)
        check(st_ej == 200 and _exp_total == len(_e_lines)
              and h_ej.get("X-Export-Count") == str(_exp_total)
              and h_ej.get("X-Export-Truncated") == "false",
              "导出默认返回该筛选下全部行（受上限约束），不传 limit 不被默认 200 截断")
        st_eb, h_eb, b_eb = get_noredirect(
            "/api/analytics/calls?format=csv&sid=%s" % quote(_exp_sid, safe=""))
        _eb_rows = list(_csv.reader(_io.StringIO(b_eb.decode("utf-8-sig"))))
        check(st_eb == 200 and len(_eb_rows) == _exp_total + 1
              and len(_eb_rows[0]) == len(T.ANALYTICS_FIELDS),
              "CSV 默认导出全列全行（行数=total+1 含表头）")

        st_fb, b_fb = get("/api/analytics/calls?format=xml")
        _fbj = json.loads(b_fb)
        st_ef, h_ef, b_ef = get_noredirect("/api/analytics/calls?format=csv&fields=nope")
        _efj = json.loads(b_ef)
        check(st_fb == 400 and _fbj.get("ok") is False and _fbj.get("error")
              and st_ef == 400 and _efj.get("ok") is False
              and h_ef.get("Content-Type", "").startswith("application/json"),
              "非法 format 或 fields 导出仍返回 400 + JSON 错误信封")

        print("== 衍生缓存 LRU ==")
        _saved_rel = T._SUBAGENT_REL_CACHE.copy()
        try:
            T._SUBAGENT_REL_CACHE.clear()
            _dummies = [[] for _ in range(26)]
            for _d in _dummies:
                T._subagent_relations_cached(_d)
            _vals = [v[0] for v in T._SUBAGENT_REL_CACHE.values()]
            _lru_ok = (len(_vals) == 24
                       and all(v is not _dummies[0] for v in _vals)
                       and all(v is not _dummies[1] for v in _vals)
                       and any(v is _dummies[-1] for v in _vals))
            # 访问最旧保留项后它应移到队尾，再插入新项时被逐出的是下一个最旧项
            T._subagent_relations_cached(_dummies[2])
            _new_d = []
            T._subagent_relations_cached(_new_d)
            _vals2 = [v[0] for v in T._SUBAGENT_REL_CACHE.values()]
            _lru_ok = _lru_ok and len(_vals2) == 24 \
                and all(v is not _dummies[3] for v in _vals2) \
                and any(v is _dummies[2] for v in _vals2) \
                and any(v is _new_d for v in _vals2)
            check(_lru_ok, "衍生缓存溢出按访问次序 LRU 逐出最旧条目，不整表清空")
        finally:
            T._SUBAGENT_REL_CACHE.clear()
            T._SUBAGENT_REL_CACHE.update(_saved_rel)

        print("== 服务端分组聚合 /api/analytics/aggregate ==")
        st_ag, b_ag = get("/api/analytics/aggregate?by=model&limit=1000")
        ag = json.loads(b_ag)
        _ag_fields = {"calls", "pin", "hit", "miss", "pout", "credit",
                      "cost", "unpriced", "rate", "avg_pin"}
        check(st_ag == 200 and ag.get("ok") is True
              and ag["meta"]["by"] == ["model"]
              and ag["meta"]["units"]["cost"] == T.AGG_UNITS["cost"]
              and set(ag["meta"]["fields"]) == _ag_fields
              and ag["data"]
              and all(set(r) == (_ag_fields | {"model"}) for r in ag["data"]),
              "聚合端点返回统一信封、分组键 + 指标字段与 meta.units/fields")
        _tot = ag["meta"]["totals"]
        _rows_ok = all(
            r["calls"] > 0 and r["miss"] == r["pin"] - r["hit"]
            and (abs(r["rate"] - r["hit"] / r["pin"]) < 1e-12
                 if r["pin"] else r["rate"] is None)
            and abs(r["avg_pin"] - r["pin"] / r["calls"]) < 1e-12
            for r in ag["data"])
        _sum_ok = all(
            _tot[k] == sum(r[k] for r in ag["data"])
            for k in ("calls", "pin", "hit", "miss", "pout", "unpriced"))
        check(_rows_ok and _sum_ok,
              "每组 miss/rate/avg_pin 自洽，组求和等于 meta.totals")
        check(ag["meta"]["total_groups"] == len(ag["data"])
              and ag["meta"]["truncated"] is False
              and ag["meta"]["has_more"] is False,
              "limit 足够时返回全部分组，truncated/has_more 为 false")

        st_lim, b_lim = get("/api/analytics/aggregate?by=model&limit=1")
        ag_lim = json.loads(b_lim)
        _more = ag["meta"]["total_groups"] > 1
        check(st_lim == 200 and len(ag_lim["data"]) == 1
              and ag_lim["data"] == ag["data"][:1]
              and ag_lim["meta"]["limit"] == 1
              and ag_lim["meta"]["total_groups"] == ag["meta"]["total_groups"]
              and ag_lim["meta"]["has_more"] is _more
              and ag_lim["meta"]["truncated"] is _more
              and ag_lim["meta"]["totals"] == _tot,
              "limit 只截断 rows，不影响 meta.totals / total_groups，并声明 has_more/truncated")
        st_off, b_off = get("/api/analytics/aggregate?by=model&offset=1&limit=1")
        ag_off = json.loads(b_off)
        check(st_off == 200 and ag_off["meta"]["offset"] == 1
              and ag_off["data"] == ag["data"][1:2],
              "offset 在排序后的分组上分页")
        st_dm, b_dm = get("/api/analytics/aggregate?by=day,model&limit=5")
        ag_dm = json.loads(b_dm)
        check(st_dm == 200 and ag_dm["meta"]["by"] == ["day", "model"]
              and len(ag_dm["data"]) <= 5
              and all(set(r) == (_ag_fields | {"day", "model"})
                      for r in ag_dm["data"]),
              "多维度 by=day,model 每行给出各维度键")

        st_agd, b_agd = get("/api/analytics/aggregate?by=day&from=%s&to=%s&limit=1000"
                            % (any_date, any_date))
        ag_d = json.loads(b_agd)
        check(st_agd == 200 and ag_d["meta"]["totals"]["calls"] == expected
              and all(r["day"] == any_date for r in ag_d["data"])
              and ag_d["meta"]["scope"]["time_field"].startswith("call ts")
              and ag_d["meta"]["scope"]["call_time_filtered"] is True
              and ag_d["meta"]["scope"]["session_time_filtered"] is False,
              "from/to 按调用 ts 过滤，与 /api/analytics/calls 单日总数一致"
              "（%s：%d 条）" % (any_date, expected))
        st_agw, b_agw = get("/api/analytics/aggregate?by=week&limit=1000")
        ag_w = json.loads(b_agw)
        check(st_agw == 200 and ag_w["meta"]["week_start"] == "monday"
              and ag_w["data"]
              and all(not r["week"] or
                      T.datetime.date.fromisoformat(r["week"]).weekday() == 0
                      for r in ag_w["data"])
              and ag_w["meta"]["totals"]["calls"] == _tot["calls"],
              "week 分组键为所在周周一且总量与 model 分组一致")
        st_agh, b_agh = get("/api/analytics/aggregate?by=hour&limit=5")
        ag_h = json.loads(b_agh)
        check(st_agh == 200
              and ag_h["meta"]["hour_format"].startswith("YYYY-MM-DD HH:00")
              and len(ag_h["data"]) <= 5
              and all(not r["hour"] or
                      re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:00$", r["hour"])
                      for r in ag_h["data"]),
              "hour 分组键为本地 YYYY-MM-DD HH:00 且 meta 声明小时格式")
        st_agsub, b_agsub = get("/api/analytics/aggregate?by=is_sub&limit=10")
        ag_sub = json.loads(b_agsub)
        check(st_agsub == 200 and ag_sub["data"]
              and all(isinstance(r["is_sub"], bool) for r in ag_sub["data"])
              and sum(r["calls"] for r in ag_sub["data"]) == _tot["calls"],
              "is_sub 分组键为布尔且各组求和等于总量")

        _agg_sid = None
        _st_sa, _b_sa = get("/api/sessions")
        _sess_sa = json.loads(_b_sa)["data"] if _st_sa == 200 else []
        for _sx in sorted(_sess_sa, key=lambda x: x.get("calls") or 0)[:5]:
            _stx, _bx = get("/api/analytics/calls?sid=%s&limit=1&fields=pin"
                            % _sx["id"])
            if _stx == 200 and json.loads(_bx)["meta"]["total"] <= T.ANALYTICS_MAX_LIMIT:
                _agg_sid = _sx["id"]
                break
        _agg_pair = False
        if _agg_sid:
            _st1, _b1 = get("/api/analytics/aggregate?by=src&sid=%s&limit=10" % _agg_sid)
            _st2, _b2 = get("/api/analytics/calls?sid=%s&limit=500"
                            "&fields=pin,hit,pout,credit,cost" % _agg_sid)
            if _st1 == 200 and _st2 == 200:
                _a1 = json.loads(_b1)
                _c2 = json.loads(_b2)
                _r2 = _c2["data"]
                _t2 = _a1["meta"]["totals"]
                _agg_pair = (
                    _t2["calls"] == _c2["meta"]["total"] == len(_r2)
                    and _t2["pin"] == sum(r["pin"] for r in _r2)
                    and _t2["hit"] == sum(r["hit"] for r in _r2)
                    and _t2["pout"] == sum(r["pout"] for r in _r2)
                    and abs(_t2["credit"] - sum(r["credit"] for r in _r2)) < 1e-3
                    and abs(_t2["cost"] - sum(r["cost"] for r in _r2)) < 0.01)
                _st3, _b3 = get("/api/analytics/aggregate?by=src&sid=%s"
                                "&billed_only=1&limit=10" % _agg_sid)
                _a3 = json.loads(_b3)
                _billed = sum(1 for r in _r2 if (r["credit"] > 0 or r["cost"] > 0))
                _agg_pair = _agg_pair and _st3 == 200 \
                    and _a3["meta"]["totals"]["calls"] == _billed
        check(_agg_pair,
              "聚合 totals 与 /api/analytics/calls 明细逐列求和一致，billed_only 只保留计费调用")
        _bad_aggs = [
            "/api/analytics/aggregate?by=foo",
            "/api/analytics/aggregate?by=",
            "/api/analytics/aggregate?from=bad",
            "/api/analytics/aggregate?from=2026-12-20&to=2026-12-01",
            "/api/analytics/aggregate?billed_only=maybe",
            "/api/analytics/aggregate?is_sub=maybe",
        ]
        _bad_ok = True
        for _u in _bad_aggs:
            _s, _b = get(_u)
            _obj = json.loads(_b)
            if not (_s == 400 and _obj.get("ok") is False
                    and isinstance(_obj.get("error"), str)):
                _bad_ok = False
        check(_bad_ok, "非法 by / from-to / billed_only / is_sub 返回 400 + 错误信封")

        _fb = None
        _rc_sess = next((s for s in T.STORE.sessions()
                         if isinstance(s.get("rows_c"), T.G.CallRows)), None)
        if _rc_sess is not None:
            _base_fb, _st_base = T.analytics_aggregate({"by": ["is_sub"], "limit": ["11"]})
            _saved_rows = _rc_sess["rows_c"]
            try:
                _rc_sess["rows_c"] = None
                T._AGG_CACHE.clear()
                _resp_fb, _st_fb = T.analytics_aggregate(
                    {"by": ["is_sub"], "limit": ["10"], "offset": ["0"]})
                _fb = (_st_base == 200 and _st_fb == 200
                       and _resp_fb["meta"]["fallback_sessions"]
                       == _base_fb["meta"]["fallback_sessions"] + 1
                       and _resp_fb["meta"]["degraded"] is True
                       and _resp_fb["meta"]["totals"] == _base_fb["meta"]["totals"])
            finally:
                _rc_sess["rows_c"] = _saved_rows
                T._AGG_CACHE.clear()
        check(_fb is True,
              "rows_c 缺失的会话回退全文并计入 fallback_sessions / degraded，合计不变")

        print("== 排行 JSON /api/rank ==")
        st_rk, b_rk = get("/api/rank?limit=5")
        d_rk = json.loads(b_rk)
        _rk_keys = {"rank", "sid", "title", "idx", "kind", "label", "ts",
                    "day", "est", "users", "product", "metric", "share", "src"}
        check(st_rk == 200 and d_rk.get("ok") is True
              and d_rk["meta"]["what"] == "block"
              and d_rk["meta"]["sort"] == "token"
              and d_rk["meta"]["order"] == "desc"
              and len(d_rk["data"]) <= 5
              and all(set(r) == _rk_keys for r in d_rk["data"])
              and all(r["rank"] == i + 1 and r["product"] == r["est"] * r["users"]
                      and 0 <= r["share"] <= 1
                      for i, r in enumerate(d_rk["data"])),
              "默认块排行 JSON：字段完整、rank 连续、product=est*users、share∈[0,1]")
        check((not d_rk["meta"]["cx"])
              and all(not (r["label"] or "").startswith("压缩摘要")
                      for r in d_rk["data"]),
              "块排行默认排除压缩摘要（meta.cx=false）")
        st_rkc, b_rkc = get("/api/rank?cx=1&limit=5")
        d_rkc = json.loads(b_rkc)
        check(st_rkc == 200 and d_rkc["meta"]["cx"] is True
              and d_rkc["meta"]["total"] >= d_rk["meta"]["total"],
              "cx=1 纳入压缩摘要，total 不小于默认视图")

        st_rk2, b_rk2 = get("/api/rank?what=call&sort=token&limit=5")
        d_rk2 = json.loads(b_rk2)
        _rk2_keys = {"rank", "sid", "title", "seq", "model", "model_key",
                     "tool", "ts", "day", "pin", "pout", "total", "turn",
                     "metric", "share", "src"}
        _tot2 = [r["total"] for r in d_rk2["data"]]
        check(st_rk2 == 200 and d_rk2["meta"]["what"] == "call"
              and d_rk2["meta"]["totals"]["calls"] == d_rk2["meta"]["total"]
              and all(set(r) == _rk2_keys and r["total"] == r["pin"] + r["pout"]
                      and r["metric"] == r["total"] for r in d_rk2["data"])
              and all(_tot2[i] >= _tot2[i + 1] for i in range(len(_tot2) - 1)),
              "调用排行 JSON：total=pin+pout、metric 与排序键一致且降序")
        st_rk3, b_rk3 = get("/api/rank?what=call&sort=in&order=asc&limit=10")
        d_rk3 = json.loads(b_rk3)
        _ins = [r["pin"] for r in d_rk3["data"]]
        check(st_rk3 == 200 and d_rk3["meta"]["order"] == "asc"
              and all(r["metric"] == r["pin"] for r in d_rk3["data"])
              and all(_ins[i] <= _ins[i + 1] for i in range(len(_ins) - 1)),
              "调用排行 sort=in&order=asc 正序并正确落到 metric=pin")
        st_rk4, b_rk4 = get("/api/rank?what=call&sort=token&offset=2&limit=2")
        d_rk4 = json.loads(b_rk4)
        check(st_rk4 == 200 and len(d_rk4["data"]) <= 2
              and all(r["rank"] in (3, 4) for r in d_rk4["data"])
              and ("what=call" in (d_rk2["meta"].get("next") or "")
                   if d_rk2["meta"]["total"] > 5 else True),
              "排行 JSON offset/limit 分页且 meta.next 保留参数")

        _pick_k = next((r["model_key"] for r in d_rk2["data"] if r["model_key"]), "")
        if _pick_k:
            st_rkk, b_rkk = get("/api/rank?what=call&k=%s&limit=100"
                                % quote(_pick_k, safe=""))
            d_rkk = json.loads(b_rkk)
            _k_ok = (st_rkk == 200 and d_rkk["meta"]["k"] == [_pick_k]
                     and d_rkk["data"]
                     and all(r["model_key"] == _pick_k for r in d_rkk["data"])
                     and d_rkk["meta"]["total"] <= d_rk2["meta"]["total"])
        else:
            _k_ok = False
        _multi_k = []
        for _r in d_rk["data"]:
            if _r["kind"] and _r["kind"] not in _multi_k:
                _multi_k.append(_r["kind"])
        _k2_ok = False
        if _multi_k:
            _st_k2, _b_k2 = get("/api/rank?k=%s&limit=100"
                                % ",".join(quote(x, safe="") for x in _multi_k))
            _d_k2 = json.loads(_b_k2)
            _k2_ok = (_st_k2 == 200
                      and _d_k2["meta"]["k"] == sorted(_multi_k, key=T.ORDER.index)
                      and all(r["kind"] in _multi_k for r in _d_k2["data"])
                      and _d_k2["meta"]["total"] >= len(d_rk["data"]))
        check(_k_ok and _k2_ok, "k 单值与逗号多值筛选生效并回显规范化 k 列表")

        _rk_day = d_rk2["data"][0]["day"] if d_rk2["data"] else ""
        _day_ok = False
        if _rk_day:
            _st_d1, _b_d1 = get("/api/rank?what=call&from=%s&to=%s&limit=500"
                                % (_rk_day, _rk_day))
            _d_d1 = json.loads(_b_d1)
            _st_d2, _b_d2 = get("/api/analytics/aggregate?by=day&from=%s&to=%s&limit=1"
                                % (_rk_day, _rk_day))
            _d_d2 = json.loads(_b_d2)
            _day_ok = (_st_d1 == 200 and _st_d2 == 200
                       and _d_d1["data"]
                       and all(r["day"] == _rk_day for r in _d_d1["data"])
                       and _d_d1["meta"]["total"] == _d_d2["meta"]["totals"]["calls"])
        check(_day_ok, "本地日期闭区间 from/to 与聚合端点同日调用数一致")

        _bad_rks = [
            "/api/rank?what=foo",
            "/api/rank?what=block&sort=in",
            "/api/rank?order=sideways",
            "/api/rank?from=bad",
            "/api/rank?from=2026-12-20&to=2026-12-01",
            "/api/rank?what=call&k=no-such-model",
            "/api/rank?cx=maybe",
        ]
        _bad_rks_ok = True
        for _u in _bad_rks:
            _s, _b = get(_u)
            _obj = json.loads(_b)
            if not (_s == 400 and _obj.get("ok") is False
                    and isinstance(_obj.get("error"), str)):
                _bad_rks_ok = False
        check(_bad_rks_ok, "排行 JSON 非法 what/sort/order/日期/k/cx 返回 400 + 错误信封")

        print("== 字段字典 /api/schema ==")
        st_sc, b_sc = get("/api/schema")
        d_sc = json.loads(b_sc)
        sc = d_sc.get("data") or {}
        _f = sc.get("fields") or {}
        _c_al = ((_f.get("analytics_calls") or {}).get("columns") or {})
        check(st_sc == 200 and d_sc.get("ok") is True
              and sc.get("api_version") == T.APP_VERSION
              and set(_c_al) == set(T.ANALYTICS_FIELDS)
              and all(set(v) == {"type", "unit", "nullable", "desc"}
                      and v["type"] and v["unit"] and v["desc"]
                      for v in _c_al.values())
              and _c_al["rate"]["nullable"] is True
              and _c_al["ts"]["unit"] == "unix_ms",
              "schema 给出宽表 %d 列类型 / 单位 / 可空 / 说明，与 ANALYTICS_FIELDS 一致"
              % len(T.ANALYTICS_FIELDS))
        _aggsc = _f.get("analytics_aggregate") or {}
        _dims = _aggsc.get("dimensions") or {}
        _mets = _aggsc.get("metrics") or {}
        check(set(_dims) == set(T.AGG_DIMS) == set(T._AGG_DIM_SCHEMA)
              and set(_mets) == set(T.AGG_UNITS)
              and all(_mets[k]["unit"] == T.AGG_UNITS[k] for k in T.AGG_UNITS)
              and _mets["rate"]["nullable"] is True
              and _mets["avg_pin"]["nullable"] is True,
              "schema 聚合维度与 AGG_DIMS 一致、指标单位与 AGG_UNITS 一致")
        _rk_sc = _f.get("rank") or {}
        _blk_keys = set((_rk_sc.get("block") or {}).get("row") or {})
        _cll_keys = set((_rk_sc.get("call") or {}).get("row") or {})
        _rk_sc_ok = (_blk_keys == _rk_keys and _cll_keys == _rk2_keys)
        if d_rk["data"]:
            _rk_sc_ok = _rk_sc_ok and set(d_rk["data"][0]) == _blk_keys
        if d_rk2["data"]:
            _rk_sc_ok = _rk_sc_ok and set(d_rk2["data"][0]) == _cll_keys
        check(_rk_sc_ok, "schema 排行行字段与 /api/rank 实际返回逐字段一致")
        _exp_routes = [r["route"] for r in T.ROUTE_SPEC if r["kind"] == "api"]
        _ep = sc.get("endpoints") or []
        check([e.get("route") for e in _ep] == _exp_routes
              and all(e.get("doc") for e in _ep)
              and "/api/schema" in [e.get("route") for e in _ep],
              "schema 端点清单与 ROUTE_SPEC 全部 API 端点一致（%d 条）"
              % len(_exp_routes))
        check((_f.get("stats") or {}).get("units") == T.STATS_UNITS,
              "schema 携带 /api/stats 字段量纲表")

        print("== 三桶字段 / sid 精筛 / 数据新鲜度 ==")
        st_s, b_s = get("/api/sessions")
        sess_s = json.loads(b_s)["data"]
        check(all("hit" in s and "miss" in s and "rate" in s for s in sess_s)
              and all(s["miss"] == s["pin"] - s["hit"]
                      and 0 <= s["rate"] <= 1
                      and (s["rate"] == 0 if not s["pin"] else True)
                      for s in sess_s),
              "/api/sessions 每行含 hit/miss/rate，miss=pin-hit，rate∈[0,1] 且 pin=0 时为 0（%d 会话）"
              % len(sess_s))
        st_sid, b_sid = get("/api/analytics/calls?sid=%s&limit=500" % sid)
        d_sid = json.loads(b_sid)
        check(st_sid == 200 and d_sid["meta"]["total"] > 0
              and all(r["sid"] == sid for r in d_sid["data"]),
              "sid 精筛只返回该会话（total=%s）" % d_sid["meta"].get("total"))
        st_none, b_none = get("/api/analytics/calls?sid=no-such-session&limit=3")
        d_none = json.loads(b_none)
        check(st_none == 200 and d_none["data"] == [] and d_none["meta"]["total"] == 0,
              "不存在的 sid 返回空页而非 404/500")
        st_proj, b_proj = get("/api/analytics/calls?fields=is_sub,root,pin&limit=2")
        check(st_proj == 200 and all(set(r) == {"is_sub", "root", "pin"}
                                     for r in json.loads(b_proj)["data"]),
              "新增 is_sub / root 可参与 fields 投影")
        st_rf, b_rf = get("/api/analytics/calls?refresh=1&limit=2")
        m_rf = json.loads(b_rf)["meta"]
        check(st_rf == 200 and m_rf.get("refreshed") is True
              and isinstance(m_rf.get("indexed_at"), (int, float))
              and isinstance(m_rf.get("source_mtime_max"), (int, float))
              and bool(re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}",
                                m_rf.get("data_as_of", ""))),
              "refresh=1 的 meta 给出 indexed_at / source_mtime_max / data_as_of / refreshed")
        check("refresh=1" not in (m_rf.get("next") or ""),
              "分页 next 不携带 refresh，翻页不会每页强制重扫")
        # 取一个小会话，避免 limit=500 截断影响口径对齐
        small = [x for x in sess_s if 0 < x["calls"] < 400]
        t_sid = next((x["id"] for x in small if x.get("is_sub")),
                     small[0]["id"] if small else sid)
        st_al, b_al = get("/api/analytics/calls?sid=%s&refresh=1&limit=500"
                          "&fields=tool,pin,hit,pout" % t_sid)
        aligned = [r for r in json.loads(b_al)["data"]
                   if r["tool"] != "最终回答" and r["pin"] > 0]
        # 源 jsonl 在测试期间仍可能增长：refresh=1 重扫后必须重取会话摘要，
        # 否则拿测试开头缓存的旧摘要对比新宽表会稳定假失败（实测同一会话
        # pin 从 1691092 涨到 1744143，重取后三个字段差值均为 0）。
        s_al = next(x for x in json.loads(get("/api/sessions")[1])["data"]
                    if x["id"] == t_sid)
        check(sum(r["pin"] for r in aligned) == s_al["pin"]
              and sum(r["hit"] for r in aligned) == s_al["hit"]
              and sum(r["pout"] for r in aligned) == s_al["pout"],
              "refresh 后宽表按同口径过滤与 /api/sessions 的 pin/hit/pout 完全一致")
        T.STORE.get(t_sid)
        had = t_sid in T.STORE._cache
        T.STORE.sessions(refresh=True)
        cleared = t_sid not in T.STORE._cache
        T.STORE.get(t_sid)
        check(had and cleared and t_sid in T.STORE._cache,
              "refresh=1 失效会话全文缓存，下次访问重新解析最新 jsonl")

        print("== 块时间戳 / 估算 token / 成本排名 ==")
        d0 = T.STORE.get(sid)
        check(all("ts" in b and "e" in b for b in d0["ctx"]),
              "解析期给每个块写入 ts 与估算 token e（%d 块）" % len(d0["ctx"]))
        check(T.G.est_tokens("你好世界") == 4
              and T.G.est_tokens("a" * 100) == 25,
              "估算口径：CJK 1 字 ≈1 token，ASCII 4 字 ≈1 token")
        check(T.block_use_counts(d0) ==
              [len(T.block_users(d0, i)) for i in range(len(d0["ctx"]))],
              "差分 block_use_counts 与逐块二分完全一致")
        hb = T.v_block({}, sid, 0)
        check("写入时间" in hb and "估算 token" in hb and "≈" in hb,
              "块全文页 KPI 显示时间戳与 ≈ 估算 token")
        cb = T.global_stats()["costly_blocks"]
        # 真实库携带块通常远超 20，演示库不足 20；只要求非空、至多 20、降序且口径自洽。
        check(0 < len(cb) <= 20
              and all(cb[i]["cost"] >= cb[i + 1]["cost"] for i in range(len(cb) - 1))
              and all(x["cost"] == x["est"] * x["users"] for x in cb)
              and all(x["carry_tokens"] == x["cost"] for x in cb),
              "最贵的块按「估算 token × 被携带次数」降序（%d 条），并给自解释别名 carry_tokens"
              % len(cb))
        gs = T.global_stats()
        check(abs(gs["cost"] - (gs["cost_fresh"] + gs["cost_cache"]
                                + gs["cost_out"])) < 1e-6
              and all(gs[k] >= 0 for k in ("cost_fresh", "cost_cache", "cost_out")),
              "成本拆成未命中 / 缓存读 / 输出三段，三段之和等于总估算（¥%.2f）"
              % gs["cost"])
        check("成本构成" in T.v_stats({}),
              "统计页 KPI 显示成本构成占比，而不只给一个总额")
        tl = gs["tools"]
        check(tl and abs(sum(v["fresh"] for v in tl.values()) - gs["miss"])
              <= max(1.0, gs["miss"] * 0.001)
              and abs(sum(v["cost"] for v in tl.values()) - gs["cost"]) < 1e-6,
              "按工具归因的未命中 / 估算之和与全局一致（%d 个工具）" % len(tl))
        check("最终回答" in tl and not any("×" in k for k in tl),
              "工具名归一：并行调用 Bash×2 并入 Bash，空工具并入「最终回答」")
        _rc_n, _rc_ok = 0, True
        for _s in T.STORE.sessions():
            _rc = _s.get("rows_c")
            if not isinstance(_rc, T.G.CallRows):
                continue
            _rc_n += len(_rc)
            for _i in range(len(_rc)):
                _exp = T.pricing.cost_cny(_rc.model[_i], _rc.pin[_i],
                                          _rc.hit[_i], _rc.pout[_i],
                                          _rc.ts[_i]) or 0.0
                if _rc.cost[_i] != _exp or _rc[_i]["cost"] != _exp:
                    _rc_ok = False
                    break
            if not _rc_ok:
                break
        check(_rc_n > 0 and _rc_ok,
              "CallRows 扫描期预计算 cost 与 pricing.cost_cny 逐行一致（%d 行）"
              % _rc_n)
        vs = T.v_stats({})
        check('<details class="attrib"' in vs and "未命中 token 归因" in vs
              and 'class="row hd"' in vs and "占未命中" in vs,
              "统计页把归因折叠成一行摘要（details），展开才是逐工具表格")

        print("== 逐块 / 逐调用排行 /rank ==")
        for what in ("block", "call"):
            st, body = get("/rank?what=%s" % what)
            check(st == 200 and b"<script" not in body and len(body) <= MAX_HTML,
                  "/rank what=%s 200 / 零脚本 / 未越 96KB" % what)
        for what, sorts in (("block", ("token", "count", "product")),
                            ("call", ("token", "in", "out"))):
            for sk in sorts:
                st, body = get("/rank?what=%s&sort=%s" % (what, sk))
                check(st == 200 and b"<script" not in body
                      and len(body) <= MAX_HTML,
                      "/rank what=%s sort=%s 200 / 零脚本 / 未越 96KB" % (what, sk))
        h = T.v_rank({"what": ["../../x"], "sort": ["<script>"], "p": ["999999"]})
        check("<script" not in h and "按块 token" in h and "对象" in h
              and 'class="pager"' in h,
              "非法 what/sort 与越界分页回落白名单，不回显注入串")
        # 每一行就是一个对象：块行数 = 全库块数，调用行数 = 全库调用数，不做聚合
        nb = sum(len(T.STORE.get(s["id"])["ctx"]) for s in T.STORE.sessions())
        nc = sum(len(T.STORE.get(s["id"])["calls"]) for s in T.STORE.sessions())
        brows = T.rank_rows("block")
        crows = T.rank_rows("call")
        check(len(brows) == nb and len(crows) == nc,
              "逐块 / 逐调用行数与全库对象数一致（%d 块 / %d 次）" % (nb, nc))
        check(all(r[4] >= 0 and r[5] >= 0 for r in brows)
              and all(r[2]["pin"] >= 0 and r[2]["pout"] >= 0 for r in crows),
              "块 token / 携带次数、调用输入 / 输出均非负")
        for what, sorts, rows in (("block", ("token", "count", "product"), brows),
                                  ("call", ("token", "in", "out"), crows)):
            for sk in sorts:
                rr = sorted(rows, key=T.rank_sort_key(what, sk))
                vals = [T.rank_metric(what, sk, r) for r in rr]
                check(all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1)),
                      "%s 按 %s 排序结果单调不增（%d 行）" % (what, sk, len(rr)))
                ra = sorted(rows, key=T.rank_sort_key(what, sk, "asc"))
                vals = [T.rank_metric(what, sk, r) for r in ra]
                check(all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1)),
                      "%s 按 %s 正序结果单调不减（%d 行）" % (what, sk, len(ra)))
        # 筛选：种类 / 时间 / 任意组合
        kk = next((x for x in T.ORDER if any(r[3]["k"] == x for r in brows)),
                  brows[0][3]["k"])
        f1 = T.rank_filter("block", brows, kk, "", "")
        check(len(f1) > 0 and all(r[3]["k"] == kk for r in f1),
              "块种类筛选只保留该类型（%s，%d 行）" % (kk, len(f1)))
        day = next((T.G.day_key(r[3].get("ts")) for r in brows
                    if T.G.day_key(r[3].get("ts"))), "")
        f2 = T.rank_filter("block", brows, "", day, day)
        check(len(f2) > 0 and all(T.G.day_key(r[3].get("ts")) == day for r in f2),
              "块时间筛选只保留该日期（%s，%d 行）" % (day, len(f2)))
        f3 = T.rank_filter("block", brows, kk, day, day)
        check(all(r[3]["k"] == kk and T.G.day_key(r[3].get("ts")) == day
                  for r in f3),
              "块种类 + 时间组合筛选（%d 行）" % len(f3))
        mk = T.G.canon_model(crows[0][2]["model"])
        cday = next((T.G.day_key(r[2].get("ts")) for r in crows
                     if T.G.canon_model(r[2]["model"]) == mk
                     and T.G.day_key(r[2].get("ts"))), "")
        f4 = T.rank_filter("call", crows, mk, "", "")
        check(len(f4) > 0 and all(T.G.canon_model(r[2]["model"]) == mk
                                  for r in f4),
              "调用模型筛选（%s，%d 行）" % (mk, len(f4)))
        f5 = T.rank_filter("call", crows, mk, cday, cday)
        check(bool(cday) and len(f5) > 0
              and all(T.G.canon_model(r[2]["model"]) == mk
                      and T.G.day_key(r[2].get("ts")) == cday for r in f5),
              "调用模型 + 时间组合筛选（%d 行）" % len(f5))
        hf = T.v_rank({"what": ["block"], "k": [kk], "from": ["2026-13-99"],
                       "to": ["<script>"], "p": ["999999"]})
        check("<script" not in hf and "全部种类" in hf and 'class="on"' in hf
              and 'class="datepick"' in hf and 'name="from" value=""' in hf
              and 'value="%s"' % kk in hf,
              "筛选表单回显种类、非法日期被忽略，日期改自绘日历")
        check('<details class="pick">' in hf and '<select name=' not in hf,
              "种类筛选用自绘 details 菜单，不再出现原生 select")
        hc = T.v_rank({"what": ["call"], "k": [mk], "from": [day], "to": [day]})
        check("全部模型" in hc and 'class="on"' in hc and day in hc,
              "调用筛选表单回显模型与日期")
        hnone = T.v_rank({"what": ["block"], "k": [kk], "from": ["2099-01-01"],
                          "to": ["2099-12-31"]})
        check("没有匹配当前筛选条件" in hnone,
              "空结果给出提示而不是空白表格")
        def _with_linked_css(body_bytes):
            out = body_bytes
            for u in re.findall(rb'<link rel="stylesheet" href="(/static/[a-z0-9_-]+\.css)"', body_bytes):
                st_c, b_c = get(u.decode("ascii"))
                if st_c == 200:
                    out += b"\n" + b_c
            return out

        # 原生控件统一：搜索范围改 radio、color-scheme 跟随主题、日历改自绘
        st, sbody = get("/search?q=token")
        sbody_css = _with_linked_css(sbody)
        check(st == 200 and b'name="scope"' in sbody
              and b'<select name="scope"' not in sbody,
              "检索范围用 radio 分段控件，不再出现原生 select")
        check(b"color-scheme:light" in sbody_css and b"color-scheme:dark" in sbody_css,
              "页面声明 color-scheme，原生控件跟随明暗主题")
        st, rbody = get("/rank?what=block")
        rbody_css = _with_linked_css(rbody)
        check(st == 200 and b'class="datepick"' in rbody
              and b'class="calgrid"' in rbody and b'type="date"' not in rbody,
              "日期改自绘日历，页面不再有原生 date 弹层")
        hcal = T.v_rank({"what": ["block"], "k": [kk], "from": ["2026-11-01"],
                         "to": ["2026-11-30"], "cal": ["2026-10"],
                         "calfield": ["from"]})
        check("2026 年 10 月" in hcal and 'class="datepick" open' in hcal
              and "calfield=from" in hcal and "cal=2026-09" in hcal
              and "cal=2026-11" in hcal
              and "from=2026-11-01" in hcal and "to=2026-11-30" in hcal
              and "k=" + kk in hcal,
              "自绘日历翻月保持展开，日期链接保留全部筛选参数")
        check("筛选后块数" not in T.v_rank({"what": ["block"],
                                          "cal": ["2026-10"],
                                          "calfield": ["from"]}),
              "日历翻页参数不参与筛选口径")
        # 种类多选：逗号分隔多值是并集；下拉里逐项点选 / 取消，状态跟着 URL 回显
        brows = T.rank_sorted("block", "token")
        n_u = len(T.rank_filter("block", brows, "user", "", ""))
        n_t = len(T.rank_filter("block", brows, "tool_result", "", ""))
        n_both = len(T.rank_filter("block", brows, "user,tool_result", "", ""))
        hmulti = T.v_rank({"what": ["block"], "k": ["user,tool_result"]})
        check(n_both == n_u + n_t and "已选 2 类" in hmulti
              and 'name="k" value="tool_result,user"' in hmulti,
              "种类可多选组合，多值是并集且按规范顺序回显到表单")
        # 默认排除压缩摘要块，cx=1 才纳入
        hdef = T.v_rank({"what": ["block"]})
        hcx = T.v_rank({"what": ["block"], "cx": ["1"]})
        check("显示压缩摘要" in hdef and 'name="cx" value="1"' not in hdef
              and hdef.count(">压缩摘要</b>") == 0,
              "排行默认不纳入压缩摘要块")
        check("隐藏压缩摘要" in hcx and 'name="cx" value="1"' in hcx
              and hcx.count(">压缩摘要</b>") > 0,
              "cx=1 可把压缩摘要块纳入排行")
        # 正序：标签带 ↑、翻页与筛选表单都保留 order=asc，零用量行压到末尾
        ha = T.v_rank({"what": ["call"], "sort": ["token"], "order": ["asc"]})
        nzero = sum(1 for r in crows if r[2]["pin"] + r[2]["pout"] <= 0)
        check("按合计 ↑" in ha and "order=asc" in ha
              and 'name="order" value="asc"' in ha,
              "排行页正序：标签带 ↑，翻页与筛选表单都保留 order=asc")
        hd = T.v_rank({"what": ["call"], "sort": ["token"]})
        check("按合计 ↓" in hd and 'name="order"' not in hd
              and "排到了末尾" not in hd,
              "排行页默认仍是降序，URL 不回显 order")
        if nzero:
            m0 = re.search(r'<span class="num credit">([\d,]+)</span>', ha)
            check(bool(m0) and int(m0.group(1).replace(",", "")) > 0
                  and "排到了末尾" in ha,
                  "正序首页首行不是 0：%d 行零用量对象已压到末尾" % nzero)
        # 点当前排序标签翻转方向，点其他标签只换字段并保留方向
        s_tabs = re.search(r"<b>排序</b>(.*?)</div>", ha).group(1)
        links = re.findall(r'href="([^"]+)"', s_tabs)
        check(any("sort=token" in x and "order=asc" not in x for x in links)
              and all("order=asc" in x for x in links if "sort=token" not in x),
              "正序下点当前标签翻回降序，点其他标签保留 order=asc")
        # 块类型标签按类别配色，五类各一色
        check(b".chip.bk0" in rbody_css and b".chip.bk4" in rbody_css
              and b'class="chip t bk' in rbody,
              "块类型标签按类别配不同颜色")
        st, stats_body = get("/stats")
        stats_css = _with_linked_css(stats_body)
        check(b".viz2{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:stretch" in stats_css,
              "全局统计两张卡片等高对齐，不再一高一低")
        hm_rule = re.search(rb"\.hm\{[^}]*\}", stats_css)
        check(st == 200 and hm_rule is not None
              and b"overflow" not in hm_rule.group(0)
              and b"grid-template-rows:repeat(7,auto)" in hm_rule.group(0)
              and b"grid-template-columns:18px repeat(var(--hmc)" in hm_rule.group(0),
              "热力图容器不裁切气泡，显式 7 行且首列留给星期标签")
        # 色阶使用预计算 sRGB 令牌 --hm1..--hm4（零运行时 color-mix，也不把 ::after 气泡一起带淡）
        check(b".hm i.h1{background:var(--hm1)}" in stats_css
              and b"--hm1:#C5D9D4" in stats_css
              and b"opacity:.3}.hm i.h2" not in stats_css
              and b"color-mix(" not in stats_css[stats_css.index(b".hm{"):],
              "热力图色阶使用预计算 sRGB 令牌，零运行时 color-mix 且气泡不被 opacity 带淡")
        check(b"width:max-content" in stats_css,
              "气泡宽度用 max-content，不被小格子的包含块压成竖条")
        check(b"--ease-in:cubic-bezier(.4,0,.2,1)" in stats_css
              and b"::view-transition-group(trace-kpi){animation-duration:.24s" in stats_css,
              "详情入场用均衡缓动，切页使用短 KPI 过渡")
        # 性能：索引增量复用 + 已排序缓存
        a1 = G.scan_all()
        sig1 = G._SCAN_LAST["sig"]
        a2 = G.scan_all()
        sig2 = G._SCAN_LAST["sig"]
        # WorkBuddy 会实时追加 jsonl / 更新 sessions 表，两次扫描之间全库签名
        # 变化属正常：只在签名未变时才要求复用同一对象，避免实时写入造成假失败。
        check(a2 is a1 or sig2 != sig1,
              "scan_all 数据未变时复用同一索引对象（下游缓存继续命中）")
        a3 = G.scan_all(force=True)
        check(a3 is not a1 and (len(a3) == len(a1)
                                or len(G._SCAN_LAST["sig"]) != len(sig1)),
              "scan_all(force=True) 强制重建列表对象但复用文件摘要")
        s1 = T.rank_sorted("block", "product")
        s2 = T.rank_sorted("block", "product")
        check(s2 is s1, "rank_sorted 重复调用命中已排序缓存")
        ff = T.rank_filter("block", s1, "tool_result", "", "")
        expect = [r for r in s1 if r[3]["k"] == "tool_result"]
        check(len(ff) == len(expect) and all(a is b for a, b in zip(ff, expect)),
              "筛选结果保持已排序顺序，不重新排序")
        before = T.rank_rows("block")
        T.STORE.sessions(refresh=True)
        after = T.rank_rows("block")
        check(after is not before and len(after) > 0,
              "索引刷新后逐块排行重算，缓存不误命中复用的 id")
        hj = T.v_rank({"what": ["<script>"], "sort": ["y"], "p": ["1"]})
        check("%3Cscript" not in hj and "what=block" in hj and "sort=" in hj,
              "分页链接改用白名单值，不继续传播原始非法参数")

        print("== 聚合锁收窄：CALC_LOCK 只包缓存读写 ==")
        import threading as _thr2

        _orig_fp = T._index_fingerprint
        _orig_gs = T.global_stats

        # 1) global_stats 的求和计算（在缓存回填前调用指纹）不在锁内
        _ev_g, _go_g = _thr2.Event(), _thr2.Event()

        def _fp_gate(idx):
            _ev_g.set()
            _go_g.wait(3)
            return _orig_fp(idx)

        T._GS_CACHE.pop("__lock_probe__", None)
        T._index_fingerprint = _fp_gate
        try:
            _box_g = {}
            _th_g = _thr2.Thread(target=lambda: _box_g.setdefault(
                "st", T.global_stats(tag="__lock_probe__")))
            _th_g.start()
            _hit_g = _ev_g.wait(5)
            _got_g = T.CALC_LOCK.acquire(timeout=0.5) if _hit_g else False
            if _got_g:
                T.CALC_LOCK.release()
            _go_g.set()
            _th_g.join(10)
        finally:
            T._index_fingerprint = _orig_fp
            _go_g.set()
            T._GS_CACHE.pop("__lock_probe__", None)
        check(_hit_g and _got_g and not _th_g.is_alive() and "st" in _box_g,
              "global_stats 全库求和期间不持有 CALC_LOCK")

        # 2) tool_stats_cached 聚合（锁外调 tool_stats）
        _ev_t, _go_t = _thr2.Event(), _thr2.Event()
        _orig_ts = T.tool_stats

        def _ts_gate(*a, **kw):
            _ev_t.set()
            _go_t.wait(3)
            return _orig_ts(*a, **kw)

        T.tool_stats = _ts_gate
        T.TOOL_CACHE.pop("|__lock_probe__", None)
        try:
            _box_t = {}
            _th_t = _thr2.Thread(target=lambda: _box_t.setdefault(
                "ts", T.tool_stats_cached(src="__lock_probe__", refresh=True)))
            _th_t.start()
            _hit_t = _ev_t.wait(5)
            _got_t = T.CALC_LOCK.acquire(timeout=0.5) if _hit_t else False
            if _got_t:
                T.CALC_LOCK.release()
            _go_t.set()
            _th_t.join(10)
        finally:
            T.tool_stats = _orig_ts
            _go_t.set()
            T.TOOL_CACHE.pop("|__lock_probe__", None)
        check(_hit_t and _got_t and not _th_t.is_alive() and "ts" in _box_t,
              "tool_stats_cached 聚合期间不持有 CALC_LOCK")

        # 3) rank_rows 构建全库行（指纹回填前）不在锁内
        _ev_r, _go_r = _thr2.Event(), _thr2.Event()

        def _fp_gate_r(idx):
            _ev_r.set()
            _go_r.wait(3)
            return _orig_fp(idx)

        T._RANK_CACHE.clear()
        T._RANK_SORTED.clear()
        T._index_fingerprint = _fp_gate_r
        try:
            _box_r = {}
            _th_r = _thr2.Thread(target=lambda: _box_r.setdefault(
                "r", T.rank_rows("call")))
            _th_r.start()
            _hit_r = _ev_r.wait(8)
            _got_r = T.CALC_LOCK.acquire(timeout=0.5) if _hit_r else False
            if _got_r:
                T.CALC_LOCK.release()
            _go_r.set()
            _th_r.join(15)
        finally:
            T._index_fingerprint = _orig_fp
            _go_r.set()
        check(_hit_r and _got_r and not _th_r.is_alive()
              and len(_box_r.get("r") or ()) > 0,
              "rank_rows 构建全库行期间不持有 CALC_LOCK")

        # 4) rank_sorted 全库排序（排序键首次取用时）不在锁内
        _ev_s, _go_s = _thr2.Event(), _thr2.Event()
        _orig_rsk = T.rank_sort_key

        def _rsk_gate(what, sort, order="desc"):
            kf = _orig_rsk(what, sort, order)
            seen = [False]

            def _wrapped(r):
                if not seen[0]:
                    seen[0] = True
                    _ev_s.set()
                    _go_s.wait(3)
                return kf(r)
            return _wrapped

        T._RANK_SORTED.clear()
        T.rank_sort_key = _rsk_gate
        try:
            _box_s = {}
            _th_s = _thr2.Thread(target=lambda: _box_s.setdefault(
                "r", T.rank_sorted("block", "count", "asc")))
            _th_s.start()
            _hit_s = _ev_s.wait(10)
            _got_s = T.CALC_LOCK.acquire(timeout=0.5) if _hit_s else False
            if _got_s:
                T.CALC_LOCK.release()
            _go_s.set()
            _th_s.join(15)
        finally:
            T.rank_sort_key = _orig_rsk
            _go_s.set()
        check(_hit_s and _got_s and not _th_s.is_alive()
              and len(_box_s.get("r") or ()) > 0,
              "rank_sorted 全库排序期间不持有 CALC_LOCK")

        # 5) /stats 与 /api/stats 的 global_stats 调用不在锁内，回填用短锁
        for _label, _call in (
                ("/stats", lambda: T.v_stats({})),
                ("/api/stats", lambda: T.api_route("/api/stats", {}))):
            _ev_a, _go_a = _thr2.Event(), _thr2.Event()

            def _gs_gate(*a, **kw):
                _ev_a.set()
                _go_a.wait(3)
                return _orig_gs(*a, **kw)

            T.global_stats = _gs_gate
            try:
                _box_a = {}
                _th_a = _thr2.Thread(target=lambda: _box_a.setdefault("r", _call()))
                _th_a.start()
                _hit_a = _ev_a.wait(10)
                _got_a = T.CALC_LOCK.acquire(timeout=0.5) if _hit_a else False
                if _got_a:
                    T.CALC_LOCK.release()
                _go_a.set()
                _th_a.join(15)
            finally:
                T.global_stats = _orig_gs
                _go_a.set()
            check(_hit_a and _got_a and not _th_a.is_alive() and "r" in _box_a,
                  "%s 调用 global_stats 时不在 CALC_LOCK 内" % _label)

        print("== 外部源缓存：WAL 追加必须让 Antigravity 重新解析 ==")
        import sqlite3
        import tempfile
        import shutil as _shutil
        from sources import antigravity as _ag

        def _pv(n):
            out = bytearray()
            while True:
                b = n & 0x7f
                n >>= 7
                out.append(b | (0x80 if n else 0))
                if not n:
                    return bytes(out)

        def _pbuf(fld, payload):
            return _pv(fld << 3 | 2) + _pv(len(payload)) + payload

        def _pint(fld, value):
            return _pv(fld << 3) + _pv(value)

        _blob = _pbuf(1, _pbuf(4, _pint(2, 100) + _pint(3, 10))
                      + _pbuf(19, b"test-model"))
        _home = tempfile.mkdtemp(prefix="tt-selftest-agwal-")
        try:
            _cdir = os.path.join(_home, "conversations")
            os.makedirs(_cdir)
            _db = os.path.join(_cdir, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.db")
            _con = sqlite3.connect(_db)
            _con.execute("pragma journal_mode=wal")
            _con.execute("create table gen_metadata(idx integer primary key, data blob)")
            _con.execute("create table steps(idx integer, step_type integer, metadata blob, step_payload blob)")
            _con.execute("insert into gen_metadata values(1, ?)", (_blob,))
            _con.commit()
            _n0 = sum(s["calls"] for s in _ag.scan(home=_home))
            _con.execute("insert into gen_metadata values(2, ?)", (_blob,))
            _con.commit()
            _n1 = sum(s["calls"] for s in _ag.scan(home=_home))
            check(_n0 == 1 and _n1 == 2,
                  "WAL 追加后 scan() 看见新调用，不再只认主库签名（%d -> %d）" % (_n0, _n1))
            _con.close()
        finally:
            _shutil.rmtree(_home, ignore_errors=True)

        print("== Antigravity transcript：新版 AGY 令牌与真实日期 ==")
        import tempfile as _tf
        _aghome = _tf.mkdtemp(prefix="tt-selftest-agtr-")
        try:
            _sid = "tttttttt-0000-0000-0000-000000000001"
            _tdir = os.path.join(_aghome, "brain", _sid,
                                 ".system_generated", "logs")
            os.makedirs(_tdir)
            _tf_path = os.path.join(_tdir, "transcript_full.jsonl")
            with open(_tf_path, "w", encoding="utf-8") as _f:
                for _i, (_day, _tok) in enumerate(
                        (("2026-11-26T02:00:00Z", 1111),
                         ("2026-11-27T02:00:00Z", 2222))):
                    _f.write(json.dumps({
                        "type": "PLANNER_RESPONSE", "step_index": _i + 2,
                        "created_at": _day, "model": "gemini-4-neon-xhigh",
                        "input_tokens": _tok, "cache_read_tokens": 10,
                        "output_tokens": 20}) + "\n")
            _tr, _sig = _ag._transcript_calls(_sid, home=_aghome)
            check(len(_tr) == 2 and _tr[0]["pin"] == 1121
                  and _tr[1]["ts"] > _tr[0]["ts"] and _sig is not None,
                  "transcript 解析：token 三段相加、UTC 时间按行递增")
            check(_tr[0]["model"] == "gemini-4-neon",
                  "Antigravity 推理档位后缀 xhigh 归一到基础模型 gemini-4-neon")
            check(_ag._base_model("gemini-4-neon-high") == "gemini-4-neon"
                  and _ag._base_model("claude-sonnet-5-5-medium") == "claude-sonnet-5-5"
                  and _ag._base_model("gemini-3.8-flash-n") == "gemini-3.8-flash-n"
                  and _ag._base_model("gemini-3.8-flash-tiered") == "gemini-3.8-flash-tiered",
                  "Antigravity 推理档位后缀归一，路由/计费后缀 -n/-tiered 保留")
            check(_ag._ts_utc("2026-11-27T02:00:00Z") > 0
                  and not _ag._ts_utc("bad-date"),
                  "transcript 时间戳：Z 结尾 UTC 可解析，坏值不抛异常")
            agdb = Path(_aghome) / "conversations" / (_sid + ".db")
            agdb.parent.mkdir()
            with sqlite3.connect(str(agdb)) as con:
                con.execute("create table gen_metadata(idx integer primary key, data blob)")
                con.execute("create table steps(idx integer, step_type integer, metadata blob, step_payload blob)")
            con.close()
            with patch.object(_ag, "AG_HOME", _aghome), \
                    patch.dict(os.environ, {"AG_HOME": _aghome}):
                # 子进程池用 spawn 重新 import 模块，只能从环境变量拿到临时根；
                # 只 patch 模块属性会让池里的外部源扫描退回默认目录、拿不到本会话。
                def ag_summary():
                    return next(s for s in G.scan_all() if s["id"] == "antigravity-" + _sid)

                previous = ag_summary()
                with open(_tf_path, "a", encoding="utf-8") as transcript:
                    transcript.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 4,
                                                 "created_at": "2026-11-28T02:00:00Z", "input_tokens": 123}) + "\n")
                updated = ag_summary()
                check(previous["calls"] == 2 and updated["calls"] == 3 and updated["pin"] - previous["pin"] == 123,
                      "仅追加 transcript 时，普通扫描能穿过两层缓存更新调用数与 token")
                # 主进程预热一次：G.scan_all 的外部源扫描在进程池子进程内完成，
                # 子进程的解析缓存不会回填主进程，这里手动填上才能验证缓存命中路径。
                _ag.scan(home=_aghome)
                with patch.object(_ag, "_transcript_calls", side_effect=AssertionError("缓存命中不应读全文")):
                    check(_ag.scan(home=_aghome)[0]["calls"] == 3, "会话缓存命中时只读文件签名")
        finally:
            _shutil.rmtree(_aghome, ignore_errors=True)

        print("== 文档与代码一致性 ==")
        ddir = os.path.join(ROOT, "docs")
        rd = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
        docs = rd + "".join(
            path.read_text(encoding="utf-8")
            for path in sorted(Path(ddir).rglob("*.md")))
        check("PAGE_SESSIONS=%d" % T.PAGE_SESSIONS in docs
              and "`PAGE_SESSIONS` | %d" % T.PAGE_SESSIONS in docs,
              "文档里的首页分页常量与代码一致（PAGE_SESSIONS=%d）" % T.PAGE_SESSIONS)
        check("%d 列，含" % len(T.ANALYTICS_FIELDS) in docs and "四个源" not in docs,
              "文档里的宽表列数与数据源表述与代码一致（%d 列 / 五源）"
              % len(T.ANALYTICS_FIELDS))
        _api_n = sum(1 for r in T.ROUTE_SPEC if r["kind"] == "api")
        check(("%d 条" % len(T.ROUTE_SPEC)) in docs
              and ("%d 个 JSON 端点" % _api_n) in docs
              and "/api/analytics/aggregate" in docs,
              "文档端点计数与 ROUTE_SPEC 一致（%d 条 / %d 个 JSON 端点）"
              % (len(T.ROUTE_SPEC), _api_n))
        check(len(rd.encode()) < 40 * 1024,
              "README 保持入口页体量（< 40 KB，实际 %.1f KB）"
              % (len(rd.encode()) / 1024.0))
        en = (Path(ROOT) / "README.en.md").read_text(encoding="utf-8")
        readmes = (rd, en)
        targets = {m.split("#", 1)[0] for body in readmes for m in re.findall(r"\]\(([^)\s]+)\)", body)
                   if not m.startswith(("#", "http:", "https:"))}
        missing = sorted(m for m in targets if not (Path(ROOT) / m).is_file())
        check(not missing, "双语 README 的本地链接和配图都存在（%s）" % (missing or "无缺失"))
        skill_path = os.path.join(ROOT, "skills", "token-trace", "SKILL.md")
        skill = open(skill_path, encoding="utf-8").read() if os.path.isfile(skill_path) else ""
        api_routes = {r["route"].split("?")[0] for r in T.ROUTE_SPEC if r["kind"] == "api"}
        skill_paths = set(re.findall(r"/api/[A-Za-z0-9_<>/.-]+", skill)) - {"/api"}
        unknown = sorted(p for p in skill_paths if p not in api_routes)
        check(skill.startswith("---\nname: token-trace\n")
              and "TRACE_PORT" in skill and "Server: TokenTrace/" in skill
              and "TRACE_NO_BROWSER=1" in (Path(ddir) / "INSTALL.md").read_text(encoding="utf-8"),
              "技能包含探活依据，安装手册提供无头启动方式")
        check({"/api/health", "/api/schema"} <= skill_paths and not unknown,
              "技能的探活、能力发现与其他 API 引用均属于已注册端点")
        usg = open(os.path.join(ddir, "USAGE.md"), encoding="utf-8").read()
        api_doc = (Path(ddir) / "API.md").read_text(encoding="utf-8")
        quick_routes = re.findall(r"^\| `GET (/api/[^?` ]+)", api_doc, re.M)
        check(sorted(quick_routes) == sorted(api_routes),
              "API 速查与全部 JSON 路由逐一对应且无重复")
        check("skills/token-trace/SKILL.md" in rd and "skills/token-trace/SKILL.md" in usg
              and all(os.path.exists(os.path.join(ROOT, p))
                      for p in re.findall(r"\]\((skills/[\w./-]+)\)", rd)),
              "README / USAGE 提到技能文件且链接存在")
        check("`tt`" in rd and "`tt`" in skill and "简称" in skill,
              "README 与 skill 统一声明 tt 别名")
        _sk_c = HTTPConnection("127.0.0.1", PORT, timeout=5)
        _sk_c.request("GET", "/skill")
        _sk_r = _sk_c.getresponse()
        _sk_body = _sk_r.read()
        _sk_disp = _sk_r.getheader("Content-Disposition") or ""
        _sk_ct = _sk_r.getheader("Content-Type") or ""
        _sk_c.close()
        check(_sk_r.status == 200 and 'filename="SKILL.md"' in _sk_disp
              and "text/markdown" in _sk_ct and b"name: token-trace" in _sk_body
              and 'href="/skill"' in T.update_tools()
              and "/skill" in rd and "/skill" in usg,
              "GET /skill 可离线下载 SKILL.md，设置菜单提供导出链接且 README/USAGE 已同步")
        figure = Path(ddir) / "figure"
        svg = (figure / "architecture.svg").read_text(encoding="utf-8")
        mmd = (figure / "architecture.mmd").read_text(encoding="utf-8")
        check(all(all(name in diagram for name in ("WorkBuddy", "Codex", "ZCode", "DSH", "Antigravity"))
                  and "%d 个端点" % _api_n in diagram for diagram in (svg, mmd))
              and "四个只读数据源" not in svg,
              "架构图和图源均包含五个来源与当前 %d 个 JSON 端点" % _api_n)
        check("可视化页面" in svg and "只读 JSON API" in svg
              and 'id="sh"' in svg and 'class="code"' in svg
              and not any(x in svg for x in ("重活全在后端", "原文一字不丢", "照样能用", "提供供")),
              "架构图标题居中、带阴影与代码样式，标明页面与 API 两类入口")
        check(all("tt waste --here --priority" in body and "tt compare --here" in body
                  for body in readmes), "双语 README 说明如何定位开销和对照用量")
        # README 展示对应语言的总览和界面，技术架构图由架构文档单独展示。
        architecture = (Path(ddir) / "reference" / "architecture.md").read_text(encoding="utf-8")
        check(re.search(r"!\[[^]]*\]\(\.\./figure/architecture\.svg\)", architecture),
              "架构文档展示技术架构图")
        handoff_doc = (Path(ddir) / "guide" / "handoff-example.md").read_text(encoding="utf-8")
        check(all(q in handoff_doc for q in ("tt handoff --here", "tt commands --sid")),
              "独立交接示例保留本机查询与命令回查")
        def readme_examples(body, overview):
            visible = re.sub(r"<details>.*?</details>", "", body, flags=re.S)
            illustrations = re.findall(r"!\[[^]]*\]\(([^)]+)\)", visible)
            demo = body.find("docs/demo/demo-handoff")
            handoff_ref = body.find("docs/guide/handoff-example.md")
            return (0 <= handoff_ref < demo
                    and overview in illustrations
                    and "docs/figure/architecture.svg" not in body
                    and "docs/reference/architecture.md#架构一览" in visible
                    and any(path.endswith(".png") for path in illustrations))
        check(readme_examples(rd, "docs/figure/overview.svg")
              and readme_examples(en, "docs/figure/overview.en.svg") and "Claude Code" not in rd,
              "双语 README 展示对应语言的总览图和界面，保留交接示例与架构文档入口")
        version = "v" + T.APP_VERSION
        releases = (Path(ddir) / "RELEASE.md").read_text(encoding="utf-8")
        check(all(version in body for body in (rd, en, api_doc))
              and re.search(r"^### " + re.escape(version) + r"(?![\w.-])", releases, re.M),
              "当前版本在双语 README、API 和发布说明中均可定位")
        check("[简体中文](README.md)" in en and
              all("core/cli.py demo" in text and "docs/demo/demo-handoff" in text for text in (rd, en)),
              "双语 README 可互相跳转，包含离线演示命令与单文件示例")

        print("== 同源校验：远程部署（--host 0.0.0.0 + 令牌） ==")
        class _Srv(object):
            server_address = ("0.0.0.0", PORT)

        class _Hdr(dict):
            def get(self, k, d=None):
                return dict.get(self, k, d)

        def _same_origin(host, token="", origin="", sfs=""):
            h = T.Handler.__new__(T.Handler)
            h.server = _Srv()
            h.path = "/"
            h._set_cookie = False
            hd = _Hdr()
            if host:
                hd["Host"] = host
            if token:
                hd["Authorization"] = "Bearer " + token
            if origin:
                hd["Origin"] = origin
            if sfs:
                hd["Sec-Fetch-Site"] = sfs
            h.headers = hd
            return h._same_origin_ok()

        _tok0 = T.TOKEN
        try:
            T.TOKEN = ""
            check(_same_origin("127.0.0.1:%d" % PORT),
                  "同源校验：默认 loopback 部署（无令牌）放行")
            check(not _same_origin("192.168.1.9:%d" % PORT),
                  "同源校验：无令牌时非 loopback Host 一律拒绝（防 DNS rebinding）")
            T.TOKEN = "selftest-token"
            check(not _same_origin("192.168.1.9:%d" % PORT),
                  "同源校验：非 loopback 且不带令牌拒绝")
            check(_same_origin("192.168.1.9:%d" % PORT, token="selftest-token",
                               origin="http://192.168.1.9:%d" % PORT,
                               sfs="same-origin"),
                  "同源校验：--host 0.0.0.0 + 合法令牌 + 同源 Origin 放行"
                  "（/shutdown、/download 不再恒 403）")
            check(not _same_origin("192.168.1.9:%d" % PORT, token="selftest-token",
                                   origin="https://evil.example", sfs="cross-site"),
                  "同源校验：带令牌也不接受跨站 Origin")
        finally:
            T.TOKEN = _tok0

        print("== 运行期零写盘 ==")
        check(not os.path.isdir(os.path.join(ROOT, "__pycache__")),
              "项目目录无 __pycache__")
        st, body = get("/api/health")
        check(json.loads(body)["data"].get("write_files") is False,
              "/api/health 自报 write_files=false")
        hv = json.loads(body)["data"]
        check(hv.get("version") == T.APP_VERSION
              and (hv.get("update") or {}).get("state") == "off"
              and (hv.get("update") or {}).get("auto") is False,
              "/api/health 暴露版本号与自动检查开关（v%s / %s，--no-update-check 生效）"
              % (hv.get("version"), (hv.get("update") or {}).get("state")))
        def _post_noredirect(path, form=None, headers=None, timeout=120):
            class _NR(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, hdrs, newurl):
                    return None
            data = urlencode(form).encode("utf-8") if form is not None else b""
            hdrs = {"Content-Type": "application/x-www-form-urlencoded"} if form is not None else {}
            if headers:
                hdrs.update(headers)
            req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method="POST")
            try:
                with urllib.request.build_opener(_NR).open(req, timeout=timeout) as r:
                    return r.status, dict(r.headers), r.read()
            except urllib.error.HTTPError as e:
                return e.code, dict(e.headers), e.read()
        st_chk, hd_chk, _ = _post_noredirect(
            "/check", headers={"Referer": BASE + "/stats?x=1"})
        loc_chk = hd_chk.get("Location", "")
        check(st_chk == 303 and loc_chk == "/stats?x=1&_upd=1#upd-result",
              "POST /check 查完 303 回来源页带 #upd-result，不渲染独立结果页（%s %s）"
              % (st_chk, loc_chk))
        st_evil, hd_evil, _ = _post_noredirect(
            "/check", headers={"Referer": "https://evil.example/x"})
        check(st_evil == 303 and hd_evil.get("Location") == "/?_upd=1#upd-result",
              "外站 Referer 一律回首页，不给开放跳转留口子")
        st_dl, hd_dl, _ = _post_noredirect(
            "/download", headers={"Referer": BASE + "/stats"})
        check(st_dl == 303 and hd_dl.get("Location") == "/stats?_upd=1#upd-result",
              "POST /download 同源校验后 303 回原页；--no-update-check 下不联网")
        st_back, b_back = get("/?_upd=1")
        check(st_back == 200 and b'class="boot"' not in b_back,
              "带 _upd=1 回跳的首页直接展示检查结果")
        print("== 详情页流式渲染 ==")
        demo = T.page("T", [("索引", "/")], '<div class="kpi">x</div>')
        check(demo.count(T.PAGE_SPLIT) == 1
              and demo.index(T.PAGE_SPLIT) > demo.index("</header>"),
              "page() 在页眉之后、正文之前留一个流式分段标记")
        head = T.page_head_block("T", [("索引", "/")], "HINT-骨架")
        check(head.count("<header>") == 1 and "</html>" not in head
              and head.count("</style>") >= 1 and 'id="ttboot"' in head
              and "HINT-骨架" in head,
              "第一段 = head（含全量 CSS）+ 页眉 + 骨架，且不闭合文档")
        check('<div class="kpi"' not in head,
              "第一段不含正文（骨架盖住的确实是「还没解析」）")
        tail = T.page_tail(demo)
        check(tail.startswith('<div class="wrap">') and tail.count("</html>") == 1
              and T.BOOT_OFF in tail and tail.rstrip().endswith("</html>"),
              "第二段从正文起到底，骨架撤场样式在 </html> 之前")
        joined = head.replace(T.boot_html("HINT-骨架"), "", 1) + tail
        check(joined.count("<html") == 1 and joined.count("</html>") == 1
              and joined.count("<header>") == 1 and joined.count("<footer>") == 1
              and joined.count(T.PAGE_SPLIT) == 0,
              "两段拼接后仍是单个完整文档（页眉页脚各一次）")
        bar = T.BOOT_CSS[T.BOOT_CSS.index("#ttboot .bar i{"):]
        bar = bar[:bar.index("}")]
        check("transform" in bar and "animation" in bar
              and "width:" not in bar and "background-position" not in bar
              and "filter" not in bar,
              "骨架进度条只动 transform（合成层动画），不碰 width / filter / 背景位移")
        check(".14s" in T.BOOT_CSS and "@keyframes ttboot-out" in T.BOOT_CSS
              and "visibility:hidden" in T.BOOT_CSS,
              "骨架延迟 140ms 淡入（快请求看不到），撤场后 visibility:hidden 释放合成层")
        check("prefers-reduced-motion" in T.BOOT_CSS
              and "#ttboot .bar i{animation:none" in T.BOOT_CSS.replace("\n", ""),
              "reduce 动效偏好下骨架不动画")
        print("== 检索配额 / 时间范围 / 流式骨架 / 渲染防卡顿 ==")
        check(T.SEARCH_MAX == 80 and T.SEARCH_PER_SESSION == 4,
              "默认检索总数回落到 80，单会话默认上限为 4（%d / %d）"
              % (T.SEARCH_MAX, T.SEARCH_PER_SESSION))
        check(T.SEARCH_LOCK is not T.CALC_LOCK,
              "检索扫描与统计/排行聚合使用独立锁，互不阻塞")
        # 1) 搜索页可调节 limit / per / 时间范围，且零脚本 / 无原生 select / 无原生 date
        st_s, b_s = get("/search?q=token&limit=20&per=2")
        s_txt = b_s.decode("utf-8", "replace")
        check(st_s == 200 and b"<script" not in b_s and b"<select" not in b_s
              and b'type="date"' not in b_s
              and "总数 20 条" in s_txt and "单会话 2 条" in s_txt
              and 'name="limit"' in s_txt and 'name="per"' in s_txt
              and 'class="sfilt"' in s_txt and 'class="datepick' in s_txt
              and "重置筛选" in s_txt,
              "/search 提供总数/单会话配额调节与 mtime 时间范围控件（零脚本、无原生弹层）")
        # 2) 流式骨架：未命中缓存的新词先发 ttboot，重复词（命中缓存）走同步直出
        fresh_term = "streamprobe99"
        st_m, b_m = get("/search?q=" + fresh_term)
        st_h, b_h = get("/search?q=" + fresh_term)
        m_kb = re.search(rb"HTML ([\d.]+) KB", b_m)
        m_kb_ok = bool(m_kb) and abs(float(m_kb.group(1)) - len(b_m) / 1024.0) <= 0.15
        check(st_m == 200 and b'id="ttboot"' in b_m and T.BOOT_OFF.encode() in b_m
              and m_kb_ok and st_h == 200 and b'id="ttboot"' not in b_h,
              "/search 新词走流式加载动画（页脚 KB 准确），缓存命中走同步直出")
        st_fm, b_fm = get("/find?q=" + fresh_term)
        st_fh, b_fh = get("/find?q=" + fresh_term)
        check(st_fm == 200 and b'id="ttboot"' in b_fm and T.BOOT_OFF.encode() in b_fm
              and st_fh == 200 and b'id="ttboot"' not in b_fh,
              "/find 新词走流式加载动画，缓存命中走同步直出")
        # 3) limit 与 per_session（含 per=0 不限）真实生效 + API 契约
        q_probe = urlencode({"q": probe_term})
        st_a1, b_a1 = get("/api/search?%s&limit=5&per=1" % q_probe)
        st_a0, b_a0 = get("/api/search?%s&limit=50&per=0" % q_probe)
        j_a1 = json.loads(b_a1)
        j_a0 = json.loads(b_a0)
        sid_counts_a1 = {}
        for item in j_a1["data"]:
            sid_counts_a1[item["sid"]] = sid_counts_a1.get(item["sid"], 0) + 1
        check(st_a1 == 200 and j_a1["meta"]["limit"] == 5
              and j_a1["meta"]["per_session"] == 1
              and 0 < len(j_a1["data"]) <= 5
              and all(v <= 1 for v in sid_counts_a1.values()),
              "/api/search limit=5&per=1 精确生效（命中 %d 条，单会话最多 1 条）" % len(j_a1["data"]))
        check(st_a0 == 200 and j_a0["meta"]["per_session"] == 0
              and len(j_a0["data"]) >= len(j_a1["data"]),
              "/api/search per=0 解除单会话上限（%d >= %d）"
              % (len(j_a0["data"]), len(j_a1["data"])))
        # 4) mtime 时间范围过滤：过去/未来区间裁剪、非法 from > to 提示、/find 不串缓存
        latest_day = T.fmt_ts(max(s["mtime"] for s in sessions), "%Y-%m-%d", "")
        st_in, b_in = get("/api/search?%s&from=%s&to=%s" % (q_probe, latest_day, latest_day))
        st_out, b_out = get("/api/search?%s&from=2099-01-01&to=2099-12-31" % q_probe)
        st_bad, b_bad = get("/api/search?%s&from=2026-12-31&to=2026-01-01" % q_probe)
        j_in, j_out, j_bad = json.loads(b_in), json.loads(b_out), json.loads(b_bad)
        check(st_in == 200 and j_in["meta"].get("from") == latest_day
              and j_in["meta"].get("to") == latest_day and len(j_in["data"]) > 0,
              "/api/search 按 mtime 当日区间命中（%s，%d 条）" % (latest_day, len(j_in["data"])))
        check(st_out == 200 and len(j_out["data"]) == 0 and j_out["meta"]["scanned"] == 0,
              "/api/search 未来区间零扫描提前裁剪（scanned=%d）" % j_out["meta"]["scanned"])
        check(st_bad == 200 and "起始日期不能晚于结束日期" in j_bad["meta"]["note"],
              "/api/search from > to 返回明确提示")
        st_f_all, b_f_all = get("/api/find?" + q_probe)
        st_f_out, b_f_out = get("/api/find?%s&from=2099-01-01&to=2099-12-31" % q_probe)
        st_f_in, b_f_in = get("/api/find?%s&from=%s&to=%s" % (q_probe, latest_day, latest_day))
        check(st_f_all == 200 and st_f_out == 200 and st_f_in == 200
              and json.loads(b_f_out)["meta"]["total"] == 0
              and json.loads(b_f_in)["meta"]["total"] > 0,
              "/api/find 按 mtime 时间范围过滤且不误复用未过滤缓存")
        # 5) stream_head 支持外部源体积估算（.zst / file / calls）与 1MB 阈值
        fake_zst = {"id": "fake-zst-id", "path": "dsh://fake", "file": "/nonexistent.jsonl.zst",
                    "source_bytes": 250 * 1024, "calls": 10, "title": "zst test"}
        fake_zcode = {"id": "fake-zcode-id", "path": "zcode://fake",
                      "source_bytes": 0, "calls": 120, "title": "zcode test"}
        with patch.object(T.STORE, "by_id", return_value=fake_zst), \
             patch.object(T.STORE, "is_cached", return_value=False):
            hz = T.stream_head("fake-zst-id", "/s/fake-zst-id")
        with patch.object(T.STORE, "by_id", return_value=fake_zcode), \
             patch.object(T.STORE, "is_cached", return_value=False):
            hzc = T.stream_head("fake-zcode-id", "/s/fake-zcode-id/b/0")
        check(hz is not None and 'id="ttboot"' in hz and hzc is not None and "120 次调用" in hzc,
              "stream_head 覆盖外部源（.zst 压缩估算 + ZCode 调用数估算）")
        # 6) CSS 渲染防卡顿护栏 + 性能优化开关（静态 CSS 强缓存 & 离屏 content-visibility）
        check("transform:scaleY" in T.CSS_NAV and "transition:top" not in T.CSS_NAV,
              ".navcard:before 改用合成层 transform:scaleY，不触发布局重排")
        check(".row{" in T.CSS and "content-visibility:auto;contain-intrinsic-size:auto 38px" in T.CSS
              and ".row.srow{" in T.CSS,
              "常规列表行与检索卡片均启用 content-visibility:auto 降低首帧布局与绘制开销")
        check("box-shadow" not in T.CSS_VIZ[T.CSS_VIZ.index(".cal-c i{"):T.CSS_VIZ.index(".cal-c:hover")],
              "月历格子过渡去掉逐帧 box-shadow 重绘")
        st_h_on, b_h_on = get("/")
        h_on_txt = b_h_on.decode("utf-8", "replace")
        css_links = re.findall(r'<link rel="stylesheet" href="(/static/[a-z0-9_-]+\.css)"', h_on_txt)
        check(st_h_on == 200 and "性能优化" in h_on_txt and 'id="perf-tip"' in h_on_txt
              and 'action="/perf-toggle"' in h_on_txt and 'name="on" value="0"' in h_on_txt
              and len(css_links) >= 1,
              "性能优化默认开启：页眉提供 POST 开关与 ⓘ 说明浮层，页面使用同源 /static/*.css")
        st_css_200, hd_css_200, b_css_200 = get_noredirect(css_links[0])
        etag_css = hd_css_200.get("ETag") or ""
        st_css_304, _, _ = get_noredirect(css_links[0], headers={"If-None-Match": etag_css})
        check(st_css_200 == 200 and "immutable" in (hd_css_200.get("Cache-Control") or "")
              and len(b_css_200) > 10000 and st_css_304 == 304,
              "同源静态 CSS 返回 200 + immutable 强缓存，带 ETag 返回 304")
        st_gz, hd_gz, b_gz = get_noredirect(css_links[0], headers={"Accept-Encoding": "gzip"})
        etag_gz = hd_gz.get("ETag") or ""
        st_gz_304, _, _ = get_noredirect(
            css_links[0], headers={"Accept-Encoding": "gzip", "If-None-Match": etag_gz})
        check(st_gz == 200 and hd_gz.get("Content-Encoding") == "gzip"
              and "Accept-Encoding" in (hd_gz.get("Vary") or "")
              and etag_gz.endswith('-gz"') and etag_gz != etag_css
              and len(b_gz) * 2 < len(b_css_200) and st_gz_304 == 304,
              "同源静态 CSS 支持预压缩 gzip 协商与独立 ETag 304")
        st_p403, _, _ = _post_noredirect("/perf-toggle", {"on": "0"}, headers={"Origin": "https://evil.example"})
        st_poff, hd_poff, _ = _post_noredirect("/perf-toggle", {"on": "0"}, headers={"Referer": BASE + "/stats"})
        st_h_off, b_h_off = get("/")
        h_off_txt = b_h_off.decode("utf-8", "replace")
        st_pon, _, _ = _post_noredirect("/perf-toggle", {"on": "1"}, headers={"Referer": BASE + "/"})
        check(st_p403 == 403 and st_poff == 303 and hd_poff.get("Location") == "/stats"
              and st_h_off == 200 and '<link rel="stylesheet"' not in h_off_txt and "<style>" in h_off_txt
              and "content-visibility:visible" in h_off_txt
              and 'action="/perf-toggle"' in h_off_txt and 'name="on" value="1"' in h_off_txt
              and len(b_h_off) > len(b_h_on) + 25000
              and st_pon == 303,
              "性能优化 POST 开关受同源保护：关闭后退回全量内联单文件 HTML（零外链样式表且恢复可见渲染），重开恢复瘦身")
        st_sa, hd_sa, b_sa = get_noredirect("/?standalone=1&download=1")
        sa_txt = b_sa.decode("utf-8", "replace")
        st_h_after, b_h_after = get("/")
        check(st_sa == 200 and "<link " not in sa_txt and "<style>" in sa_txt
              and "content-visibility:visible" in sa_txt
              and 'id="ttboot"' not in sa_txt
              and "attachment" in (hd_sa.get("Content-Disposition") or "")
              and st_h_after == 200 and b'<link rel="stylesheet"' in b_h_after,
              "?standalone=1&download=1 单次导出自包含离线 HTML，不改变全局性能优化状态")
        # 7) 行级分块早停检索与全量扫描口径一致（含 scope=all / blocks、per=1 / 4 / 0）
        T.SEARCH_CACHE.clear()
        T.STORE._cache.clear()
        os.environ.pop("TRACE_NO_LINESCAN", None)
        eq_fast = T.search(probe_term, scope="all", limit=20, per_session=2)
        T.SEARCH_CACHE.clear()
        T.STORE._cache.clear()
        os.environ["TRACE_NO_LINESCAN"] = "1"
        try:
            eq_full = T.search(probe_term, scope="all", limit=20, per_session=2)
        finally:
            os.environ.pop("TRACE_NO_LINESCAN", None)
        check(eq_fast == eq_full and len(eq_fast[0]) > 0,
              "scope=all 行级分块早停与全量扫描结果逐字段一致（%d 条）" % len(eq_fast[0]))
        # 8) 前端/API 交互一致性回归：分页不传 refresh、/tools?view=progs 保留视图、
        #    /rank 正序切压缩摘要保 order=asc、v_output ?raw=1/高亮、/api/* ?src= 生效、state 白名单
        pg_clean = T.pager("/find", {"q": ["token"], "refresh": ["1"], "standalone": ["1"]}, 0, 10, 25)
        api_pg = T.paged([1], 10, 0, 1, "/api/find", {"q": ["token"], "refresh": ["1"]})
        check("refresh=" not in pg_clean and "standalone=" not in pg_clean
              and "refresh=" not in (api_pg["meta"].get("next") or ""),
              "HTML 与 API 分页链接自动剥离一次性 refresh / standalone 参数")
        tp_html = T.v_tools({"view": ["progs"]})
        check('name="view" value="progs"' in tp_html,
              "/tools?view=progs 筛选表单保留 view=progs，提交不弹回按工具视图")
        rk_asc = T.v_rank({"what": ["block"], "sort": ["token"], "order": ["asc"]})
        check("order=asc" in rk_asc and ("cx=1" in rk_asc),
              "/rank 正序视图下压缩摘要开关保留 order=asc")
        cx_m = re.search(r'href="([^"]*cx=1[^"]*)"', rk_asc)
        check(bool(cx_m) and "order=asc" in cx_m.group(1),
              "/rank 正序切换「显示压缩摘要」链接完整保留 order=asc")
        st_as, b_as = get("/api/stats?src=workbuddy")
        st_at, b_at = get("/api/tools?src=workbuddy")
        st_ase, b_ase = get("/api/sessions?src=workbuddy")
        st_as0, b_as0 = get("/api/stats?src=__none__")
        check(st_as == 200 and st_at == 200 and st_ase == 200 and st_as0 == 200
              and json.loads(b_as0)["data"]["sessions"] == 0
              and json.loads(b_as)["data"]["sessions"] > 0
              and all((x.get("src") or "workbuddy") == "workbuddy"
                      for x in json.loads(b_ase)["data"]),
              "/api/stats、/api/tools、/api/sessions 正确支持 ?src= 平台筛选")
        st_bad_st, b_bad_st = get("/api/s/%s/calls/1/context?state=invalid_xyz" % sid)
        st_all_st, b_all_st = get("/api/s/%s/calls/1/context?state=all" % sid)
        check(st_bad_st == 200 and st_all_st == 200
              and json.loads(b_bad_st)["meta"]["total"] == json.loads(b_all_st)["meta"]["total"],
              "调用上下文 API 对非法 state 白名单回落到 all，不返回误导性空表")
        d_out = T.STORE.get(sid)
        out_seq = next((c["seq"] for c in d_out["calls"] if c["out"]), 0)
        if out_seq:
            st_oraw, b_oraw = get("/s/%s/o/%d?raw=1" % (sid, out_seq))
            out_txt = d_out["calls"][out_seq - 1]["out"][0]["text"]
            m_w = re.search(r"[A-Za-z]{3,}", out_txt)
            if m_w:
                st_oq, b_oq = get("/s/%s/o/%d?q=%s" % (sid, out_seq, m_w.group(0)))
                check(st_oraw == 200 and st_oq == 200 and b"<mark>" in b_oq,
                      "输出详情页支持 ?raw=1 纯文本与 ?q= 关键词高亮及跳片")
            else:
                check(st_oraw == 200, "输出详情页支持 ?raw=1 纯文本")
        # 9) 16 KiB 会话级 Bloom 过滤器（零写盘 / 零假阴性 / 不泄露到 API）+ 外部源早停
        from core import bloom as _blm
        _ss_deep = T.STORE.sessions()
        # 外部源（SQLite/.zst/Codex）在 deep 阶段即带 Bloom；本地 .jsonl 已有 mmap 行级早停，
        # 默认不在 deep 或后台常驻池构本地 Bloom（避免 540 MB 后台 CPU 争抢与 VmSize 膨胀），
        # 仅在显式开启磁盘倒排同步时按需调用 warm_local_blooms。
        _ext_deep = [x for x in _ss_deep if T.is_ext_summary(x)]
        _loc_deep = [x for x in _ss_deep if not T.is_ext_summary(x)]
        _valid_bloom_sizes = (_blm.BLOOM_MIN_BYTES, _blm.BLOOM_MID_BYTES, _blm.BLOOM_BYTES)
        check(all(isinstance(x.get("bloom"), bytes) and len(x["bloom"]) in _valid_bloom_sizes
                  for x in _ext_deep),
              "深索引为全部外部源会话构建自适应 Bloom 过滤器（%d 个外部源）" % len(_ext_deep))
        check(all(x.get("bloom") is None for x in _loc_deep),
              "默认 deep 索引不为本地 .jsonl 构 Bloom（零额外 CPU 开销，%d 个本地会话）" % len(_loc_deep))
        _loc_sample = [dict(x) for x in _loc_deep[:3]]
        T.warm_local_blooms(_loc_sample, keep_grams=False)
        check(all(isinstance(x.get("bloom"), bytes) and len(x["bloom"]) in _valid_bloom_sizes
                  for x in _loc_sample),
              "按需 warm_local_blooms 可为本地会话生成自适应 Bloom（抽检 %d 个）" % len(_loc_sample))
        _api_ss = json.loads(get("/api/sessions")[1])["data"]
        check(all("bloom" not in x and "bloom_scope" not in x and "file" not in x for x in _api_ss),
              "/api/sessions 剥离 bloom / bloom_scope / file 内部字段")
        _bb = _blm.BloomBuilder()
        _bb.add("TokenTrace_Search 性能分析工具 2026")
        _bf = _bb.finish()
        _bf_raw = _blm.bloom_from_raw_bytes(
            b'{"text":"TokenTrace_Search \\u6027\\u80fd\\u5206\\u6790 2026"}')
        _rare_miss = "龥齉龘爨爩"
        check(_blm.may_contain(_bf, _blm.query_checks("trace_search"))
              and _blm.may_contain(_bf, _blm.query_checks("性能"))
              and _blm.may_contain(_bf_raw, _blm.query_checks("性能"))
              and not _blm.may_contain(_bf, _blm.query_checks(_rare_miss)),
              "Bloom 过滤器支持 ASCII 3-gram / 中文 2-gram 及 \\uXXXX 转义零假阴性判定并剪枝无关词")
        # 超大会话饱和封顶（双闸门）：中等代码/重复串（唯一 gram 远未饱和）保持精确过滤，
        # 只有超过唯一 gram 上限或百万级原始发射量保护上限时才落定全 1 位图（零假阴性）。
        _bb_med = _blm.BloomBuilder()
        _bb_med.add(" ".join("var_session_%05d_handler_%04x" % (i, i * 7) for i in range(6000)))
        _bf_med = _bb_med.finish()
        check(_bf_med != b"\xff" * _blm.BLOOM_BYTES
              and _blm.may_contain(_bf_med, _blm.query_checks("var_session_00042"))
              and not _blm.may_contain(_bf_med, _blm.query_checks("zzqqkkmm")),
              "Bloom 统计唯一 gram 上限，常规中等代码会话（raw_cnt>10 万但位图未满）不被提前全 1 化")
        _bb_big = _blm.BloomBuilder()
        _bb_big.add("abcdefghij" * 50000)
        _bf_big = _bb_big.finish()
        check(_bf_big == b"\xff" * _blm.BLOOM_BYTES
              and _blm.may_contain(_bf_big, _blm.query_checks("anything")),
              "Bloom 超过饱和/保护上限时按全 1 位图落定（零假阴性，不再枚举百万级 3-gram）")
        _bb_keep = _blm.BloomBuilder(keep_grams=True)
        _bb_keep.add("alpha beta gamma")
        _bb_keep.finish()
        _bb_keep_over = _blm.BloomBuilder(keep_grams=True)
        _bb_keep_over.add("a" * (_blm.KEEP_RAW_GRAM_CAP + 100))
        _bf_keep_over = _bb_keep_over.finish()
        check(len(_bb_keep.grams_u32()) > 0
              and _bf_keep_over == b"\xff" * _blm.BLOOM_BYTES
              and _bb_keep_over.grams_u32() is None
              and _blm.bloom_from_raw_bytes(b"a" * (_blm.KEEP_RAW_GRAM_CAP + 100), keep_grams=True)
                  == (b"\xff" * _blm.BLOOM_BYTES, None),
              "keep_grams 常规会话保留精确 gram 集合，超出独立保护上限时返回 grams=None 跳过入倒排（零假阴性）")
        # 10) 可选持久化 SQLite 索引缓存 + posting-BLOB n-gram 倒排表（在隔离临时库验证，不受本机活跃会话追加写与 base64 干扰）
        from core import index_cache as _IC
        check(not _IC.enabled() and json.loads(get("/api/health")[1])["data"]["index_cache"]["enabled"] is False,
              "默认模式不启用持久化索引缓存，严格保持零写盘")
        _ic_dir = tempfile.mkdtemp(prefix="tt-icache-test-")
        _ic_path = os.path.join(_ic_dir, "index.sqlite")
        _ic_wb = os.path.join(_ic_dir, "wb_home")
        _ic_proj = os.path.join(_ic_wb, "projects", "icache-ws")
        os.makedirs(_ic_proj, exist_ok=True)
        _ic_ws = "d:/项目/Demo"
        with closing(sqlite3.connect(os.path.join(_ic_wb, "workbuddy.db"))) as db, db:
            db.execute("CREATE TABLE sessions (id TEXT, cwd TEXT, title TEXT, custom_title TEXT, model TEXT)")
            db.execute("INSERT INTO sessions VALUES ('icache-s1', ?, '', '', '')", (_ic_ws,))
        for _idx_i, (_sid_i, _txt_i) in enumerate((
            ("icache-s1", "AlphaNeedle_TokenTrace 性能优化测试"),
            ("icache-s2", "BetaOther_Session 普通内容记录"),
            ("icache-s3", "GammaThird_Session 日志排查记录"),
        )):
            with open(os.path.join(_ic_proj, _sid_i + ".jsonl"), "w", encoding="utf-8") as _fh:
                _fh.write(json.dumps({"type": "session-meta", "id": _sid_i, "cwd": "/tmp/icache"}) + "\n")
                _fh.write(json.dumps({
                    "type": "message", "role": "user", "timestamp": 1700000000000 + _idx_i * 1000,
                    "content": [{"text": _txt_i}],
                }, ensure_ascii=False) + "\n")
                _fh.write(json.dumps({
                    "type": "message", "role": "assistant", "timestamp": 1700000000500 + _idx_i * 1000,
                    "content": [{"text": "回复 %d" % _idx_i}],
                    "providerData": {"requestModelName": "claude-sonnet", "rawUsage": {
                        "prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 50,
                    }},
                }, ensure_ascii=False) + "\n")
        # spawn 子进程不继承父进程 patch，必须同时把外部源目录环境变量指向空目录
        _ic_env_keys = ("WORKBUDDY_HOME", "_TT_CACHE_GRAMS",
                        "CODEX_HOME", "ZCODE_HOME", "DSH_HOME", "AG_HOME", "OPENCODE_HOME")
        _ic_saved_env = {k: os.environ.get(k) for k in _ic_env_keys}
        _ic_saved_files = dict(T.G._SCAN_FILES)
        _ic_saved_last = dict(T.G._SCAN_LAST)
        _ic_saved_ext = dict(T.G._EXT_DEEP_CACHE)
        try:
            from sources import bridge as _ic_br
            from sources import antigravity as _ic_ag, codex as _ic_cx, dsh as _ic_ds, opencode as _ic_oc, zcode as _ic_zc
            os.environ["WORKBUDDY_HOME"] = _ic_wb
            # 各源 *_HOME 是导入时固化的模块常量，只改 os.environ 对主进程无效；
            # 必须同时 patch 常量并清空增量缓存，否则 scan_all 会扫回本机 146 个外部会话。
            _ic_saved_homes = (_ic_cx.CODEX_HOME, _ic_zc.ZCODE_HOME, _ic_ds.DSH_HOME, _ic_ag.AG_HOME, _ic_oc.OPENCODE_HOME)
            _ic_saved_ext_caches = (dict(T.G._EXT_CODEX_FILES), dict(T.G._EXT_CODEX_MERGED),
                                    dict(T.G._EXT_AGY_FILES), dict(T.G._EXT_DSH_FILES),
                                    dict(T.G._EXT_SRC_CACHE), dict(T.G._EXT_DIGEST_CACHE))
            for _src_env, _src_sub, _src_mod in (("CODEX_HOME", "empty-codex", _ic_cx),
                                                 ("ZCODE_HOME", "empty-zcode", _ic_zc),
                                                 ("DSH_HOME", "empty-dsh", _ic_ds),
                                                 ("AG_HOME", "empty-ag", _ic_ag),
                                                 ("OPENCODE_HOME", "empty-opencode", _ic_oc)):
                _src_dir = os.path.join(_ic_dir, _src_sub)
                os.makedirs(_src_dir, exist_ok=True)
                os.environ[_src_env] = _src_dir
                setattr(_src_mod, _src_env, _src_dir)
            for _cache in (T.G._EXT_CODEX_FILES, T.G._EXT_CODEX_MERGED, T.G._EXT_AGY_FILES,
                           T.G._EXT_DSH_FILES, T.G._EXT_SRC_CACHE, T.G._EXT_DIGEST_CACHE):
                _cache.clear()
            with patch.object(_ic_br, "source_sigs", return_value={}), \
                 patch.object(_ic_br, "_sig", return_value=None), \
                 patch.object(_ic_br, "files_of", return_value=[]), \
                 patch.object(T.G, "_external_summaries", return_value=[]):
                # 源文件未变时，旧版摘要和倒排也不能跨版本命中。
                _old_path = os.path.join(_ic_proj, "icache-s1.jsonl")
                _old_stat = os.stat(_old_path)
                _old_sig = (_old_stat.st_mtime_ns, _old_stat.st_size)
                with patch.object(_IC, "SCHEMA_VER", "3"):
                    _IC.configure(_ic_path)
                    _old = {"id": "icache-s1", "digest": {"costly_blocks": [{"users": 1}]}}
                    _IC.save_local_many([(_old_path, _old_sig, _old)])
                    _IC.save_ext_bundle(("old",), False, [{"id": "codex-old"}])
                    _IC.update_ngrams([("icache-s1", _old_sig, "blocks", [123])])
                    check(_IC.status()["local_cached"] == _IC.status()["ngram_sessions"] == 1
                          and _IC.load_ext_bundle(("old",), False), "构造 v3 旧摘要和倒排缓存")
                    _IC.close()
                check(not _IC.configure(_ic_path, mode="readonly") and not _IC.enabled(),
                      "只读模式拒绝旧版索引缓存")
                check(_IC.configure(_ic_path), "可选 --cache-db SQLite 索引缓存可初始化")
                check(not _IC.has_warm_data() and not _IC.synced_ngram_fps(),
                      "升级后清除旧版本地摘要、外部摘要和倒排指纹")
                T.G._SCAN_FILES.clear()
                T.G._SCAN_LAST.update(sig=None, out=None)
                T.G._EXT_DEEP_CACHE.update(sig=None, no_rows=None, out=None)
                _idx1 = T.G.scan_all(force=False)
                _st1 = _IC.status()
                # 模拟冷重启：清空进程内全部索引缓存，确认第二次扫描直接从 SQLite 命中
                T.G._SCAN_FILES.clear()
                T.G._SCAN_LAST.update(sig=None, out=None)
                T.G._EXT_DEEP_CACHE.update(sig=None, no_rows=None, out=None)
                with patch.object(T.G, "scan_file", side_effect=AssertionError("should hit sqlite cache")):
                    _idx2 = T.G.scan_all(force=False)
                check(len(_idx2) == len(_idx1) == 3 and _st1["local_cached"] == 3 and _st1["ngram_sessions"] == 3
                      and all("tool_carry" in s["digest"] and
                              {"usage_uses", "usage_carry_tokens"} <= s["digest"]["costly_blocks"][0].keys()
                              for s in _idx2),
                      "启用 --cache-db 后冷重启直接命中 SQLite 缓存（跳过 scan_file，%d 会话 / %d 倒排）"
                      % (len(_idx2), _st1["ngram_sessions"]))
                _fp_map = T._index_fingerprint(_idx2)
                _cand_en = _IC.candidate_sids("AlphaNeedle_TokenTrace", _fp_map, require_all_scope=False)
                _cand_zh = _IC.candidate_sids("性能优化", _fp_map, require_all_scope=False)
                _cand_miss = _IC.candidate_sids("龥齉龘爨爩", _fp_map, require_all_scope=False)
                check(_cand_en is not None and _cand_en[0] == {"icache-s1"} and len(_cand_en[1]) == 3
                      and _cand_zh is not None and _cand_zh[0] == {"icache-s1"}
                      and _cand_miss is not None and len(_cand_miss[0]) == 0 and len(_cand_miss[1]) == 3,
                      "SQLite n-gram 倒排表精确命中中英文关键词并 0 误杀剪枝无关词")
                _drop_sid = "icache-s1"
                _IC.drop_sids([_drop_sid])
                _cand_after = _IC.candidate_sids("AlphaNeedle_TokenTrace", _fp_map, require_all_scope=False)
                check(_cand_after is None or _drop_sid not in _cand_after[1],
                      "隐私/移除会话调用 drop_sids 后立即从倒排表清除")
                # 原始工作区由 workbuddy.db 提供，旧 v4 缓存内可能没有 ws 字段。
                _local = dict(T.G._SCAN_FILES[_old_path][1])
                check(_local.pop("ws", None) == _ic_ws, "落盘前本地摘要保留原始工作区")
                _IC.save_local_many([(_old_path, _old_sig, _local)])
                _ag_ws = "/d:/%E9%A1%B9%E7%9B%AE/Demo"
                _IC.save_ext_bundle(("test-ws",), False, [{"id": "antigravity-ws", "ws": _ag_ws, "digest": {}}])
                _rules = T.PrivacyRules(workspaces=[_ic_ws, _ag_ws])
                with patch.object(_IC, "_PRIVACY_FN", _rules.enabled):
                    T.G._SCAN_FILES.clear()
                    T.G._SCAN_LAST.update(sig=None, out=None)
                    T.G.scan_all()
                    _IC.load_ext_bundle(("test-ws",), False)
                # 直接核对磁盘载荷，避免把读取时的内存脱敏误判为已写回。
                with closing(sqlite3.connect(_ic_path)) as db:
                    _loc = _IC._unpack(db.execute("SELECT payload FROM local_sessions WHERE path=?",
                                                 (_old_path,)).fetchone()[0])
                    _ext = _IC._unpack(db.execute("SELECT payload FROM ext_bundle").fetchone()[0])[0]
                check(all(r.get("_priv_stub") and "digest" not in r and "rows_b" not in r
                          for r in (_loc, _ext)), "自动模式按原始工作区修复本地和外部隐私摘要")
                # 安全解码验证：无 pickle、拒绝恶意 pickle payload
                import pickle as _pk_chk, zlib as _zl_chk, sqlite3 as _sq_chk
                _evil_flag = []
                _evil_blob = _zl_chk.compress(_pk_chk.dumps({"__tt__": "p"}))
                _bad_con = _sq_chk.connect(_ic_path)
                _bad_con.execute(
                    "UPDATE local_sessions SET payload=? WHERE path=?",
                    (_evil_blob, os.path.join(_ic_proj, "icache-s2.jsonl")))
                _bad_con.commit()
                _bad_con.close()
                _tampered = _IC.load_local_many({
                    os.path.join(_ic_proj, "icache-s2.jsonl"): (
                        os.stat(os.path.join(_ic_proj, "icache-s2.jsonl")).st_mtime_ns,
                        os.stat(os.path.join(_ic_proj, "icache-s2.jsonl")).st_size)})
                _src_ic = open(os.path.join(ROOT, "core", "index_cache.py"), encoding="utf-8").read()
                _arr_q = _IC.array("q", [0, 12, 34])
                _arr_i = _IC.array("i", [0, 1, 2])
                _lp_rt = _IC._unpack_line_prefix(_IC._pack_line_prefix(_arr_q, _arr_i))
                check("import pickle" not in _src_ic
                      and not _tampered
                      and _lp_rt == (_arr_q, _arr_i)
                      and _IC._unpack(_IC._pack({"__tt__": "raw", "b": b"\x01\x02", "t": (1, "x")}))
                          == {"__tt__": "raw", "b": b"\x01\x02", "t": (1, "x")},
                      "index_cache 使用受限 JSON + 裸字节，拒载篡改载荷")
        finally:
            _IC.close()
            for _ek, _ev in _ic_saved_env.items():
                if _ev is None:
                    os.environ.pop(_ek, None)
                else:
                    os.environ[_ek] = _ev
            T.G._SCAN_FILES.clear()
            T.G._SCAN_FILES.update(_ic_saved_files)
            T.G._SCAN_LAST.clear()
            T.G._SCAN_LAST.update(_ic_saved_last)
            T.G._EXT_DEEP_CACHE.clear()
            T.G._EXT_DEEP_CACHE.update(_ic_saved_ext)
            _ic_cx.CODEX_HOME, _ic_zc.ZCODE_HOME, _ic_ds.DSH_HOME, _ic_ag.AG_HOME, _ic_oc.OPENCODE_HOME = _ic_saved_homes
            for _cache, _saved in zip((T.G._EXT_CODEX_FILES, T.G._EXT_CODEX_MERGED, T.G._EXT_AGY_FILES,
                                       T.G._EXT_DSH_FILES, T.G._EXT_SRC_CACHE, T.G._EXT_DIGEST_CACHE),
                                      _ic_saved_ext_caches):
                _cache.clear()
                _cache.update(_saved)
            shutil.rmtree(_ic_dir, ignore_errors=True)
        # 11) 「更多性能选项」入口与 /perf 设置页（默认关闭、目录/更新模式/粒度配置、安全护栏、手动同步与清理）
        def _post_form(p, form=None, headers=None, timeout=180):
            class _NR(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, hdrs, newurl):
                    return None
            data = urlencode(form).encode("utf-8") if form is not None else b""
            hdrs = {"Content-Type": "application/x-www-form-urlencoded"}
            if headers:
                hdrs.update(headers)
            req = urllib.request.Request(BASE + p, data=data, headers=hdrs, method="POST")
            try:
                with urllib.request.build_opener(_NR).open(req, timeout=timeout) as r:
                    return r.status, dict(r.headers), r.read()
            except urllib.error.HTTPError as e:
                return e.code, dict(e.headers), e.read()

        check('href="/perf"' in h_on_txt and "更多性能选项" in h_on_txt
              and h_on_txt.index('class="cfg-pop"') < h_on_txt.index('class="cfg-item perf-ctl"')
              and h_on_txt.index('class="cfg-item perf-ctl"') < h_on_txt.index('href="/perf"')
              and h_on_txt.index('href="/perf"') < h_on_txt.index('版本与更新'),
              "设置菜单的「性能优化」分组内提供「更多性能选项」(/perf) 入口")
        st_pf, b_pf = get("/perf")
        pf_txt = b_pf.decode("utf-8", "replace")
        pf_main = pf_txt[pf_txt.index("</header>"):pf_txt.index("<footer>")]
        check(st_pf == 200 and "性能收益与写盘代价说明" in pf_txt
              and "纯内存与界面优化" in pf_txt and "可选磁盘索引缓存" in pf_txt
              and "默认关闭" in pf_txt and "仅手动 / 显式刷新更新" in pf_txt
              and "严格只读复用" in pf_txt and "<script" not in pf_txt.lower()
              and "（" not in pf_main and "）" not in pf_main,
              "GET /perf 返回 200 零脚本设置页，正文无冗余括号说明并完整展示更新模式与代价对照表")
        st_pf403, _, _ = _post_form("/perf", {"perf_opt": "1"},
                                    headers={"Origin": "https://evil.example"})
        check(st_pf403 == 403, "POST /perf 拦截跨站请求（403）")
        st_bad_dir, hd_bad_dir, _ = _post_form("/perf", {
            "perf_opt": "1", "cache_enabled": "1",
            "cache_path": os.path.join(ROOT, "bad.sqlite"),
            "update_mode": "auto", "save_index": "1",
        })
        hl_bad = json.loads(get("/api/health")[1])["data"]
        check(st_bad_dir == 303 and hd_bad_dir.get("Location") == "/perf?err=forbid_dir"
              and hl_bad["index_cache"]["enabled"] is False and hl_bad["write_files"] is False,
              "POST /perf 拒绝将缓存写入项目源码目录并保持零写盘状态")
        _pf_tmp = tempfile.mkdtemp(prefix="tt-perf-ui-")
        try:
            st_ro0, hd_ro0, _ = _post_form("/perf", {
                "perf_opt": "1", "cache_enabled": "1",
                "cache_path": _pf_tmp, "update_mode": "readonly", "save_index": "1",
            })
            check(st_ro0 == 303 and hd_ro0.get("Location") == "/perf?err=readonly_missing",
                  "只读模式下缓存文件不存在时给出明确提示，不建空库")
            st_lz, hd_lz, _ = _post_form("/perf", {
                "perf_opt": "1", "cache_enabled": "1",
                "cache_path": _pf_tmp, "update_mode": "lazy",
                "save_index": "1", "save_lines": "1", "save_ngrams": "1",
            })
            hl_lz = json.loads(get("/api/health")[1])["data"]
            expected_db = os.path.join(os.path.abspath(_pf_tmp), "index.sqlite")
            check(st_lz == 303 and hd_lz.get("Location") == "/perf?saved=1"
                  and hl_lz["index_cache"]["enabled"] is True
                  and hl_lz["index_cache"]["mode"] == "lazy"
                  and hl_lz["index_cache"]["path"] == expected_db
                  and hl_lz["index_cache"].get("local_cached", 0) == 0,
                  "POST /perf 支持自定义目录自动补 index.sqlite 与 lazy 模式（未同步前不落盘）")
            st_sy, hd_sy, _ = _post_form("/perf/sync")
            hl_sy = json.loads(get("/api/health")[1])["data"]
            check(st_sy == 303 and hd_sy.get("Location") == "/perf?synced=1"
                  and hl_sy["index_cache"].get("local_cached", 0) > 0
                  and hl_sy["index_cache"].get("ngram_sessions", 0) > 0
                  and hl_sy["index_cache"].get("line_prefixes", 0) > 0
                  and hl_sy["index_cache"].get("size_kb", 0) > 0,
                  "POST /perf/sync 立即同步全库摘要、倒排表与行前缀到缓存文件")
            st_ro1, hd_ro1, _ = _post_form("/perf", {
                "perf_opt": "1", "cache_enabled": "1",
                "cache_path": _pf_tmp, "update_mode": "readonly",
                "save_index": "1", "save_lines": "1", "save_ngrams": "1",
            })
            hl_ro1 = json.loads(get("/api/health")[1])["data"]
            st_rosy, hd_rosy, _ = _post_form("/perf/sync")
            check(st_ro1 == 303 and hd_ro1.get("Location") == "/perf?saved=1"
                  and hl_ro1["index_cache"]["enabled"] is True
                  and hl_ro1["index_cache"]["mode"] == "readonly"
                  and hl_ro1["write_files"] is False
                  and st_rosy == 303 and hd_rosy.get("Location") == "/perf?err=readonly_sync",
                  "切换为严格只读模式后 write_files=false 且拒绝写盘同步")
            st_cl, hd_cl, _ = _post_form("/perf/clear")
            hl_cl = json.loads(get("/api/health")[1])["data"]
            check(st_cl == 303 and hd_cl.get("Location") == "/perf?cleared=1"
                  and hl_cl["index_cache"]["enabled"] is False
                  and hl_cl["write_files"] is False
                  and not os.path.exists(expected_db),
                  "POST /perf/clear 关闭缓存、删除磁盘文件并恢复严格零写盘")
            if _test_perf_file:
                os.environ["TRACE_PERF_FILE"] = _test_perf_file
                try:
                    check(not os.path.exists(_test_perf_file),
                          "POST /perf/clear 同步清理跨重启偏好文件 perf-cache.json")
                    st_ps, _, _ = _post_form("/perf", {
                        "perf_opt": "1", "cache_enabled": "1",
                        "cache_path": _pf_tmp, "update_mode": "lazy",
                        "save_index": "1", "save_ngrams": "1",
                    })
                    pf_saved = T._IC.load_pref()
                    check(st_ps == 303 and pf_saved is not None
                          and pf_saved["path"] == expected_db
                          and pf_saved["mode"] == "lazy"
                          and pf_saved["save_lines"] is False
                          and pf_saved["save_ngrams"] is True,
                          "POST /perf 开启磁盘缓存时持久化跨重启偏好（不写默认态）")
                    _post_form("/perf/clear")
                    check(T._IC.load_pref() is None and not os.path.exists(_test_perf_file),
                          "再次 /perf/clear 后偏好文件清除，恢复纯净零写盘")
                    # 测试静态 CSS gzip 可选开关 + 跨重启偏好 + 恢复默认删文件
                    import re as _re_gz
                    _css_m = _re_gz.search(r'href="(/static/base-[^"]+\.css)"', get("/")[1].decode("utf-8", "replace"))
                    _css_u = _css_m.group(1) if _css_m else ""
                    _req_gz = urllib.request.Request(
                        BASE + _css_u, headers={"Accept-Encoding": "gzip"})
                    with urllib.request.urlopen(_req_gz, timeout=5) as _r_gz:
                        _enc_on = _r_gz.headers.get("Content-Encoding", "")
                        _vary_on = _r_gz.headers.get("Vary", "")
                    st_gz0, _, _ = _post_form("/perf", {
                        "perf_opt": "1", "gzip_static_present": "1",
                        "update_mode": "auto",
                    })
                    pf_gz0 = T._IC.load_pref()
                    with urllib.request.urlopen(_req_gz, timeout=5) as _r_off:
                        _enc_off = _r_off.headers.get("Content-Encoding", "")
                    # /perf/clear 应保留用户显式关闭的 gzip 偏好
                    _post_form("/perf/clear")
                    pf_after_cl = T._IC.load_pref()
                    # 重新开启 gzip 且未开磁盘缓存 → 删偏好文件恢复零写盘
                    st_gz1, _, _ = _post_form("/perf", {
                        "perf_opt": "1", "gzip_static_present": "1",
                        "gzip_static": "1", "update_mode": "auto",
                    })
                    with urllib.request.urlopen(_req_gz, timeout=5) as _r_on2:
                        _enc_on2 = _r_on2.headers.get("Content-Encoding", "")
                    check(bool(_css_u) and _enc_on == "gzip" and "Accept-Encoding" in _vary_on
                          and st_gz0 == 303
                          and pf_gz0 is not None and pf_gz0["enabled"] is False and pf_gz0["gzip_static"] is False
                          and _enc_off == ""
                          and pf_after_cl is not None and pf_after_cl["gzip_static"] is False
                          and st_gz1 == 303
                          and _enc_on2 == "gzip"
                          and T._IC.load_pref() is None and not os.path.exists(_test_perf_file),
                          "/perf 静态 CSS gzip 开关生效、关闭态跨重启保留且恢复默认即删偏好文件")
                    # 测试 skip_subagents 开关：默认关闭、开启态跨重启保留且 /perf/clear 后保留、恢复默认即删偏好文件
                    with patch.object(T.STORE, "_start_bg_refresh"):
                        st_ss1, _, _ = _post_form("/perf", {
                            "perf_opt": "1", "gzip_static_present": "1", "gzip_static": "1",
                            "skip_subagents_present": "1", "skip_subagents": "1",
                            "update_mode": "auto",
                        })
                        pf_ss1 = T._IC.load_pref()
                        _post_form("/perf/clear")
                        pf_ss_cl = T._IC.load_pref()
                        st_ss0, _, _ = _post_form("/perf", {
                            "perf_opt": "1", "gzip_static_present": "1", "gzip_static": "1",
                            "skip_subagents_present": "1",
                            "update_mode": "auto",
                        })
                    check(st_ss1 == 303 and T.G.SKIP_SUBAGENTS is False
                          and pf_ss1 is not None and pf_ss1["enabled"] is False
                          and pf_ss1["skip_subagents"] is True
                          and pf_ss_cl is not None and pf_ss_cl["skip_subagents"] is True
                          and st_ss0 == 303
                          and T._IC.load_pref() is None and not os.path.exists(_test_perf_file),
                          "/perf 跳过 Codex 子代理深索引开关默认关闭、开启态跨重启保留且恢复默认即删偏好文件")
                finally:
                    T.G.set_skip_subagents(False)
                    os.environ.pop("TRACE_PERF_FILE", None)
        finally:
            shutil.rmtree(_pf_tmp, ignore_errors=True)
        # == P0 与外部源（DSH / ZCode / /search / /api/health / Win rss_mb）回归 ==
        print("== P0 缺陷修复与 DSH / ZCode 提速回归 ==")
        # 1) /api/health 冷态非阻塞：_index=None 时不触发同步 G.scan_all
        _saved_idx = T.STORE._index
        try:
            T.STORE._index = None
            with patch.object(T.G, "scan_all", side_effect=AssertionError("health 不应同步触发 scan_all")):
                _hl_raw = T.api_route("/api/health", {})
            _hl_obj = json.loads(_hl_raw[2])["data"]
            check(_hl_raw[0] == 200 and _hl_obj["status"] == "ok"
                  and _hl_obj["index_ready"] is False and _hl_obj["sessions"] == 0,
                  "/api/health 冷态未就绪时非阻塞直出（不触发同步轻索引）")
        finally:
            T.STORE._index = _saved_idx

        # 2) core/memory.py Windows x64 ctypes argtypes/restype 显式签名
        import ctypes as _ct
        from core import memory as _mem_mod
        _fake_called = {}

        class _FakeFn:
            def __init__(self, name, ret_fn):
                self._name = name
                self._ret_fn = ret_fn
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                _fake_called[self._name] = (self.argtypes, self.restype, args)
                return self._ret_fn(*args)

        def _fake_pmi(handle, p_pmc, cb):
            # ctypes.byref(m) -> _obj 为原 PMC 结构
            p_pmc._obj.WorkingSetSize = int(64 * 1048576)
            return 1

        class _FakeWinDLL:
            class kernel32:
                GetCurrentProcess = _FakeFn("GetCurrentProcess", lambda: -1)
            class psapi:
                GetProcessMemoryInfo = _FakeFn("GetProcessMemoryInfo", _fake_pmi)

        with patch.object(_mem_mod.os, "name", "nt"), \
             patch.object(_ct, "windll", _FakeWinDLL, create=True):
            # Linux 上 ctypes.wintypes 缺省不定义，临时注入最小桩对象验证签名赋值
            import types as _types
            _fake_wt = _types.SimpleNamespace(DWORD=_ct.c_uint32, BOOL=_ct.c_int, HANDLE=_ct.c_void_p)
            with patch.dict(sys.modules, {"ctypes.wintypes": _fake_wt}), \
                 patch.object(_ct, "wintypes", _fake_wt, create=True):
                _win_rss = _mem_mod.rss_mb()
        check(_win_rss == 64.0
              and _fake_called["GetCurrentProcess"][1] is _ct.c_void_p
              and _fake_called["GetProcessMemoryInfo"][0] is not None
              and len(_fake_called["GetProcessMemoryInfo"][0]) == 3,
              "Windows rss_mb 显式声明 HANDLE argtypes/restype 并正确读出 WorkingSetSize")

        # 3) /search scope=all 切并行前经 Bloom 剪枝，且 codex/agy 早停精确判 turns
        from sources import codex as _cx_mod, antigravity as _ag_mod
        from core import bloom as _blm_mod
        _tmp_s = tempfile.mkdtemp(prefix="tt-search-p0-")
        try:
            _cx_p = os.path.join(_tmp_s, "rollout-p0.jsonl")
            _cx_lines = [
                json.dumps({"type": "session_meta", "payload": {"session_id": "cx-p0", "cwd": "/tmp"}}),
                json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "前一百二十字全是无关描述" + "x" * 160 + " 唯一尾词NeedleZ"}]
                }}),
                json.dumps({"type": "response_item", "payload": {
                    "type": "function_call_output", "output": "输出也有唯一尾词NeedleZ"
                }}),
            ]
            with open(_cx_p, "w", encoding="utf-8") as _fh:
                _fh.write("\n".join(_cx_lines) + "\n")
            _cx_spec = T._prefilter_needles("NeedleZ")
            _cx_st, _cx_rows = _cx_mod.search_blocks_early(
                _cx_p, "NeedleZ", _cx_spec[0], _cx_spec[1], 4, T._hit_positions)
            check(_cx_st == "complete" and len(_cx_rows) == 2,
                  "Codex search_blocks_early 精确核对前 120 字：后段命中返回 complete 而非 done（%s/%d）"
                  % (_cx_st, len(_cx_rows)))

            # 并行切换分支必须保留 Bloom 剪枝（不把 Bloom 排除的外部会话送进 _search_parallel）
            _blm_miss = _blm_mod.BloomBuilder()
            _blm_miss.add("completely unrelated content only")
            _b_miss = _blm_miss.finish()
            _blm_hit = _blm_mod.BloomBuilder()
            _blm_hit.add("contains targetneedle alpha")
            _b_hit = _blm_hit.finish()
            _fake_targets = [
                {"id": "antigravity-keep-0", "ws": "/tmp", "path": "antigravity://keep-0",
                 "file": "", "mtime": 1000, "src": "antigravity", "bloom": _b_hit, "bloom_scope": "all"},
            ] + [
                {"id": "antigravity-skip-%d" % i, "ws": "/tmp", "path": "antigravity://skip-%d" % i,
                 "file": "", "mtime": 900 - i, "src": "antigravity", "bloom": _b_miss, "bloom_scope": "all"}
                for i in range(40)
            ] + [
                {"id": "antigravity-keep-1", "ws": "/tmp", "path": "antigravity://keep-1",
                 "file": "", "mtime": 100, "src": "antigravity", "bloom": _b_hit, "bloom_scope": "all"},
            ]
            _par_seen = []
            with patch.object(T.STORE, "sessions", return_value=_fake_targets), \
                 patch.object(T, "SEARCH_SERIAL_SWITCH_SEC", 0.0), \
                 patch.object(T, "SEARCH_PARALLEL_MIN", 1), \
                 patch.object(T, "_search_parallel",
                              side_effect=lambda rest, *a, **kw: (_par_seen.extend(s["id"] for s in rest), ([], False))[1]), \
                 patch.object(T.G, "build", return_value=([], [], {}, [])):
                T.SEARCH_CACHE.clear()
                T.search("targetneedle", scope="all")
            check(_par_seen == ["antigravity-keep-1"],
                  "/search scope=all 切并行前执行 Bloom 剪枝，40 个外部不命中会话零进入子进程池（实际 %s）" % _par_seen)

            # 4) ZCode 单次聚合 scan + 批量 calls 映射 + 带空格路径 URI 打开
            from sources import zcode as _zc_mod
            import sqlite3 as _sq
            _zc_dir = os.path.join(_tmp_s, "zc space dir", "cli", "db")
            os.makedirs(_zc_dir, exist_ok=True)
            _zc_db = os.path.join(_zc_dir, "db.sqlite")
            _con = _sq.connect(_zc_db)
            try:
                _con.executescript("""
                    CREATE TABLE session (id TEXT, title TEXT, parent_id TEXT, directory TEXT,
                                          time_created INTEGER, time_deleted INTEGER);
                    CREATE TABLE model_usage (session_id TEXT, assistant_message_id TEXT,
                                              started_at INTEGER, attempt_index INTEGER,
                                              model_id TEXT, input_tokens INTEGER,
                                              output_tokens INTEGER, cache_read_input_tokens INTEGER,
                                              turn_id INTEGER, status TEXT, trace_id TEXT,
                                              time_to_first_token_ms INTEGER, duration_ms INTEGER,
                                              tool_call_count INTEGER);
                    CREATE TABLE part (id TEXT, session_id TEXT, message_id TEXT,
                                       time_created INTEGER, sequence INTEGER, data TEXT);
                    CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER,
                                          sequence INTEGER, data TEXT);
                """)
                _con.execute("INSERT INTO session VALUES ('zs1','Z测试','','/ws/z',1780000000000,NULL)")
                _con.execute("INSERT INTO message VALUES ('m1','zs1',1780000000000,0,'{\"role\":\"assistant\"}')")
                _con.execute("INSERT INTO part VALUES ('p1','zs1','m1',1780000000000,0,'{\"type\":\"tool\",\"tool\":\"Bash\",\"state\":{\"input\":{\"command\":\"ls\"},\"output\":\"ok\"}}')")
                _con.execute("INSERT INTO part VALUES ('p2','zs1','m1',1780000000001,1,'{\"type\":\"tool\",\"tool\":\"Bash\",\"state\":{\"input\":{\"command\":\"pwd\"},\"output\":\"/\"}}')")
                _con.execute("INSERT INTO model_usage VALUES ('zs1','m1',1780000000005,0,'glm-5',1000,200,600,1,'ok','t1',50,300,2)")
                _con.execute("INSERT INTO model_usage VALUES ('zs1','m1',1780000000010,1,'glm-5',0,0,0,1,'error','t2',0,10,0)")
                _con.commit()
            finally:
                _con.close()
            _zcon = _zc_mod.connect(os.path.join(_tmp_s, "zc space dir"))
            try:
                _zss = _zc_mod.scan(_zcon, home=os.path.join(_tmp_s, "zc space dir"))
                _zcs = _zc_mod.calls(_zcon, "zs1")
            finally:
                _zcon.close()
            check(len(_zss) == 1 and _zss[0]["pin"] == 1000 and _zss[0]["hit"] == 600
                  and _zss[0]["calls"] == 1 and _zss[0]["raw_calls"] == 2
                  and _zss[0].get("_ver") == (2, 2)
                  and len(_zcs) == 2 and _zcs[0]["tool"] == "Bash×2",
                  "ZCode 跨平台只读 URI（含空格）、无子查询 scan/_ver 与批量 calls 工具聚合全对齐")

            # 5) DSH keep_ctx=False 字节跳解与 file_hint / scan_one 契约
            from sources import dsh as _dsh_mod
            _dsh_f = os.path.join(_tmp_s, "session-dshfast", "session.v4.jsonl")
            os.makedirs(os.path.dirname(_dsh_f), exist_ok=True)
            _dsh_evs = [
                {"type": "session", "id": "dshfast", "cwd": "/ws/d", "createdAt": 1780000000000},
                {"type": "turn/start", "time": 1780000000001},
                {"type": "user/message", "time": 1780000000002, "data": {"content": "hello dsh fast"}},
                {"type": "assistant/message", "time": 1780000000003, "data": {
                    "message": {"source": {"model": "ds-r1"}, "content": "ok"},
                    "usage": {"inputTokens": 100, "cacheReadTokens": 400, "cacheWriteTokens": 50, "outputTokens": 80},
                }},
                {"type": "tool/call", "time": 1780000000004, "data": {"name": "Bash", "arguments": "{\"cmd\":\"ls\"}"}},
                {"type": "tool/result", "time": 1780000000005, "data": {"message": {"content": "x" * 50000}}},
            ]
            with open(_dsh_f, "w", encoding="utf-8") as _fh:
                _fh.write("\n".join(json.dumps(x) for x in _dsh_evs) + "\n")
            _dr_fast = _dsh_mod.parse(_dsh_f, keep_ctx=False)
            _dr_full = _dsh_mod.parse(_dsh_f, keep_ctx=True)
            _ds_one = _dsh_mod.scan_one(_dsh_f)
            _dctx, _dcs, _dmeta, _dturns = _dsh_mod.build("dsh://dshfast", file_hint=_dsh_f, tokens=False)
            check(_dr_fast["calls"][0]["tool"] == _dr_full["calls"][0]["tool"] == "Bash"
                  and _dr_fast["calls"][0]["pin"] == _dr_full["calls"][0]["pin"] == 550
                  and _ds_one is not None and _ds_one["id"] == "dsh-dshfast"
                  and len(_dctx) == 4 and all(b["e"] == 0 for b in _dctx),
                  "DSH 字节快跳 keep_ctx=False 与全量解析 0 差异，scan_one 与 build(file_hint, tokens=False) 生效")
        finally:
            shutil.rmtree(_tmp_s, ignore_errors=True)

        st_stop, b_stop = get("/shutdown", method="POST")
        check(st_stop == 200 and "已停止".encode("utf-8") in b_stop,
              "页面「停止服务」POST 返回停止回执并关停进程")

        print("== 界面层叠修复 / 极速弹出 / 冷启动 API 行为回归 ==")
        # 1) 设置弹层与弹窗层叠隔离 + 撤销 view-transition-name 防止穿透覆盖
        check("header:has(.cfg[open]){position:relative;z-index:25}" in T.CSS
              and "header:has(.upd-modal:target,.upd-result:target){position:relative;z-index:55}" in T.CSS
              and ":root:has(.cfg[open]," in T.CSS
              and ".ovgrid{view-transition-name:none}" in T.CSS
              and "@view-transition{navigation:none}" in T.BOOT_CSS
              and T.Handler.disable_nagle_algorithm is True,
              "设置弹层/弹窗/骨架屏均具备正确层叠上下文并隔离 view-transition-name，Handler 启用 TCP_NODELAY")

        # 2) boot_page_head 0ms 自包含首段（零渲染阻塞外链）+ page_from_header 补发样式表并精确算 KB
        _bh = T.boot_page_head("会话索引", [("索引", "")], "加载中", need=("index", "viz"), immediate=True)
        _bh_bytes = len(_bh.encode("utf-8"))
        _sample_doc = T.page("会话索引", [("索引", "")], '<div class="hero">ok</div>', need=("index", "viz"))
        _bt = T.page_from_header(_sample_doc, _bh_bytes)
        _m_kb = re.search(r"<footer><span>本页 HTML ([\d.]+) KB</span>", _bt)
        _total_kb = (_bh_bytes + len(_bt.encode("utf-8"))) / 1024.0
        check("<link " not in _bh and 'id="ttboot"' in _bh and "<style>" in _bh
              and ("<link rel=\"stylesheet\"" in _bt[:_bt.index("<header>")]
                   or "<style>" in _bt[:_bt.index("<header>")])
              and T.BOOT_OFF in _bt[:_bt.index("<header>")] and _m_kb is not None
              and abs(float(_m_kb.group(1)) - _total_kb) <= 0.15
              and "ttboot-done" in T.BOOT_CSS and "ttboot-pg-in" in T.BOOT_CSS
              and "#ttboot.now~.wrap" in T.BOOT_OFF,
              "boot_page_head 首段零阻塞外链即刻绘制加载动画，BOOT_OFF 置于页眉前避免环图抢跑且精确计字节")

        # 3) --listen-fd 预绑定套接字接管 + desktop 并发弹出浏览器
        if os.name == "posix":
            from core import desktop as _desk
            _lsock = _desk._bind_listen_socket(0)
            check(_lsock is not None, "desktop._bind_listen_socket 成功预绑定监听套接字")
            _lport = _lsock.getsockname()[1]
            # --listen-fd 用例只验证端口接管与首个 /health，用独立空数据源，
            # 既避免真实目录启动慢，也不依赖 demo_dir（真实目录模式下为 None）。
            _lfd_dir = tempfile.mkdtemp(prefix="tt-listenfd-")
            _lproc = subprocess.Popen(
                [sys.executable, "-B", os.path.join(ROOT, "trace_server.py"),
                 "--port", str(_lport), "--listen-fd", str(_lsock.fileno()),
                 "--no-update-check"],
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(_lsock.fileno(),),
                env=dict(os.environ, TRACE_NO_WARM_BG="1", TRACE_MONITOR_URL=" ",
                         WORKBUDDY_HOME=_lfd_dir, CODEX_HOME=_lfd_dir + "-x",
                         ZCODE_HOME=_lfd_dir + "-x", DSH_HOME=_lfd_dir + "-x",
                         AG_HOME=_lfd_dir + "-x", OPENCODE_HOME=_lfd_dir + "-x"))
            _lsock.close()
            try:
                _conn = HTTPConnection("127.0.0.1", _lport, timeout=10)
                try:
                    _conn.request("GET", "/health")
                    _res = _conn.getresponse()
                    _ok_fd = _res.status == 200 and _res.read().strip() == b"ok"
                finally:
                    _conn.close()
                check(_ok_fd, "trace_server --listen-fd 直接接管预绑定端口并受理首个 /health 请求")
            finally:
                _lproc.terminate()
                try:
                    _lproc.wait(timeout=3)
                except Exception:
                    _lproc.kill()
            shutil.rmtree(_lfd_dir, ignore_errors=True)

        # 4) 冷启动与建索引期间 API 竞态校核：
        #    (a) light 扫描进行中调用 sessions(light_ok=False) 必须等 deep-index 补完，绝不漏出轻索引；
        #    (b) _start_deep 与 refresh=True 经 _scan_lock 严格串行，不会并发改写 gen_trace 缓存；
        #    (c) /api/health 在冷态 / 轻索引 / 超过 60s TTL 的全量态均准确汇报 index_ready 与 deep_ready；
        #    (d) by_id 在 _public_base 失效后仍刷新公开视图，不读陈旧映射。
        import threading as _thr
        _st_race = T.Store(cap=16)
        _light_entered = _thr.Event()
        _release_light = _thr.Event()
        _active_scans = [0]
        _max_concurrent = [0]
        _scan_cnt_lock = _thr.Lock()
        _base_stat = {
            "id": "s-race", "ws": "/tmp/w", "path": "/tmp/s-race.jsonl",
            "mtime": 100.0, "pin": 10, "hit": 5, "miss": 5, "rate": 0.5, "pout": 2,
            "calls": 1, "turns": 1, "credit": 0.0, "models": {}, "votes": {},
            "days": {}, "day_models": {}, "title": "race", "ai": "race",
            "first_ts": 1000, "agent": "cli", "is_sub": False, "root": "",
            "agent_calls": [], "agent_reqs": [], "skipped": 0,
        }
        _light_idx = T.G.SessionIndex([dict(_base_stat)], {}, True, {})
        _deep_idx = T.G.SessionIndex(
            [dict(_base_stat, digest={
                "calls": 1, "turns": 1, "blocks": 0, "chars": 0,
                "visible_peak": 0, "compactions": 0, "pin": 10, "hit": 5,
                "miss": 5, "pout": 2, "credit": 0.0, "compose": {},
                "cost": 0.0, "unpriced": 0, "cost_fresh": 0.0,
                "cost_cache": 0.0, "cost_out": 0.0, "tools": {},
                "cold": [], "top_calls": [], "top_blocks": [], "costly_blocks": []})],
            {}, True, {})

        def _fake_scan_all(force=False, light=False):
            with _scan_cnt_lock:
                _active_scans[0] += 1
                if _active_scans[0] > _max_concurrent[0]:
                    _max_concurrent[0] = _active_scans[0]
            try:
                if light:
                    _light_entered.set()
                    _release_light.wait(timeout=5.0)
                    return _light_idx
                time.sleep(0.05)
                return _deep_idx
            finally:
                with _scan_cnt_lock:
                    _active_scans[0] -= 1

        _got_deep = [None]
        with patch.object(T.G, "scan_all", side_effect=_fake_scan_all), \
             patch.object(T, "LIGHT_OFF", False), \
             patch.object(T._IC, "has_warm_data", return_value=False):
            _t1 = _thr.Thread(target=lambda: _st_race.sessions(light_ok=True))
            _t1.start()
            _light_entered.wait(timeout=3.0)
            _t2 = _thr.Thread(target=lambda: _got_deep.__setitem__(0, _st_race.sessions(light_ok=False)))
            _t2.start()
            time.sleep(0.04)
            _release_light.set()
            _t1.join(timeout=5.0)
            _t2.join(timeout=5.0)
            if _st_race._deep_thread is not None:
                _st_race._deep_thread.join(timeout=5.0)
            # 再验证 _start_deep 与 refresh=True 严格串行
            _st_race._deep = False
            _st_race._deep_ev.clear()
            _st_race._gen += 1
            _st_race._start_deep(_st_race._gen)
            _t3 = _thr.Thread(target=lambda: _st_race.sessions(refresh=True))
            _t3.start()
            _t3.join(timeout=5.0)
            if _st_race._deep_thread is not None:
                _st_race._deep_thread.join(timeout=5.0)

        check(_got_deep[0] is _deep_idx and _max_concurrent[0] == 1,
              "冷启动 light 扫描期并发 deep 请求等待全量就绪且 scan_all 严格串行（并发峰值=%d）"
              % _max_concurrent[0])

        # /api/health 状态在冷态 / 轻索引 / 过 60s TTL 的全量态均一致
        _saved_store = T.STORE
        try:
            T.STORE = _st_race
            _st_race._index = None
            _st_race._deep = False
            _h0 = json.loads(T.api_route("/api/health", {})[2])["data"]
            _st_race._index = _light_idx
            _st_race._by_id = {"s-race": _light_idx[0]}
            _st_race._index_at = time.time()
            _st_race._deep = False
            _h1 = json.loads(T.api_route("/api/health", {})[2])["data"]
            _st_race._index = _deep_idx
            _st_race._by_id = {"s-race": _deep_idx[0]}
            _st_race._index_at = time.time() - 120.0
            _st_race._deep = True
            _h2 = json.loads(T.api_route("/api/health", {})[2])["data"]
            check(_h0["index_ready"] is False and _h0["deep_ready"] is False
                  and _h1["index_ready"] is True and _h1["deep_ready"] is False
                  and _h2["index_ready"] is True and _h2["deep_ready"] is True,
                  "/api/health 在冷态/轻索引/空闲超 60s 全量态准确汇报 index_ready 与 deep_ready")

            # 首页 60s TTL 过期后走 stale-while-revalidate：切平台立刻直出旧索引、不弹整屏重载骨架，后台静默刷新
            _swr_started = _thr.Event()
            _swr_release = _thr.Event()
            _swr_new = [dict(_deep_idx[0], title="swr-refreshed")]

            def _fake_swr_scan(force=False, light=False):
                _swr_started.set()
                _swr_release.wait(timeout=3.0)
                return _swr_new

            _st_race._index = _deep_idx
            _st_race._by_id = {"s-race": _deep_idx[0]}
            _st_race._index_at = time.time() - 120.0
            _st_race._deep = True
            _st_race._deep_ev.set()
            with patch.object(T.G, "scan_all", side_effect=_fake_swr_scan):
                _t_swr0 = time.monotonic()
                _got_swr = _st_race.sessions(light_ok=True, stale_ok=True)
                _swr_ms = (time.monotonic() - _t_swr0) * 1000.0
                _swr_started.wait(timeout=2.0)
                # 同时验证 HTTP 层：已有内存索引但超过 60s TTL 时，GET /?src=workbuddy 直接同步 200、不弹 #ttboot
                _swr_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
                _swr_thr = _thr.Thread(target=_swr_srv.serve_forever, daemon=True)
                _swr_thr.start()
                try:
                    _sc = T.http.client.HTTPConnection("127.0.0.1", _swr_srv.server_address[1], timeout=3)
                    _sc.request("GET", "/?src=workbuddy")
                    _sr = _sc.getresponse()
                    _sbody = _sr.read()
                    _ste = (_sr.getheader("Transfer-Encoding") or "").lower()
                    _sc.close()
                finally:
                    _swr_srv.shutdown()
                    _swr_srv.server_close()
                _swr_release.set()
                if _st_race._refresh_thread is not None:
                    _st_race._refresh_thread.join(timeout=3.0)
            check(_got_swr is _deep_idx and _swr_ms < 200.0
                  and _swr_started.is_set() and _st_race._index is _swr_new
                  and _sr.status == 200 and b'id="ttboot"' not in _sbody and "chunked" not in _ste,
                  "首页 60s TTL 过期走 stale-while-revalidate：%.1f ms 立即返回旧索引、HTTP 不弹整屏骨架并后台静默刷新" % _swr_ms)
            _st_race._index = _deep_idx
            _st_race._by_id = {"s-race": _deep_idx[0]}

            # 首页工具栏「刷新」走 /?fresh=1 增量核对：不走 force=True、不清空未变全文缓存、不弹整屏骨架、不写入分页链接
            _fr_calls = []
            _fr_saved_at = _st_race._index_at
            _fr_saved_deep = _st_race._deep
            _fr_saved_gen = _st_race._gen
            _fr_saved_base = _st_race._public_base
            _fr_saved_cache = dict(_st_race._cache)

            def _fake_fresh_scan(force=False, light=False):
                _fr_calls.append((force, light))
                return _deep_idx

            try:
                _st_race._index_at = time.time()
                _st_race._deep = True
                _st_race._deep_ev.set()
                _st_race._cache["keep-sid"] = {"s": {"id": "keep-sid"}}
                with patch.object(T.G, "scan_all", side_effect=_fake_fresh_scan):
                    _fr_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
                    _fr_thr = _thr.Thread(target=_fr_srv.serve_forever, daemon=True)
                    _fr_thr.start()
                    try:
                        _fc = T.http.client.HTTPConnection("127.0.0.1", _fr_srv.server_address[1], timeout=3)
                        _fc.request("GET", "/?fresh=1")
                        _fr = _fc.getresponse()
                        _fbody = _fr.read()
                        _fte = (_fr.getheader("Transfer-Encoding") or "").lower()
                        _fc.close()
                    finally:
                        _fr_srv.shutdown()
                        _fr_srv.server_close()
                _ftxt = _fbody.decode("utf-8", "replace")
                _pg_fr = T.pager("/", {"fresh": ["1"], "src": ["workbuddy"]}, 0, 40, 100)
                check(_fr.status == 200
                      and _fr_calls == [(False, False)]
                      and "keep-sid" in _st_race._cache
                      and 'id="ttboot"' not in _ftxt and "chunked" not in _fte
                      and 'href="/?fresh=1"' in _ftxt
                      and 'href="/?refresh=1"' in _ftxt
                      and "fresh=1" not in _pg_fr,
                      "首页工具栏「刷新」走 /?fresh=1 增量核对，保留未变缓存且不弹骨架、不写入分页链接")
            finally:
                _st_race._index = _deep_idx
                _st_race._by_id = {"s-race": _deep_idx[0]}
                _st_race._index_at = _fr_saved_at
                _st_race._deep = _fr_saved_deep
                _st_race._gen = _fr_saved_gen
                _st_race._public_base = _fr_saved_base
                _st_race._cache.clear()
                _st_race._cache.update(_fr_saved_cache)

            # by_id 在 _public_base 失效后立即重建公开视图
            _priv_rules = T.PrivacyRules(workspaces=set(), sessions={"s-race": True})
            _tok = T.PUBLIC_VIEW.set({"rules": _priv_rules, "display": {}})
            try:
                _st_race._index_at = time.time()
                _st_race._public_base = None
                _st_race._public_by_id = {"s-race": _deep_idx[0]}
                _blocked = False
                try:
                    _st_race.by_id("s-race")
                except KeyError:
                    _blocked = True
                check(_blocked, "Store.by_id 在公开视图失效后锁内刷新过滤映射，不泄露隐私会话")
            finally:
                T.PUBLIC_VIEW.reset(_tok)

            print("== 审计缺陷回归（缓存库归属 / CSV 公式注入 / API JSON 异常 / 外部源口径 / Cookie 编码）==")
            # 1) 已有外部 SQLite / 普通文件不得被 --cache-db 或 /perf 改写或删除
            with tempfile.TemporaryDirectory(prefix="tt-foreign-db-") as _fdb_dir:
                import sqlite3 as _sq
                _foreign_db = os.path.join(_fdb_dir, "other.sqlite")
                _fc = _sq.connect(_foreign_db)
                _fc.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
                _fc.execute("INSERT INTO users VALUES (1, 'alice')")
                _fc.commit()
                _fc.close()
                _raw_file = os.path.join(_fdb_dir, "notes.db")
                with open(_raw_file, "wb") as _rf:
                    _rf.write(b"plain text not sqlite")
                _ok_fdb = T._IC.configure(_foreign_db, mode="auto")
                _err_fdb = T._IC.last_error()
                _ok_raw = T._IC.configure(_raw_file, mode="auto")
                _err_raw = T._IC.last_error()
                _rm_fdb = T._IC.delete_files(_foreign_db)
                _rm_raw = T._IC.delete_files(_raw_file)
                _fc2 = _sq.connect(_foreign_db)
                _tbls2 = {r[0] for r in _fc2.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                _rows2 = _fc2.execute("SELECT id, name FROM users").fetchall()
                _fc2.close()
                _raw_after = open(_raw_file, "rb").read()
                _fdb_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
                _fdb_thr = _thr.Thread(target=_fdb_srv.serve_forever, daemon=True)
                _fdb_thr.start()
                try:
                    _fc_http = T.http.client.HTTPConnection("127.0.0.1", _fdb_srv.server_address[1], timeout=5)
                    _fdb_body = urlencode({
                        "perf_opt": "1", "cache_enabled": "1", "update_mode": "auto",
                        "cache_path": _foreign_db, "save_index": "1",
                    }).encode("utf-8")
                    _fc_http.request("POST", "/perf", body=_fdb_body, headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Content-Length": str(len(_fdb_body)),
                    })
                    _fdb_res = _fc_http.getresponse()
                    _fdb_res.read()
                    _st_fdb_http = _fdb_res.status
                    _hd_fdb_http = {"Location": _fdb_res.getheader("Location") or ""}
                    _fc_http.close()
                finally:
                    _fdb_srv.shutdown()
                    _fdb_srv.server_close()
                _owned_db = os.path.join(_fdb_dir, "owned.sqlite")
                _ok_own = T._IC.configure(_owned_db, mode="auto")
                _own_ok_chk = T._IC.is_owned_cache(_owned_db)
                _rm_own = T._IC.delete_files(_owned_db)
                check(not _ok_fdb and _err_fdb == "foreign_db"
                      and not _ok_raw and _err_raw == "foreign_db"
                      and _rm_fdb == 0 and _rm_raw == 0
                      and _tbls2 == {"users"} and _rows2 == [(1, "alice")]
                      and not os.path.exists(_foreign_db + "-wal")
                      and _raw_after == b"plain text not sqlite"
                      and _st_fdb_http == 303 and _hd_fdb_http.get("Location") == "/perf?err=foreign_db"
                      and _ok_own and _own_ok_chk and _rm_own >= 1 and not os.path.exists(_owned_db),
                      "已有非本程序 SQLite/普通文件拒绝写入与删除，自有缓存正常读写与清理")

            # 2) CSV 导出防公式注入（仅对危险前导字符串加单引号，数值与常规文本不变）
            from server.analytics import _export_cell
            check(_export_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
                  and _export_cell("+1+1") == "'+1+1"
                  and _export_cell("-2+3") == "'-2+3"
                  and _export_cell("@cmd") == "'@cmd"
                  and _export_cell("\t=1") == "'\t=1"
                  and _export_cell(" =1+1") == "' =1+1"
                  and _export_cell(-42) == -42
                  and _export_cell(True) == "true"
                  and _export_cell(None) == ""
                  and _export_cell("/home/user/proj") == "/home/user/proj",
                  "CSV _export_cell 对危险公式前缀字符串转义，数值/布尔/常规路径不受影响")

            # 3) /api/* 内部抛出 KeyError 或 Exception 时统一返回 JSON 错误信封而非 HTML
            _err_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
            _err_thr = _thr.Thread(target=_err_srv.serve_forever, daemon=True)
            _err_thr.start()
            try:
                _api_err_ok = True
                for _exc in (KeyError("missing_key"), RuntimeError("boom")):
                    with patch.object(T, "api_route", side_effect=_exc):
                        _ec = T.http.client.HTTPConnection("127.0.0.1", _err_srv.server_address[1], timeout=3)
                        _ec.request("GET", "/api/health")
                        _er = _ec.getresponse()
                        _eb = _er.read()
                        _ect = _er.getheader("Content-Type") or ""
                        _ec.close()
                        _ej = json.loads(_eb.decode("utf-8"))
                        if not (_er.status == 500 and _ect.startswith("application/json")
                                and _ej.get("ok") is False and _ej.get("error")):
                            _api_err_ok = False
                check(_api_err_ok, "/api/* 意外异常（KeyError / Exception）返回 500 + JSON 错误信封而非 HTML")
            finally:
                _err_srv.shutdown()
                _err_srv.server_close()

            # 4) 外部源空模型名调用不写入 models，与 day_models 统计口径保持严格一致
            from sources import antigravity as _ag_mod, dsh as _dsh_mod
            _ag_parsed = {
                "sid": "test-empty-model", "title": "t", "cwd": "/tmp", "bad": 0,
                "calls": [
                    {"model": "", "pin": 2000, "hit": 500, "pout": 100, "ts": 1780000001000, "turn": 1},
                    {"model": "gemini-3.8-pro", "pin": 5000, "hit": 4000, "pout": 200, "ts": 1780000002000, "turn": 2},
                    {"model": "zero-pin-model", "pin": 0, "hit": 0, "pout": 0, "ts": 1780000003000, "turn": 3},
                ],
            }
            _ag_sum = _ag_mod._summary("/tmp/fake.db", _ag_parsed, 1780000003.0)
            _dsh_parsed = {
                "sid": "dsh-empty-model", "title": "t", "cwd": "/tmp", "bad": 0,
                "depth": 0, "parent": "",
                "calls": [
                    {"model": "", "pin": 1500, "hit": 0, "pout": 50, "ts": 1780000001000, "turn": 1},
                    {"model": "deepseek-v4.1", "pin": 3000, "hit": 1000, "pout": 80, "ts": 1780000002000, "turn": 2},
                ],
            }
            _dsh_sum = _dsh_mod._summary("/tmp/fake.zstd", _dsh_parsed, 1780000002.0)
            check("" not in _ag_sum["models"] and "zero-pin-model" not in _ag_sum["models"]
                  and sum(_ag_sum["models"].values())
                  == sum(v for mm in _ag_sum["day_models"].values() for v in mm.values()) == 5000
                  and sum(b[0] for b in _ag_sum["days"].values()) == 7000
                  and "" not in _dsh_sum["models"]
                  and sum(_dsh_sum["models"].values())
                  == sum(v for mm in _dsh_sum["day_models"].values() for v in mm.values()) == 3000,
                  "外部源空模型名调用不混入 models，models 与 day_models 合计严格自洽")

            # 5) 含分号/空格/百分号/中文的 token 写入 Cookie 时做百分号编码并可完整鉴权
            _ck_tok_saved = T.TOKEN
            T.TOKEN = "tok;with space=1%20中文"
            _ck_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
            _ck_thr = _thr.Thread(target=_ck_srv.serve_forever, daemon=True)
            _ck_thr.start()
            try:
                _cc1 = T.http.client.HTTPConnection("127.0.0.1", _ck_srv.server_address[1], timeout=3)
                _cc1.request("GET", "/?" + urlencode({"token": T.TOKEN}))
                _cr1 = _cc1.getresponse()
                _cr1.read()
                _sc_hdr = _cr1.getheader("Set-Cookie") or ""
                _cc1.close()
                _cookie_kv = _sc_hdr.split(";", 1)[0]
                _cc2 = T.http.client.HTTPConnection("127.0.0.1", _ck_srv.server_address[1], timeout=3)
                _cc2.request("GET", "/api/health", headers={"Cookie": _cookie_kv})
                _cr2 = _cc2.getresponse()
                _cr2.read()
                _cc2.close()
                check(_cr1.status == 303 and _cookie_kv.startswith("trace_token=")
                      and " " not in _cookie_kv and ";" not in _cookie_kv
                      and "Secure" not in _sc_hdr and _cr2.status == 200,
                      "含特殊字符的 token 经 URL 编码写入 Cookie 且不加 Secure，后续请求携带该 Cookie 正常通过鉴权")
            finally:
                T.TOKEN = _ck_tok_saved
                _ck_srv.shutdown()
                _ck_srv.server_close()
        finally:
            T.STORE = _saved_store

        if True:
            print("== 深度代码审阅回归（打包/启动器/并发/数据源/边界防护）==")
            # 1) TokenTrace.bat 内嵌包保留 SKILL.md，且 build_deb.sh 校验版本并委托 desktop.py
            import importlib.util as _ilu
            _bat_mod_spec = _ilu.spec_from_file_location("_tt_build_bat", os.path.join(ROOT, "scripts", "build_win_bat.py"))
            _bat_mod = _ilu.module_from_spec(_bat_mod_spec)
            _bat_mod_spec.loader.exec_module(_bat_mod)
            _bat_check_dir = tempfile.mkdtemp(prefix="tt-bat-skill-")
            try:
                _fake_mods = {"skills/token-trace/SKILL.md": "---\nname: token-trace\n---\nbody\n",
                              "dummy_mod.py": "VAL = 42\n"}
                import base64 as _b64, zlib as _zlib
                _raw_m = json.dumps(_fake_mods).encode("utf-8")
                _packed_m = _b64.b64encode(_zlib.compress(_raw_m, 9)).decode("ascii")
                _loader_src = (_bat_mod.LOADER_HEAD + _packed_m + "\n"
                               + _bat_mod.LOADER_TAIL.replace("    import trace_server\n    trace_server.main()\n",
                                                              "    import json, sys\n    print(json.dumps(sorted(sys._tt_bundle_files)))\n"))
                _loader_py = os.path.join(_bat_check_dir, "launcher.py")
                with open(_loader_py, "w", encoding="ascii") as _lf:
                    _lf.write(_loader_src)
                _lr = subprocess.run([sys.executable, "-B", _loader_py],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
                _bundle_keys = json.loads(_lr.stdout.decode("utf-8")) if _lr.returncode == 0 else []
                check("skills/token-trace/SKILL.md" in _bundle_keys and "dummy_mod.py" in _bundle_keys
                      and "-I -X utf8 -B -c " in _bat_mod.BAT_HEAD
                      and "http.client.HTTPConnection" in _bat_mod.LOADER_TAIL
                      and "urllib.request" not in _bat_mod.BAT_HEAD
                      and "urllib.request" not in _bat_mod.LOADER_TAIL,
                      "TokenTrace.bat 内嵌 sys._tt_bundle_files 保留 SKILL.md 且全路径改走 http.client 绕代理")
                for _server_name, _expected in (("TokenTrace/test", 0), ("other", 1)):
                    with _stub_http_server(200, _server_name, b'{"ok":true}') as _port:
                        _status = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", _loader_py,
                                                  "--status", str(_port)], capture_output=True, timeout=10)
                    check(_status.returncode == _expected and
                          (_status.stdout.strip() == b'{"ok":true}') == (_expected == 0),
                          "Windows 单文件 status 校验 %s，退出码 %d" % (_server_name, _expected))
            finally:
                import shutil as _shutil_b
                _shutil_b.rmtree(_bat_check_dir, ignore_errors=True)

            _deb_sh = open(os.path.join(ROOT, "scripts", "build_deb.sh"), encoding="utf-8").read()
            check('exec "$PY" -B "$APPDIR/core/desktop.py" "$1"' in _deb_sh
                  and "urllib.request" not in _deb_sh
                  and "exit 2" in _deb_sh,
                  "deb 启动器委托 desktop.py 并拒绝未知参数")
            check('compileall -q -f /usr/share/token-trace' in _deb_sh
                  and 'find /usr/share/token-trace -type d -name __pycache__' in _deb_sh,
                  "deb 安装期预编译字节码并在卸载时清理 __pycache__")
            if os.name == "posix":
                _bad_deb_sh = subprocess.run(["bash", "scripts/build_deb.sh", "../evil"],
                                             cwd=ROOT, capture_output=True, timeout=15)
                _sh_help = subprocess.run(["bash", "start.sh", "--help"],
                                          cwd=ROOT, capture_output=True, timeout=10)
                _sh_bad = subprocess.run(["bash", "start.sh", "restart"],
                                         cwd=ROOT, capture_output=True, timeout=10)
                check(_bad_deb_sh.returncode != 0 and _sh_help.returncode == 0 and _sh_bad.returncode == 2,
                      "build_deb.sh 拒绝非法版本号，start.sh 支持帮助并拒绝未知参数")

            # 2) core/desktop.py 拒绝停止第三方服务、无 xdg-open 不崩、非法端口/CRLF 令牌拒绝
            from core import desktop as _desk
            if os.name == "posix":
                _f_reqs = []
                class _ForeignH(T.BaseHTTPRequestHandler):
                    def version_string(self):
                        return "nginx/1.24"
                    def do_GET(self):
                        _f_reqs.append(("GET", self.path))
                        self.send_response(200)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"ok")
                    def do_POST(self):
                        _f_reqs.append(("POST", self.path))
                        self.send_response(200)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"ok")
                    def log_message(self, fmt, *args):
                        pass
                _f_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), _ForeignH)
                _f_thr = _thr.Thread(target=_f_srv.serve_forever, daemon=True)
                _f_thr.start()
                try:
                    _f_port = _f_srv.server_address[1]
                    _f_env = dict(os.environ, TRACE_PORT=str(_f_port), TRACE_TOKEN="",
                                  TRACE_PYTHON=sys.executable)
                    _f_res = subprocess.run(["bash", os.path.join(ROOT, "start.sh"), "stop"],
                                            cwd=ROOT, env=_f_env,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
                    _sent_shutdown = any(m == "POST" and p == "/shutdown" for m, p in _f_reqs)
                    check(_f_res.returncode == 1 and not _sent_shutdown,
                          "start.sh stop 检测到非 TokenTrace 服务时拒绝发 POST /shutdown 并返回 1")
                finally:
                    _f_srv.shutdown()
                    _f_srv.server_close()
            with patch.object(subprocess, "Popen", side_effect=FileNotFoundError("xdg-open")):
                check(_desk._open_browser(8765, "") is False,
                      "desktop._open_browser 缺失 xdg-open 时安全返回 False 不抛异常")
            _bad_p = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "core", "desktop.py"), "status"],
                                    env=dict(os.environ, TRACE_PORT="99999"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            _bad_t = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "core", "desktop.py"), "status"],
                                    env=dict(os.environ, TRACE_TOKEN="bad\r\ntok"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            check(_bad_p.returncode != 0 and _bad_t.returncode != 0,
                  "desktop.py 拒绝越界 TRACE_PORT 与含 CRLF 的 TRACE_TOKEN")

            # 3) _IC.configure() 原子性 + POST /perf 失败不污染 PERF_OPT / GZIP_STATIC
            with tempfile.TemporaryDirectory(prefix="tt-atomic-ic-") as _at_dir:
                _good_db = os.path.join(_at_dir, "good.sqlite")
                _bad_db = os.path.join(_at_dir, "foreign.sqlite")
                with open(_bad_db, "wb") as _bf:
                    _bf.write(b"not a cache")
                _ic_prev_en = T._IC.enabled()
                _ic_prev_st = T._IC.status()
                _po_prev, _gz_prev = T.PERF_OPT, T.GZIP_STATIC
                try:
                    _ok1 = T._IC.configure(_good_db, mode="auto")
                    _ok2 = T._IC.configure(_bad_db, mode="auto")
                    _ic_path = T._IC.status().get("path") or ""
                    _still_good = (T._IC.enabled() and bool(_ic_path)
                                   and os.path.exists(_ic_path) and os.path.exists(_good_db)
                                   and os.path.samefile(_ic_path, _good_db))
                    _pf_srv2 = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
                    _pf_thr2 = _thr.Thread(target=_pf_srv2.serve_forever, daemon=True)
                    _pf_thr2.start()
                    try:
                        T.PERF_OPT = True
                        T.GZIP_STATIC = True
                        _p2_body = urlencode({
                            "perf_opt": "0", "gzip_static": "0",
                            "cache_enabled": "1", "cache_path": _bad_db,
                            "update_mode": "auto", "save_index": "1",
                        }).encode("utf-8")
                        _p2c = T.http.client.HTTPConnection("127.0.0.1", _pf_srv2.server_address[1], timeout=3)
                        _p2c.request("POST", "/perf", body=_p2_body, headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Content-Length": str(len(_p2_body)),
                        })
                        _p2r = _p2c.getresponse()
                        _p2r.read()
                        _p2_loc = _p2r.getheader("Location") or ""
                        _p2c.close()
                        check(_ok1 and not _ok2 and _still_good
                              and _p2r.status == 303 and _p2_loc == "/perf?err=foreign_db"
                              and T.PERF_OPT is True and T.GZIP_STATIC is True,
                              "_IC.configure 失败保留原活跃缓存，且 POST /perf 失败不提前改写 PERF_OPT / GZIP_STATIC")
                    finally:
                        _pf_srv2.shutdown()
                        _pf_srv2.server_close()
                finally:
                    T.PERF_OPT, T.GZIP_STATIC = _po_prev, _gz_prev
                    if _ic_prev_en and _ic_prev_st.get("path"):
                        T._IC.configure(_ic_prev_st["path"], mode=_ic_prev_st.get("mode", "auto"))
                    else:
                        T._IC.close()

            # 4) 冷会话 ?raw=1、HEAD 拒绝变更路由、TRACE_VERBOSE 流式导出、fields 去重与日历越界保护
            _r_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
            _r_thr = _thr.Thread(target=_r_srv.serve_forever, daemon=True)
            _r_thr.start()
            try:
                _r_port = _r_srv.server_address[1]
                # GET 与 HEAD 对状态变更路由均返回 405（Allow: POST）且不修改服务端状态
                _po_before = T.PERF_OPT
                _method_ok = True
                for _mth in ("GET", "HEAD"):
                    for _hp in ("/perf-toggle?on=0", "/update-toggle?on=1", "/check", "/download"):
                        _hc = T.http.client.HTTPConnection("127.0.0.1", _r_port, timeout=3)
                        _hc.request(_mth, _hp)
                        _hr = _hc.getresponse()
                        _hr.read()
                        _allow = _hr.getheader("Allow") or ""
                        _hc.close()
                        if _hr.status != 405 or _allow != "POST":
                            _method_ok = False
                check(_method_ok and T.PERF_OPT == _po_before,
                      "GET / HEAD 访问 /perf-toggle /update-toggle /check /download 均返回 405 (Allow: POST) 且不改服务端状态")

                # 冷会话 ?raw=1 不走 HTML 骨架流式路径，稳定返回 200 text/plain
                _raw_ss = T.STORE.sessions()
                if _raw_ss:
                    _rsid = _raw_ss[0]["id"]
                    T.STORE._cache.pop(_rsid, None)
                    _orig_sb = _raw_ss[0].get("source_bytes", 0)
                    _raw_ss[0]["source_bytes"] = 5 * 1024 * 1024
                    try:
                        _would_stream = T.stream_head(_rsid, "/s/%s/b/0" % _rsid) is not None
                        _rc = T.http.client.HTTPConnection("127.0.0.1", _r_port, timeout=5)
                        _rc.request("GET", "/s/%s/b/0?raw=1" % _rsid)
                        _rr = _rc.getresponse()
                        _rb = _rr.read()
                        _rct = _rr.getheader("Content-Type") or ""
                        _rc.close()
                        check(_would_stream and _rr.status == 200 and _rct.startswith("text/plain") and b"<!doctype" not in _rb.lower(),
                              "大文件冷会话 /s/<sid>/b/0?raw=1 直接返回纯文本而不崩溃或误发 HTML 骨架")
                    finally:
                        _raw_ss[0]["source_bytes"] = _orig_sb

                # TRACE_VERBOSE 开启时流式导出 CSV/JSONL 不触发 len(generator) TypeError
                with patch.dict(os.environ, {"TRACE_VERBOSE": "1"}):
                    _vc_ok = True
                    for _fmt in ("csv", "jsonl"):
                        _vc = T.http.client.HTTPConnection("127.0.0.1", _r_port, timeout=5)
                        _vc.request("GET", "/api/analytics/calls?format=%s&limit=3" % _fmt)
                        _vr = _vc.getresponse()
                        _vr.read()
                        _vc.close()
                        if _vr.status != 200:
                            _vc_ok = False
                    check(_vc_ok, "TRACE_VERBOSE=1 时 /api/analytics/calls?format=csv|jsonl 流式导出正常返回 200")

                # fields 重复 18 次不绕过投影，且 schema 包含 format 筛选项
                _dup_f = ",".join(["sid"] * len(T.ANALYTICS_FIELDS))
                _fc = T.http.client.HTTPConnection("127.0.0.1", _r_port, timeout=5)
                _fc.request("GET", "/api/analytics/calls?fields=%s&limit=2" % _dup_f)
                _fr = _fc.getresponse()
                _fj = json.loads(_fr.read().decode("utf-8"))
                _fc.close()
                _rows_dup = _fj.get("data") or []
                _fc2 = T.http.client.HTTPConnection("127.0.0.1", _r_port, timeout=5)
                _fc2.request("GET", "/api/schema")
                _fr2 = _fc2.getresponse()
                _fj2 = json.loads(_fr2.read().decode("utf-8"))
                _fc2.close()
                check(_fr.status == 200 and all(list(r.keys()) == ["sid"] for r in _rows_dup)
                      and "format" in (_fj2["data"]["fields"]["analytics_calls"]["filterable"])
                      and all("&p=" not in r["route"] or "?" in r["route"] for r in T.ROUTE_SPEC),
                      "fields 重复列名去重投影、schema 含 format 且 ROUTE_SPEC 查询串合法")

                # 日历年份越界 (?cal=9999-12 / ?cal=0001-01) 返回 200 不抛 OverflowError 500
                _cal_ok = True
                for _cp in ("/?cal=9999-12&calfield=from", "/?cal=0001-01&calfield=from",
                            "/rank?cal=9999-12&calfield=from", "/rank?cal=0001-01&calfield=from"):
                    _cc = T.http.client.HTTPConnection("127.0.0.1", _r_port, timeout=5)
                    _cc.request("GET", _cp)
                    _cr = _cc.getresponse()
                    _cr.read()
                    _cc.close()
                    if _cr.status != 200:
                        _cal_ok = False
                check(_cal_ok, "首页与 /rank 越界日历参数 cal=9999-12 / 0001-01 均安全夹取返回 200")
            finally:
                _r_srv.shutdown()
                _r_srv.server_close()

            # 5) trend_rows 冷启动下标对齐 + pricing 负 token 裁剪 + core.text/_ms + memory.trim_supported
            _tr_d = {
                "s": {"id": "tr-test"},
                "ctx": [{"k": "user", "n": 100}, {"k": "tool_result", "n": 200}],
                "calls": [
                    {"seq": 1, "turn": 1, "ctxN": 1, "vf": 0, "pin": 1000, "hit": 0, "pout": 50, "credit": 0.1, "compact": False},
                    {"seq": 2, "turn": 1, "ctxN": 2, "vf": 0, "pin": 2000, "hit": 100, "pout": 50, "credit": 0.2, "compact": False},
                ],
                "turns": [{"i": 1, "q": "hi"}],
                "cold": {1},
                "pref": [0, 100, 300],
            }
            _tr_rows, _, _ = T.trend_rows(_tr_d)
            import pricing as _pr_mod
            from core import text as _ct_mod, memory as _cm_mod
            check(_tr_rows[0]["cold"] is False and _tr_rows[1]["cold"] is True
                  and _pr_mod.cost_cny("Hy4", -100, -50, -20) == 0.0
                  and _pr_mod.cost_split("Hy4", -100, -50, -20) == (0.0, 0.0, 0.0)
                  and _ct_mod._ms("1969-12-31T23:59:59Z") == 0
                  and _ct_mod._ms("2026-01-01t00:00:00z") > 0
                  and isinstance(_cm_mod.trim_supported(), bool),
                  "trend_rows 冷启动 0-based 下标对齐、pricing 负 token 裁剪、_ms 与 trim_supported 边界正确")

            # 6) 数据源与 gen_trace 关键修复回归（AGY/DSH/Codex/ZCode/_line_blocks）
            from sources import antigravity as _ag_r, codex as _cx_r, dsh as _dsh_r, zcode as _zc_r
            from core import bloom as _blm_r
            _m_step = _ag_r._LAST_STEP_RE.search(b"last_step_index\x12\x0242\x32\x01x")
            _step_ok = (_m_step is not None and len(_m_step.group(1)) == 1
                        and b"last_step_index\x12\x0242\x32\x01x"[_m_step.end():_m_step.end() + _m_step.group(1)[0]] == b"42")
            _cx_norm = _cx_r._normalize_calls([
                {"ts": 1000, "model": "gpt-6.2-sol", "ctxN": 1, "turn": 1, "tool": "",
                 "_legacy": ({"input_tokens": None, "cached_input_tokens": None, "output_tokens": None}, None)},
                {"ts": 2000, "model": "gpt-6.2-sol", "ctxN": 2, "turn": 1, "tool": "",
                 "_legacy": ({"input_tokens": 500, "cached_input_tokens": 100, "output_tokens": 50}, None)},
            ])
            # DSH lean=True 时 thinking 块仍进 Bloom，且孙代理带 agent_reqs
            _dsh_bf = _blm_r.BloomBuilder()
            with tempfile.TemporaryDirectory(prefix="tt-dsh-blm-") as _db_dir:
                _dsh_f = os.path.join(_db_dir, "session.v4.jsonl")
                _dsh_lines = [
                    json.dumps({"type": "session", "id": "dsh-sub-2", "delegationDepth": 2, "parentSessionId": "dsh-sub-1"}),
                    json.dumps({"type": "assistant/message", "time": 1780000001000,
                                "data": {"message": {"content": [{"type": "thinking", "thinking": "UniqueSecretReasoningToken9876"},
                                                                 {"type": "text", "text": "done"}]},
                                         "usage": {"inputTokens": 100, "cacheReadTokens": 0, "cacheWriteTokens": 0, "outputTokens": 10}}}),
                ]
                with open(_dsh_f, "w", encoding="utf-8") as _dfh:
                    _dfh.write("\n".join(_dsh_lines) + "\n")
                _dsh_r.parse(_dsh_f, keep_ctx=True, lean=True, bloom=_dsh_bf)
                _dsh_sum2 = _dsh_r._summary(_dsh_f, _dsh_r.parse(_dsh_f, keep_ctx=False), 1780000001.0)
            _dsh_blm_ok = _blm_r.may_contain(_dsh_bf.finish(), _blm_r.query_checks("UniqueSecretReasoningToken9876"))
            # ZCode 首块 ts=0 不锁死 ctxN + scan 写 agent_reqs 支持子代理挂载
            with tempfile.TemporaryDirectory(prefix="tt-zc-reg-") as _zc_dir:
                os.makedirs(os.path.join(_zc_dir, "cli", "db"), exist_ok=True)
                _zc_db = os.path.join(_zc_dir, "cli", "db", "db.sqlite")
                _zcon = sqlite3.connect(_zc_db)
                _zcon.executescript("""
                    create table session (id text, title text, directory text, parent_id text, time_created integer, time_deleted integer);
                    create table message (id text, session_id text, sequence integer, time_created integer, data text);
                    create table part (id text, session_id text, message_id text, sequence integer, time_created integer, data text);
                    create table model_usage (session_id text, assistant_message_id text, started_at integer, attempt_index integer,
                        model_id text, input_tokens integer, output_tokens integer, cache_read_input_tokens integer,
                        turn_id integer, status text, trace_id text, time_to_first_token_ms integer, duration_ms integer, tool_call_count integer);
                    insert into session values ('p1', 'Parent', '/tmp', null, 1780000000000, null);
                    insert into session values ('c1', 'Child', '/tmp', 'p1', 1780000001000, null);
                    insert into message values ('m1', 'p1', 0, 0, '{"role":"user"}');
                    insert into message values ('m2', 'p1', 0, 1780000000500, '{"role":"assistant"}');
                    insert into part values ('pt1', 'p1', 'm1', 0, 0, '{"type":"text","text":"hello"}');
                    insert into part values ('pt2', 'p1', 'm2', 0, 1780000000500, '{"type":"text","text":"world"}');
                    insert into model_usage values ('p1', 'm2', 1780000001000, 0, 'glm-5.4', 500, 50, 0, 1, 'ok', '', 10, 20, 0);
                """)
                _zcon.commit()
                _zcon.row_factory = sqlite3.Row
                _zctx, _zcs, _, _ = _zc_r.build(_zcon, "p1")
                _zss = _zc_r.scan(_zcon, home=_zc_dir)
                _zcon.close()
                _zby = {s["id"]: s for s in _zss}
                _z_ok = (_zcs[0]["ctxN"] == 2
                         and _zby["zcode-p1"]["agent_reqs"] == ["p1"]
                         and _zby["zcode-c1"]["root"] == "p1")
            # gen_trace._line_blocks 空行/截断/嵌套 type/超长空白 arguments/BOM
            import mmap as _mm_r
            _lb_samples = (
                b"\n"
                b'{"type":"function_call_result","content":"truncated\n'
                b'{"nested":{"type":"function_call_result"},"type":"reasoning"}\n'
                b'{"type":"function_call","arguments":"' + b" " * 80 + b'"}\n'
                b'\xef\xbb\xbf{"type":"message","role":"user","content":[{"type":"input_text","text":"hello"}]}\n'
            )
            with tempfile.NamedTemporaryFile(delete=False) as _lbf:
                _lbf.write(_lb_samples)
                _lbf_path = _lbf.name
            try:
                with open(_lbf_path, "rb") as _lfh:
                    _lmm = _mm_r.mmap(_lfh.fileno(), 0, access=_mm_r.ACCESS_READ)
                    try:
                        _pos = 0
                        _lb_got = []
                        while _pos < len(_lb_samples):
                            _nl = _lmm.find(b"\n", _pos)
                            _lb_got.append(T.G._line_blocks(_lmm, _pos, _nl))
                            _pos = _nl + 1
                    finally:
                        _lmm.close()
            finally:
                os.unlink(_lbf_path)
            check(_step_ok and len(_cx_norm) == 1 and _cx_norm[0]["pin"] == 500
                  and _dsh_blm_ok and _dsh_sum2["agent_reqs"] == ["dsh-sub-2"]
                  and _z_ok and _lb_got == [0, None, None, None, 1],
                  "AGY 长度前缀解析、Codex null token、DSH lean 思考入 Bloom 与孙代理、ZCode 零时间戳/子代理与 _line_blocks 防护全过")

            # 7) 复审补充回归：_zstd read_across_frames、bat --print-url/--stop、_args_blocks \u0020 与嵌套括号、peek_by_id 隐私窗口、codex BOM
            import types as _types_r
            _zsr_calls = []
            class _FakeZDec(object):
                def stream_reader(self, bio, read_across_frames=False):
                    _zsr_calls.append(read_across_frames)
                    class _R(object):
                        def __enter__(self_r): return self_r
                        def __exit__(self_r, *a): pass
                        def read(self_r): return b"ok-multiframe"
                    return _R()
            _fake_zmod = _types_r.SimpleNamespace(ZstdDecompressor=_FakeZDec)
            from sources import _zstd as _zs_r
            with patch.dict(sys.modules, {"zstandard": _fake_zmod, "compression": None, "compression.zstd": None}):
                _zdec_fn, _zdec_how = _zs_r._module()
                _zdec_out = _zdec_fn(b"x") if _zdec_fn else b""
            # _args_blocks 转义空白与伪深度穿透
            _lb2 = (
                b'{"type":"function_call","arguments":"' + b"\\u0020" * 15 + b'"}\n'
                b'{"a":"}","b":{"arguments":"ok"},"type":"function_call"}\n'
                b'{"type":"function_call","note":"{","arguments":"ok"}\n'
            )
            with tempfile.NamedTemporaryFile(delete=False) as _lbf2:
                _lbf2.write(_lb2)
                _lbf2_path = _lbf2.name
            try:
                with open(_lbf2_path, "rb") as _lfh2:
                    _lmm2 = _mm_r.mmap(_lfh2.fileno(), 0, access=_mm_r.ACCESS_READ)
                    try:
                        _pos2 = 0
                        _lb2_got = []
                        while _pos2 < len(_lb2):
                            _nl2 = _lmm2.find(b"\n", _pos2)
                            _lb2_got.append(T.G._line_blocks(_lmm2, _pos2, _nl2))
                            _pos2 = _nl2 + 1
                    finally:
                        _lmm2.close()
            finally:
                os.unlink(_lbf2_path)
            # peek_by_id 在 _public_base is None 时不回落泄露隐私会话
            from core import privacy as _priv_r
            _pk_st = T.Store()
            _pk_rules = _priv_r.PrivacyRules(sessions={"priv-s": True})
            _pk_st._index = [{"id": "priv-s", "ws": "w"}, {"id": "pub-s", "ws": "w"}]
            _pk_st._by_id = {x["id"]: x for x in _pk_st._index}
            _pk_st._public_base = None
            _pv_tok = T.PUBLIC_VIEW.set({"rules": _pk_rules, "display": {}})
            try:
                _pk_ok = (_pk_st.peek_by_id("priv-s") is None
                          and _pk_st.peek_by_id("pub-s") is not None)
            finally:
                T.PUBLIC_VIEW.reset(_pv_tok)
            # bat --print-url 与 --stop 行为
            _bat_u_dir = tempfile.mkdtemp(prefix="tt-bat-url-")
            try:
                import base64 as _b64u, zlib as _zlibu
                _lp_u = os.path.join(_bat_u_dir, "launcher.py")
                _pk_u = _b64u.b64encode(_zlibu.compress(json.dumps({"dummy.py": "X=1"}).encode("utf-8"), 9)).decode("ascii")
                with open(_lp_u, "w", encoding="ascii") as _lfu:
                    _lfu.write(_bat_mod.LOADER_HEAD + _pk_u + "\n" + _bat_mod.LOADER_TAIL)
                _pr_u = subprocess.run([sys.executable, "-B", _lp_u, "--print-url", "8765"],
                                       env=dict(os.environ, TRACE_TOKEN="a&b=中文"),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
                _pr_u_out = _pr_u.stdout.decode("utf-8").strip()
                # --stop 遇到 /health 返回 401 且带 Server: TokenTrace/ 时不发 /shutdown
                _s401_reqs = []
                class _H401(T.BaseHTTPRequestHandler):
                    def version_string(self): return "TokenTrace/test"
                    def do_GET(self):
                        _s401_reqs.append(("GET", self.path))
                        self.send_response(401)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    def do_POST(self):
                        _s401_reqs.append(("POST", self.path))
                        self.send_response(401)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    def log_message(self, fmt, *args): pass
                _srv401 = T.ThreadingHTTPServer(("127.0.0.1", 0), _H401)
                _thr401 = _thr.Thread(target=_srv401.serve_forever, daemon=True)
                _thr401.start()
                try:
                    _st_u = subprocess.run([sys.executable, "-B", _lp_u, "--stop", str(_srv401.server_address[1])],
                                           env=dict(os.environ, TRACE_TOKEN="bad"),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
                finally:
                    _srv401.shutdown()
                    _srv401.server_close()
                _bat_ok2 = (_pr_u.returncode == 0
                            and _pr_u_out == "http://127.0.0.1:8765/?token=a%26b%3D%E4%B8%AD%E6%96%87"
                            and _st_u.returncode == 1
                            and not any(m == "POST" for m, _ in _s401_reqs)
                            and "--print-url" in _bat_mod.LOADER_TAIL
                            and "--stop" in _bat_mod.LOADER_TAIL)
            finally:
                import shutil as _shutil_u
                _shutil_u.rmtree(_bat_u_dir, ignore_errors=True)
            # _scan_one_source 失败返回 None，且 Codex search_blocks_early 剥离首行 BOM
            with patch("sources.bridge.scan_source", side_effect=RuntimeError("boom")):
                _zcode_fail_none = T.G._scan_one_source("zcode") is None
            with tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False) as _cbf:
                _cbf.write(b'\xef\xbb\xbf{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"BomNeedle99"}]}}\n')
                _cbf_path = _cbf.name
            try:
                _c_st, _c_rows = _cx_r.search_blocks_early(_cbf_path, "BomNeedle99", [b"bomneedle99"], True, 10, T._hit_positions)
            finally:
                os.unlink(_cbf_path)
            check(_zdec_how == "zstandard" and _zdec_out == b"ok-multiframe" and _zsr_calls == [True]
                  and _lb2_got == [None, None, 1] and _pk_ok and _bat_ok2
                  and _zcode_fail_none and _c_st == "done" and len(_c_rows) == 1,
                  "复审补修回归：_zstd 跨帧参数、_args_blocks 转义/深度、peek_by_id 隐私窗口、bat --print-url/--stop、zcode 错误返回 None 与 Codex 首行 BOM 全过")

            # 8) 非 ASCII 中文令牌启动器回退 + ZCode part.time_updated 签名 + SQLite _priv_stub 脱敏与解锁失效
            _zh_tok = "中文口令-123"
            _tok_prev = T.TOKEN
            T.TOKEN = _zh_tok
            _zh_srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
            _zh_thr = _thr.Thread(target=_zh_srv.serve_forever, daemon=True)
            _zh_thr.start()
            try:
                _zh_port = _zh_srv.server_address[1]
                _qp, _qh = _desk._auth_req("/api/health", _zh_tok)
                _zh_ok = (_desk.cmd_status(_zh_port, _zh_tok) == 0
                          and not _qh and "token=" in _qp
                          and "token=" in open(os.path.join(ROOT, "windows", "start.ps1"), encoding="utf-8-sig").read())
                with tempfile.TemporaryDirectory(prefix="tt-bat-zh-") as _bz_dir:
                    import base64 as _b64z, zlib as _zlibz
                    _lp_z = os.path.join(_bz_dir, "launcher.py")
                    _pk_z = _b64z.b64encode(_zlibz.compress(json.dumps({"dummy.py": "X=1"}).encode("utf-8"), 9)).decode("ascii")
                    with open(_lp_z, "w", encoding="ascii") as _lfz:
                        _lfz.write(_bat_mod.LOADER_HEAD + _pk_z + "\n" + _bat_mod.LOADER_TAIL)
                    _wr_z = subprocess.run([sys.executable, "-B", _lp_z, "--wait-ready", str(_zh_port)],
                                           env=dict(os.environ, TRACE_TOKEN=_zh_tok),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
                    _zh_ok = _zh_ok and _wr_z.returncode == 0
            finally:
                T.TOKEN = _tok_prev
                _zh_srv.shutdown()
                _zh_srv.server_close()

            with tempfile.TemporaryDirectory(prefix="tt-zc-upd-") as _zcu_dir:
                _zcu_db = os.path.join(_zcu_dir, "db.sqlite")
                _zcu_con = sqlite3.connect(_zcu_db)
                _zcu_con.executescript("""
                    create table session (id text, title text, directory text, parent_id text, time_created integer, time_deleted integer);
                    create table message (id text, session_id text, sequence integer, time_created integer, data text);
                    create table part (id text, session_id text, message_id text, sequence integer, time_created integer, time_updated integer, data text);
                    create table model_usage (session_id text, assistant_message_id text, started_at integer, attempt_index integer,
                        model_id text, input_tokens integer, output_tokens integer, cache_read_input_tokens integer,
                        turn_id integer, status text, trace_id text, time_to_first_token_ms integer, duration_ms integer, tool_call_count integer);
                    insert into session values ('u1', 'Upd', '/tmp', null, 1780000000000, null);
                    insert into part values ('p1', 'u1', 'm1', 0, 100, 200, '{"type":"text","text":"v1"}');
                """)
                _zcu_con.row_factory = sqlite3.Row
                _v1 = _zc_r.scan(_zcu_con, home=_zcu_dir)[0]["_ver"]
                _zcu_con.execute("update part set time_updated=300, data='{\"type\":\"text\",\"text\":\"v2\"}' where id='p1'")
                _v2 = _zc_r.scan(_zcu_con, home=_zcu_dir)[0]["_ver"]
                _zcu_con.close()
                _zcu_ok = (_v1 == (1, 1, 200) and _v2 == (1, 1, 300))

            with tempfile.TemporaryDirectory(prefix="tt-priv-stub-") as _ps_dir:
                _ps_db = os.path.join(_ps_dir, "priv.sqlite")
                _ps_old_en = T._IC.enabled()
                _ps_old_st = T._IC.status()
                _ps_old_fn = T._IC._PRIVACY_FN
                try:
                    T._IC.configure(_ps_db, mode="auto")
                    _ps_rules_on = _priv_r.PrivacyRules(sessions={"ps1": True})
                    _ps_rules_off = _priv_r.PrivacyRules()
                    T._IC.set_privacy_fn(_ps_rules_on.enabled)
                    _ps_item = {
                        "id": "ps1", "path": "/tmp/ps1.jsonl", "ws": "w", "src": "workbuddy",
                        "ai": "绝密标题", "turns": 2, "calls": 3, "pin": 500, "pout": 80,
                        "hit": 200, "miss": 300, "credit": 1.2, "cost": 0.45,
                        "rows_b": {"cmd": "secret"}, "rows_c": {"tool": "Bash"},
                        "uses": [1], "digest": {"cold": []}, "bloom": b"\x01" * 16,
                        "agent_calls": [123], "agent_reqs": ["ps1"],
                    }
                    T._IC.put_line_prefix("/tmp/ps1.jsonl", 10, 20, T._IC.array("q", [0]), T._IC.array("i", [0]), explicit=True)
                    T._IC.save_local_many([("/tmp/ps1.jsonl", (10, 20), _ps_item)], explicit=True)
                    _ps_loaded = T._IC.load_local_many({"/tmp/ps1.jsonl": (10, 20)}).get("/tmp/ps1.jsonl")
                    _ps_lp = T._IC.get_line_prefix("/tmp/ps1.jsonl", 10, 20)
                    T._IC.set_privacy_fn(_ps_rules_off.enabled)
                    _ps_unlocked = T._IC.load_local_many({"/tmp/ps1.jsonl": (10, 20)})
                    _ps_ok = (
                        _ps_loaded is not None and _ps_loaded.get("_priv_stub") is True
                        and _ps_loaded.get("ai") == "" and "rows_b" not in _ps_loaded
                        and "rows_c" not in _ps_loaded and "digest" not in _ps_loaded
                        and "bloom" not in _ps_loaded and _ps_loaded.get("agent_reqs") == []
                        and _ps_loaded.get("pin") == 500 and _ps_loaded.get("pout") == 80
                        and _ps_loaded.get("credit") == 1.2 and _ps_loaded.get("cost") == 0.45
                        and _ps_lp is None and _ps_unlocked == {}
                    )
                finally:
                    T._IC.set_privacy_fn(_ps_old_fn)
                    if _ps_old_en and _ps_old_st.get("path"):
                        T._IC.configure(_ps_old_st["path"], mode=_ps_old_st.get("mode", "auto"))
                    else:
                        T._IC.close()
            check(_zh_ok and _zcu_ok and _ps_ok,
                  "中文 TRACE_TOKEN 启动器回退 ?token=、ZCode part.time_updated 捕获原地更新与 SQLite _priv_stub 脱敏/解锁失效全过")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        if demo_dir and os.path.isdir(demo_dir):
            import shutil
            shutil.rmtree(demo_dir, ignore_errors=True)
        if os.path.isdir(_perf_iso_dir):
            shutil.rmtree(_perf_iso_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
    bad = RESULTS.count(False)
    print("")
    print("共 %d 项检查，失败 %d 项" % (len(RESULTS), bad))
    sys.exit(1 if bad else 0)
