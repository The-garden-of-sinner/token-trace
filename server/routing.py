"""HTTP 路由声明（ROUTE_SPEC / HTML_ROUTES）与请求处理器（Handler）。"""
import gzip
import hmac
import os
import re
import threading
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from . import scans

_T = None
ROUTE_SPEC = []
HTML_ROUTES = []
_HTML_EXACT = {}
_HTML_REGEX = []
_QUIET = threading.Condition()
_VISITS = set()


def yield_to_queries():
    """仅后台行索引调用。连续访问也要允许预热缓慢推进。"""
    with _QUIET:
        _QUIET.wait_for(lambda: not _VISITS, timeout=2)


def H(pattern, view, route, doc, sample):
    """声明一个 HTML 路由：pattern/view 给分发，route/doc 给文档，sample 给自检。"""
    return dict(kind="html", pattern=pattern, view=view, route=route,
                doc=doc, sample=sample)


def A(route, doc, sample):
    """声明一个只读 JSON 端点。"""
    return dict(kind="api", route=route, doc=doc, sample=sample)


def _demo(q, match):
    # 固定样本不接收 SID、路径、正文或导出内容。独立于会话页渲染。
    from core.demo_page import render
    return render(en=_T.qstr(q, "lang") == "en")


def _build_routes():
    # 单一事实源：HTML 分发、/api 文档页、scripts/selftest.py 三者都读这里。
    # 新增端点只需在此加一行；sample 里的 {sid} 由自检脚本替换成真实会话 id。
    ROUTE_SPEC = [
        H(r"^/$", lambda q, m: _T.v_index(q), "GET /", "会话索引，按工作区分组", "/"),
        H(r"^/demo$", _demo, "GET /demo?lang=zh|en", "仅含虚构记录的交接练习", "/demo"),
        H(r"^/stats$", lambda q, m: _T.v_stats(q), "GET /stats", "跨会话全量聚合、最贵调用 / 最贵块与最大块", "/stats"),
        H(r"^/rank$", lambda q, m: _T.v_rank(q),
          "GET /rank?what=&sort=&k=&from=&to=&p=",
          "逐块 / 逐调用排行：每行一个块或一次调用，可按种类 / 模型与时间筛选，按 token / 次数 / 乘积排序",
          "/rank?what=block&sort=product&k=tool_result"),
        H(r"^/api$", lambda q, m: _T.v_api_doc(q), "GET /api", "API 文档", "/api"),
        H(r"^/perf$", lambda q, m: _T.v_perf(q), "GET /perf", "更多性能选项与可选磁盘缓存设置", "/perf"),
        H(r"^/search$", lambda q, m: _T.v_search(q), "GET /search?q=&scope=&limit=&per=&from=&to=",
          "全文搜索（跨会话；支持总数上限 / 单会话配额 / mtime 时间范围）", "/search?q=token"),
        H(r"^/find$", lambda q, m: _T.v_find(q), "GET /find?q=&from=&to=&p=",
          "按块精确检索（跨会话；支持 mtime 时间范围）", "/find?q=token"),
        H(r"^/tools$", lambda q, m: _T.v_tools(q), "GET /tools?tool=&view=&q=&p=", "工具与命令聚合（跨会话）", "/tools"),
        H(r"^/s/([0-9A-Za-z_-]+)/search$", lambda q, m: _T.v_search(q, m.group(1)),
          "GET /s/<sid>/search?q=", "会话内全文搜索", "/s/{sid}/search?q=token"),
        H(r"^/s/([0-9A-Za-z_-]+)/find$", lambda q, m: _T.v_find(q, m.group(1)),
          "GET /s/<sid>/find?q=&p=", "会话内按块精确检索", "/s/{sid}/find?q=token"),
        H(r"^/s/([0-9A-Za-z_-]+)/tools$", lambda q, m: _T.v_tools(q, m.group(1)),
          "GET /s/<sid>/tools?tool=&view=", "会话内工具与命令聚合", "/s/{sid}/tools"),
        H(r"^/s/([0-9A-Za-z_-]+)/trend$", lambda q, m: _T.v_trend(q, m.group(1)),
          "GET /s/<sid>/trend?g=&mode=&p=", "逐调用上下文趋势（累计组成 / 净变化）", "/s/{sid}/trend"),
        H(r"^/s/([0-9A-Za-z_-]+)/map$", lambda q, m: _T.v_map(q, m.group(1)),
          "GET /s/<sid>/map?k=&n=", "上下文块地图（面积 ∝ 字数，点块跳全文）", "/s/{sid}/map"),
        H(r"^/s/([0-9A-Za-z_-]+)/compact$", lambda q, m: _T.v_compact(q, m.group(1)),
          "GET /s/<sid>/compact", "压缩事件：真实账单与修正前后统计对照", "/s/{sid}/compact"),
        H(r"^/s/([0-9A-Za-z_-]+)/calls$", lambda q, m: _T.v_session(dict(q, view=["calls"]), m.group(1)),
          "GET /s/<sid>/calls?p=", "会话按调用分页", "/s/{sid}/calls"),
        H(r"^/s/([0-9A-Za-z_-]+)/t/(\d+)$", lambda q, m: _T.v_turn(q, m.group(1), int(m.group(2))),
          "GET /s/<sid>/t/<n>", "单轮的全部调用", "/s/{sid}/t/1"),
        H(r"^/s/([0-9A-Za-z_-]+)/c/(\d+)$", lambda q, m: _T.v_call(q, m.group(1), int(m.group(2))),
          "GET /s/<sid>/c/<seq>?state=&p=", "单次调用的完整上下文块清单", "/s/{sid}/c/1"),
        H(r"^/s/([0-9A-Za-z_-]+)/b/(\d+)$", lambda q, m: _T.v_block(q, m.group(1), int(m.group(2))),
          "GET /s/<sid>/b/<idx>?part=&q=", "块全文分片（raw=1 纯文本；q= 高亮并列出命中片）", "/s/{sid}/b/0"),
        H(r"^/s/([0-9A-Za-z_-]+)/o/(\d+)$", lambda q, m: _T.v_output(q, m.group(1), int(m.group(2))),
          "GET /s/<sid>/o/<seq>?seg=&part=", "该次调用的输出全文分片", "/s/{sid}/o/1"),
        H(r"^/s/([0-9A-Za-z_-]+)$", lambda q, m: _T.v_session(q, m.group(1)),
          "GET /s/<sid>?view=turns|calls|handoff|cost|compare&p=&from=&to=", "会话概览、工作交接、工具开销和用量对照", "/s/{sid}"),

        A("/api/health", "状态、pid、rss_mb、tree_pss_mb、child_count、source_digest、版本与自动检查开关、更新结果、会话数、缓存数、write_files、monitor", "/api/health"),
        A("/api/sessions?src=&from=&to=&ws=&ws_mode=&sort=&exclude_sid=&model=&compact=&fields=&offset=&limit=&fresh=",
          "会话摘要：src / 会话 mtime 日期区间 / ws / 主模型筛选；limit=0 返回全部（保持兼容），"
          "可按 fields 投影或 compact=1 去 days/day_models；data 仍为 list，分页信息在 meta",
          "/api/sessions"),
        A("/api/stats?src=&ws=&from=&to=&exclude_sid=",
          "跨会话全量聚合（src / ws / from / to / exclude_sid 会话级筛选；meta.units 给字段量纲，"
          "meta.scope 注明 from/to 按会话 mtime 筛整段会话）",
          "/api/stats"),
        A("/api/analytics/calls?from=&to=&model=&ws=&tool=&src=&sid=&exclude_sid=&fields=&sort=&order=&format=&refresh=&offset=&limit=",
          "跨会话扁平调用宽表：sid 精筛、exclude_sid 排除、is_sub/root 列、sort/order 排序（null 排最后）、"
          "format=csv|jsonl 流式导出（上限 %d 行）、refresh=1 强制重扫并在 meta 给出数据新鲜度（详见 docs/API.md）"
          % _T.ANALYTICS_EXPORT_MAX,
          "/api/analytics/calls?limit=3"),
        A("/api/analytics/aggregate?by=&from=&to=&model=&ws=&tool=&src=&sid=&exclude_sid=&is_sub=&billed_only=&include_children=&offset=&limit=&refresh=",
          "服务端分组聚合：by 任选 day/week/hour/model/ws/tool/src/is_sub 组合；from/to 按调用 ts 过滤；"
          "limit 只截断 rows，meta.totals 为全量合计并带 total_groups/truncated/fallback_sessions",
          "/api/analytics/aggregate?by=day,model&limit=5"),
        A("/api/rank?what=&sort=&order=&k=&from=&to=&cx=&src=&offset=&limit=&refresh=",
          "逐块 / 逐调用排行的 JSON 分页：what=block|call，k 多值筛选，cx=1 纳入压缩摘要（默认排除），"
          "本地日期闭区间 from/to，share 为该行 metric/最大 metric；冷请求首次构建并排序全库排行",
          "/api/rank"),
        A("/api/schema",
          "机器可读字段字典：宽表列 / 聚合维度与指标 / 排行行字段的类型、单位、可空与端点清单",
          "/api/schema"),
        A("/api/s/<sid>", "单会话全量统计 + 每一轮摘要", "/api/s/{sid}"),
        A("/api/s/<sid>/tree?fresh=", "公开子代理树、归属依据和去重合计", "/api/s/{sid}/tree"),
        A("/api/s/<sid>/brief?last=&budget_chars=&actions=&background=&kind=&per_turn=&fresh=",
          "接续摘录，按预算返回需求、回答和操作证据（可关 actions/background、按 kind 筛 dialogue、per_turn 每轮只取末条回答）",
          "/api/s/{sid}/brief"),
        A("/api/s/<sid>/handoff?budget_chars=&context_chars=&fresh=", "接手简报与证据核验：可选 context_chars 附最近对话节选，默认纯脱敏证据", "/api/s/{sid}/handoff"),
        A("/api/s/<sid>/audit?context_chars=&fresh=", "单会话断言核验：抽取最近一轮完成声明并对照执行证据标注 verified/unverified/contradicted/stale", "/api/s/{sid}/audit"),
        A("/api/s/<sid>/turn-status?turn=&after=&reply=&candidate=",
          "单次核对指定轮次状态，默认不返回答复正文", "/api/s/{sid}/turn-status"),
        A("/api/handoff?ws=&ws_mode=here&src=&exclude_sid=&limit=&offset=&budget_chars=&context_chars=&preview=&fresh=",
          "当前工作区的交接候选，只有一个匹配时直接展示；preview=0 仅读索引元数据", "/api/handoff?ws=/__tt_example__"),
        A("/api/audit?ws=&ws_mode=here&src=&exclude_sid=&from=&to=&status=&limit=&offset=&max_sessions=&context_chars=&fresh=",
          "按工作区或日期范围批量核验助手最近一轮的完成声明", "/api/audit?ws=/__tt_example__"),
        A("/api/s/<sid>/timeline?around=&before=&after=&after_idx=&limit=&kind=&budget_chars=&fresh=",
          "按块号取前后文或增量消息，默认取末尾", "/api/s/{sid}/timeline?around=0"),
        A("/api/s/<sid>/diagnose?detail=0",
          "会话诊断：最近/前次计费调用命中率对比、冷启动骤降与摘要；detail=0 纯内存 0 次全文解析，"
          "detail=1 另给压缩校验表与骤降点新增块估算（estimated）",
          "/api/s/{sid}/diagnose"),
        A("/api/s/<sid>/calls?offset=&limit=&turn=&after_seq=&fresh=", "调用列表（分页；不含正文）", "/api/s/{sid}/calls?limit=3"),
        A("/api/s/<sid>/calls/<seq>", "单次调用：usage、缓存边界、输出段索引", "/api/s/{sid}/calls/1"),
        A("/api/s/<sid>/calls/<seq>/context?offset=&limit=&state=", "上下文块清单（分页 / 按状态筛选）", "/api/s/{sid}/calls/1/context?limit=3"),
        A("/api/s/<sid>/blocks?idxs=&offset=&limit=&full=1&decode=1",
          "批量读取块全文（1..50 个逗号分隔块号；decode=1 可解析 tool_call JSON 参数）",
          "/api/s/{sid}/blocks?idxs=0,1&limit=100"),
        A("/api/s/<sid>/blocks/<idx>?offset=&limit=&full=1&around_pos=&decode=1",
          "块全文（Range 语义，full=1 一次取完，decode=1 可解析 tool_call JSON 参数）", "/api/s/{sid}/blocks/0?limit=100"),
        A("/api/s/<sid>/blocks/<idx>/users?offset=&limit=", "哪些调用带上了这个块", "/api/s/{sid}/blocks/0/users?limit=3"),
        A("/api/s/<sid>/outputs/<seq>?seg=&offset=&limit=", "输出全文（分段 + 分片）", "/api/s/{sid}/outputs/1?limit=100"),
        A("/api/s/<sid>/turns/<n>", "某一轮的全部调用", "/api/s/{sid}/turns/1"),
        A("/api/search?q=&sid=&scope=&limit=&per=&offset=&after=&before=&from=&to=&src=&ws=&ws_mode=&kind=&exclude_sid=&include_guardian=&sort=&time_by=&group=&snippet_chars=&fresh=",
          "全文搜索，返回片段与跳转链接；提供 sid 且省略 q 时可按 kind / after / before / offset 列出块摘要",
          "/api/search?q=token&limit=3"),
        A("/api/find?q=&sid=&after=&before=&from=&to=&src=&offset=&limit=&ws=&ws_mode=&kind=&exclude_sid=&include_guardian=&sort=&time_by=&snippet_chars=&refresh=",
          "按块精确检索：命中块、命中数、命中分片（支持按会话 mtime 筛时间范围）",
          "/api/find?q=token&limit=3"),
        A("/api/s/<sid>/blocks/<idx>/find?q=&offset=&limit=", "单块内全部命中位置与所在分片", "/api/s/{sid}/blocks/0/find?q=token&limit=3"),
        A("/api/s/<sid>/blocks/<idx>/images?raw=1&i=0", "按需读取 Codex 主分片块内嵌图片元信息；raw=1 时返回第 i 张位图二进制（PNG/JPEG/GIF/WebP）", "/api/s/{sid}/blocks/0/images"),
        A("/api/actions?sid=&ws=&ws_mode=&src=&exclude_sid=&q=&file=&tool=&operation=&status=&from=&to=&max_sessions=&offset=&limit=&fresh=",
          "工具请求和实际结果，默认最近 12 个匹配会话，按操作时间筛选，支持 exclude_sid 排除会话", "/api/actions?sid={sid}&limit=3"),
        A("/api/waste?sid=&ws=&ws_mode=&src=&exclude_sid=&from=&to=&view=&reason=&min_tokens=&max_sessions=&offset=&limit=&fresh=",
          "大返回和重复操作。view=priority 按块去重后给出核查依据、汇总与建议，支持 reason 筛选与 exclude_sid", "/api/waste?sid={sid}"),
        A("/api/compare?sid=&ws=&ws_mode=&src=&from=&to=&exclude_sid=&max_sessions=&fresh=",
          "指定会话或工作区，默认覆盖两期全部匹配会话，按自然日对照用量与重试",
          "/api/compare?sid={sid}&from=2026-12-20&to=2026-12-26"),
        A("/api/tools?sid=&ws=&ws_mode=&src=&exclude_sid=&view=&tool=&from=&to=&offset=&limit=&refresh=", "工具聚合 / Shell 程序频次 / view=carry 工具结果持续携带量（支持 ws/ws_mode/from/to 按会话修改日圈选整段及 exclude_sid）", "/api/tools?limit=3"),
        A("/api/s/<sid>/trend?g=&offset=&limit=", "逐调用上下文演化与相邻 delta", "/api/s/{sid}/trend?limit=3"),
        A("/api/s/<sid>/compact", "压缩事件：真实 pin/hit/credit 与修正前后可见字数对照", "/api/s/{sid}/compact"),
    ]

    HTML_ROUTES = [(r["pattern"], r["view"]) for r in ROUTE_SPEC if r["kind"] == "html"]
    exact = {}
    regex = []
    for pat, fn in HTML_ROUTES:
        # 固定路径（如 ^/stats$）直接进 O(1) 字典；含正则元字符的子路由预编译
        if pat.startswith("^/") and pat.endswith("$"):
            lit = pat[1:-1]
            if lit == "/" or lit.replace("/", "").replace("-", "").isalnum():
                exact[lit] = fn
                continue
        regex.append((re.compile(pat), fn))
    return ROUTE_SPEC, HTML_ROUTES, exact, regex


def bind(host):
    """绑定宿主 trace_server 模块并初始化路由表与 Server 版本头。"""
    global _T, ROUTE_SPEC, HTML_ROUTES, _HTML_EXACT, _HTML_REGEX
    _T = host
    Handler.server_version = "TokenTrace/" + host.APP_VERSION
    ROUTE_SPEC, HTML_ROUTES, _HTML_EXACT, _HTML_REGEX = _build_routes()
    return ROUTE_SPEC, HTML_ROUTES


class Handler(BaseHTTPRequestHandler):
    server_version = "TokenTrace/"
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, fmt, *args):
        if os.environ.get("TRACE_VERBOSE"):
            _T.sys.stderr.write("  %s %s\n" % (self.address_string(), fmt % args))

    def log_request(self, code="-", size="-"):
        # 查询串可包含访问令牌和检索词；访问日志只记录路由。
        path = getattr(self, "path", "").partition("?")[0]
        self.log_message('"%s %s" %s %s', self.command, path, code, size)

    def _authorized(self):
        """--token 非空时校验 Bearer 头 / ?token= / Cookie。

        浏览器首次带 ?token= 访问会种下 Cookie，后续零 JS 的 <a href> 自动带上，
        不需要给每个链接拼令牌。
        """
        if not _T.TOKEN:
            return True
        tok_b = _T.TOKEN.encode("utf-8")
        auth = self.headers.get("Authorization") or ""
        if hmac.compare_digest(auth.encode("utf-8"), b"Bearer " + tok_b):
            return True
        q = parse_qs(urlsplit(self.path).query).get("token", [""])[0]
        if q and hmac.compare_digest(q.encode("utf-8"), tok_b):
            self._set_cookie = True
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "trace_token" and hmac.compare_digest(unquote(v).encode("utf-8"), tok_b):
                return True
        return False

    def _token_cookie_header(self):
        return "trace_token=%s; Path=/; HttpOnly; SameSite=Strict" % quote(_T.TOKEN, safe="")

    def _same_origin_ok(self):
        """挡住跨站请求与 DNS rebinding：来源必须同源，远程访问必须带令牌。

        /shutdown 与 /download 都靠它：前者会关服务，后者会联网写下载目录，
        都不该被任意网页静默触发。默认部署 Host 是 loopback，按 loopback 钉死；
        `--host 0.0.0.0` 时 Host 天然不是 loopback（argparse 已强制要求 --token），
        此时以令牌为准——令牌不会随跨站请求发出，DNS rebinding 也拿不到它，
        否则远程部署下这两个端点会恒 403。
        """
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").lower()
        host_only = host[1:].split("]")[0] if host.startswith("[") else host.split(":")[0]
        local = host_only in _T.LOOPBACK
        if not local and not (_T.TOKEN and self._authorized()):
            return False
        origin = (self.headers.get("Origin") or "").rstrip("/").lower()
        if origin:
            allowed = ("http://127.0.0.1:%d" % port,
                       "http://localhost:%d" % port,
                       "http://[::1]:%d" % port)
            if origin not in allowed and not (not local and host
                                              and origin == "http://" + host):
                return False
        sfs = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        return self._authorized()

    def _privacy_manager(self):
        host = (self.headers.get("Host") or "").lower()
        host_only = host.split("]", 1)[0][1:] if host.startswith("[") else host.split(":", 1)[0]
        return (self.client_address[0] in _T.LOOPBACK and host_only in _T.LOOPBACK
                and not any(self.headers.get(header) for header in ("Forwarded", "X-Forwarded-For")))

    def _safe_referer(self):
        """只回跳本机同源页面；外站或别的端口的 Referer 一律丢弃。"""
        u = urlsplit(self.headers.get("Referer") or "")
        port = self.server.server_address[1]
        if u.scheme != "http" or (u.hostname or "") not in ("127.0.0.1", "localhost", "::1"):
            return ""
        if u.port not in (port, None):
            return ""
        return _T._safe_local_target(u.path, ("?" + u.query) if u.query else "")

    def _drain_body(self):
        """消费请求体并关闭连接，避免 HTTP/1.1 下残留 body 被当成下一个请求行。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > 0:
            self.rfile.read(min(n, 65536))
        self.close_connection = True

    def _reply(self, status, ctype, payload, headers=(), cache_control="no-store"):
        try:
            # 仅对非本机访问的动态大响应（>16 KB）按需协商 level=1 gzip，本机 loopback 保持零压缩开销。
            if (len(payload) > 16384 and not getattr(self, "_head_only", False)
                    and not self._privacy_manager()
                    and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                    and ctype.startswith(("application/json", "text/html", "text/plain",
                                          "text/csv", "application/x-ndjson"))
                    and not any(k.lower() == "content-encoding" for k, _ in headers)):
                gz = gzip.compress(payload, compresslevel=1, mtime=0)
                if len(gz) < len(payload):
                    payload = gz
                    headers = tuple(headers) + (("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding"))
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            for key, value in headers:
                self.send_header(key, value)
            if getattr(self, "_set_cookie", False):
                self.send_header("Set-Cookie", self._token_cookie_header())
            self.end_headers()
            if not getattr(self, "_head_only", False):
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _chunk(self, part, flush=True):
        """写一个 HTTP/1.1 chunk；空段会写成终止符，所以跳过。"""
        if not part:
            return
        if isinstance(part, str):
            part = part.encode("utf-8")
        self.wfile.write(("%x\r\n" % len(part)).encode("ascii") + part + b"\r\n")
        if flush:
            self.wfile.flush()

    def _reply_iter(self, status, ctype, chunks, headers=()):
        """chunked 流式发送任意可迭代字节块（CSV / JSONL 导出用）。"""
        try:
            if getattr(self, "_head_only", False):
                self._reply(status, ctype, b"", headers=headers)
                return
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            for key, value in headers:
                self.send_header(key, value)
            if getattr(self, "_set_cookie", False):
                self.send_header("Set-Cookie", self._token_cookie_header())
            self.end_headers()
            for part in chunks:
                self._chunk(part, flush=False)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            self.close_connection = True

    def _reply_stream(self, status, ctype, first, follow):
        """先发头 + 页眉 + 骨架并 flush，正文算完再补第二段。

        用 chunked 而不是「算完一次写」：浏览器收到首段就能开始解析、把骨架动画
        跑起来，等待期里不是「点了链接旧页面停着、不知道在不在加载」。HTTP/1.1
        下不必先算总长度；本地单用户场景多几个 chunk 头的开销可以忽略。
        follow 必须惰性调用——若写成 (first, follow()) 元组会在发第一段之前就把
        正文算完，等于没流式。
        """
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            if getattr(self, "_set_cookie", False):
                self.send_header("Set-Cookie", self._token_cookie_header())
            self.end_headers()
            self._chunk(first)
            try:
                second = follow()
            except Exception:
                traceback.print_exc()
                second = ('<div class="wrap" style="max-width:680px;margin:48px auto;padding:0 24px">'
                          '<div class="warn" style="background:#F8EFE0;border-left:3px solid #C08A2E;'
                          'padding:11px 15px;border-radius:0 7px 7px 0;color:#7A5326;'
                          'font:13px/1.6 system-ui,sans-serif">服务端出错，详见终端日志。'
                          '</div></div>' + _T.BOOT_OFF + '</html>')
            self._chunk(second)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _scan_frames(self, path, q, rules):
        """CLI 显式协商的 NDJSON。先发数量，最后复核权限后才给状态和完整 JSON。"""
        import select
        import socket

        class PrivacyChanged(Exception):
            pass

        last = 0

        def check_rules():
            try:
                current = _T.STORE.current_privacy()
            except (ValueError, OSError):
                raise PrivacyChanged()
            if current is not rules:
                raise PrivacyChanged()

        def update(done, total):
            nonlocal last
            now = _T.time.monotonic()
            if done and done < total and now - last < .2:
                return
            last = now
            check_rules()
            # FIN 已到时第一次 write 仍可能成功。用 peek 区分 EOF 和下一条请求。
            if (select.select([self.connection], [], [], 0)[0]
                    and not self.connection.recv(1, socket.MSG_PEEK)):
                raise BrokenPipeError()
            self._chunk('{"progress":[%d,%d]}\n' % (done, total))

        yield b'{"progress":[0,null]}\n'
        token = scans.PROGRESS.set(update)
        try:
            status, _, body = _T.api_route(path, q)
            check_rules()
        except PrivacyChanged:
            status, _, body = _T.json_bytes({"ok": False, "error": "privacy settings changed, retry"}, 409)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            raise
        except Exception:
            traceback.print_exc()
            status, _, body = _T.json_bytes({"ok": False, "error": "internal server error"}, 500)
        finally:
            scans.PROGRESS.reset(token)
        yield b'{"status":%d}\n' % status
        yield body + b"\n"

    def do_GET(self):
        _T.touch_activity()
        u = urlsplit(self.path)
        path, q = u.path, parse_qs(u.query, keep_blank_values=True)
        t0 = _T.time.time()
        if not self._authorized():
            self._reply(401, "application/json; charset=utf-8",
                        b'{"ok":false,"error":"unauthorized"}')
            return
        if path == "/health":
            # 进程探活无需取会话锁，冷索引尚在扫描时也能打开浏览器。
            self._reply(200, "text/plain; charset=utf-8", b"ok",
                        ((_T.SOURCE_HEADER, _T.SOURCE_DIGEST),) if _T.SOURCE_DIGEST else ())
            return
        if path == "/skill":
            raw_skill = _T._read_skill_bytes()
            if raw_skill is None:
                self._reply(404, "text/plain; charset=utf-8", b"SKILL.md not found")
                return
            self._reply(200, "text/markdown; charset=utf-8", raw_skill,
                        (("Content-Disposition", 'attachment; filename="SKILL.md"'),))
            return
        if path.startswith("/static/"):
            asset = _T._STATIC_CSS_FILES.get(path)
            if asset is None:
                self._reply(404, "text/plain; charset=utf-8", b"not found")
                return
            raw_css, raw_gz, etag = asset
            use_gz = (_T.GZIP_STATIC
                      and "gzip" in (self.headers.get("Accept-Encoding") or "").lower())
            if use_gz and raw_gz is None:
                raw_gz = gzip.compress(raw_css, compresslevel=6, mtime=0)
                asset[1] = raw_gz
            send_etag = (etag[:-1] + '-gz"') if use_gz else etag
            base_hdrs = (("ETag", send_etag), ("Vary", "Accept-Encoding"))
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm == send_etag:
                self._reply(304, "text/css; charset=utf-8", b"",
                            base_hdrs,
                            cache_control="public, max-age=31536000, immutable")
                return
            if use_gz:
                self._reply(200, "text/css; charset=utf-8", raw_gz,
                            base_hdrs + (("Content-Encoding", "gzip"),),
                            cache_control="public, max-age=31536000, immutable")
            else:
                self._reply(200, "text/css; charset=utf-8", raw_css,
                            base_hdrs,
                            cache_control="public, max-age=31536000, immutable")
            return
        if getattr(self, "_set_cookie", False) and "token" in q and not path.startswith(("/api/", "/health")):
            clean_q = {k: v for k, v in q.items() if k != "token"}
            clean_qs = ("?" + urlencode(clean_q, doseq=True)) if clean_q else ""
            clean_loc = _T._safe_local_target(path, clean_qs)
            self.send_response(303)
            self.send_header("Location", clean_loc)
            self.send_header("Set-Cookie", self._token_cookie_header())
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        public_only = path in ("/", "/stats") and _T.qstr(q, "public") == "1"
        rules = self._current_privacy(soft=not public_only and (path in ("/", "/stats", "/rank", "/tools", "/search", "/find")
                                            or path.startswith("/s/")))
        if rules is None:
            return
        scoped_detail = path.startswith("/s/") and bool(rules.workspaces or rules.sessions)
        public_view = (public_only or scoped_detail or path.startswith("/api/")
                       or path in ("/search", "/find", "/tools", "/rank", "/stats"))
        scope = _T.PUBLIC_VIEW.set({"rules": rules, "display": {}}) if public_view else None
        standalone = (not path.startswith("/api/")) and _T.qstr(q, "standalone") == "1"
        inline_tok = _T.INLINE_CSS.set(True) if standalone else None
        url_tok = None
        if not path.startswith("/api/") and path.startswith("/"):
            safe_q = [(k, v[0]) for k, v in q.items()
                      if k in _T._EXPORT_KEYS and v and v[0]]
            cur_u = path + (("?" + urlencode(safe_q)) if safe_q else "")
            url_tok = _T.CURRENT_URL.set(cur_u)
        stream = None
        api_hdrs = ()
        defer_tok = None
        with _QUIET:
            _VISITS.add(self)
        try:
            try:
                if path in ("/update-toggle", "/perf-toggle", "/check", "/download"):
                    self._reply(405, "text/plain; charset=utf-8", b"method not allowed",
                                (("Allow", "POST"),))
                    return
                if path == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if getattr(self, "_head_only", False) and not _T.qstr(q, "sid") and path in (
                        "/stats", "/api/stats", "/search", "/api/search",
                        "/find", "/api/find", "/tools", "/api/tools"):
                    # HEAD 用于探活/链路检查，不触发全库遍历；其余路径仍走真实 GET 保持状态码语义
                    status, ctype, payload = 200, (
                        "application/json; charset=utf-8" if path.startswith("/api/")
                        else "text/html; charset=utf-8"), b""
                elif path.startswith("/api/"):
                    if (self.command == "GET" and self.headers.get("X-Token-Trace-Progress") == "1"
                            and (path in ("/api/actions", "/api/waste", "/api/compare")
                                 or (path == "/api/tools" and _T.qstr(q, "view") == "carry"))):
                        self._reply_iter(200, "application/x-ndjson; charset=utf-8",
                                         self._scan_frames(path, q, rules))
                        return
                    _ares = _T.api_route(path, q)
                    if len(_ares) == 4:
                        status, ctype, payload, api_hdrs = _ares
                    else:
                        status, ctype, payload = _ares
                        api_hdrs = ()
                    if _T.SOURCE_DIGEST:
                        api_hdrs = tuple(api_hdrs) + ((_T.SOURCE_HEADER, _T.SOURCE_DIGEST),)
                else:
                    fn_exact = _HTML_EXACT.get(path)
                    if fn_exact is not None:
                        found = (fn_exact, None)
                    else:
                        found = None
                        for rx, fn in _HTML_REGEX:
                            m = rx.match(path)
                            if m:
                                found = (fn, m)
                                break
                    if not found:
                        raise KeyError("no route: " + path)
                    defer_tok = _T.DEFER_KB.set(True)

                    def _boot_stream(title, crumbs, hint, render_fn, need=None):
                        first = _T.boot_page_head(title, crumbs, hint, need=need, immediate=True)
                        fb = first.encode("utf-8")

                        def _follow():
                            out_doc = render_fn()
                            if isinstance(out_doc, tuple):
                                out_doc = out_doc[2].decode("utf-8", "replace")
                            return _T.page_from_header(out_doc, len(fb))

                        return None, (fb, _follow)

                    def _detail(fn, m):
                        """详情页能流式就流式：先发页眉 + 骨架，解析完再补正文。

                        返回 (整页结果, None) 或 (None, (第一段, 取第二段的函数))。
                        隐私预览页（v_private_summary）与 ?raw=1 纯文本响应不走这里。
                        """
                        sid = m.group(1) if (m is not None and m.groups()) else ""
                        if not (sid and not no_stream and path.startswith("/s/")):
                            return fn(q, m), None
                        first = _T.stream_head(sid, path)
                        if first is None:
                            return fn(q, m), None
                        # head 是 str，中文一字三字节：必须取字节数才是真实首段长度
                        return None, (first, lambda: _T.gated_tail(fn, q, m,
                                                                len(first.encode("utf-8"))))

                    def _search_stream_hint(p_path, qp):
                        """跨会话 /search 与 /find：冷索引或缓存未命中时立即先发加载动画，翻页/命中缓存走同步直出。"""
                        is_find = (p_path == "/find" or _T.qstr(qp, "mode", "text") == "blocks")
                        title = "块检索" if is_find else "全文搜索"
                        if _T.STORE._index is None:
                            return title, "正在建立会话索引，完成后自动开始检索"
                        term = _T.qstr(qp, "q").strip()
                        if len(term) < 2 or len(term) > 200:
                            return None
                        limit, per, dfrom, dto = _T._parse_search_opts(qp)
                        if dfrom and dto and dfrom > dto:
                            return None
                        src = _T.qstr(qp, "src")
                        now = _T.time.time()
                        # 与 search() / find_blocks() 对齐当前视角索引（开启隐私规则时为 _public_index）
                        base = (_T.STORE._public_index
                                if (_T.PUBLIC_VIEW.get() is not None
                                    and _T.STORE._public_base is _T.STORE._index
                                    and _T.STORE._public_index is not None)
                                else _T.STORE._index)
                        got_lock = _T.SEARCH_LOCK.acquire(blocking=False)
                        try:
                            if is_find:
                                if got_lock and _T.qstr(qp, "refresh") != "1":
                                    fk = (term, "", src)
                                    k = fk if (not dfrom and not dto) else (term, "", src, dfrom, dto)
                                    ent = _T.FIND_CACHE.get(k) or (_T.FIND_CACHE.get(fk) if k != fk else None)
                                    if (ent is not None and now - ent["ts"] < _T.FIND_CACHE_TTL
                                            and (ent.get("base") is base
                                                 or ent.get("fp") == _T._index_fingerprint(base))):
                                        return None
                                rng = (" · %s 至 %s" % (dfrom or "起", dto or "今")) if (dfrom or dto) else ""
                                return title, ('正在按块检索 <b class="k">%s</b><br>'
                                               '扫描上下文块并定位分片%s，完成后自动呈现' %
                                               (_T.esc(term[:28]), _T.esc(rng)))
                            scope_v = _T.qstr(qp, "scope", "all")
                            if scope_v not in ("all", "blocks", "outputs", "turns"):
                                return None
                            if got_lock:
                                k = _T._search_cache_key(term, scope_v, "", src, limit, per, dfrom, dto)
                                hit = _T.SEARCH_CACHE.get(k)
                                if (hit is not None and now - hit[1] < _T.FIND_CACHE_TTL
                                        and (hit[0] is base
                                             or (len(hit) > 5 and hit[5] == _T._index_fingerprint(base)))):
                                    return None
                            rng = (" · %s 至 %s" % (dfrom or "起", dto or "今")) if (dfrom or dto) else ""
                            return title, ('正在搜索 <b class="k">%s</b><br>'
                                           '按最近活跃顺序扫描会话%s，完成后自动呈现' %
                                           (_T.esc(term[:28]), _T.esc(rng)))
                        finally:
                            if got_lock:
                                _T.SEARCH_LOCK.release()

                    def _deep_stream_hint(p_path, qp):
                        """统计/排行/工具页：未就绪、刷新或大库冷排序未命中时先发骨架。"""
                        _titles = {"/stats": "全局统计", "/rank": "筛选与排序", "/tools": "工具与命令"}
                        _needs = {"/stats": ("viz", "hm"), "/rank": (), "/tools": ()}
                        t_name = _titles[p_path]
                        if not _T.STORE.is_deep_ready() or want_refresh:
                            return (t_name, _needs[p_path],
                                    "正在准备全库统计与明细索引<br>首次启动后台建库中，完成后自动呈现")
                        idx = (_T.STORE._public_index
                               if (_T.PUBLIC_VIEW.get() is not None
                                   and _T.STORE._public_base is _T.STORE._index
                                   and _T.STORE._public_index is not None)
                               else _T.STORE._index)
                        n_ss = len(idx) if idx is not None else 0
                        if p_path == "/rank" and n_ss >= 50:
                            what = _T.qstr(qp, "what", "block")
                            if what not in _T.RANK_WHAT:
                                what = "block"
                            sorts = _T.RANK_SORT[what]
                            sk = _T.qstr(qp, "sort", sorts[0])
                            if sk not in sorts:
                                sk = sorts[0]
                            ord_ = "asc" if _T.qstr(qp, "order", "") == "asc" else "desc"
                            rc = _T._RANK_CACHE.get((what, n_ss))
                            rs = _T._RANK_SORTED.get((what, sk, ord_))
                            page_hit = any(k[:3] == (what, sk, ord_) and v[0] is idx
                                           for k, v in list(_T._RANK_PAGE_CACHE.items()))
                            if not page_hit and (rc is None or rc[0] is not idx or rs is None or rs[0] is not rc[1]):
                                return (t_name, (),
                                        "正在构建全库排行索引<br>首次排序后将常驻缓存，翻页与筛选即时响应")
                        elif p_path == "/stats" and n_ss >= 80:
                            src = _T.qstr(qp, "src")
                            gh = _T._GS_CACHE.get(src)
                            if (gh is None or gh[0] is not idx) and any(
                                    not s.get("digest") and not _T.G.skip_codex_deep(s) for s in idx):
                                return (t_name, ("viz", "hm"),
                                        "正在汇总全库统计数据<br>完成后自动呈现")
                        elif p_path == "/tools" and n_ss >= 100:
                            src = _T.qstr(qp, "src")
                            th = _T.TOOL_CACHE.get("|" + src)
                            if th is None or th[1] is not idx or _T.time.time() - th[0] >= _T.TOOL_CACHE_TTL:
                                return (t_name, (),
                                        "正在聚合全库工具与命令数据<br>完成后自动呈现")
                        return None

                    head_only = getattr(self, "_head_only", False)
                    is_raw = _T.qstr(q, "raw") == "1"
                    # 工作交接使用固定标题，避免流式页眉提前输出原会话标题和路径。
                    is_sheet = path.startswith("/s/") and _T.qstr(q, "view") in ("handoff", "cost", "compare")
                    no_stream = head_only or standalone or is_raw or is_sheet
                    want_refresh = _T.qstr(q, "refresh") == "1"
                    if path == "/":
                        # 首页：仅冷启动（尚无内存索引）或显式刷新时先发加载动画；
                        # 已有索引时即便超过 60s TTL 也走 stale-while-revalidate 毫秒直出并后台增量刷新，
                        # 避免切平台 / 排序 / 翻页时偶发整屏重载骨架打断视图过渡。
                        if not no_stream and (_T.STORE._index is None or want_refresh):
                            out, stream = _boot_stream(
                                "会话索引", [("索引", "")],
                                "正在建立会话索引<br>首次启动或刷新需扫描本地记录，完成后自动呈现",
                                lambda: _T.v_index(q, can_manage=self._privacy_manager()),
                                need=("index", "viz"))
                        else:
                            out = _T.v_index(q, can_manage=self._privacy_manager())
                    elif path == "/perf":
                        out = _T.v_perf(q, can_manage=self._privacy_manager())
                    elif not no_stream and path in ("/stats", "/rank", "/tools"):
                        dh = _deep_stream_hint(path, q)
                        if dh is not None:
                            _T.FIRST_HOME.set()
                            out, stream = _boot_stream(
                                dh[0], [("索引", "/"), (dh[0], "")], dh[2],
                                lambda fn=found[0], m=found[1]: fn(q, m),
                                need=dh[1])
                        else:
                            out = found[0](q, found[1])
                    elif not no_stream and path in ("/search", "/find"):
                        sh = _search_stream_hint(path, q)
                        if sh is not None:
                            out, stream = _boot_stream(
                                sh[0], [("索引", "/"), (sh[0], "")], sh[1],
                                lambda fn=found[0], m=found[1]: fn(q, m),
                                need=())
                        else:
                            out = found[0](q, found[1])
                    elif scoped_detail:
                        # 仅统计入口可看完整摘要，实际读取详情仍须通过公开索引。
                        summary = _T.STORE.by_id(found[1].group(1), all_sessions=True)
                        if rules.enabled(summary):
                            out = _T.v_private_summary(summary)
                            if is_sheet or path != "/s/" + summary["id"]:
                                out = 404, "text/html; charset=utf-8", _T.encode_page_kb(out)
                        else:
                            out, stream = _detail(found[0], found[1])
                    elif (not no_stream and path.startswith("/s/")
                          and not _T.STORE.is_index_ready()
                          and found[1].groups()
                          and _T.SID_RE.fullmatch(found[1].group(1))
                          and (_T.STORE._index is None
                               or _T.STORE.peek_by_id(found[1].group(1)) is not None)):
                        # 60s 索引 TTL 过期或冷启动直达详情页：先推骨架，避免同步重扫干等。
                        out, stream = _boot_stream(
                            "会话详情", [("索引", "/"), ("加载中", "")],
                            "正在刷新会话索引并加载详情<br>完成后自动呈现",
                            lambda fn=found[0], m=found[1]: fn(q, m),
                            need=_T._detail_stream_need(path))
                    else:
                        # 会话详情（本地与外部源大会话）冷态自动先发页眉和骨架再补正文。
                        out, stream = _detail(found[0], found[1])
                    if stream is not None:
                        # 正文稍后由 _reply_stream 补发，这里只定状态码与类型。
                        status, ctype, payload = 200, "text/html; charset=utf-8", b""
                    elif isinstance(out, tuple):
                        status, ctype, payload = out
                    else:
                        status, ctype, payload = (200, "text/html; charset=utf-8",
                                                  _T.encode_page_kb(out))
            except KeyError as e:
                stream = None
                api_hdrs = ()
                if path.startswith("/api/"):
                    traceback.print_exc()
                    status, ctype, payload = _T.json_bytes(
                        {"ok": False, "error": "internal server error"}, 500)
                else:
                    status = 404
                    ctype = "text/html; charset=utf-8"
                    payload = _T.encode_page_kb(_T.page("404", [("索引", "/"), ("未找到", "")],
                                   '<div class="warn">%s</div><a class="btn" href="/">回索引</a>' %
                                   _T.esc(str(e))))
            except Exception:
                traceback.print_exc()
                stream = None
                api_hdrs = ()
                if path.startswith("/api/"):
                    status, ctype, payload = _T.json_bytes(
                        {"ok": False, "error": "internal server error"}, 500)
                else:
                    status = 500
                    ctype = "text/html; charset=utf-8"
                    payload = _T.encode_page_kb(_T.page("500", [("索引", "/"), ("错误", "")],
                                   '<div class="warn">服务端出错，详见终端日志。</div>'))
            if defer_tok is not None:
                _T.DEFER_KB.reset(defer_tok)
                defer_tok = None
            # 流式分支用 soft：预热线程可能正持锁建索引，而我们要做的是「马上发骨架」。
            # 这一步只是「确认隐私设置没在请求过程中被改」，延后一拍不影响过滤结果。
            current = self._current_privacy(soft=stream is not None)
            if current is None:
                return
            if rules is not current:
                # 隐私设置在请求过程中变了：流式已经发出页眉，改不了状态码，退回整页 409。
                stream = None
                api_hdrs = ()
                if path.startswith("/api/"):
                    status, ctype, payload = _T.json_bytes({"ok": False, "error": "privacy settings changed, retry"}, 409)
                else:
                    status, ctype, payload = 409, "text/plain; charset=utf-8", "隐私设置已更新，请刷新页面。".encode("utf-8")
            # 必须在 PUBLIC_VIEW 作用域内执行 _reply_stream：follow() 惰性渲染视图时会读 PUBLIC_VIEW，
            # 先前在 finally 里提前 reset 会让流式页面绕过隐私过滤。
            if stream is not None:
                self._reply_stream(status, ctype, stream[0], stream[1])
            else:
                extra_hdrs = (
                    (("Content-Disposition", 'attachment; filename="token-trace.html"'),)
                    if (standalone and _T.qstr(q, "download") == "1"
                        and status == 200 and ctype.startswith("text/html"))
                    else api_hdrs)
                if not isinstance(payload, (bytes, bytearray)):
                    self._reply_iter(status, ctype, payload, headers=extra_hdrs)
                else:
                    self._reply(status, ctype, payload, headers=extra_hdrs)
        finally:
            with _QUIET:
                _VISITS.discard(self)
                if not _VISITS:
                    _QUIET.notify_all()
            if defer_tok is not None:
                _T.DEFER_KB.reset(defer_tok)
            if url_tok is not None:
                _T.CURRENT_URL.reset(url_tok)
            if inline_tok is not None:
                _T.INLINE_CSS.reset(inline_tok)
            if scope is not None:
                _T.PUBLIC_VIEW.reset(scope)
        if path == "/" and status == 200 and self.command == "GET":
            ready = getattr(self.server, "first_index_sent", None)
            if ready is not None:
                ready.set()
        if (status == 200 and self.command == "GET" and not path.startswith("/api/")):
            _T.FIRST_HOME.set()
        if os.environ.get("TRACE_VERBOSE"):
            _size_s = ("stream"
                       if (stream is not None or not isinstance(payload, (bytes, bytearray)))
                       else "%.1f KB" % (len(payload) / 1024.0))
            _T.sys.stderr.write("  %3d %6s %5d ms  %s\n" %
                             (status, _size_s, (_T.time.time() - t0) * 1000, path))

    def _current_privacy(self, soft=False):
        try:
            return _T.STORE.current_privacy(soft=soft)
        except (OSError, ValueError):
            self._reply(*_T.json_bytes({"ok": False, "error": "无法读取隐私设置，请检查本机配置。"}, 503))
            return None

    def do_HEAD(self):
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def _post_privacy(self, query):
        self.close_connection = True
        if not self._privacy_manager() or not self._same_origin_ok():
            self._reply(*_T.json_bytes({"ok": False, "error": "forbidden"}, 403))
            return
        filters = _T.index_query(parse_qs(query))
        try:
            size = int(self.headers.get("Content-Length", ""))
            if (not 0 < size <= 16384 or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                    or self.headers.get("Transfer-Encoding")):
                raise ValueError("invalid privacy form")
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError("incomplete privacy form")
            fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True,
                              errors="strict", max_num_fields=3)
            target = "session" if "session" in fields else "workspace"
            flag = _T.qstr(fields, "enabled")
            expected = {target, "enabled"}
            if flag == "0" and "password" in fields:
                expected.add("password")
            if (set(fields) != expected or flag not in ("0", "1") or not _T.qstr(fields, target)
                    or any(len(values) != 1 for values in fields.values())):
                raise ValueError("invalid privacy form")
            key = _T.qstr(fields, target)
            _T.STORE.set_privacy(target, key, flag == "1", _T.qstr(fields, "password"))
        except (_T.PasswordRequired, _T.PasswordUnavailable) as exc:
            page_html = _T.privacy_password_page(target, key, filters, str(exc), isinstance(exc, _T.PasswordRequired))
            self._reply(403, "text/html; charset=utf-8", page_html.encode("utf-8"))
            return
        except ValueError:
            self._reply(*_T.json_bytes({"ok": False, "error": "invalid privacy form"}, 400))
            return
        except KeyError:
            self._reply(*_T.json_bytes({"ok": False, "error": "unknown session or workspace"}, 404))
            return
        except OSError:
            traceback.print_exc()
            self._reply(500, "text/plain; charset=utf-8", "无法保存隐私设置，请检查配置目录的写入权限。".encode("utf-8"))
            return
        self.send_response(303)
        # 回跳直接展示新隐私状态，避免旧标题停留在跨页快照里。
        self.send_header("Location", "/?" + (filters + "&" if filters else "") + "_privacy_changed=1")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _perf_redirect(self, qs):
        self.send_response(303)
        self.send_header("Location", "/perf" + (("?" + qs) if qs else ""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _post_perf(self, action):
        self.close_connection = True
        if not self._privacy_manager() or not self._same_origin_ok():
            self._drain_body()
            self._reply(*_T.json_bytes({"ok": False, "error": "forbidden"}, 403))
            return
        if action in ("sync", "clear"):
            self._drain_body()
            if action == "clear":
                _T._IC.delete_files()
                if _T.GZIP_STATIC and not _T.G.SKIP_SUBAGENTS:
                    _T._IC.clear_pref()
                else:
                    _T._IC.save_pref(enabled=False, gzip_static=_T.GZIP_STATIC,
                                     skip_subagents=_T.G.SKIP_SUBAGENTS)
                _T.SEARCH_CACHE.clear()
                _T.FIND_CACHE.clear()
                print("已关闭持久化索引缓存并清理磁盘缓存文件")
                self._perf_redirect("cleared=1")
                return
            if not _T._IC.enabled():
                self._perf_redirect("err=cache_off")
                return
            if not _T._IC.writes_enabled():
                self._perf_redirect("err=readonly_sync")
                return
            _T._sync_disk_cache_now()
            _T.SEARCH_CACHE.clear()
            _T.FIND_CACHE.clear()
            self._perf_redirect("synced=1")
            return
        try:
            raw_len = self.headers.get("Content-Length", "0")
            size = int(raw_len) if raw_len else 0
            if (size < 0 or size > 16384 or self.headers.get("Transfer-Encoding")
                    or (size > 0 and self.headers.get_content_type() != "application/x-www-form-urlencoded")):
                raise ValueError("invalid perf form")
            body = self.rfile.read(size) if size else b""
            if len(body) != size:
                raise ValueError("incomplete perf form")
            fields = (parse_qs(body.decode("utf-8"), keep_blank_values=True,
                               strict_parsing=True, errors="strict", max_num_fields=24)
                      if body else {})
        except (ValueError, UnicodeDecodeError):
            self._perf_redirect("err=bad_form")
            return
        new_perf_opt = _T.qstr(fields, "perf_opt") == "1"
        has_gz_field = ("gzip_static_present" in fields or "gzip_static" in fields)
        new_gzip_static = (_T.qstr(fields, "gzip_static") == "1"
                           if has_gz_field else _T.GZIP_STATIC)
        has_ss_field = ("skip_subagents_present" in fields or "skip_subagents" in fields)
        old_skip_sub = _T.G.SKIP_SUBAGENTS
        new_skip_sub = (_T.qstr(fields, "skip_subagents") == "1"
                        if has_ss_field else old_skip_sub)
        cache_on = _T.qstr(fields, "cache_enabled") == "1"
        mode = _T.qstr(fields, "update_mode", "auto")
        if mode not in _T._IC.UPDATE_MODES:
            self._perf_redirect("err=bad_form")
            return
        save_index = _T.qstr(fields, "save_index") == "1"
        save_lines = _T.qstr(fields, "save_lines") == "1"
        save_ngrams = _T.qstr(fields, "save_ngrams") == "1"
        raw_path = _T.qstr(fields, "cache_path").strip()
        forbid = _T._cache_forbid_dirs()
        if cache_on:
            try:
                target = _T._IC.normalize_cache_path(raw_path, forbid_dirs=forbid)
            except ValueError as exc:
                code = "forbid_dir" if "不能位于" in str(exc) else "bad_path"
                self._perf_redirect("err=" + code)
                return
            if mode == "readonly" and not os.path.isfile(target):
                self._perf_redirect("err=readonly_missing")
                return
            ok = _T._IC.configure(target, mode=mode, save_index=save_index,
                               save_lines=save_lines, save_ngrams=save_ngrams,
                               forbid_dirs=forbid)
            if not ok:
                err_code = _T._IC.last_error() or "open_fail"
                self._perf_redirect("err=" + err_code)
                return
            _T.PERF_OPT = new_perf_opt
            _T.GZIP_STATIC = new_gzip_static
            _T.G.set_skip_subagents(new_skip_sub)
            _T._IC.save_pref(_T._IC.cache_path(), mode=mode, save_index=save_index,
                          save_lines=save_lines, save_ngrams=save_ngrams,
                          enabled=True, gzip_static=_T.GZIP_STATIC,
                          skip_subagents=new_skip_sub)
            print("已更新持久化索引缓存: %s（mode=%s，gzip=%s，skip_subagents=%s，已保存跨重启偏好）"
                  % (_T._IC.cache_path(), mode, "on" if _T.GZIP_STATIC else "off",
                     "on" if new_skip_sub else "off"))
        else:
            _T.PERF_OPT = new_perf_opt
            _T.GZIP_STATIC = new_gzip_static
            _T.G.set_skip_subagents(new_skip_sub)
            _T._IC.configure("", mode=mode, save_index=save_index,
                          save_lines=save_lines, save_ngrams=save_ngrams)
            if _T.GZIP_STATIC and not new_skip_sub:
                _T._IC.clear_pref()
            else:
                _T._IC.save_pref(enabled=False, gzip_static=_T.GZIP_STATIC,
                                 skip_subagents=new_skip_sub)
            print("持久化索引缓存已关闭（纯内存零写盘，gzip=%s，skip_subagents=%s）"
                  % ("on" if _T.GZIP_STATIC else "off", "on" if new_skip_sub else "off"))
        if new_skip_sub != old_skip_sub:
            _T.G._EXT_DEEP_CACHE["sig"] = None
            _T.G._EXT_CODEX_MERGED.clear()
            _T._drop_derived_caches()
            with _T.STORE.lock:
                _T.STORE._index_at = 0.0
            _T.STORE._start_bg_refresh()
        _T.SEARCH_CACHE.clear()
        _T.FIND_CACHE.clear()
        self._perf_redirect("saved=1")

    def _read_action_fields(self, raw_query):
        """读取状态变更 POST 表单字段（兼容查询串参数，限制 1 KB）。"""
        fields = parse_qs(raw_query)
        try:
            raw_len = self.headers.get("Content-Length", "0")
            size = int(raw_len) if raw_len else 0
            if size < 0 or size > 1024 or self.headers.get("Transfer-Encoding"):
                self._drain_body()
                return None
            body = self.rfile.read(size) if size else b""
            if body and self.headers.get_content_type() == "application/x-www-form-urlencoded":
                for k, v in parse_qs(body.decode("utf-8"), keep_blank_values=True).items():
                    fields[k] = v
        except (ValueError, UnicodeDecodeError):
            return None
        return fields

    def _redirect_303(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _post_action(self, path, raw_query):
        if not self._same_origin_ok():
            self._drain_body()
            if path == "/download":
                self._reply(403, "application/json; charset=utf-8",
                            b'{"ok":false,"error":"forbidden"}')
            else:
                self._reply(403, "text/plain; charset=utf-8", b"forbidden")
            return
        fields = self._read_action_fields(raw_query)
        if fields is None:
            self._reply(400, "text/plain; charset=utf-8", b"bad request")
            return
        if path == "/perf-toggle":
            _T.PERF_OPT = (fields.get("on") or [""])[0] == "1"
            print("性能优化已%s" % ("开启" if _T.PERF_OPT else "关闭"))
            self._redirect_303(self._safe_referer() or "/")
            return
        if path == "/update-toggle":
            on = (fields.get("on") or [""])[0] == "1"
            if not _T.UPDATE_OFF:
                with _T.UPDATE_LOCK:
                    _T.UPDATE["auto"] = on
                    if not on:
                        _T.UPDATE.update(state="off", latest="", url="",
                                         at=0.0, error="")
                if on:
                    threading.Thread(target=_T.check_update, daemon=True).start()
                print("自动检查更新已%s" % ("开启" if on else "关闭"))
            self._redirect_303(self._safe_referer() or "/")
            return
        if path == "/check":
            if not _T.UPDATE_OFF:
                _T.UPDATE.pop("download", None)
                _T.check_update(force=True)
            back = self._safe_referer() or "/"
            back += ("&" if "?" in back else "?") + "_upd=1"
            self._redirect_303(back + "#upd-result")
            return
        if path == "/download":
            _T.UPDATE.pop("download", None)
            ok, info = _T.download_update()
            _T.UPDATE["download"] = {"ok": ok, "path": info if ok else "",
                                     "info": info, "at": _T.time.time()}
            back = self._safe_referer() or "/"
            back += ("&" if "?" in back else "?") + "_upd=1"
            self._redirect_303(back + "#upd-result")
            return

    def do_POST(self):
        """一键停止、隐私管理、性能设置与状态变更操作：均校验同源，避免跨站修改状态。"""
        _T.touch_activity()
        url = urlsplit(self.path)
        if url.path in ("/perf-toggle", "/update-toggle", "/check", "/download"):
            self._post_action(url.path, url.query)
            return
        if url.path == "/session-privacy":
            self._post_privacy(url.query)
            return
        if url.path == "/perf":
            self._post_perf("save")
            return
        if url.path == "/perf/sync":
            self._post_perf("sync")
            return
        if url.path == "/perf/clear":
            self._post_perf("clear")
            return
        if url.path != "/shutdown":
            self._drain_body()
            self.send_error(404)
            return
        self._drain_body()
        if not self._same_origin_ok():
            self._reply(403, "application/json; charset=utf-8",
                        b'{"ok":false,"error":"forbidden: cross-site or bad host/token"}')
            return
        # 页面表单提交后给一张静态回执，而不是纯文本 "ok"；脚本 stop 只关心状态码。
        self._reply(200, "text/html; charset=utf-8", (
            '<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>已停止 · Token 轨迹</title><style>'
            'body{margin:0;display:grid;place-items:center;min-height:100vh;'
            'font:14px/1.7 system-ui,-apple-system,"Noto Sans CJK SC",sans-serif;'
            'background:#F7F6F1;color:#2C2C2A}'
            'div{text-align:center;padding:32px}b{display:block;font-size:17px;'
            'font-weight:500;margin-bottom:8px}span{color:#5F5E5A}'
            '@media(prefers-color-scheme:dark){body{background:#1C211E;color:#E8E6DF}'
            'span{color:#B4B2A9}}'
            '</style><div><b>token-trace 已停止</b>'
            '<span>本页面可以关闭；需要时从应用菜单或终端重新启动。</span></div>'
            '</html>').encode("utf-8"))
        threading.Thread(target=self.server.shutdown, daemon=True).start()
