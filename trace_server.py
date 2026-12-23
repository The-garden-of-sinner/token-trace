#!/usr/bin/env python3
# trace_server.py —— token-trace 的完整模式服务端
#
# 目标：内容 100% 完整，但浏览器每次只渲染一屏。
# 做法：把「展开」变成一次后端请求 —— 翻页、看某次调用、看某个块的全文，
#       全部由服务端查数据、算缓存边界、渲染 HTML，返回几 KB 的一页。
#       零 JavaScript：核心路径全是 <a href>，在禁用脚本的托管预览里也能用。
#
# 启动： python3 trace_server.py [--port 8765] [--host 127.0.0.1]
# 数据： 只读 ~/.workbuddy/projects/**/*.jsonl 与 workbuddy.db，不写任何源文件。
#
# 依赖：Python 3.8+，仅标准库；复用 gen_trace.py 的解析逻辑。

import argparse
import bisect
import calendar
import datetime
import getpass
import gzip
import hashlib
import heapq
import hmac
import html
import http.client
import json
import math
import os
import re
import socket
import sys
import threading
import time
import traceback
from collections import Counter, OrderedDict, deque
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit

# 主脚本 import gen_trace 时 Python 默认会写 __pycache__/*.pyc。
# 读取和渲染不写盘，在 import 之前就关掉字节码落盘（代价仅几毫秒重编译）。
sys.dont_write_bytecode = True
# spawn 出来的子进程不继承 -B，但会继承环境变量；不设这一条，预热用进程池时
# 会在项目目录里冒出 __pycache__（自检「运行期零写盘」实测抓到过）。
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core.desktop import SOURCE_HEADER, source_digest
from core import bloom as bloom_mod
from core import index_cache as _IC
from core import memory as mem

# Linux 桌面用启动时的源码快照识别旧进程。Windows 单文件版的模块在内存中。
SOURCE_DIGEST = source_digest() if os.name == "posix" and os.path.isfile(__file__) else ""
import gen_trace as G  # noqa: E402  复用 build / scan_all / brief / cmd_html
import pricing  # noqa: E402  按刊例价估算成本，只用于排序与横向对比
from core.privacy import (PasswordRequired, PasswordUnavailable, PrivacyRules, configure_password,
                          file_stamp, privacy_path, require_password, settings_lock)

# 每屏渲染上限 —— 调大只会让单页变重，不会让内容变多
PAGE_TURNS = 20        # 会话页每页轮数
PAGE_CALLS = 40        # 调用列表每页条数
PAGE_BLOCKS = 40       # 单次调用的上下文块列表每页条数
PAGE_SESSIONS = 32     # 首页每页会话数：约 0.6 KB/会话，32 条约 20 KB；
                       # 多平台接入后单页基数变大，40 条会贴到 96 KB 硬闸
PART_CHARS = 12000     # 全文每片字数（约 30 KB HTML）
SEARCH_MAX = 80        # 跨会话搜索默认上限（单页渲染 50 条，页体轻量且覆盖 20 个会话）
SEARCH_PAGE = 50       # 每页命中数：守住单页体积与首帧渲染耗时
SEARCH_PER_SESSION = 4  # 单会话默认最多收这么多条：避免一个大会话吃满配额
                        # （实测一个 zcode 会话曾独占 28/80）；80/4 至少覆盖 20 个会话
SEARCH_LIMIT_PRESETS = (20, 50, 80, 150, 300, 500)
SEARCH_PER_PRESETS = (1, 2, 4, 8, 15, 0)  # 0 = 不限单会话条数
FIND_MAX_BLOCKS = 40   # 块检索结果每页块数（与 PAGE_BLOCKS 同量级）
FIND_MAX_HITS = 500    # 单块最多记录多少处命中位置
FIND_MAX_PARTS = 60    # 单块导航最多列多少个命中分片
FIND_CACHE_MAX = 8     # 缓存几个检索词的全库扫描结果，翻页不重扫全库原文
SEARCH_CACHE_MAX = 8   # 全文搜索结果缓存条数（只缓存跨会话检索）
FIND_CACHE_TTL = 60    # 与会话索引同 TTL；源文件新增会话后结果不会一直陈旧
HL_MAX = 200           # 单片最多高亮多少处（守住单页体积）
CACHE_SESSIONS = 0     # 0 = 自适应：按会话数与设备内存定容，避免 cap < 会话数 导致缓存永久失效
CACHE_MIN = 32         # 自适应下限
CACHE_MAX = 0          # 0 = 不设会话数硬顶；容量由内存预算决定（见 SESSION_MB）
CACHE_FALLBACK_MAX = 256  # 内存探测不可用时的保守上限（单会话约 1.5 MB，256 个约 380 MB）
SESSION_MB = 1.8       # 单个已解析会话的保守占用（实测 1.53 MB，留 15% 余量）
CACHE_MEM_SHARE = 0.5  # 可用内存里最多拿多少给会话缓存；另一半留给解析峰值与其它程序
CACHE_KEEP_FREE_MB = 512  # 先给系统留出的余量，不计入缓存预算
TRIM_OFF = bool(os.environ.get("TRACE_NO_TRIM"))  # 关掉堆裁剪（仅计时/对照用，不改变结果）
# 冷启动两段式：先发轻索引（首页），后台补全量。LIGHT_OFF 关掉这个快路径
# （退回「一次扫完全量再出首页」，调对比基线时用）。
LIGHT_OFF = bool(os.environ.get("TRACE_NO_LIGHT_INDEX"))
DEEP_WAIT_SEC = 300.0     # /stats 这类页面等全量索引的上限；超时就降级现算
API_MAX_LIMIT = 500    # /api/ 单次返回条数上限
# /api/sessions 与 /api/s/<sid> 共用：索引里挂的 digest / rows_b / rows_c / uses
# 都是进程内对象（BlockRows/CallRows），json_bytes 的 default=str 会把它们序列化成
# "<gen_trace.BlockRows object at 0x...>"，既污染 JSON 契约又泄露内存地址。
_PUBLIC_SESSION_SKIP = frozenset(("path", "digest", "rows_b", "rows_c", "uses",
                                    "file", "bloom", "bloom_scope"))
# /api/sessions 的公开字段白名单：与上面跳过集合互斥，供 fields 投影做 400 校验。
_PUBLIC_SESSION_FIELDS = ("id", "ws", "src", "title", "model", "models", "agent",
                          "is_sub", "root", "first_ts", "agent_calls", "agent_reqs",
                          "mtime", "source_bytes", "days", "day_models", "turns",
                          "calls", "credit", "pin", "pout", "hit", "miss", "rate",
                          "skipped", "meta_ok", "cost")
MAX_CHARS = 10_000_000  # 块/输出全文的字符 offset 上限，与 limit 同一量级
# 同机 WorkBuddy 用量监视（workbuddy-token-monitor --web）的地址。
# 不去猜它装在哪，只在 /api/ping 有应答时给一个跳转入口，避免页面上出现死链。
MONITOR_URL = (os.environ.get("TRACE_MONITOR_URL") or "http://127.0.0.1:8791/").strip()
MONITOR_TTL = 15       # 探测结果缓存秒数：成功失败都缓存，翻页不会每页连一次

# 平台注册表：切换栏 / 全库画像 / 会话行 chip 的名称与配色全从这里取。
# 新增平台时这里加一行，另在 sources/ 加适配器、在 bridge 注册即可。
# (key, 全称, 窄屏短名, 分类色)。全称用于图例、说明与宽屏切换栏；短名只在
# 窄屏顶替全称，避免 6 个长标签把标题栏挤成两行（hover 的 title 始终给全称）。
PLATFORMS = (
    ("workbuddy", "WorkBuddy", "WB", "var(--p0)"),
    ("zcode", "ZCode", "ZCode", "var(--p1)"),
    ("codex", "Codex", "Codex", "var(--p2)"),
    ("dsh", "DeepSeek Harness", "DSH", "var(--p3)"),
    ("antigravity", "Antigravity", "AG", "var(--p4)"),
)
PLAT_NAME = dict((k, full) for k, full, _s, _c in PLATFORMS)
PLAT_SHORT = dict((k, short) for k, _f, short, _c in PLATFORMS)
PLAT_COLOR = dict((k, c) for k, _f, _s, c in PLATFORMS)
# 平台徽章与切换栏共用的轻量 SVG 标识（参考各平台官方 logo 轮廓，单色跟随
# currentColor，零外链图片）。完整 path 仅在页面内通过 <symbol> 精灵输出一次，
# 每行徽章只引用 <use href="#tt-p-...">，把 Codex 等多贝塞尔路径重复开销降到 1/N。
PLAT_DEFS_SVG = (
    '<svg class="plat-defs" width="0" height="0" aria-hidden="true" '
    'style="position:absolute;width:0;height:0;overflow:hidden"><defs>'
    # WorkBuddy（腾讯）：官方歪头猫耳机器人头盔剪影 + 双斜胶囊眼（单色跟随 currentColor）
    '<symbol id="tt-p-workbuddy" viewBox="0 0 346 330" fill="currentColor">'
    '<path fill-rule="evenodd" clip-rule="evenodd" d="'
    'M204.15 6.89352C206.896 4.43111 207.061 4.33611 209.074 4.21524C212.336 3.97692 215.324 5.54248 220.41 10.1729'
    'C232.291 20.9692 248.834 43.1654 259.119 62.1205L263.093 69.4768L268.707 72.2672'
    'C274.126 75.0055 283.015 80.6198 286.728 83.6308C288.407 85.0191 288.642 85.0483 290.388 84.3692'
    'C298.267 81.3008 309.553 85.3675 319.508 94.9178C328.47 103.507 337.052 118.181 340.34 130.429'
    'C340.82 132.4 341.458 136.638 341.69 139.794C342.44 150.876 338.886 159.726 332.042 163.733'
    'C330.644 164.54 330.551 164.759 330.59 168.245C330.905 184.841 326.432 201.406 317.445 217.561'
    'C307.301 235.7 289.238 254.464 264.791 272.142C251.663 281.695 220.604 299.792 206.561 306.145'
    'C172.92 321.29 145.952 327.1 122.527 324.23C108.554 322.537 92.7397 317.083 83.3819 310.752'
    'C80.9182 309.049 80.5286 308.944 78.6462 309.483C68.6285 312.36 55.5086 306.447 44.3628 294.075'
    'C39.9174 289.129 32.743 276.986 30.417 270.488C25.0365 255.281 26.1061 241.558 33.273 233.363'
    'C35.1245 231.252 35.1835 231.163 34.7791 227.614C34.1112 221.804 33.808 213.206 34.1131 207.656'
    'L34.3541 202.472L26.5713 188.706C14.5194 167.262 6.8648 149.255 3.91152 135.497'
    'C2.35249 127.954 2.44923 124.607 4.36401 122.131C5.52945 120.635 9.35191 119.087 13.9599 118.236'
    'C25.5602 116.199 50.8596 118.043 79.0059 123.012L81.9295 123.517L88.3537 117.834'
    'C99.0194 108.386 106.105 103.089 119.168 94.9439C132.783 86.4254 148.148 79.4181 165.452 73.8693'
    'L171.004 72.09L174.054 64.0775C184.981 35.233 196.172 13.9675 204.15 6.89352Z'
    'M112.625 154.702C100.275 161.832 94.0999 165.397 89.5627 169.393C71.1894 185.572 64.3228 211.198 72.145 234.396'
    'C74.0767 240.125 77.642 246.3 84.7719 258.65C91.9018 270.999 95.4667 277.173 99.4619 281.711'
    'C115.641 300.084 141.267 306.95 164.466 299.128C170.194 297.197 176.369 293.631 188.719 286.501'
    'L259.76 245.486C272.109 238.356 278.284 234.791 282.821 230.796C301.194 214.617 308.061 188.99 300.239 165.792'
    'C298.307 160.063 294.742 153.889 287.612 141.54C280.482 129.19 276.917 123.015 272.922 118.478'
    'C256.743 100.104 231.116 93.2378 207.918 101.06C202.19 102.992 196.015 106.557 183.666 113.687'
    'L112.625 154.702Z"/>'
    '<rect x="119.473" y="204.341" width="28.0633" height="58.2852" rx="14.0316" transform="rotate(-30 119.473 204.341)"/>'
    '<rect x="195.186" y="160.627" width="28.0633" height="58.2852" rx="14.0316" transform="rotate(-30 195.186 160.627)"/>'
    '</symbol>'
    # ZCode（Z.ai / 智谱）：粗斜体几何 Z + 左上/右下断开横杠
    '<symbol id="tt-p-zcode" viewBox="0 0 16 16" fill="currentColor">'
    '<path d="M2.1 2.8h5.8L6.5 4.9H2.1zm11.8 10.4H8.1l1.4-2.1h4.4zM11.1 2.8h2.8L4.9 13.2H2.1z"/>'
    '</symbol>'
    # Codex（OpenAI Codex）：官方圆润花瓣轮廓内嵌 >_ 终端提示符
    '<symbol id="tt-p-codex" viewBox="0 0 24 24" fill="currentColor">'
    '<path d="M9.064 3.344a4.578 4.578 0 012.285-.312c1 .115 1.891.54 2.673 1.275'
    '.01.01.024.017.037.021a.09.09 0 00.043 0 4.55 4.55 0 013.046.275l.047.022'
    '.116.057a4.581 4.581 0 012.188 2.399c.209.51.313 1.041.315 1.595a4.24 4.24 0 01-.134 1.223'
    '.123.123 0 00.03.115c.594.607.988 1.33 1.183 2.17.289 1.425-.007 2.71-.887 3.854'
    'l-.136.166a4.548 4.548 0 01-2.201 1.388.123.123 0 00-.081.076c-.191.551-.383 1.023-.74 1.494'
    '-.9 1.187-2.222 1.846-3.711 1.838-1.187-.006-2.239-.44-3.157-1.302a.107.107 0 00-.105-.024'
    'c-.388.125-.78.143-1.204.138a4.441 4.441 0 01-1.945-.466 4.544 4.544 0 01-1.61-1.335'
    'c-.152-.202-.303-.392-.414-.617a5.81 5.81 0 01-.37-.961 4.582 4.582 0 01-.014-2.298'
    '.124.124 0 00.006-.056.085.085 0 00-.027-.048 4.467 4.467 0 01-1.034-1.651'
    ' 3.896 3.896 0 01-.251-1.192 5.189 5.189 0 01.141-1.6c.337-1.112.982-1.985 1.933-2.618'
    '.212-.141.413-.251.601-.33.215-.089.43-.164.646-.227a.098.098 0 00.065-.066'
    ' 4.51 4.51 0 01.829-1.615 4.535 4.535 0 011.837-1.388zm3.482 10.565a.637.637 0 000 1.272'
    'h3.636a.637.637 0 100-1.272h-3.636zM8.462 9.23a.637.637 0 00-1.106.631l1.272 2.224'
    '-1.266 2.136a.636.636 0 101.095.649l1.454-2.455a.636.636 0 00.005-.64L8.462 9.23z"/>'
    '</symbol>'
    # DeepSeek Harness：官方 DeepSeek 鲸鱼剪影（thesvg.org 24×24 标准路径）
    '<symbol id="tt-p-dsh" viewBox="0 0 24 24" fill="currentColor">'
    '<path d="M23.748 4.482c-.254-.124-.364.113-.512.234-.051.039-.094.09-.137.136'
    '-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548'
    '-.352-.156-.708-.311-.955-.65-.172-.241-.219-.51-.305-.774-.055-.16-.11-.323-.293-.35'
    '-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393'
    '.137.094.172.187.129.323-.082.28-.18.553-.266.833-.055.179-.137.218-.328.14'
    'a5.5 5.5 0 0 1-1.737-1.179c-.857-.828-1.631-1.743-2.597-2.46a12 12 0 0 0-.689-.47'
    'c-.985-.957.13-1.743.387-1.836.27-.098.094-.433-.778-.428-.872.003-1.67.295-2.687.685'
    'a3 3 0 0 1-.465.136 9.6 9.6 0 0 0-2.883-.101c-1.885.21-3.39 1.1-4.497 2.622'
    'C.082 8.776-.231 10.854.152 13.02c.403 2.284 1.568 4.175 3.36 5.653'
    ' 1.857 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.132-.284 4.994-1.86'
    '.47.234.962.328 1.78.398.629.058 1.235-.031 1.705-.129.735-.155.684-.836.418-.961'
    '-2.155-1.004-1.682-.595-2.112-.926 1.095-1.295 2.768-3.598 3.284-6.733'
    '.05-.346.115-.834.108-1.114-.004-.171.035-.238.23-.257a4.2 4.2 0 0 0 1.545-.475'
    'c1.397-.763 1.96-2.016 2.093-3.517.02-.23-.004-.467-.247-.588"/>'
    '</symbol>'
    # Antigravity（Google Antigravity）：无横杠、双脚外撇的漂浮拱形 A
    '<symbol id="tt-p-antigravity" viewBox="0 0 16 16" fill="currentColor">'
    '<path d="M2.6 13.1c2.1-1.3 2.7-10.2 5.4-10.2s3.3 8.9 5.4 10.2'
    'c.6.4-.2 1.2-1.2.5-1.5-1-2.2-4.6-4.2-4.6s-2.7 3.6-4.2 4.6c-1 .7-1.8-.1-1.2-.5z"/>'
    '</symbol>'
    '</defs></svg>'
)
PLAT_ICON = {
    k: '<svg class="plat-ic" aria-hidden="true"><use href="#tt-p-%s"/></svg>' % k
    for k, _f, _s, _c in PLATFORMS
}

TYPES = {"user": "用户输入", "injected": "系统提示", "tool_result": "工具返回",
         "tool_call": "工具参数", "assistant": "助手回复"}
ORDER = ["tool_result", "injected", "user", "tool_call", "assistant"]
# 分类色引用 CSS 令牌：同一组颜色同时用于行内 style、SVG 与图例，
# 切换深浅色时无需重算任何一行 HTML。短名 --p0..--p4 按 ORDER 顺序对应
# tool_result / injected / user / tool_call / assistant，与趋势渐变共用。
PALETTE = {"tool_result": "var(--p0)", "injected": "var(--p1)",
           "user": "var(--p2)", "tool_call": "var(--p3)",
           "assistant": "var(--p4)"}
# 块类型标签的配色类，与 PALETTE 一一对应；所有列出块类型的地方共用，
# 避免 /rank 是灰的、调用详情是彩的、搜索结果又是另一种写法。
BK_CLS = {"tool_result": "bk0", "injected": "bk1", "user": "bk2",
          "tool_call": "bk3", "assistant": "bk4"}
SID_RE = re.compile(r"^[0-9A-Za-z_-]+$")
TOKEN = ""          # --token / TRACE_TOKEN；非空时所有请求都要鉴权
LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}

# ---- 版本与更新检查 ----------------------------------------------------------
# 版本号只有一个来源：scripts/VERSION（构建时随产物走）。单文件 bat 把版本
# 写在批处理头部，运行时用 TRACE_VERSION 传进来；deb 带一份 VERSION 文件。
# 都没有就回落到 "dev"：开发快照不参与新旧比较，免得本地改一版就永远
# 「比线上新」、或者反过来每次开页都提示更新。
def _read_version():
    env = (os.environ.get("TRACE_VERSION") or "").strip()
    if env:
        return env.lstrip("vV")
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "VERSION"),
              os.path.join(here, "scripts", "VERSION")):
        try:
            with open(p, encoding="utf-8") as f:
                v = f.read().strip().lstrip("vV")
        except OSError:
            continue
        if v:
            return v
    return "dev"


APP_VERSION = _read_version()


def _read_skill_bytes():
    """读取随发行包 / 源码 / 单文件 .bat 内嵌的 Agent 技能文件 SKILL.md。"""
    bundled = getattr(sys, "_tt_bundle_files", None)
    if isinstance(bundled, dict):
        raw = bundled.get("skills/token-trace/SKILL.md")
        if raw:
            return raw.encode("utf-8") if isinstance(raw, str) else raw
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "skills", "token-trace", "SKILL.md")
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None
REPO_SLUG = "The-garden-of-sinner/token-trace"
RELEASES_URL = "https://github.com/%s/releases" % REPO_SLUG
ISSUES_URL = "https://github.com/%s/issues" % REPO_SLUG
# 页脚署名：知乎「晋之谶」+ GitHub 账号主页，都是纯导航链接，不加载任何资源
ZHIHU_URL = "https://www.zhihu.com/people/ke-duo-li-nuo-ta-se-ni-ou-li-si"
GITHUB_URL = "https://github.com/The-garden-of-sinner"

# 更新检查的全部状态就这一份内存缓存：不落盘、不碰任何会话数据、不参与
# 渲染路径（页面只读它，永不等待它）。state: off / checking / ok / error。
# auto 是页眉开关的运行时状态：新安装默认关闭（零写盘，不记住上次选择），
# 用户在本次进程里手动开启才查；--no-update-check 则是永久强制禁用。
UPDATE_OFF = bool(os.environ.get("TRACE_NO_UPDATE_CHECK"))
UPDATE = {"state": "off", "latest": "", "url": "", "at": 0.0, "error": "",
          "auto": False, "via": ""}
UPDATE_LOCK = threading.Lock()

# 性能优化开关（默认开启）：启用同源静态 CSS 强缓存（/static/*.css，immutable）
# 与跨页样式表复用；关闭后退回全量内联 <style>，便于保存单文件静态 HTML。
PERF_OPT = not bool(os.environ.get("TRACE_NO_PERF_OPT"))


def _env_no_gzip():
    raw = (os.environ.get("TRACE_NO_GZIP") or "").strip().lower()
    if not raw:
        return None
    if raw in ("0", "false", "off", "no"):
        return False
    return True


# 静态 CSS 预压缩 gzip 开关（默认开启）：全部模块压缩后约 20 KB 内存，传输缩小约 4.3×。
# 可在 /perf 页切换并跨重启记忆；关闭后按需停用且不再生成预压缩缓冲。
GZIP_STATIC = (_env_no_gzip() is not True)

# 空闲退出：只记成功请求的时间，后台预热线程不参与。默认 10 小时无访问就
# 主动停服，避免服务长期挂在后台占内存；--idle-timeout 0 可完全关闭。
IDLE_LOCK = threading.Lock()
IDLE_AT = [time.time()]
IDLE_SECONDS = 10 * 3600


def touch_activity():
    with IDLE_LOCK:
        IDLE_AT[0] = time.time()


def idle_seconds():
    with IDLE_LOCK:
        return time.time() - IDLE_AT[0]


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


def _ver_key(text):
    """版本号折成 ((主版本四元组), 正式版权重)——字符串比会把 1.4.10 判成小于 1.4.9。

    预发布后缀（-exp / -rc1）不参与数字比较，改用独立权重位：同数字的正式版
    严格大于预发布版。旧实现按 [.+-] 切，"2.0.0-exp" 得 4 元组而 "2.0.0" 得
    3 元组，Python 里 (2,0,0) > (2,0,0,0) 为 False，预发布用户查不到同名正式版。
    """
    s = (text or "").strip().lstrip("vV")
    if not s or s.lower() == "dev":
        return None
    main, sep, pre = s.partition("-")
    if not sep:
        main, _, pre = s.partition("+")
    nums = [int(x) for x in re.findall(r"\d+", main.split("+", 1)[0])[:4]]
    while len(nums) < 4:
        nums.append(0)
    return (tuple(nums), 0 if pre else 1)


def update_newer():
    """当前版本是否落后于查到的最新 release。dev / 未查到 / 已关闭都返回 False。"""
    cur, latest = _ver_key(APP_VERSION), _ver_key(UPDATE.get("latest"))
    return bool(cur and latest and latest > cur)


# 可选 L2：只下载 + 校验，不执行安装。目录与镜像都可由环境变量覆盖：
#   TRACE_DOWNLOAD_DIR  下载保存位置（默认 ~/Downloads/token-trace-updates）
#   TRACE_MIRROR        GitHub 加速前缀，如 https://ghfast.top
DOWNLOAD_DIR = (os.environ.get("TRACE_DOWNLOAD_DIR")
                or os.path.join(os.path.expanduser("~"), "Downloads",
                                "token-trace-updates"))
MIRROR = (os.environ.get("TRACE_MIRROR") or "").strip()
DEFAULT_MIRRORS = ("https://ghfast.top", "https://gh-proxy.com")
DOWNLOAD_LIMIT = 16 * 1024 * 1024
_RELEASE_TAG_RE = re.compile(
    r"/releases/tag/(v?\d+(?:\.\d+){1,3}(?:-[0-9A-Za-z.]+)?)"
)


def _mirror_url(url, mirror=None):
    m = (MIRROR if mirror is None else mirror).strip()
    return (m.rstrip("/") + "/" + url) if m else url


def _mirror_candidates():
    """可用镜像列表：用户显式 TRACE_MIRROR 优先，其次内置公共镜像（去重）。"""
    out = []
    for m in ((MIRROR,) if MIRROR else ()) + DEFAULT_MIRRORS:
        u = (m or "").strip().rstrip("/")
        if u.startswith(("https://", "http://")) and u not in out:
            out.append(u)
    return out


def _open_url(req, timeout=5.0, direct=False):
    """发起 HTTP 请求；direct=True 时绕过系统代理，避免失效本地代理拖死直连/国内镜像。"""
    if direct:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _parse_release_tag(text):
    """从 releases.atom 或 releases/latest 页面/跳转 URL 中提取首个合法版本 tag。"""
    for m in _RELEASE_TAG_RE.finditer(text or ""):
        tag = m.group(1)
        if _ver_key(tag) is not None:
            return tag
    return ""


def _check_github_api(timeout, direct=False):
    url = "https://api.github.com/repos/%s/releases/latest" % REPO_SLUG
    req = urllib.request.Request(url, headers={
        "User-Agent": "token-trace/%s" % APP_VERSION,
        "Accept": "application/vnd.github+json",
    })
    with _open_url(req, timeout=timeout, direct=direct) as r:
        d = json.load(r)
    tag = (d.get("tag_name") or "").strip()
    page = (d.get("html_url") or "").strip()
    if not page.startswith("https://"):
        page = ""                 # 非 https 不吃：渲染成 <a href> 后可能带协议注入
    if not tag or _ver_key(tag) is None:
        raise ValueError("release 里没有合法 tag_name")
    return tag, page or ("https://github.com/%s/releases/tag/%s" % (REPO_SLUG, tag))


def _check_via_mirror(mirror, timeout, direct=True):
    """经 GitHub 镜像读取 releases.atom / releases/latest 提取最新版本号。

    只提取通过 _ver_key 校验的 tag，发布页链接固定拼回官方 github.com，不信任镜像任意跳转。
    """
    hdrs = {"User-Agent": "token-trace/%s" % APP_VERSION}
    last_err = None
    for suffix in ("releases.atom", "releases/latest"):
        raw_url = "https://github.com/%s/%s" % (REPO_SLUG, suffix)
        req = urllib.request.Request(_mirror_url(raw_url, mirror), headers=hdrs)
        try:
            with _open_url(req, timeout=timeout, direct=direct) as r:
                final_url = r.geturl() or ""
                tag = _parse_release_tag(final_url)
                if not tag:
                    body = r.read(65536).decode("utf-8", "replace")
                    tag = _parse_release_tag(body)
            if tag:
                page = "https://github.com/%s/releases/tag/%s" % (REPO_SLUG, tag)
                return tag, page
            last_err = ValueError("镜像未返回有效版本标签")
        except Exception as e:
            last_err = e
    raise last_err or ValueError("镜像检查失败")


def check_update(timeout=5.0, force=False):
    """查一次 GitHub 最新 release，结果只写内存。

    这是本项目**唯一**的主动外联：只在启动时跑一次，之后仅当用户手动点「检查更新」
    或开启自动更新时才查；`TRACE_NO_UPDATE_CHECK=1` 或 `--no-update-check` 可整个关掉。
    支持代理不通/直连受阻时自动绕过失效代理并回退到 GitHub 镜像（优先 TRACE_MIRROR），
    任何失败都静默（state=error），绝不让网络问题影响页面加载或启动速度。
    """
    if UPDATE_OFF or (not force and not UPDATE.get("auto", False)):
        return False
    with UPDATE_LOCK:
        UPDATE["state"] = "checking"
    budget = max(float(timeout), 6.0) if force else float(timeout)
    deadline = time.monotonic() + budget
    has_proxy = bool(urllib.request.getproxies())

    attempts = []
    if MIRROR:
        # 显式指定 TRACE_MIRROR 时优先走镜像（先绕开失效代理，再试默认代理），再兜底官方 API
        for m in _mirror_candidates():
            host = urlsplit(m).netloc or m
            attempts.append((host, lambda t, _m=m: _check_via_mirror(_m, t, direct=True)))
            if has_proxy:
                attempts.append((host, lambda t, _m=m: _check_via_mirror(_m, t, direct=False)))
        attempts.append(("", lambda t: _check_github_api(t, direct=False)))
    else:
        attempts.append(("", lambda t: _check_github_api(t, direct=False)))
        if has_proxy:
            attempts.append(("", lambda t: _check_github_api(t, direct=True)))
        for m in _mirror_candidates():
            host = urlsplit(m).netloc or m
            attempts.append((host, lambda t, _m=m: _check_via_mirror(_m, t, direct=True)))
            if has_proxy:
                attempts.append((host, lambda t, _m=m: _check_via_mirror(_m, t, direct=False)))

    last_err = None
    for via, fn in attempts:
        rem = deadline - time.monotonic()
        if rem <= 0.25:
            break
        step_t = min(rem, 3.0 if not via else 2.5)
        try:
            tag, page = fn(step_t)
            with UPDATE_LOCK:
                UPDATE.update(state="ok", latest=tag.lstrip("vV"), at=time.time(),
                              url=page or RELEASES_URL, error="", via=via)
            return True
        except Exception as e:
            last_err = e
    with UPDATE_LOCK:
        UPDATE.update(state="error", at=time.time(), via="",
                      error="%s: %s" % (type(last_err).__name__ if last_err else "Error",
                                        str(last_err or "timeout")[:120]))
    return False


def _fetch(url, timeout=40, limit=DOWNLOAD_LIMIT, direct=False):
    req = urllib.request.Request(url, headers={
        "User-Agent": "token-trace/%s" % APP_VERSION})
    with _open_url(req, timeout=timeout, direct=direct) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件超过 %d MB 上限" % (limit // 1024 // 1024))
    return data


def _fetch_release_asset(raw_url, timeout=40):
    """下载发布资产：支持直连与镜像回退（含绕过失效代理），仍由调用方做 SHA256 校验。"""
    has_proxy = bool(urllib.request.getproxies())
    plan = []
    if MIRROR:
        for m in _mirror_candidates():
            plan.append((_mirror_url(raw_url, m), True))
            if has_proxy:
                plan.append((_mirror_url(raw_url, m), False))
        plan.append((raw_url, False))
    else:
        plan.append((raw_url, False))
        if has_proxy:
            plan.append((raw_url, True))
        for m in _mirror_candidates():
            plan.append((_mirror_url(raw_url, m), True))
    last_err = None
    for target, direct in plan:
        try:
            return _fetch(target, timeout=timeout, direct=direct)
        except Exception as e:
            last_err = e
    raise last_err or ValueError("下载失败")


def download_update(timeout=40):
    """下载当前最新版资产并校验 SHA256，只写下载目录，不执行安装。

    返回 (ok, text)：成功时 text 是保存路径，失败时是原因。不自动 dpkg /
    替换运行中的 bat——那需要 root 或覆盖正在运行的文件，等于开一条 RCE 路径。
    """
    if UPDATE_OFF:
        return False, "更新检查已被禁用"
    if not update_newer():
        return False, "当前已是最新版本，无需下载"
    ver = UPDATE["latest"]
    asset = ("TokenTrace.bat" if os.name == "nt"
             else "token-trace_%s_all.deb" % ver)
    base = "https://github.com/%s/releases/download/v%s/" % (REPO_SLUG, ver)
    try:
        sums = _fetch_release_asset(base + "SHA256SUMS", timeout).decode(
            "utf-8", "replace")
        blob = _fetch_release_asset(base + asset, timeout)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:140])
    want = ""
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset:
            want = parts[0].lower()
            break
    if not want:
        return False, "SHA256SUMS 里没有 %s" % asset
    got = hashlib.sha256(blob).hexdigest()
    if got != want:
        return False, ("SHA256 校验失败（期望 %s…，实际 %s…）"
                       % (want[:8], got[:8]))
    try:
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        path = os.path.join(DOWNLOAD_DIR, asset)
        with open(path, "wb") as fh:
            fh.write(blob)
    except OSError as e:
        return False, "写入下载目录失败：%s" % e
    return True, path


def _update_boot():
    """启动后台线程：查到新版本在控制台留一行，页面提示由 update_banner() 出。"""
    if not UPDATE.get("auto", False):
        return
    if check_update() and update_newer():
        print("发现新版本 v%s（当前 v%s）：%s"
              % (UPDATE["latest"], APP_VERSION, UPDATE["url"]))


def update_banner():
    """查到新版本时显示的一条窄提示；其余情况返回空串，不占任何高度。"""
    if not update_newer():
        return ""
    return ('<a class="upd" href="%s"><b>新版本 %s</b>'
            '<span>当前 v%s · 查看更新说明与安装包</span><i>→</i></a>'
            % (esc(UPDATE.get("url") or RELEASES_URL),
               esc(UPDATE["latest"]), esc(APP_VERSION)))


def update_result_modal():
    """检查结果浮窗：由 /check 查完 303 回原页的 #upd-result 触发，纯 CSS :target。

    四种状态都在服务端渲染进每页，碎片只负责显隐；不常驻「已是最新」横幅，
    免得每次打开页面都喊一遍。
    """
    dl = UPDATE.get("download") or {}
    if dl.get("at"):
        eyebrow = "更新下载"
        acts = '<a class="btn" href="#">知道了</a>'
        if dl.get("ok"):
            path = esc(dl.get("path") or "")
            title = "更新包已就绪"
            if os.name == "nt":
                msg = ("已下载到 <code>%s</code>。停止服务后用新文件替换旧的 "
                       "TokenTrace.bat 即可。" % path)
            else:
                msg = ("已下载并校验 <code>%s</code>。安装：<br>"
                       "<code>sudo dpkg -i %s</code>" % (path, path))
        else:
            title = "下载未完成"
            msg = ("%s<br>可直接打开 Release 手动下载；访问不了 GitHub 时，"
                   "可用 <code>TRACE_MIRROR=https://ghfast.top</code> 启动后重试。"
                   % esc(dl.get("info") or "网络或校验失败"))
            acts = ('<a class="btn" href="#">关闭</a>'
                    '<a class="btn" href="/download">重试下载</a>')
    elif UPDATE_OFF:
        eyebrow, title, msg = ("更新检查", "检查已禁用",
                               "服务通过 <code>--no-update-check</code> 启动，本机不做版本检查。")
        acts = '<a class="btn" href="#">知道了</a>'
    elif UPDATE.get("state") == "error":
        eyebrow = "更新检查"
        title = "检查未完成"
        msg = ("暂时无法连接 GitHub 与镜像站（%s）。也可通过 "
               "<code>TRACE_MIRROR=https://ghfast.top</code> 指定自定义镜像后重试。"
               % esc(UPDATE.get("error", "网络连接异常")))
        acts = ('<a class="btn" href="#">关闭</a>'
                '<a class="btn on" href="/check">重新检查</a>')
    elif update_newer():
        eyebrow = "更新检查"
        title = "有可用更新 v%s" % esc(UPDATE.get("latest"))
        via = ("（经镜像 %s 获取）" % esc(UPDATE.get("via")) if UPDATE.get("via") else "")
        msg = ("当前运行版本 v%s，前往发布页查看更新说明与安装包%s。"
               % (esc(APP_VERSION), via))
        acts = ('<a class="btn" href="#">知道了</a>'
                '<a class="btn" href="/download">下载到本地</a>'
                '<a class="btn on" href="%s" target="_blank" rel="noopener">'
                '打开 Release ↗</a>' % esc(UPDATE.get("url") or RELEASES_URL))
    else:
        eyebrow = "更新检查"
        title = "已是最新版本"
        via = ("（经镜像 %s 核对）" % esc(UPDATE.get("via")) if UPDATE.get("via") else "")
        msg = "当前运行版本 v%s，无需更新%s。" % (esc(APP_VERSION), via)
        acts = '<a class="btn" href="#">知道了</a>'
    return ('<div class="upd-result" id="upd-result">'
            '<a class="upd-scrim" href="#" aria-label="关闭检查结果"></a>'
            '<div class="upd-card" role="alertdialog" aria-label="更新检查结果">'
            '<div class="upd-eyebrow"><span class="upd-dot" aria-hidden="true"></span>'
            '%s</div>'
            '<h3 class="upd-title">%s</h3><p>%s</p>'
            '<div class="upd-acts">%s</div></div></div>'
            % (eyebrow, title, msg, acts))


def version_link():
    """页脚品牌签名：项目名做主字、版本做徽章，左分割线与说明文字隔离。"""
    return ('<span class="foot-brand"><b>token-trace</b>'
            '<i>v%s</i></span>' % esc(APP_VERSION))


def stop_control():
    """页脚「停止服务」：先弹确认层，确认后 POST /shutdown 真正退出进程。

    同源表单，零脚本；POST 处理器会校验 Host / Origin / Sec-Fetch-Site，
    挡住任意网页静默关停。放在页脚而不是页眉，降低误触。
    """
    return (
        '<span class="foot-stop"><a href="#stop-confirm" '
        'title="停止本机服务，释放内存">停止服务</a></span>'
        '<div class="upd-result" id="stop-confirm">'
        '<a class="upd-scrim" href="#" aria-label="取消停止服务"></a>'
        '<div class="upd-card" role="alertdialog" aria-label="停止服务确认">'
        '<div class="upd-eyebrow"><span class="upd-dot" aria-hidden="true"></span>'
        '本机服务</div>'
        '<h3 class="upd-title">停止 token-trace？</h3>'
        '<p>停止后本页面将无法访问，需要从应用菜单或终端重新启动。'
        '会话数据与缓存都在内存里，停止不会改动任何源文件。</p>'
        '<div class="upd-acts"><a class="btn" href="#">取消</a>'
        '<form method="post" action="/shutdown" style="display:inline">'
        '<button class="btn on" type="submit">停止服务</button></form>'
        '</div></div></div>')


# 离线导出链接保留的安全查询参数白名单，避免把未知或注入参数回显进页面。
_EXPORT_KEYS = (
    "src", "ws", "sort", "order", "view", "p", "p1", "what", "k",
    "from", "to", "q", "scope", "limit", "per", "tool", "g", "mode",
    "state", "part", "seg", "cx", "n", "model", "raw",
)


def _export_href():
    """构造「导出当前页离线 HTML」同源链接，保留当前页面路径与合法筛选条件。"""
    cur = CURRENT_URL.get()
    if not cur:
        return "/?standalone=1&download=1"
    sep = "&" if "?" in cur else "?"
    return cur + sep + "standalone=1&download=1"


def update_tools():
    """标题栏右侧的设置齿轮菜单：性能优化、更新管理、离线导出与反馈入口，纯 CSS 零脚本。

    - 收起态仅占一枚紧凑的「⚙ 设置」按钮，大幅释放页眉空间；发现新版本时在按钮角标
      点亮圆点提示。
    - 展开靠原生 <details class="cfg">，外部点击由 summary::before 固定透明遮罩承接，
      点空白处或再次点按钮均可收起；零脚本、全浏览器可用。
    - 开启自动检查确认层（#upd-confirm）与检查结果浮窗（#upd-result）放在 details 外层，
      z-index 高于设置面板，点击即盖在上方；取消链接指向 `#` 即收起。
    """
    has_new = update_newer()
    ic_zap = (
        '<svg class="cfg-ic" width="15" height="15" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>'
    )
    ic_auto = (
        '<svg class="cfg-ic" width="15" height="15" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>'
    )
    ic_chk = (
        '<svg class="cfg-ic" width="15" height="15" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="9"/><polyline points="16 12 12 8 8 12"/>'
        '<line x1="12" y1="16" x2="12" y2="8"/></svg>'
    )
    if UPDATE_OFF:
        auto_row = (
            '<span class="cfg-item sw sw-dis" role="switch" aria-checked="false" '
            'title="启动时已用 --no-update-check 禁用自动检查">'
            '%s<span class="cfg-meta"><span class="sw-t">自动检查更新</span>'
            '<span class="cfg-sub">已通过 --no-update-check 禁用</span></span>'
            '<span class="sw-tg" aria-hidden="true"><i></i></span></span>' % ic_auto)
    elif UPDATE.get("auto", False):
        auto_row = (
            '<a class="cfg-item sw on" role="switch" aria-checked="true" '
            'href="/update-toggle?on=0" title="点击关闭自动检查更新">'
            '%s<span class="cfg-meta"><span class="sw-t">自动检查更新</span>'
            '<span class="cfg-sub">启动时比对版本 · 不上传本地数据</span></span>'
            '<span class="sw-tg" aria-hidden="true"><i></i></span></a>' % ic_auto)
    else:
        auto_row = (
            '<a class="cfg-item sw" role="switch" aria-checked="false" '
            'href="#upd-confirm" title="点击开启自动检查更新">'
            '%s<span class="cfg-meta"><span class="sw-t">自动检查更新</span>'
            '<span class="cfg-sub">启动时比对版本 · 不上传本地数据</span></span>'
            '<span class="sw-tg" aria-hidden="true"><i></i></span></a>' % ic_auto)
    modal = (
        '<div class="upd-modal" id="upd-confirm">'
        '<a class="upd-scrim" href="#" aria-label="关闭确认框"></a>'
        '<div class="upd-card" role="alertdialog" '
        'aria-label="确认开启自动检查更新">'
        '<div class="upd-eyebrow"><span class="upd-dot" aria-hidden="true"></span>'
        '更新偏好</div>'
        '<h3 class="upd-title">开启自动检查更新？</h3>'
        '<p>开启时自动检查是否有新版本，可能消耗少量流量（每次约几KB），'
        '不会上传任何本地数据，是否确定开启？</p>'
        '<div class="upd-acts">'
        '<a class="btn" href="#">取消</a>'
        '<a class="btn on" href="/update-toggle?on=1">确定开启</a>'
        '</div></div></div>')

    ic_on = _IC.enabled()
    perf_next = "0" if PERF_OPT else "1"
    perf_row = (
        '<div class="cfg-item perf-ctl">%s'
        '<span class="cfg-meta">'
        '<span class="perf-main">'
        '<a class="sw-link" href="/perf-toggle?on=%s">性能优化</a>'
        '<span class="tip-wrap" tabindex="0" aria-label="性能优化说明">'
        '<span class="tip-ic" aria-hidden="true">i</span>'
        '<span class="tip-pop" id="perf-tip" role="tooltip">'
        '默认开启，使用同源静态 CSS 强缓存与 <code>content-visibility</code> 离屏延迟渲染技术以进一步优化性能开销，'
        '推荐低配电脑开启；如需保存静态 HTML，可直接使用下方「导出当前页离线 HTML」，或关闭此选项后刷新保存。'
        '如需配置可选的本机磁盘索引缓存，可点下方「更多性能选项」。'
        '</span></span></span>'
        '<span class="cfg-sub">静态 CSS 强缓存 · 离屏延迟渲染</span>'
        '</span>'
        '<a class="sw%s" role="switch" aria-checked="%s" aria-label="性能优化" '
        'href="/perf-toggle?on=%s" aria-describedby="perf-tip">'
        '<span class="sw-tg" aria-hidden="true"><i></i></span></a></div>'
        % (ic_zap,
           perf_next,
           " on" if PERF_OPT else "",
           "true" if PERF_OPT else "false",
           perf_next)
    )
    ic_sliders = (
        '<svg class="cfg-ic" width="15" height="15" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/>'
        '<line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/>'
        '<line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/>'
        '<line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/>'
        '<line x1="17" y1="16" x2="23" y2="16"/></svg>'
    )
    perf_tag = ('<span class="cfg-tag on"><i class="perf-dot" aria-hidden="true"></i>已启用</span>'
                if ic_on else '')
    perf_more = (
        '<a class="cfg-link perf-more%s" href="/perf" '
        'title="设置可选磁盘索引缓存路径、更新模式并查看收益与写盘代价">'
        '%s<span class="cfg-meta"><span class="cfg-name">更多性能选项</span>'
        '<span class="cfg-sub">可选 SQLite 磁盘缓存与更新策略</span></span>'
        '<span class="cfg-tail">%s<span class="cfg-ar" aria-hidden="true">›</span></span></a>'
        % (" on" if ic_on else "", ic_sliders, perf_tag)
    )

    if has_new:
        ver_btn = ('<a class="upd-ver upd-new" href="#upd-result" '
                   'title="发现新版本 v%s，点击查看更新详情与发布页">有可用更新 v%s</a>'
                   % (esc(UPDATE.get("latest")), esc(UPDATE.get("latest"))))
        ver_sub = "发现新版本 v%s，点击查看详情" % esc(UPDATE.get("latest"))
    else:
        ver_btn = ('<a class="upd-ver" href="/check" '
                   'title="主动比对版本：检查后在本页弹出结果浮窗">检查更新</a>')
        if UPDATE_OFF:
            ver_sub = "已禁用联网版本比对"
        elif UPDATE.get("state") == "error":
            ver_sub = "上次检查未完成，可点击重试"
        else:
            ver_sub = "主动比对 GitHub 最新发布"
    manual_row = (
        '<div class="cfg-item cfg-upd">%s'
        '<span class="cfg-meta"><span class="cfg-name">手动检查更新</span>'
        '<span class="cfg-sub">%s</span></span>%s</div>'
        % (ic_chk, ver_sub, ver_btn)
    )

    ic_dl = (
        '<svg class="cfg-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'
    )
    ic_rf = (
        '<svg class="cfg-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        # 弧段预采样为高密度折线（误差 <0.02px），避开 Chromium/Skia 悬停动画期将弧线退化成粗折线
        '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/>'
        '<path d="M3.51 9L4.08 7.73L4.83 6.55L5.76 5.51L6.84 4.63L8.04 3.92L9.33 3.40L10.69 3.10'
        'L12.09 3.00L13.47 3.12L14.83 3.46L16.11 4.00L17.30 4.73L18.36 5.64L23 10"/>'
        '<path d="M20.49 15L19.92 16.27L19.17 17.45L18.24 18.49L17.16 19.37L15.96 20.08L14.67 20.60L13.31 20.90'
        'L11.91 21.00L10.53 20.88L9.17 20.54L7.89 20.00L6.70 19.27L5.64 18.36L1 14"/></svg>'
    )
    ic_fb = (
        '<svg class="cfg-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>'
    )
    ic_rel = (
        '<svg class="cfg-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/>'
        '<line x1="7" y1="7" x2="7.01" y2="7"/></svg>'
    )
    ic_gear = (
        '<svg class="cfg-gear" width="16" height="16" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
        'a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09'
        'a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83'
        'l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09'
        'a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83'
        'l.06.06a1.65 1.65 0 0 0 1.82.33h.09a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09'
        'a1.65 1.65 0 0 0 1 1.51h.09a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83'
        'l-.06.06a1.65 1.65 0 0 0-.33 1.82v.09a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09'
        'a1.65 1.65 0 0 0-1.51 1z"/></svg>'
    )

    ic_skill = (
        '<svg class="cfg-ic" width="14" height="14" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M4 19.5C4 18.12 5.12 17 6.5 17H20"/>'
        '<path d="M6.5 2H20v20H6.5C5.12 22 4 20.88 4 19.5v-15C4 3.12 5.12 2 6.5 2z"/>'
        '<line x1="9" y1="8" x2="16" y2="8"/><line x1="9" y1="12" x2="14" y2="12"/></svg>'
    )
    tools_sec = (
        '<div class="cfg-sec">'
        '<div class="cfg-lab">帮助与工具</div>'
        '<a class="cfg-link cfg-row" href="%s" '
        'title="将当前页面打包为单文件离线 HTML 下载，不改动全局性能设置">'
        '%s<span class="cfg-name">导出当前页离线 HTML</span>'
        '<span class="cfg-tail">↓</span></a>'
        '<a class="cfg-link cfg-row" href="/skill" '
        'title="下载 Agent 接入技能 SKILL.md（离线可用，放入对应平台的 skills 目录即可）">'
        '%s<span class="cfg-name">导出 Agent 技能</span>'
        '<span class="cfg-tail">SKILL.md ↓</span></a>'
        '<a class="cfg-link cfg-row" href="/?refresh=1" '
        'title="重新扫描本机各平台会话目录并刷新索引">'
        '%s<span class="cfg-name">重新扫描本地会话</span>'
        '<span class="cfg-tail">↻</span></a>'
        '<a class="cfg-link cfg-row" href="%s" target="_blank" rel="noopener" '
        'title="前往 GitHub Issues 提交问题反馈或功能建议">'
        '%s<span class="cfg-name">使用反馈</span>'
        '<span class="cfg-tail">Issue ↗</span></a>'
        '<a class="cfg-link cfg-row" href="%s" target="_blank" rel="noopener" '
        'title="查看各版本更新日志与安装包">'
        '%s<span class="cfg-name">更新日志与发布页</span>'
        '<span class="cfg-tail">Release ↗</span></a>'
        '</div>'
        % (esc_attr(_export_href()), ic_dl, ic_skill, ic_rf,
           esc(ISSUES_URL), ic_fb,
           esc(RELEASES_URL), ic_rel)
    )

    cur = ('<span class="upd-cur" title="当前运行的版本">当前版本 '
           '<code>v%s</code></span>' % esc(APP_VERSION))
    ver_pill = ('<span class="hd-ver" title="当前运行版本 v%s">v%s</span>'
                % (esc(APP_VERSION), esc(APP_VERSION)))
    btn_dot = '<i class="cfg-dot" aria-hidden="true"></i>' if has_new else ''
    btn_title = ("设置 · 发现新版本 v%s（当前 v%s）" % (esc(UPDATE.get("latest")), esc(APP_VERSION))
                 if has_new else "设置 · 当前版本 v%s" % esc(APP_VERSION))
    btn_aria = "设置（有可用更新）" if has_new else "设置"

    menu = (
        '<details class="cfg">'
        '<summary class="cfg-btn%s" aria-label="%s" title="%s">'
        '%s<span class="cfg-btn-t">设置</span>%s</summary>'
        '<div class="cfg-pop" role="region" aria-label="设置菜单">'
        '<div class="cfg-hd"><span class="cfg-title">设置</span>%s</div>'
        '<div class="cfg-sec"><div class="cfg-lab">性能优化</div>%s%s</div>'
        '<div class="cfg-sec"><div class="cfg-lab">版本与更新</div>%s%s</div>'
        '%s'
        '<div class="cfg-ft">'
        '<a class="cfg-ft-a" href="/api">API 文档</a>'
        '<a class="cfg-ft-a cfg-danger" href="#stop-confirm" title="停止本机服务，释放内存">停止服务</a>'
        '</div></div></details>'
        % (" has-new" if has_new else "", btn_aria, btn_title,
           ic_gear, btn_dot, cur,
           perf_row, perf_more,
           auto_row, manual_row,
           tools_sec)
    )
    return '<div class="updbox">%s%s%s%s</div>' % (ver_pill, menu, modal, update_result_modal())


def esc(s):
    return html.escape("" if s is None else str(s), quote=True)


def esc_attr(s):
    """属性值转义：HTML 特殊字符之外再把括号转成实体。

    跳页表单要把原查询参数写进 hidden value；非法参数（如 kind=<script>alert(1)）
    经 esc 后仍会留下 alert(1) 字样，被「不回显注入串」的自检判失败。括号转实体
    后浏览器解析出的值不变，但源码里不再出现完整注入串。
    """
    return esc(s).replace("(", "&#40;").replace(")", "&#41;")


def type_chip(k):
    """块类型标签：五类各一色（BK_CLS），未知类型退回中性灰。"""
    return '<span class="chip t %s">%s</span>' % (
        BK_CLS.get(k, ""), esc(TYPES.get(k, k)))


def nfmt(n):
    return "{:,}".format(int(n or 0))


def fmt_ts(v, fmt="%Y-%m-%d %H:%M:%S", empty="时间未知"):
    """把 WorkBuddy 时间戳格式化成本地时间（毫秒 / 秒都接受）。

    jsonl 里的 timestamp 是毫秒。Windows CRT 的 localtime 对 1970 之前、
    3000 年之后的值会抛 OSError(Errno 22)，Linux 则静默给出 58375 年之类
    的荒谬结果；这里统一做量纲归一 + 范围校验，异常值退回 empty。
    """
    try:
        n = float(v)
        if not (0 < n < 1e14):
            return empty
        sec = n / 1000.0 if n > 1e11 else n
        if not (0 < sec < 32503680000):     # 1970-01-01 .. 3000-01-01
            return empty
        return time.strftime(fmt, time.localtime(sec))
    except (OSError, ValueError, OverflowError, TypeError):
        return empty


def is_ext_summary(s):
    """外部源会话：路径是 `<src>://…` 伪路径（codex / zcode / dsh / antigravity）。"""
    return "://" in (s.get("path") or "")


def warm_pick(sessions, cap, auto, include_ext=True):
    """挑预热目标：默认全部会话，并在自动容量下按预算收敛。

    外部源（Codex / ZCode / Antigravity）解析一次要读 sqlite 或解 zst，64 个会话
    共 69 MB 常驻、约 6.8 s——换来「打开外部会话快 40 ms」与「统计页首刷快 7 s」。
    默认保留这一步（统计/排行是常用入口）；想要低常驻时用 `TRACE_WARM_LOCAL=1`
    只预热 WorkBuddy 主源：本机实测预热 29.9 → 22.9 s、常驻 391 → 316 MB，代价是
    外部会话首开 +40 ms、统计页首刷 0.6 → 7.9 s。

    自动容量下还要按预算收敛：全量预热在低内存机器上会把 LRU 洗好几遍——刚
    解析的会话立刻被后来的挤掉，等于白烧 CPU 和磁盘，还顺手驱逐用户马上要
    打开的会话。
    """
    pool = list(sessions) if include_ext else [s for s in sessions if not is_ext_summary(s)]
    if auto:
        room = min(max(0, cap - 8), len(pool))
        if room < len(pool):
            return sorted(pool, key=lambda s: -(s.get("mtime") or 0))[:room]
    return pool


def cut(s, n):
    s = s or ""
    return s if len(s) <= n else s[:n] + "…"


def trim_heap():
    """把主动丢弃的大块缓存真正还给系统（仅 Linux 生效）。

    `self._cache.clear()` 只解除引用，glibc 不把 arena 交还 OS，RSS 会停在高水位：
    实测清空 357 个会话后仍占 404 MB，裁剪后回到 123 MB（33 ms）。只在低频路径
    调用（显式刷新、缩容、隐私变更），几十毫秒不值得省；缓存满时裁不出东西
    （无空闲 arena）。Windows / macOS 上 core.memory.trim() 直接返回 False，
    不加载任何东西。
    """
    if TRIM_OFF:
        return False
    try:
        return mem.trim()
    except Exception:
        return False


# ---------------------------------------------------------------- 数据层

PUBLIC_VIEW = ContextVar("public_view", default=None)
INLINE_CSS = ContextVar("inline_css", default=False)
CURRENT_URL = ContextVar("current_url", default="")


class Store(object):
    """会话索引 + 按需解析 + LRU 缓存。

    索引常驻；单个会话全文只在第一次访问时解析（最大会话 0.7 s）。

    容量默认**自适应**：cap 取 max(CACHE_MIN, 会话数 + 8)，上限 CACHE_MAX。
    这一点是必要的——全库统计 / 搜索这类路径要逐个遍历所有会话，若 cap 小于
    会话数，LRU 会在每轮把开头刚解析的会话淘汰掉，下一轮又全部重解析，
    缓存等于完全失效（33 个会话 / cap 32 时 /stats 实测 ~5 s，cap 33 时 ~40 ms）。
    会话数超过 CACHE_MAX 时退回 LRU，代价是 /stats 每次重新解析超出部分，
    可用 --cache 显式指定一个更大或更小的值。
    """

    def __init__(self, cap=CACHE_SESSIONS, settings_path=None, cache_mb=0):
        self.auto = not cap or cap <= 0
        self.cap = CACHE_MIN if self.auto else cap
        self.cache_mb = float(cache_mb or 0)
        self.plan = {}              # 最近一次容量规划的诊断信息，/api/health 直接读
        self.lock = threading.RLock()
        self._scan_lock = threading.Lock()  # 串行化 scan_all，避免持 self.lock 扫描阻塞读路径
        self._index = None
        self._by_id = {}
        self._index_at = 0.0
        self._public_index = None
        self._public_base = None
        self._public_rules = None
        self._public_by_id = {}
        self._cache = OrderedDict()
        # sid -> 全库统计摘要（约 1 KB/会话）。与 _cache 分开存：/stats 只要摘要，
        # 不必为了聚合把每个会话的 ctx 全文塞进 LRU（那是 400 MB 的来源）。
        self._digests = {}
        self._loading = {}          # sid -> Event，防止并发首访重复解析
        # 冷启动两段式：先用「轻索引」把首页顶出去（只解首页需要的行类型），
        # 全量扫描（digest / rows、/stats /rank /tools 依赖）转后台线程。
        # _deep 表示 _index 已经是全量索引；_deep_ev 供其他页面等待。
        self._deep = False
        self._deep_ev = threading.Event()
        self._deep_ev.set()
        self._deep_thread = None
        self._refresh_thread = None
        self._gen = 0               # 索引代际：防止过期后台全量覆盖较新的显式刷新
        self.settings_path = settings_path
        self._privacy_stamp = None
        self.privacy = PrivacyRules()
        self.current_privacy()

    def current_privacy(self, soft=False):
        """每次请求检查规则版本，让使用同一配置的多个服务及时看到彼此的修改。

        soft=True：拿不到锁就先用现有规则返回，不阻塞。首页在预热线程持锁建
        索引（9~10 s）时要先发骨架，不能因为一道隐私检查就把首字节拖到索引
        完成之后。真正的规则变更下一次请求就会生效，读旧一瞬不影响正确性
        ——隐私过滤始终用返回的规则对象，而不是“稍后再补”。
        """
        if soft and not self.lock.acquire(blocking=False):
            return self.privacy
        try:
            if not soft:
                self.lock.acquire()
            if self.settings_path is not None:
                stamp = file_stamp(self.settings_path)
                if stamp != self._privacy_stamp:
                    if stamp is None:
                        raise ValueError("原有隐私设置文件已缺失，请恢复配置。")
                    self._use_privacy(PrivacyRules.load(self.settings_path), stamp)
            return self.privacy
        finally:
            self.lock.release()

    def _use_privacy(self, rules, stamp):
        self.privacy = rules
        self._privacy_stamp = stamp
        dropped = False
        for sid in list(self._cache):
            if rules.enabled(self._cache[sid]["s"]):
                del self._cache[sid]
                dropped = True
        for sid in list(self._digests):
            s = self._by_id.get(sid)
            if s is not None and rules.enabled(s):
                del self._digests[sid]
        if dropped:
            # 刚把隐私会话的全文抖掉，顺手把空闲堆还回去。
            trim_heap()
        if _IC.enabled() and self._by_id:
            hidden = [sid for sid, s in self._by_id.items() if rules.enabled(s)]
            if hidden:
                _IC.drop_sids(hidden)

    def is_cached(self, sid):
        """只查内存里有没有现成的派生对象，绝不触发解析。

        流式响应靠它决定「先发骨架」还是「直接给整页」：命中缓存的会话本来就是
        毫秒级，套一层分块只会白多一次 flush。这里不复核文件指纹——真过期了
        get() 自己会重解析，最坏结果是多发一次骨架。
        """
        with self.lock:
            return sid in self._cache

    def put_derived(self, sid, d):
        """把子进程派生好的会话放进缓存（预热用，主线程只剩这一步）。

        与 get() 走同一道门：索引里没有这个会话、或被隐私规则屏蔽就丢弃，避免
        预热线程和刷新线程抢同一个 sid 时把旧结果写回缓存。d["s"] 换成当前索引
        里的对象，免得缓存里多持一份旧 dict。
        """
        with self.lock:
            s = self._by_id.get(sid)
            if s is None or self.privacy.enabled(s):
                return False
            d["s"] = s
            self._cache[sid] = d
            while len(self._cache) > self.cap:
                self._cache.popitem(last=False)
            return True

    def digest(self, sid):
        """读摘要，不触发解析；索引里没有或已过期就返回 None。

        过期判据与 get() 一致（mtime / 调用数），源文件追加了新行后不会拿旧摘要
        糊弄 /stats。
        """
        with self.lock:
            dig = self._digests.get(sid)
            s = self._by_id.get(sid)
            if dig is None or s is None:
                return None
            if (dig["_mtime"] != s.get("mtime")
                    or dig["_calls"] != s.get("raw_calls", s.get("calls"))):
                self._digests.pop(sid, None)
                return None
            return dig

    def put_digest(self, d):
        """把派生结果压成摘要存下（预热与 /stats 兜底共用）。

        与 put_derived 同一道门：索引里没有、或被隐私规则屏蔽就丢弃。
        """
        dig = self._digest(d)
        dig["_mtime"] = d.get("_mtime")
        dig["_calls"] = d.get("_calls")
        with self.lock:
            s = self._by_id.get(d["s"]["id"])
            if s is None or self.privacy.enabled(s):
                return None
            self._digests[s["id"]] = dig
            return dig

    def put_digest_raw(self, sid, dig):
        """直接写入已经算好的摘要（预热 worker 在子进程算完，主进程只剩这一步）。"""
        with self.lock:
            s = self._by_id.get(sid)
            if s is None or self.privacy.enabled(s):
                return False
            self._digests[sid] = dig
            return True

    def digest_of(self, sid):
        """确保有摘要：没有就现算，但**不进 LRU**。

        /stats 在预热还没跑到时会走这里。若顺手 put 进 _cache，全库聚合又会把
        每个会话的 ctx 顶进内存（正是 400 MB 的来源），所以这条路径只留摘要。
        """
        dig = self.digest(sid)
        if dig is not None:
            return dig
        s = self.by_id(sid)
        with self.lock:
            index = self._index
        ctx, calls, meta, turns = G.build(s["path"], full=True)
        d = self._derive(s, ctx, calls, meta, turns)
        d["_mtime"] = s.get("mtime")
        d["_calls"] = s.get("raw_calls", s.get("calls"))
        with self.lock:
            changed = index is not self._index
        if changed:
            return self._digest(d)     # 索引换了就别存，下一轮重算
        return self.put_digest(d) or self._digest(d)

    def _replan_cap(self, force=False):
        """按会话数与设备可用内存重算 LRU 容量。

        预算只决定「能留几个」，真值上限仍是「会话数 + 8」——留超过这个数
        没有任何收益。内存探测不可用时退回 CACHE_FALLBACK_MAX，保持旧行为。

        收缩要滞回：可用内存本来就上下浮动，一次小幅回落就裁缓存，等于把
        刚解析好的会话扔掉、下一轮全库遍历重新解析（这正是慢的根源）。
        只有降到现有容量的 75% 以下才真正缩容；增长立即生效。
        """
        want = max(CACHE_MIN, len(self._index) + 8)
        budget = mem.cache_budget_mb(share=CACHE_MEM_SHARE, keep_free_mb=CACHE_KEEP_FREE_MB,
                                     cap_mb=self.cache_mb)
        if budget is None:
            cap = min(want, CACHE_FALLBACK_MAX)
        else:
            cap = max(CACHE_MIN, min(want, int(budget / SESSION_MB)))
        if not force and cap < self.cap and cap > self.cap * 0.75:
            return                      # 小幅回落不动，避免缓存洗牌
        self.cap = cap
        # 缩容后立刻淘汰，不等下一次 get 才发现超容
        dropped = False
        while len(self._cache) > self.cap:
            self._cache.popitem(last=False)
            dropped = True
        if dropped:
            trim_heap()
        self.plan = {"cap": self.cap, "want": want, "budget_mb": budget,
                     "total_mb": mem.total_mb(), "avail_mb": mem.live_available_mb()}

    def is_index_ready(self):
        """索引已经建好（无需冷扫）时返回 True。

        首页用它决定要不要走流式：已就绪就整页同步返回（17 ms），否则先发骨架。

        **不能拿 self.lock**：冷启动时预热线程正持锁建索引（9~10 s），这个探针
        是首页在发响应之前调的，一拿锁就等同阻塞等待，骨架永远发不出去
        （实测就是这么把流式变成 6.15 s 的）。这里只读两个属性引用，
        CPython 下赋值是原子的，读到旧值最多影响一次决策，不影响正确性。
        """
        idx = self._index
        return idx is not None and time.time() - self._index_at <= 60

    def is_deep_ready(self):
        """全量索引（含 digest / rows）已经就绪且未过 TTL 时返回 True（无锁快探针）。"""
        idx = self._index
        return idx is not None and self._deep and time.time() - self._index_at <= 60

    def _public_view_locked(self, all_sessions=False):
        """在已持 self.lock 的前提下返回当前视图对应的 (index, by_id)。"""
        scope = PUBLIC_VIEW.get()
        if not all_sessions and scope is not None:
            rules = scope["rules"]
            if self._public_base is not self._index or self._public_rules is not rules:
                hidden = {s["id"] for s in self._index if rules.enabled(s)}
                self._public_index = self._index.without(hidden) if hidden else self._index
                self._public_by_id = {s["id"]: s for s in self._public_index}
                self._public_base, self._public_rules = self._index, rules
            return self._public_index, self._public_by_id
        return self._index, self._by_id

    def sessions_snapshot(self, *, all_sessions=False):
        """非阻塞读取当前已加载的索引快照；冷启动尚未就绪时返回 None（不触发同步扫描）。"""
        with self.lock:
            if self._index is None:
                return None
            if self.auto and not self.plan:
                self._replan_cap()
            idx, _ = self._public_view_locked(all_sessions=all_sessions)
            return idx

    def health_snapshot(self):
        """非阻塞原子读取 /api/health 所需的索引与缓存计数，避免冷启动或换代期竞态。"""
        with self.lock:
            if self._index is None:
                return None, False, 0, 0, self.cap, dict(self.plan)
            if self.auto and not self.plan:
                self._replan_cap()
            sessions, _ = self._public_view_locked(all_sessions=False)
            cached = sum(1 for s in sessions if s["id"] in self._cache)
            digested = sum(1 for s in sessions if s.get("digest") or s["id"] in self._digests)
            return sessions, bool(self._deep), cached, digested, self.cap, dict(self.plan)

    def sessions(self, refresh=False, *, all_sessions=False, light_ok=False, stale_ok=False):
        if not refresh and not light_ok and not self._deep:
            # 只有轻索引：等后台全量补完（/stats、/rank、/tools 需要明细）。
            # 立即唤醒 deep 线程（避免直接访问 /stats 时干等 5s FIRST_HOME 超时）。
            # **必须在锁外等**：全量在另一条线程里结束时还要拿这把锁才能 swap，
            # 持锁等就是自己锁死自己（by_id / get 等已持有 self.lock 的路径一律走 light_ok=True）。
            FIRST_HOME.set()
            self._deep_ev.wait(timeout=DEEP_WAIT_SEC)
        need_scan = False
        need_light = False
        need_bg_refresh = False
        with self.lock:
            expired = self._index is not None and time.time() - self._index_at > 60
            if refresh or self._index is None:
                need_scan = True
                need_light = (self._index is None and not refresh and light_ok
                              and not LIGHT_OFF and not _IC.has_warm_data())
            elif expired:
                if stale_ok:
                    need_bg_refresh = True
                else:
                    need_scan = True
        if need_bg_refresh:
            self._start_bg_refresh()
        if need_scan:
            # 在 self.lock 之外串行执行 scan_all：避免 60s 刷新或首次建库期间
            # 长时间占住 self.lock 导致 is_cached / digest / current_privacy 全线阻塞。
            with self._scan_lock:
                with self.lock:
                    still_need = refresh or self._index is None or time.time() - self._index_at > 60
                    need_light = (self._index is None and not refresh and light_ok
                                  and not LIGHT_OFF and not _IC.has_warm_data())
                if still_need:
                    if need_light:
                        # 冷启动快路径：轻索引先把首页顶出去，全量转后台线程补明细。
                        index = G.scan_all(light=True)
                        with self.lock:
                            if self._index is None:
                                self._index = index
                                self._by_id = {s["id"]: s for s in index}
                                self._index_at = time.time()
                                self._deep = False
                                self._deep_ev.clear()
                                self._gen += 1
                                self._start_deep(self._gen)
                                if self.auto:
                                    self._replan_cap()
                    else:
                        index = G.scan_all(force=refresh)
                        with self.lock:
                            if index is not self._index:
                                self._index = index
                                self._by_id = {s["id"]: s for s in index}
                                for sid in self._cache.keys() - self._by_id.keys():
                                    del self._cache[sid]
                                for sid in self._digests.keys() - self._by_id.keys():
                                    del self._digests[sid]
                                self._public_base = None
                                # 旧索引对象已换代：把钉住它的衍生缓存一并丢掉，否则
                                # 90 MB 的 rows_b/rows_c 会被 60 s TTL 缓存拖住不回收。
                                _drop_derived_caches()
                            self._index_at = time.time()
                            self._deep = True
                            self._gen += 1
                            self._deep_ev.set()
                            if refresh:
                                # 显式刷新同时丢弃会话全文缓存：宽表 / 调用明细走 STORE.get()
                                # 首次解析的快照，源 jsonl 追加新行后不会自动更新。
                                self._cache.clear()
                            if self.auto:
                                self._replan_cap()
                            if _IC.enabled() and (self.privacy.workspaces or self.privacy.sessions):
                                _priv_sids = [sid for sid, s in self._by_id.items()
                                              if self.privacy.enabled(s)]
                                if _priv_sids:
                                    _IC.drop_sids(_priv_sids)
                        if refresh:
                            trim_heap()
        if not refresh and not light_ok and not self._deep:
            # 竞态兜底：若前面在等 _scan_lock 期间另一线程刚装入轻索引（_deep=False），
            # 此时 still_need=False；必须在锁外等 deep-index 补完再返回，避免把轻索引
            # 漏给 /api/stats、/api/analytics/calls、/api/tools 引发全库同步重解析。
            FIRST_HOME.set()
            self._deep_ev.wait(timeout=DEEP_WAIT_SEC)
        with self.lock:
            if self.auto and not self.plan and self._index is not None:
                self._replan_cap()
            idx, _ = self._public_view_locked(all_sessions=all_sessions)
            return idx

    def _start_deep(self, gen=None):
        """后台把轻索引升级成全量索引（补 digest / rows / 统计明细）。

        首页在轻索引上就是完整内容（卡片与图表字段逐项一致，本机实测 0 差异），
        全量扫描只是给 /stats、/rank、/tools 补明细。它不进请求线程，也不持 self.lock
        扫描，但通过 _scan_lock 与显式刷新串行化，避免并发改写 gen_trace 模块级缓存；
        完成后校验代际再 swap 并 trim。启动前若已有线程在跑，不重复启。
        """
        t = self._deep_thread
        if t is not None and t.is_alive():
            return
        expected_gen = self._gen if gen is None else gen

        def run():
            # 先等首屏发出去或有深页需求立即唤醒，不抢首页的核。
            FIRST_HOME.wait(timeout=5.0)
            idx = None
            swapped = False
            try:
                with self._scan_lock:
                    with self.lock:
                        if self._gen != expected_gen:
                            return
                    # force=False：light 阶段不写 _SCAN_FILES / _EXT_DEEP_CACHE，本地仍全量深扫，
                    # 但可复用 light 刚扫完的外部源摘要（bridge._CACHE），避免外部源被扫 3 遍。
                    idx = G.scan_all(force=False)
                    with self.lock:
                        # 若扫描期间已有显式刷新完成了全量更新，不再用旧快照覆盖
                        if self._gen == expected_gen:
                            self._index = idx
                            self._by_id = {s["id"]: s for s in idx}
                            for sid in self._cache.keys() - self._by_id.keys():
                                del self._cache[sid]
                            for sid in self._digests.keys() - self._by_id.keys():
                                del self._digests[sid]
                            self._index_at = time.time()
                            self._deep = True
                            self._public_base = None      # 强制重算公开索引
                            _drop_derived_caches()        # 释放钉住旧轻索引的概览/API 缓存
                            swapped = True
            except Exception:
                # 全量失败不能把其他页面卡在 _deep_ev 上：置位后它们用轻索引
                # 继续跑（缺 digest 的会话按旧路现算，只是慢）。
                traceback.print_exc()
                with self.lock:
                    if self._gen == expected_gen:
                        self._deep = True
            finally:
                with self.lock:
                    if self._gen == expected_gen or self._deep:
                        self._deep_ev.set()
            if swapped:
                trim_heap()
                if os.environ.get("TRACE_VERBOSE"):
                    sys.stderr.write("  全量索引就绪：%d 个会话，RSS %.1f MB\n"
                                     % (len(idx), mem.rss_mb()))

        self._deep_thread = threading.Thread(target=run, name="deep-index", daemon=True)
        self._deep_thread.start()

    def wait_deep(self, timeout=DEEP_WAIT_SEC):
        """等全量索引就绪（预热线程用：避免在全量扫完前又重扫一遍）。"""
        return self._deep_ev.wait(timeout)

    def _start_bg_refresh(self):
        """60s TTL 过期后的后台增量刷新（stale-while-revalidate）。

        首页切平台 / 翻页 / 排序绝不在请求线程里同步重扫磁盘或弹整屏重载骨架：
        当前内存索引立刻返回，此线程在锁外串行跑增量 scan_all 并原子换代；
        若已有后台刷新或冷启动 deep 线程在跑，直接复用不重复启动。
        """
        with self.lock:
            t = self._refresh_thread
            dt = self._deep_thread
            if (t is not None and t.is_alive()) or (dt is not None and dt.is_alive()):
                return
            expected_gen = self._gen

            def run():
                try:
                    with self._scan_lock:
                        with self.lock:
                            if (self._gen != expected_gen or self._index is None
                                    or time.time() - self._index_at <= 60):
                                return
                        idx = G.scan_all(force=False)
                        with self.lock:
                            if self._gen != expected_gen:
                                return
                            if idx is not self._index:
                                self._index = idx
                                self._by_id = {s["id"]: s for s in idx}
                                for sid in self._cache.keys() - self._by_id.keys():
                                    del self._cache[sid]
                                for sid in self._digests.keys() - self._by_id.keys():
                                    del self._digests[sid]
                                self._public_base = None
                                _drop_derived_caches()
                            self._index_at = time.time()
                            self._deep = True
                            self._gen += 1
                            self._deep_ev.set()
                            if self.auto:
                                self._replan_cap()
                            if _IC.enabled() and (self.privacy.workspaces or self.privacy.sessions):
                                _priv_sids = [sid for sid, s in self._by_id.items()
                                              if self.privacy.enabled(s)]
                                if _priv_sids:
                                    _IC.drop_sids(_priv_sids)
                except Exception:
                    traceback.print_exc()

            self._refresh_thread = threading.Thread(
                target=run, name="index-refresh", daemon=True)
            self._refresh_thread.start()

    def set_privacy(self, target, key, enabled, password=""):
        if target not in ("session", "workspace") or type(enabled) is not bool:
            raise ValueError("invalid privacy rule")
        if self.settings_path is None:
            raise ValueError("缺少隐私设置路径")
        # 密码校验期间不占用索引锁；改密和规则写入使用同一文件锁。
        with settings_lock(self.settings_path):
            if not enabled:
                require_password(self.settings_path, password)
            self._update_rule(target, key, enabled)

    def _update_rule(self, target, key, enabled):
        # 锁外确保索引已就绪，保持全局锁序 _scan_lock -> self.lock，绝不在持 self.lock 时扫描。
        ss_all = self.sessions(light_ok=True)
        with self.lock:
            self.current_privacy()
            workspaces = set(self.privacy.workspaces)
            sessions = dict(self.privacy.sessions)
            if target == "session":
                summary = self._by_id.get(key)
                if summary is None:
                    raise KeyError(key)
                if enabled == (summary["ws"] in workspaces):
                    sessions.pop(key, None)
                else:
                    sessions[key] = enabled
            else:
                if not any(s["ws"] == key for s in ss_all):
                    raise KeyError(key)
                if enabled:
                    workspaces.add(key)
                else:
                    workspaces.discard(key)
            if workspaces == self.privacy.workspaces and sessions == self.privacy.sessions:
                return
            rules = PrivacyRules(workspaces, sessions)
            rules.save(self.settings_path)
            self._use_privacy(rules, file_stamp(self.settings_path))

    def peek_by_id(self, sid, *, all_sessions=False):
        """无锁快查当前内存索引中的会话元数据，绝不触发重扫。"""
        if not SID_RE.fullmatch(sid or ""):
            return None
        if all_sessions or PUBLIC_VIEW.get() is None:
            return self._by_id.get(sid)
        idx = self._public_by_id
        if idx:
            return idx.get(sid)
        return self._by_id.get(sid)

    def by_id(self, sid, *, all_sessions=False):
        if not SID_RE.fullmatch(sid or ""):
            raise KeyError("bad session id")
        # 锁外确保索引就绪（仅需轻索引），保持 _scan_lock -> self.lock 严格锁序。
        self.sessions(all_sessions=all_sessions, light_ok=True)
        with self.lock:
            _, by_id_map = self._public_view_locked(all_sessions=all_sessions)
            return by_id_map[sid]

    def get(self, sid):
        s = self.by_id(sid)
        with self.lock:
            index = self._index
            if sid in self._cache:
                d = self._cache[sid]
                if (d["s"]["path"] != s["path"] or d.get("_mtime") != s.get("mtime")
                        or d.get("_calls") != s.get("raw_calls", s.get("calls"))):
                    self._cache.pop(sid, None)
                else:
                    self._cache.move_to_end(sid)
                    if d["s"] is not s:
                        return dict(d, s=s)
                    return d
            ev = self._loading.get(sid)
            owner = ev is None
            if owner:
                ev = threading.Event()
                self._loading[sid] = ev
        if not owner:
            ev.wait()
            return self.get(sid)      # 缓存已被淘汰或解析失败，重新走一遍
        try:
            t0 = time.time()
            ctx, calls, meta, turns = G.build(s["path"], full=True)
            d = self._derive(s, ctx, calls, meta, turns)
            d["_mtime"] = s.get("mtime")
            d["_calls"] = s.get("raw_calls", s.get("calls"))
            d["parse_ms"] = int((time.time() - t0) * 1000)
            with self.lock:
                if index is self._index and not self.privacy.enabled(s):
                    self._cache[sid] = d
                    while len(self._cache) > self.cap:
                        self._cache.popitem(last=False)
            return d
        finally:
            with self.lock:
                self._loading.pop(sid, None)
            ev.set()

    @staticmethod
    def _derive(s, ctx, calls, meta, turns):
        # 前缀和：pref[i] = 前 i 块的累计字数，O(1) 求任意区间的可见字数
        pref = [0]
        for b in ctx:
            pref.append(pref[-1] + b["n"])
        ctxns = [c["ctxN"] for c in calls]
        vfs = [c.get("vf", 0) for c in calls]   # 单调不减，供 block_users 求可见上界

        by_turn = {}
        for i, c in enumerate(calls):
            by_turn.setdefault(c.get("turn", 0), []).append(i)

        # 缓存冷启动：上一次 >80% 命中、这一次 <50%。
        # 压缩点的命中率骤降是「历史被替换」，不是缓存失效，单独归到 compactions。
        cold = []
        prev = None
        prev_vf = None
        for i, c in enumerate(calls):
            if not c["pin"]:
                continue
            r = c["hit"] / c["pin"]
            is_compact = prev_vf is not None and c["vf"] != prev_vf
            if prev is not None and prev > 0.8 and r < 0.5 and not is_compact:
                cold.append(i)
            prev = r
            prev_vf = c["vf"]

        # 可见区间 [vf, ctxN) 的字数；chars 仍是「归档原文总量」（全部块，全文可查），
        # visible_peak/last 才是「某次请求真正带上的量」。
        vis = [pref[c["ctxN"]] - pref[c.get("vf", 0)] for c in calls]
        retired = pref[vfs[-1]] if vfs else 0
        compacts = meta.get("_compactions", [])

        billed = [c for c in calls if c["pin"]]
        tin = sum(c["pin"] for c in billed)
        thit = sum(c["hit"] for c in billed)
        tcredit = sum(c.get("credit") or 0 for c in calls)
        sz = Counter()
        for b in ctx:
            sz[b["k"]] += b["n"]

        return {
            "s": s, "ctx": ctx, "calls": calls, "meta": meta, "turns": turns,
            "pref": pref, "ctxns": ctxns, "vfs": vfs, "by_turn": by_turn,
            "cold": cold, "compacts": compacts, "billed": billed,
            "title": meta.get("aiTitle") or s.get("title") or s["id"][:8],
            "stats": {
                "turns": len(turns), "calls": len(billed), "blocks": len(ctx),
                "chars": pref[-1], "pin": tin, "hit": thit,
                "miss": tin - thit, "pout": sum(c["pout"] for c in calls),
                "credit": tcredit, "rate": (thit / tin) if tin else 0,
                "model": (billed[0]["model"] if billed else "?"),
                "compose": {k: sz[k] for k in ORDER},
                "cold": len(cold), "compactions": len(compacts),
                "visible_peak": max(vis, default=0),
                "visible_last": vis[-1] if vis else 0,
                "retired_chars": retired,
                "skipped_lines": meta.get("_skipped_lines", 0),
            },
        }

    @staticmethod
    def _digest(d):
        """会话摘要：直接转发 gen_trace.session_summary（唯一实现）。

        实现放在 gen_trace 是因为索引扫描要自己算它：scan_file 在子进程里解析完
        就地压成摘要，不必把 ctx 传回主进程。这里保留同名入口，服务端各处
        （/stats、预热、API）调用点不变。
        """
        return G.session_summary(d["ctx"], d["calls"], d["meta"], d["turns"],
                                 d["s"]["id"], d["s"].get("ws") or "")




def rss_mb():
    """进程常驻内存（MB）；平台差异统一由 core.memory 兜住（探测失败返回 None）。"""
    return mem.rss_mb()


STORE = Store()
CALC_LOCK = threading.RLock()    # stats / rank / tools / analytics 纯内存聚合锁
SEARCH_LOCK = threading.RLock()  # search / find 磁盘扫描与并行检索独立锁，不阻塞统计/排行页
START_TS = time.time()


def call_state(d, seq, i):
    """第 seq 次调用里第 i 个块的状态 —— O(1)，不展开整个上下文。

    压缩后可见区间是 [vf, ctxN)：区间外的块返回 None（不是 hit/miss）。
    缓存边界按「可见区间内的相对字数」定位，再换回绝对下标。
    """
    c = d["calls"][seq]
    n = min(c["ctxN"], len(d["ctx"]))
    lo = min(c.get("vf", 0), n)
    if i < lo or i >= n:
        return None
    if not c["pin"]:
        return "none"
    base = d["pref"][lo]
    cut_chars = (d["pref"][n] - base) * c["hit"] / c["pin"]
    st, acc = d["pref"][i] - base, d["pref"][i + 1] - base
    if acc <= cut_chars:
        return "hit"
    if st >= cut_chars:
        return "miss"
    return "part"


def call_outline(d, seq):
    """单次调用的上下文概要（不取正文）。n 是可见块数，lo/hi 是绝对块号区间。"""
    c = d["calls"][seq]
    n = min(c["ctxN"], len(d["ctx"]))
    lo = min(c.get("vf", 0), n)
    total = d["pref"][n] - d["pref"][lo]
    base = {"n": n - lo, "lo": lo, "hi": n, "compacted": bool(lo)}
    if not c["pin"]:
        return dict(base, chars=total, ratio=None, cut=None,
                    boundary=None, hit_blocks=0, miss_blocks=0)
    ratio = c["hit"] / c["pin"]
    cut_chars = total * ratio
    b = bisect.bisect_left(d["pref"], d["pref"][lo] + cut_chars, lo, n + 1)
    boundary = max(lo, min(n - 1, b - 1)) if n > lo else None
    hit_blocks = sum(1 for i in range(lo, n) if call_state(d, seq, i) == "hit")
    return dict(base, chars=total, ratio=ratio, cut=cut_chars,
                boundary=boundary, hit_blocks=hit_blocks,
                miss_blocks=(n - lo) - hit_blocks)


def block_users(d, idx):
    """哪些调用带上了第 idx 块。

    ctxN 单调不减 → 下界用 bisect_right(ctxns, idx)；
    vf 也单调不减，压缩后 vf > idx 的调用不再带这个块 → 上界用 bisect_right(vfs, idx)。
    """
    lo = bisect.bisect_right(d["ctxns"], idx)
    hi = bisect.bisect_right(d.get("vfs", [0] * len(d["calls"])), idx)
    return range(lo, max(lo, hi))


def block_use_counts(d):
    """一次线性扫描算出每个块被多少调用携带，等价于逐块 len(block_users(d, i))。

    调用 k 携带的可见块区间是 [vf_k, ctxN_k)；对区间做差分再求前缀和，
    复杂度 O(块数 + 调用数)，比逐块两次二分 O(B log C) 快一个量级
    （本机最大会话 3906 块：3.6 ms vs 43 ms）。全库块排名与统计页复用。
    """
    n = len(d["ctx"])
    diff = [0] * (n + 1)
    for c in d["calls"]:
        hi = min(c["ctxN"], n)
        lo = min(c.get("vf", 0), hi)
        if lo < hi:
            diff[lo] += 1
            diff[hi] -= 1
    out = [0] * n
    run = 0
    for i in range(n):
        run += diff[i]
        out[i] = run
    return out


_MODEL_MAP = {"key": None, "val": {}}


def session_model_map(sessions):
    m = {}
    for s in sessions:
        for name in (s.get("models") or {}):
            k = G.canon_model(name)
            if k:
                m[k] = name
        if s.get("model"):
            k = G.canon_model(s["model"])
            if k and k not in m:
                m[k] = s["model"]
    return m


def model_display_map():
    """全库统一的「归一键 -> 展示名」，让调用级 API 与会话索引口径一致。

    scan_all() 已按 providerData.model 分组、全库投票选出唯一展示名；但
    gen_trace 的逐调用记录里 model 仍是随客户端变化的原始写法（同一模型会
    出现三种大小写）。若 API 直接吐原始值，分析程序按 model 分组就会重新
    裂成多份。索引刷新会生成新的 list，故用 (id, len) 作缓存键自动失效。
    """
    scope = PUBLIC_VIEW.get()
    if scope is not None:
        if "models" not in scope:
            scope["models"] = session_model_map(STORE.sessions(light_ok=True))
        return scope["models"]
    ss = STORE.sessions(light_ok=True)
    key = (id(ss), len(ss))
    if _MODEL_MAP["key"] != key:
        _MODEL_MAP["key"] = key
        _MODEL_MAP["val"] = session_model_map(ss)
    return _MODEL_MAP["val"]


_DISP_CACHE = {"gen": None, "val": {}}


def display_model(name):
    """把逐调用的原始模型名换成全库统一展示名；查不到就原样返回。

    gen_trace 对没有 providerData 模型名的调用兜底成字面量 "?"，网页里显示
    无妨，但给分析程序会变成一个假类别；API 层统一收敛成空串（见 docs/API.md）。

    逐调用记录里原始写法只有十来种，但 /api/analytics/calls 一次要过一万多条，
    每条都跑一次 _MODEL_MAP 查表 + 正则归一（外加取一次 STORE 锁）实测吃掉
    四成耗时。这里按「原始名 → (索引代际, 展示名)」做记忆化：命中路径只有一次
    dict 读取，不碰 STORE 锁；代际（_MODEL_MAP 的 key）变了就自动不命中，
    不会拿旧映射套新数据。
    """
    if not name or name == "?":
        return ""
    scope = PUBLIC_VIEW.get()
    if scope is not None:
        cache = scope["display"]
        if name not in cache:
            cache[name] = model_display_map().get(G.canon_model(name), name)
        return cache[name]
    ent = _DISP_CACHE["val"].get(name)
    gen = _MODEL_MAP["key"]
    if ent is not None and ent[0] is gen:
        return ent[1]
    m = model_display_map()
    gen = _MODEL_MAP["key"]
    c = _DISP_CACHE["val"]
    out = m.get(G.canon_model(name), name)
    if len(c) < 4096:
        c[name] = (gen, out)
    return out


def tool_bucket(name):
    """工具名归一到主工具：并行调用记成 `Bash×2`，空值等同「最终回答」。

    不归一会把 Bash 拆成 Bash / Bash×2 / Bash×3 三行，归因表就散成十几行、
    最大来源被稀释；`最终回答` 与空串是同一件事（该轮没有下一次工具调用）。
    """
    t = (name or "").strip()
    if not t:
        return "最终回答"
    i = t.find("×")
    return t[:i] if i > 0 else t


def call_brief(c):
    """调用列表用的轻量字典，不含上下文与输出正文"""
    r = (c["hit"] / c["pin"]) if c["pin"] else None
    return {"seq": c["seq"], "ts": c["ts"], "model": display_model(c["model"]),
            "tool": c["tool"],
            "pin": c["pin"], "hit": c["hit"], "miss": c["pin"] - c["hit"],
            "pout": c["pout"], "credit": c.get("credit") or 0, "turn": c.get("turn", 0),
            "rate": r, "ctxN": c["ctxN"], "vf": c.get("vf", 0),
            "outputs": len(c["out"])}


# role=user 消息的来源分类，与 gen_trace.USER_KIND_LABEL 一致。
# WorkBuddy 把后台任务通知 / 压缩摘要 / 系统提醒也写成 user 消息，
# 所以「一轮」不等于「用户发的一条消息」。
TURN_KIND = OrderedDict([
    ("user", ("用户消息", "ku", "用户发起的对话消息")),
    ("task", ("后台任务", "kt", "后台异步任务状态回调")),
    ("compact", ("压缩摘要", "kc", "上下文压缩生成的历史摘要")),
    ("injected", ("系统提示", "ki", "系统提醒")),
    ("other", ("内部消息", "ko", "其他内部消息")),
])


def turn_chip(kind):
    label, cls, why = TURN_KIND.get(kind, TURN_KIND["other"])
    return '<span class="chip %s" title="%s">%s</span>' % (cls, esc(why), esc(label))


def turn_brief(d, t):
    cs = [d["calls"][i] for i in d["by_turn"].get(t["i"], [])]
    pin = sum(c["pin"] for c in cs)
    hit = sum(c["hit"] for c in cs)
    first = next((c for c in cs if c["pin"]), None)
    return {"i": t["i"], "q": t["q"],
            "disp": t.get("disp") or t["q"], "kind": t.get("kind") or "other",
            "calls": len(cs), "pin": pin, "hit": hit,
             "rate": (hit / pin) if pin else 0,
             "pout": sum(c["pout"] for c in cs),
             "credit": sum(c["credit"] for c in cs),
             "cost": sum(call_cost(c) for c in cs),
            "inj": t.get("inj") or 0,
            "cold": bool(first and (first["hit"] / first["pin"]) < 0.5)}


def _pick_src(src, base=None):
    """按平台筛会话；src 为空表示全部。base 可传入已取好的公开快照。"""
    ss = STORE.sessions() if base is None else base
    if not src:
        return ss
    return [s for s in ss if (s.get("src") or "workbuddy") == src]


def _drop_derived_caches():
    """索引换代时丢掉所有会钉住旧 SessionIndex 的衍生缓存。

    这些缓存的 value 里都持有 base / ss 引用（用来防 id() 复用误命中），
    不清就会把上一代索引（含 rows_b/rows_c，实测可达 90 MB）一直钉在内存里，
    refresh 后的 trim_heap() 也就还不回给 OS。索引对象没换时不要调——那时清
    等于白白丢掉本可复用的衍生结果。

    **刻意不碰 SEARCH_CACHE / FIND_CACHE**：它们自带「索引对象身份 + 内容指纹」
    校验，换代后不命中就是失效，而命中时代表会话内容没变、结果仍然正确；
    清掉会让「重建索引但签名未变」的检索重扫全库（实测 6.66 s），
    把内存回收的收益换成了一次无谓的全量扫描。
    """
    for c in (_GS_CACHE, _RANK_CACHE, _RANK_SORTED, _RANK_FILT,
              TOOL_CACHE, _OVERVIEW_CACHE, _HEATMAP_CACHE,
              _SUBAGENT_REL_CACHE, _API_SESSIONS_CACHE, _API_STATS_CACHE,
              _AGG_CACHE):
        c.clear()


_GS_CACHE = OrderedDict()
_GS_CACHE_MAX = 24      # LRU 上限：过滤组合多时不至于无限膨胀或整表抖动


def global_stats(ss=None, tag="", base=None):
    """全库汇总。按「索引数据 + 平台 tag」缓存：数据没变就直接复用。

    一次全量要遍历上万次调用并逐次算价；/stats 与 /api/stats 是同一次计算的
    两个出口，不缓存等于每次打开都重算一遍。判据分两级：索引对象身份相同
    直接命中；对象被 60 秒 TTL 换掉但每个会话的指纹没变，也照样命中——
    否则「隔一分钟再打开」就要白算一遍全库（低内存机器上是 20 秒级）。

    base 由调用方传入已取好的公开快照，避免再调一次 STORE.sessions() 触发
    扫描；CALC_LOCK 只包 _GS_CACHE 的读写，求和计算在锁外完成。
    """
    base = STORE.sessions() if base is None else base
    ss = base if ss is None else ss
    with CALC_LOCK:
        hit = _GS_CACHE.get(tag)
        if hit is not None and hit[0] is base:
            _GS_CACHE.move_to_end(tag)
            return hit[2]
    fp = None
    if hit is not None:
        fp = _index_fingerprint(base)
        if hit[1] == fp:
            # 指纹一致 = 内容没变：复用结果，并把 value 改钉到当前索引对象，
            # 避免旧索引对象还被缓存引用着迟迟不释放。
            with CALC_LOCK:
                cur = _GS_CACHE.get(tag)
                if cur is not None and cur[1] == fp:
                    _GS_CACHE[tag] = (base, fp, cur[2])
                    _GS_CACHE.move_to_end(tag)
                    return cur[2]
    out = {"sessions": len(ss), "workspaces": len(set(s["ws"] for s in ss)),
           "calls": 0, "turns": 0, "blocks": 0, "chars": 0,
           "visible_peak_sum": 0, "compactions": 0,
           "pin": 0, "hit": 0, "pout": 0, "credit": 0, "compose": Counter(),
           "wb_miss": 0,
           "cost": 0.0, "unpriced": 0,
           "cost_fresh": 0.0, "cost_cache": 0.0, "cost_out": 0.0,
           "tools": {},
           "cold": [], "top_calls": [], "top_blocks": [], "costly_blocks": []}
    for s in ss:
        # 索引扫描时已经算好摘要（本地会话），外部源还没有 → 退回预热缓存或现算。
        dig = s.get("digest") or STORE.digest(s["id"])
        if dig is None:
            dig = STORE.digest_of(s["id"])
        for k in ("calls", "turns", "blocks", "chars", "pin", "hit", "pout", "credit"):
            out[k] += dig[k]
        # 积分只有 WorkBuddy 侧有（Codex/ZCode 没有这个字段），单价分母也必须
        # 只取「有积分的会话」的未命中量，否则混入外部平台会把 unit_miss 拉低。
        if dig["credit"]:
            out["wb_miss"] += dig["miss"]
        out["visible_peak_sum"] += dig["visible_peak"]
        out["compactions"] += dig["compactions"]
        out["compose"].update(dig["compose"])
        # 成本与工具归因都在摘要里算好了（排序键是刊例价估算，不是 credit
        # ——WorkBuddy 才有积分，按它排会让外部平台永远沉底）。
        out["cost"] += dig["cost"]
        out["unpriced"] += dig["unpriced"]
        out["cost_fresh"] += dig["cost_fresh"]
        out["cost_cache"] += dig["cost_cache"]
        out["cost_out"] += dig["cost_out"]
        for name, t in dig["tools"].items():
            tb = out["tools"].get(name)
            if tb is None:
                out["tools"][name] = dict(t)
                continue
            for f in ("calls", "pin", "hit", "pout", "fresh", "cost"):
                tb[f] += t[f]
        out["cold"].extend(dig["cold"])
        out["top_calls"].extend(dig["top_calls"])
        out["top_blocks"].extend(dig["top_blocks"])
        out["costly_blocks"].extend(dig["costly_blocks"])
    out["rate"] = (out["hit"] / out["pin"]) if out["pin"] else 0
    out["miss"] = out["pin"] - out["hit"]
    # 实测单价：积分 / 未命中输入（分母只含真正有积分的平台）
    billed_credit = out["credit"]
    out["unit_miss"] = (billed_credit / out["wb_miss"] * 10000) if out["wb_miss"] else 0
    out["unit_cost_miss"] = (out["cost"] / out["miss"] * 10000) if out["miss"] else 0
    out["cold"].sort(key=lambda x: -x["pin"])
    out["top_calls"].sort(key=lambda x: -(x["cost"] or 0))
    out["top_calls"] = out["top_calls"][:20]
    out["top_blocks"].sort(key=lambda x: -x["chars"])
    out["top_blocks"] = out["top_blocks"][:20]
    out["costly_blocks"].sort(key=lambda x: -x["cost"])
    out["costly_blocks"] = out["costly_blocks"][:20]
    out["compose"] = dict(out["compose"])
    if fp is None:
        fp = _index_fingerprint(base)
    with CALC_LOCK:
        cur = _GS_CACHE.get(tag)
        if cur is not None and cur[0] is base and cur[1] == fp:
            _GS_CACHE.move_to_end(tag)
            return cur[2]
        _GS_CACHE[tag] = (base, fp, out)
        _GS_CACHE.move_to_end(tag)
        while len(_GS_CACHE) > _GS_CACHE_MAX:
            _GS_CACHE.popitem(last=False)
    return out


def _lean_search():
    """全库检索是否走「解析后即弃」（跳过 STORE.get 的 est_tokens / _derive / LRU 写入）。

    默认开启（与 /find 保持一致）：跨会话检索只需扫描原文，不必把未缓存的
    几十个完整会话顶进 LRU 或为每个块算 est_tokens；已在 LRU 里的会话仍直接
    复用内存对象。`TRACE_SEARCH_HEAVY=1` 强制走 STORE.get。
    """
    if os.environ.get("TRACE_SEARCH_HEAVY"):
        return False
    if os.environ.get("TRACE_SEARCH_LEAN") == "0":
        return STORE.cap < len(STORE.sessions(light_ok=True))
    return True


def _search_session(ctx, calls, turns, sid, ws, q, rx, scope, limit, hits, cap=0):
    """把一个会话的命中追加到 hits；返回是否已达全局上限。

    单独抽出来是为了让主进程与并行 worker 用**同一份**扫描逻辑 —— 并行只改
    分片与合并顺序，不改任何一处命中判定，结果才能与串行逐字段一致。

    `cap>0` 时单个会话最多收 cap 条（收满返回 False，让调用方扫下一个会话）：
    检索按 mtime 降序走，若不限单会话条数，一个巨型会话会把前 100 条全部吃掉。
    """
    start = len(hits)
    if scope in ("all", "blocks"):
        for i, b in enumerate(ctx):
            pos, _cap = _hit_positions(b["t"], q, 1)
            if not pos:
                continue
            st = pos[0]
            lo, hi = max(0, st - 60), min(len(b["t"]), st + len(q) + 90)
            part = st // PART_CHARS
            hits.append({"kind": "block", "sid": sid, "ws": ws,
                         "idx": i, "label": b["l"], "btype": b["k"],
                         "chars": b["n"], "pos": st, "part": part,
                         "snippet": b["t"][lo:hi],
                         "href": "/s/%s/b/%d?%s" %
                                 (sid, i, urlencode({"part": part, "q": q}))})
            if len(hits) >= limit:
                return True
            if cap and len(hits) - start >= cap:
                return False
    if scope in ("all", "outputs"):
        for seq, c in enumerate(calls):
            for k, o in enumerate(c["out"]):
                pos, _cap = _hit_positions(o["text"], q, 1)
                if not pos:
                    continue
                st = pos[0]
                lo, hi = max(0, st - 60), min(len(o["text"]), st + len(q) + 90)
                part = st // PART_CHARS
                hits.append({"kind": "output", "sid": sid, "ws": ws,
                             "seq": c["seq"], "label": o["label"] + " · #%d" % c["seq"],
                             "chars": len(o["text"]), "pos": st, "part": part,
                             "snippet": o["text"][lo:hi],
                             "href": "/s/%s/o/%d?%s" %
                                     (sid, seq + 1, urlencode({"seg": k, "part": part, "q": q}))})
                if len(hits) >= limit:
                    return True
                if cap and len(hits) - start >= cap:
                    return False
    if scope in ("all", "turns"):
        for t in turns:
            if not _hit_positions(t["q"], q, 1)[0]:
                continue
            hits.append({"kind": "turn", "sid": sid, "ws": ws,
                         "idx": t["i"], "label": "轮 %d" % t["i"],
                         "chars": len(t["q"]), "pos": 0, "snippet": t["q"],
                         "href": "/s/%s/t/%d" % (sid, t["i"])})
            if len(hits) >= limit:
                return True
            if cap and len(hits) - start >= cap:
                return False
    return False


def _ext_warm_worker(job):
    """子进程：解析 + 派生 + 压摘要，返回 (path, sid, 摘要)。

    外部源（Codex / AGY / ZCode）的解析是纯 CPU 的 json / sqlite 作业，与主进程
    预热本地会话完全独立，放到进程池里就能重叠掉。**派生与摘要压缩也在这里做**：
    `Store._derive` / `Store._digest` 都是纯静态函数，主进程只剩「存摘要」一步。
    只回摘要而不是整个 d：后者带 ctx / calls，pickle 回来比重新解析还贵。
    失败返回 None，主进程会退回串行。
    """
    path, s = job
    try:
        ctx, calls, meta, turns = G.build(path, full=True)
        if os.environ.get("TRACE_WARM_FULL"):
            # 回退档：照旧把整个派生对象带回来，主进程塞进 LRU
            import trace_server as _T
            d = _T.Store._derive(s, ctx, calls, meta, turns)
            d["_mtime"] = s.get("mtime")
            d["_calls"] = s.get("raw_calls", s.get("calls"))
            return path, s.get("id"), d
        # 默认档：只用 gen_trace 的摘要函数。旧写法 `import trace_server as _T`
        # 在这里把整个服务模块（含 HTTP 类、所有页面模板）拖进子进程，
        # 6 个 worker 就是 6 份，实测多了 3 s 开销。
        dig = G.session_summary(ctx, calls, meta, turns,
                                s.get("id") or "", s.get("ws") or "")
        dig["_mtime"] = s.get("mtime")
        dig["_calls"] = s.get("raw_calls", s.get("calls"))
        return path, s.get("id"), dig
    except Exception:
        return path, None, None


SEARCH_PARALLEL_MIN = 32     # 少于这么多会话不值得起进程池
SEARCH_PARALLEL_CHUNK = 2    # 每个分片 2 个会话：命中满额时停机快，不会白跑一整批大会话
SEARCH_SERIAL_SWITCH_SEC = 1.0  # 串行扫这么久且命中稀疏时，切并行扫剩余

_MGR = {"mgr": None}
_MGR_LOCK = threading.Lock()


def _shared_event():
    """常驻的 Manager 进程 + 一个新 Event。

    spawn 出来的子进程不能直接 pickle `multiprocessing.Event`
    （"Synchronized objects should only be shared through inheritance"），
    代理对象可以；Manager 进程只起一次，后续 Event 复用同一进程。

    并发检索可能同时进这里：双重检查必须在锁内，否则会起两个 Manager 进程，
    其中一个再无人释放。
    """
    import multiprocessing
    with _MGR_LOCK:
        if _MGR["mgr"] is None:
            _MGR["mgr"] = multiprocessing.Manager()
        return _MGR["mgr"].Event()


def _search_parallel(targets, q, scope, limit, cap=0):
    """按会话分片并行解析，按原顺序合并。失败或环境不支持时返回 None 退回串行。"""
    if not G._can_spawn_pool():
        return None
    if len(targets) < SEARCH_PARALLEL_MIN or limit <= 0:
        return None
    try:
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor
        stop = _shared_event()
        jobs = []
        for i in range(0, len(targets), SEARCH_PARALLEL_CHUNK):
            part = targets[i:i + SEARCH_PARALLEL_CHUNK]
            jobs.append(([(s["id"], s["ws"], s.get("path") or "", s.get("file")) for s in part],
                         q, scope, limit, PART_CHARS, stop, cap))
        workers = min(8, len(jobs), G._cpu_workers())
        avail = mem.available_mb()
        if avail is not None and avail < 1500:
            workers = min(workers, 2)      # 内存紧张时少开几个，避免和缓存抢页
        if workers < 2 or multiprocessing.current_process().daemon:
            return None
        merged = []
        pool = ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))
        in_flight = deque()
        job_it = iter(jobs)
        max_flight = workers * 2
        try:
            for _ in range(max_flight):
                try:
                    in_flight.append(pool.submit(G._search_worker_lite, next(job_it)))
                except StopIteration:
                    break
            while in_flight:
                fut = in_flight.popleft()
                merged.extend(fut.result())
                if len(merged) >= limit:
                    break
                try:
                    in_flight.append(pool.submit(G._search_worker_lite, next(job_it)))
                except StopIteration:
                    pass
        finally:
            stop.set()                 # 让还在跑的分片尽快收手
            for fut in in_flight:
                fut.cancel()
            pool.shutdown(wait=True)
        return merged[:limit], len(merged) >= limit
    except (ImportError, OSError, RuntimeError):
        return None


PREFILTER_CHUNK = 4 << 20   # 大小写折叠时按块复制，峰值只多一块
PREFILTER_MIN = 8           # 目标会话少于这么多时，预筛的固定开销不划算


def _prefilter_needles(term):
    """term 在 jsonl 原始字节里的全部落盘形态，返回 (needles, fold)。

    WorkBuddy 的 jsonl 有两种形态：常规字符按 UTF-8 原样落盘；被内层
    JSON.stringify 序列化过的字符串会把非 ASCII 写成 \\uXXXX，嵌套一层字符串
    再多一个反斜杠。三种都要查，否则真命中的会话会被误跳过：

        计划              UTF-8 原文
        \\u8ba1\\u5212       转义一次
        \\\\u8ba1\\\\u5212     转义两次（内层再套一层字符串）

    两条硬约束，宁可放弃预筛也不能漏：
      - 大小写折叠只对 ASCII 成立（bytes.lower 只认 A-Z），含非 ASCII 且有
        大小写的词（西里尔、希腊）一定漏，直接不筛；
      - `<` `>` `&` `/` 会被某些序列化器额外转成 \\u003c 之类，形态组合太多，
        也一律不筛。
    fold=True 表示需要把 haystack 一起转小写（见 _file_may_contain）。
    返回 None 表示这个词不预筛（走原路径）。
    """
    if not term or any(ch in term for ch in "<>&/\\") or any(ord(ch) < 32 for ch in term):
        return None
    for ch in term:
        if ord(ch) > 127 and (ch.lower() != ch or ch.upper() != ch):
            return None
    forms = [term.encode("utf-8")]
    try:
        one = json.dumps(term, ensure_ascii=True)[1:-1]
        esc = one.encode("ascii")
    except (ValueError, UnicodeError):
        return None
    if esc != forms[0]:
        forms.append(esc)
        # 二层转义必须「对一层转义的结果再做一次 json.dumps」：拿 esc 里的反斜杠
        # 做 replace 在含 " 时会得到 \\"（2 个反斜杠），而真实落盘是 \\\"
        # （3 个反斜杠 + 引号），三种 needle 全失配 → 整个会话被预筛静默跳过。
        two = json.dumps(one, ensure_ascii=True)[1:-1].encode("ascii")
        if two != esc:
            forms.append(two)
    # 只用字面 needle：实测 bytes.find 1.4 GB/s，而 re.I 的 bytes 正则是
    # 38 MB/s（逐字节折叠、没有字面量快扫），整库要 14 s —— 比 JSON 解码还慢。
    fold = any(ch.isascii() and ch.isalpha() for ch in term)
    if fold:
        forms = [f.lower() for f in forms]
    return forms, fold


def _file_may_contain(path, needles, fold):
    """整个文件里是否出现过 needles 之一；读不出来/映射不了就当作「可能有」。

    命中判定必须让内核在页缓存上直接扫：mmap + bytes.find 实测 1.4 GB/s
    （535 MB 语料 0.38 s）。需要大小写折叠时才分块 lower（额外一次复制，
    535 MB 约 +0.9 s）；一次只复制一块，峰值只多 4 MB。
    """
    try:
        with open(path, "rb") as fh:
            try:
                import mmap
                mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            except (OSError, ValueError):
                mm = None
            if mm is not None:
                try:
                    if not fold:
                        return any(mm.find(n) >= 0 for n in needles)
                    keep = max(len(n) for n in needles) - 1
                    tail = b""
                    for start in range(0, len(mm), PREFILTER_CHUNK):
                        buf = tail + mm[start:start + PREFILTER_CHUNK].lower()
                        if any(n in buf for n in needles):
                            return True
                        tail = buf[-keep:] if keep > 0 else b""
                    return False
                finally:
                    mm.close()
            tail = b""
            keep = max(len(n) for n in needles) - 1
            while True:
                chunk = fh.read(PREFILTER_CHUNK)
                if not chunk:
                    return False
                buf = (tail + (chunk.lower() if fold else chunk))
                if any(n in buf for n in needles):
                    return True
                tail = buf[-keep:] if keep > 0 else b""
    except OSError:
        return True


def _prefilter(targets, term):
    """按字节预筛出「可能命中」的会话，保持原顺序；返回 (保留列表, 跳过数)。

    只用来**跳过**：保留的照常走完整解析（块号、分片、片段全部不变），跳过的
    必然不含该关键词（三种落盘形态都查过），因此结果与全扫逐字段一致，差的只是
    耗时：全库 23 s 里 95% 是 json.loads，而字节扫一遍只要 0.4 s。
    `TRACE_NO_PREFILTER=1` 可关掉，用于对照排查（不改变结果，只影响耗时）。
    """
    spec = None if os.environ.get("TRACE_NO_PREFILTER") else _prefilter_needles(term)
    if spec is None or len(targets) < PREFILTER_MIN:
        return targets, 0
    needles, fold = spec
    keep = []
    for s in targets:
        path = s.get("path") or ""
        # 外部源（codex:// 等）没有原始 jsonl；路径为空也保留。
        if not path or "://" in path or _file_may_contain(path, needles, fold):
            keep.append(s)
    return keep, len(targets) - len(keep)


LINE_CACHE = OrderedDict()   # 路径 -> (mtime_ns, size, starts, cum)
LINE_CACHE_LOCK = threading.Lock()  # 后台 warm_lines 与请求线程都会写它
LINE_CACHE_MAX = 512         # 每项 (8+4) B/行 × 97k 行 ≈ 1.2 MB，512 个够覆盖整库


def _line_scan(path, needles, fold):
    """一趟扫文件：返回 (starts, 候选行下标)；扫不了返回 None。

    starts[i] 是第 i+1 行的字节起点（空行也占号，与 _rows() 的行号一致）；
    候选行下标是 0 起的行索引，不是行号。

    命中定位只走字面 needle：bytes 上的 re.I 实测 62 MB/s（整库 8.6 s），比
    JSON 解码还慢；需要大小写折叠时分块 lower，峰值只多一个 4 MB 块。
    """
    import mmap
    from array import array
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if not size:
                return None
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                hits = []
                keep = max(len(n) for n in needles) - 1
                if not fold:
                    for n in needles:
                        nlen = len(n)
                        i = mm.find(n)
                        while i >= 0:
                            hits.append(i)
                            nl = mm.find(b"\n", i + nlen)
                            if nl < 0:
                                break
                            i = mm.find(n, nl + 1)
                else:
                    # 分块 lower：mmap 不能原地折叠，整份复制会多占一个文件的内存；
                    # 同一行命中一次即跳到下一换行符，避免高频词在单行产生几十次重复 bisect。
                    tail = b""
                    for st in range(0, size, PREFILTER_CHUNK):
                        buf = tail + mm[st:st + PREFILTER_CHUNK].lower()
                        base = st - len(tail)
                        for n in needles:
                            nlen = len(n)
                            i = buf.find(n)
                            while i >= 0:
                                hits.append(base + i)
                                nl = buf.find(b"\n", i + nlen)
                                if nl < 0:
                                    break
                                i = buf.find(n, nl + 1)
                        tail = buf[-keep:] if keep > 0 else b""
                if not hits:
                    return array("q"), []      # 没有候选行就不必算行边界（0.23 s）
                starts = array("q")
                pos = 0
                while pos < size:
                    starts.append(pos)
                    q = mm.find(b"\n", pos)
                    if q < 0:
                        break
                    pos = q + 1
                lns = sorted({bisect.bisect_right(starts, h) - 1 for h in hits
                              if 0 <= h < size})
                return starts, [x for x in lns if x >= 0]
            finally:
                mm.close()
    except (OSError, ValueError, IndexError):
        return None


def _line_prefix_cached(path, explicit=False):
    """取（并缓存）某文件的行前缀 (starts, cum)；判不准时返回 None。

    这份前缀只依赖文件内容，与检索词无关，所以用完就留在进程里：本机整库
    97k 行只要 1.2 MB，换来之后每个查询都不必再扫一遍块数。
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    ent = LINE_CACHE.get(path)
    if ent is not None and ent[0] == st.st_mtime_ns and ent[1] == st.st_size:
        with LINE_CACHE_LOCK:
            LINE_CACHE.move_to_end(path)
        if explicit and _IC.can_write(explicit=True) and _IC.options().get("save_lines"):
            _IC.put_line_prefix(path, ent[0], ent[1], ent[2], ent[3], explicit=True)
        return ent[2], ent[3]
    pre = _IC.get_line_prefix(path, st.st_mtime_ns, st.st_size) if _IC.enabled() else None
    from_disk = pre is not None
    if pre is None:
        pre = G.line_prefix(path)
    if pre is None:
        return None
    try:
        st2 = os.stat(path)
    except OSError:
        return None
    if st2.st_mtime_ns != st.st_mtime_ns or st2.st_size != st.st_size:
        # 扫描期间文件在追加（会话正在写）：这份前缀可能跨了两个版本，不缓存
        return pre[0], pre[1]
    if not from_disk and _IC.enabled():
        _IC.put_line_prefix(path, st.st_mtime_ns, st.st_size, pre[0], pre[1], explicit=explicit)
    ent = (st.st_mtime_ns, st.st_size, pre[0], pre[1])
    # 扫描（可能几百 ms）在锁外；只有字典查改在锁内，后台预热线程并发也无损。
    with LINE_CACHE_LOCK:
        LINE_CACHE[path] = ent
        LINE_CACHE.move_to_end(path)
        while len(LINE_CACHE) > LINE_CACHE_MAX:
            LINE_CACHE.popitem(last=False)
    return ent[2], ent[3]


def _ext_files(path):
    """外部源伪路径 → 可直接字节扫的原始文件；做不到就返回 None（不预筛）。

    只接 **JSONL 原文可读** 的源（Codex / DSH）：它们的块正文就来自这些文件，
    字面查找无假阴性。两类刻意不接：

      - `.zst` 压缩流：不先解压就无法字节扫，解压比直接解析还贵；
      - Antigravity / ZCode 的 sqlite 库：正文存在 protobuf blob 里，长文本会
        落在溢出页上、被 4 KB 页头切成不连续的两段，字面查找会漏（term 跨页
        边界的概率约 term 长度 / 4 KB）。宁可让它们整份解析，也不冒漏块的风险。
    """
    src, _, sid = path.partition("://")
    try:
        if src == "codex":
            from sources import codex
            cand = [p for p in codex.session_files() if sid[:8] in os.path.basename(p)]
        elif src == "dsh":
            from sources import dsh
            cand = [p for p in dsh.session_files()
                    if sid in os.path.basename(os.path.dirname(p))
                    or sid in os.path.basename(p)]
        else:
            return None
    except (ImportError, OSError):
        return None
    if not cand or any(str(p).endswith((".zst", ".zstd")) for p in cand):
        return None
    return cand


def _block_rows_ext(s, term, needles, fold, rx):
    """外部源会话：能字节扫就先扫，扫不出该词就确定空 → 省掉整份解析。

    本机 Codex 是 16 个会话 / 178 MB，整份解析 3.3 s；字节扫 178 MB 只要
    0.16 s。返回 [] 表示确定没有命中，None 表示不确定（照旧整份解析）。
    """
    if os.environ.get("TRACE_NO_EXTSCAN"):
        return None
    path = s.get("path") or ""
    fhint = s.get("file")
    if (fhint and path.startswith(("codex://", "dsh://"))
            and not str(fhint).endswith((".zst", ".zstd"))
            and os.path.isfile(fhint)):
        return None if _file_may_contain(fhint, needles, fold) else []
    files = _ext_files(path)
    if files is None:
        return None
    if any(_file_may_contain(f, needles, fold) for f in files):
        return None
    return []


_EARLY_LINE_CHUNK = 1 << 20   # 行级早停分块大小：1 MB 足以让高频词在巨型会话开头即截断


def _line_search_blocks_early(s, term, needles, fold, max_rows=0, hit_cap=FIND_MAX_HITS):
    """单次 mmap 分块行级块检索，支持 max_rows 早停与增量块号计数。

    返回 (status, rows)：
      - ("empty", [])      整份文件未出现任何 needle 字节（blocks/outputs/turns 必空）
      - ("full", rows)     已收满 max_rows 条块命中并提前停止（无需读文件剩余部分）
      - ("complete", rows) 已扫完整份文件，且无任何 reasoning/assistant/user 候选行
                           （outputs/turns 必空，scope="all" 亦无需回退 G.build）
      - ("done", rows)     已扫完整份文件，但可能存在 outputs/turns 命中
      - ("fallback", None) 不适用或行边界判不准，调用方退回整份 G.build
    """
    path = s.get("path") or ""
    if not path or "://" in path or not term or not needles:
        return "fallback", None
    import mmap
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            size = st.st_size
            if not size:
                return "empty", []
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                cached_pre = None
                ent = LINE_CACHE.get(path)
                if ent is not None and ent[0] == st.st_mtime_ns and ent[1] == size:
                    cached_pre = (ent[2], ent[3])
                rows = []
                any_byte_hit = False
                may_have_other = False
                pref_pos = 0
                pref_total = 0
                qenc = urlencode({"q": term})
                sid, ws = s["id"], s["ws"]
                chunk_pos = 0
                while chunk_pos < size:
                    if chunk_pos + _EARLY_LINE_CHUNK >= size:
                        chunk_end = size
                    else:
                        nl_end = mm.find(b"\n", chunk_pos + _EARLY_LINE_CHUNK)
                        chunk_end = (nl_end + 1) if nl_end >= 0 else size
                    raw_hits = []
                    if not fold:
                        for n in needles:
                            nlen = len(n)
                            i = mm.find(n, chunk_pos, chunk_end)
                            while i >= 0:
                                raw_hits.append(i)
                                nl = mm.find(b"\n", i + nlen, chunk_end)
                                if nl < 0:
                                    break
                                i = mm.find(n, nl + 1, chunk_end)
                    else:
                        buf = mm[chunk_pos:chunk_end].lower()
                        for n in needles:
                            nlen = len(n)
                            i = buf.find(n)
                            while i >= 0:
                                raw_hits.append(chunk_pos + i)
                                nl = buf.find(b"\n", i + nlen)
                                if nl < 0:
                                    break
                                i = buf.find(n, nl + 1)
                    if raw_hits:
                        any_byte_hit = True
                        spans = set()
                        for h in raw_hits:
                            pnl = mm.rfind(b"\n", chunk_pos, h)
                            a = (pnl + 1) if pnl >= 0 else chunk_pos
                            nnl = mm.find(b"\n", h, chunk_end)
                            b = nnl if nnl >= 0 else chunk_end
                            spans.add((a, b))
                        for a, b in sorted(spans):
                            raw = mm[a:b].strip()
                            if not raw:
                                continue
                            try:
                                d = json.loads(raw)
                            except (ValueError, UnicodeError):
                                continue
                            if not isinstance(d, dict):
                                continue
                            typ = d.get("type")
                            if typ == "reasoning":
                                may_have_other = True
                                continue
                            if typ not in ("function_call", "function_call_result", "message"):
                                continue
                            role = d.get("role") if typ == "message" else ""
                            if typ == "message":
                                if role not in ("user", "assistant"):
                                    continue
                            ctx_line, _c_line, _m_line, turns_line = G.build(
                                path, full=True, tokens=False, rows=[(1, d)])
                            if role == "user" and not may_have_other:
                                for tl in turns_line:
                                    if _hit_positions(tl["q"], term, 1)[0]:
                                        may_have_other = True
                                        break
                            if not ctx_line:
                                continue
                            matched = []
                            for k, blk in enumerate(ctx_line):
                                pos, capped = _hit_positions(blk["t"], term, hit_cap)
                                if pos:
                                    matched.append((k, blk, pos, capped))
                            if not matched:
                                continue
                            if role == "assistant":
                                may_have_other = True
                            if cached_pre is not None:
                                st2, cum = cached_pre
                                li = bisect.bisect_left(st2, a)
                                if li >= len(st2) or st2[li] != a:
                                    return "fallback", None
                                base_idx = cum[li]
                            else:
                                while pref_pos < a:
                                    nl = mm.find(b"\n", pref_pos, a)
                                    end = nl if nl >= 0 else a
                                    nb = G._line_blocks(mm, pref_pos, end)
                                    if nb is None:
                                        return "fallback", None
                                    pref_total += nb
                                    pref_pos = end + 1
                                if pref_pos != a:
                                    return "fallback", None
                                base_idx = pref_total
                                pref_total += len(ctx_line)
                                pref_pos = b + 1 if b < size else size
                            for k, blk, pos, capped in matched:
                                idx = base_idx + k
                                parts = sorted(set(p // PART_CHARS for p in pos))
                                lo = max(0, pos[0] - 60)
                                hi = min(len(blk["t"]), pos[0] + len(term) + 90)
                                rows.append({
                                    "kind": "block", "sid": sid, "ws": ws, "idx": idx,
                                    "label": blk["l"], "btype": blk["k"], "chars": blk["n"],
                                    "count": len(pos), "capped": capped,
                                    "positions": pos[:5], "parts": parts[:FIND_MAX_PARTS],
                                    "parts_total": len(parts), "pos": pos[0],
                                    "snippet": blk["t"][lo:hi],
                                    "href": "/s/%s/b/%d?part=%d&%s" % (sid, idx, parts[0], qenc),
                                })
                                if max_rows and len(rows) >= max_rows:
                                    return "full", rows
                    chunk_pos = chunk_end
                if not any_byte_hit:
                    return "empty", []
                if not may_have_other:
                    return "complete", rows
                return "done", rows
            finally:
                mm.close()
    except (OSError, ValueError, IndexError):
        return "fallback", None


def _block_rows_line(s, term, needles, fold, rx):
    """行级块检索：只解码含关键词的那几行，块号由行前缀和精确推出。

    全库 23 s 里 95% 是 json.loads；命中所在的候选行通常只占 4% 字节，所以
    「只解这几行」就是全部提速来源。块号仍精确（gen_trace.line_prefix 给出行 →
    块的前缀和），因此 href、分片、列表语义与整份解析完全一致。

    返回 None 表示这条路不适用（外部源伪路径、判不准、文件在扫描时变化），
    调用方退回整份解析；返回 [] 表示确实没有命中。
    """
    path = s.get("path") or ""
    if not path or "://" in path or not term:
        return None
    if not os.path.exists(path):
        return None
    got = _line_scan(path, needles, fold)
    if got is None:
        return None
    starts, lns = got
    if not lns:
        return []
    pre = _line_prefix_cached(path)
    if pre is None:
        return None
    st2, cum = pre
    if len(cum) <= lns[-1]:
        return None                     # 两次扫描之间文件变了
    if st2[lns[-1]] != starts[lns[-1]]:
        return None                     # 行边界对不上：宁可退回整份解析
    # 只解码候选行：按字节区间切片，不把整份文件读进内存
    lines = []
    try:
        import mmap
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                n_cum = len(cum)
                for li in lns:
                    if li + 1 < n_cum and cum[li + 1] == cum[li]:
                        continue
                    a = starts[li]
                    b = starts[li + 1] - 1 if li + 1 < len(starts) else size
                    raw = mm[a:b].strip()
                    if not raw:
                        continue
                    try:
                        d = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(d, dict):
                        lines.append((li + 1, d))
            finally:
                mm.close()
    except (OSError, ValueError):
        return None
    if not lines:
        return []
    ctx = G.build(path, full=True, tokens=False, rows=lines)[0]
    rows = []
    seen = {}
    qenc = urlencode({"q": term})       # 只编码一次：1.5 万行时逐行 urlencode 要 0.5 s
    for blk in ctx:
        ln = blk.get("ln") or 0
        li = ln - 1
        if li < 0 or li >= len(cum):
            return None                 # 行号对不上：宁可退回整份解析
        k = seen.get(ln, 0)
        seen[ln] = k + 1
        idx = cum[li] + k
        pos, capped = _hit_positions(blk["t"], term, FIND_MAX_HITS)
        if not pos:
            continue
        parts = sorted(set(p // PART_CHARS for p in pos))
        lo, hi = max(0, pos[0] - 60), min(len(blk["t"]), pos[0] + len(term) + 90)
        rows.append({
            "kind": "block", "sid": s["id"], "ws": s["ws"], "idx": idx,
            "label": blk["l"], "btype": blk["k"], "chars": blk["n"],
            "count": len(pos), "capped": capped,
            "positions": pos[:5], "parts": parts[:FIND_MAX_PARTS],
            "parts_total": len(parts), "pos": pos[0],
            "snippet": blk["t"][lo:hi],
            "href": "/s/%s/b/%d?part=%d&%s" % (s["id"], idx, parts[0], qenc),
        })
    return rows


def _norm_date(s):
    """规范化 YYYY-MM-DD 日期字符串，非法值返回空串。"""
    s = (s or "").strip()
    if not s:
        return ""
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _date_bounds_sec(dfrom, dto):
    """将本地 YYYY-MM-DD 闭区间转成半开 Unix 秒区间 [lo, hi)。"""
    lo = None
    hi = None
    if dfrom:
        try:
            lo = time.mktime(time.strptime(dfrom, "%Y-%m-%d"))
        except (ValueError, OverflowError, OSError):
            lo = None
    if dto:
        try:
            hi = time.mktime(time.strptime(dto, "%Y-%m-%d")) + 86400.0
        except (ValueError, OverflowError, OSError):
            hi = None
    return lo, hi


def _filter_sessions_mtime(targets, dfrom, dto, sorted_desc=False):
    """按会话最近修改时间（mtime）筛选目标会话；mtime 降序时触底提前退出。"""
    if not dfrom and not dto:
        return targets
    lo, hi = _date_bounds_sec(dfrom, dto)
    if lo is None and hi is None:
        return targets
    out = []
    if sorted_desc:
        for s in targets:
            mt = s.get("mtime") or 0
            if hi is not None and mt >= hi:
                continue
            if lo is not None and mt < lo:
                break
            out.append(s)
        return out
    for s in targets:
        mt = s.get("mtime") or 0
        if lo is not None and mt < lo:
            continue
        if hi is not None and mt >= hi:
            continue
        out.append(s)
    return out


def _search_cache_key(q, scope, sid, src, limit, cap, dfrom="", dto=""):
    """保持默认参数 5 元组键（向后兼容），定制配额或时间范围时扩展为 8 元组。"""
    if not sid and cap == SEARCH_PER_SESSION and not dfrom and not dto:
        return (q, scope, "", src or "", limit)
    return (q, scope, sid or "", src or "", limit, cap, dfrom or "", dto or "")


def _parse_search_opts(q, sid=None):
    """解析搜索页与 API 的配额及时间范围参数。"""
    limit = qint(q, "limit", SEARCH_MAX, 1, API_MAX_LIMIT)
    if sid:
        per = 0
    elif "per" in q and qstr(q, "per").strip() != "":
        per = qint(q, "per", SEARCH_PER_SESSION, 0, API_MAX_LIMIT)
    else:
        per = SEARCH_PER_SESSION
    dfrom = "" if sid else _norm_date(qstr(q, "from", ""))
    dto = "" if sid else _norm_date(qstr(q, "to", ""))
    return limit, per, dfrom, dto


def search(q, sid=None, scope="all", limit=SEARCH_MAX, src=None, stats=None,
           per_session=None, dfrom="", dto=""):
    """跨会话全文搜索。用 re 直接在原文上扫，不复制一份小写副本。

    结果按 (关键词, 范围, 会话, 平台, 上限[, 单会话上限, 起止日期]) 缓存：
    支持索引对象身份 + 会话指纹复用，轻索引→全量索引换代或 TTL 刷新未变时不重扫。
    """
    q = (q or "").strip()
    if len(q) < 2:
        return [], "关键词至少 2 个字"
    if len(q) > 200:
        return [], "关键词过长"
    if scope not in ("all", "blocks", "outputs", "turns"):
        return [], "scope 只能是 all / blocks / outputs / turns"
    dfrom = "" if sid else _norm_date(dfrom)
    dto = "" if sid else _norm_date(dto)
    if dfrom and dto and dfrom > dto:
        return [], "起始日期不能晚于结束日期"
    try:
        limit = max(1, min(API_MAX_LIMIT, int(limit)))
    except (TypeError, ValueError):
        limit = SEARCH_MAX
    if sid:
        cap = 0
    elif per_session is None:
        cap = SEARCH_PER_SESSION
    else:
        try:
            cap = max(0, min(API_MAX_LIMIT, int(per_session)))
        except (TypeError, ValueError):
            cap = SEARCH_PER_SESSION
    key = _search_cache_key(q, scope, sid, src, limit, cap, dfrom, dto)
    now = time.time()
    base = STORE.sessions(light_ok=True)
    _idx_fp = [None]

    def _get_fp():
        if _idx_fp[0] is None:
            _idx_fp[0] = _index_fingerprint(base)
        return _idx_fp[0]

    hit = SEARCH_CACHE.get(key)
    if hit is not None and now - hit[1] < FIND_CACHE_TTL:
        if hit[0] is base or (len(hit) > 5 and hit[5] == _get_fp()):
            SEARCH_CACHE.move_to_end(key)
            if stats is not None:
                stats["scanned"] = hit[3] if len(hit) > 3 else 0
                if len(hit) > 4:
                    stats["total"] = hit[4]
            return hit[2]
    rx = re.compile(re.escape(q), re.I)
    hits = []
    truncated = False
    targets = [STORE.by_id(sid)] if sid else (
        [s for s in base if (s.get("src") or "workbuddy") == src] if src else base)
    if not sid:
        # 索引按 (ws, -mtime) 排序是给首页按工作区分组用的；检索必须按「最近活跃」
        # 全局降序，同时借 mtime 降序对时间范围做剪枝与触底早停。
        targets = sorted(targets, key=lambda s: -(s.get("mtime") or 0))
        targets = _filter_sessions_mtime(targets, dfrom, dto, sorted_desc=True)
    total_targets = len(targets)
    n_scan = [0]
    heavy = bool(os.environ.get("TRACE_SEARCH_HEAVY"))
    lean = not sid and _lean_search()
    ext_spec = None if (os.environ.get("TRACE_NO_EXTSCAN")
                        or os.environ.get("TRACE_NO_PREFILTER")) \
        else _prefilter_needles(q)
    local_spec = None if os.environ.get("TRACE_NO_PREFILTER") else _prefilter_needles(q)

    no_linescan = bool(os.environ.get("TRACE_NO_LINESCAN")
                       or os.environ.get("TRACE_NO_PREFILTER"))
    bchecks = () if os.environ.get("TRACE_NO_PREFILTER") else bloom_mod.query_checks(q)
    ic_cand = None
    if not sid and _IC.enabled() and not os.environ.get("TRACE_NO_PREFILTER"):
        ic_cand = _IC.candidate_sids(
            q, _get_fp(), require_all_scope=(scope in ("all", "outputs")))

    def _bloom_may_hit(s, sc):
        if ic_cand is not None:
            matched_sids, synced_sids = ic_cand
            if s["id"] in synced_sids and s["id"] not in matched_sids:
                return False
        if not bchecks:
            return True
        blm = s.get("bloom")
        if not blm:
            return True
        if sc in ("blocks", "turns") or s.get("bloom_scope") == "all":
            return bloom_mod.may_contain(blm, bchecks)
        return True

    def _ext_early(s, want):
        """对 Codex JSONL 与 Antigravity SQLite 执行流式早停块检索，免去整份解析。"""
        if sid or no_linescan or scope not in ("all", "blocks"):
            return "fallback", None
        path = s.get("path") or ""
        fhint = s.get("file") or ""
        if path.startswith("codex://") and fhint and ext_spec is not None:
            try:
                from sources import codex as _codex
                return _codex.search_blocks_early(
                    fhint, q, ext_spec[0], ext_spec[1], want, _hit_positions)
            except Exception:
                return "fallback", None
        if path.startswith("antigravity://") and fhint:
            try:
                from sources import antigravity as _agy
                return _agy.search_blocks_early(fhint, q, want, _hit_positions)
            except Exception:
                return "fallback", None
        return "fallback", None

    def _append_ext_rows(s, ext_rows):
        qenc_loc = urlencode({"q": q})
        for cur_idx, btype, label, chars, txt, st_pos in ext_rows:
            lo = max(0, st_pos - 60)
            hi = min(len(txt), st_pos + len(q) + 90)
            part = st_pos // PART_CHARS
            hits.append({"kind": "block", "sid": s["id"], "ws": s["ws"],
                         "idx": cur_idx, "label": label, "btype": btype,
                         "chars": chars, "pos": st_pos, "part": part,
                         "snippet": txt[lo:hi],
                         "href": "/s/%s/b/%d?part=%d&%s" % (s["id"], cur_idx, part, qenc_loc)})
            if len(hits) >= limit:
                return True
        return False

    def scan(s):
        n_scan[0] += 1
        path = s.get("path") or ""
        in_cache = s["id"] in STORE._cache
        skip_prefilter = False
        if not in_cache:
            if not _bloom_may_hit(s, scope):
                return False
            if "://" in path:
                will_codex_early = (
                    not sid and not no_linescan and scope in ("all", "blocks")
                    and path.startswith("codex://") and bool(s.get("file"))
                    and ext_spec is not None
                )
                if not will_codex_early and ext_spec is not None and _block_rows_ext(s, q, ext_spec[0], ext_spec[1], rx) == []:
                    return False
                rem = limit - len(hits)
                want = min(cap, rem) if cap else rem
                st_e, rows_e = _ext_early(s, want)
                if st_e == "empty":
                    return False
                if st_e in ("full", "complete") or (st_e == "done" and scope == "blocks"):
                    return _append_ext_rows(s, rows_e)
                if will_codex_early and st_e == "fallback" and _block_rows_ext(s, q, ext_spec[0], ext_spec[1], rx) == []:
                    return False
            elif local_spec is not None and path:
                if (not sid and scope == "all" and not no_linescan):
                    # _search_session 先扫 blocks，收满 cap/limit 就直接退出，不进 outputs/turns；
                    # 走行级分块早停：巨型会话只要前几百 KB 凑满配额即返回，省掉整份 G.build。
                    rem = limit - len(hits)
                    want = min(cap, rem) if cap else rem
                    st_f, rows_f = _line_search_blocks_early(
                        s, q, local_spec[0], local_spec[1], max_rows=want, hit_cap=1)
                    if st_f == "empty":
                        return False
                    if st_f in ("full", "complete"):
                        for r in rows_f:
                            hits.append({"kind": "block", "sid": r["sid"], "ws": r["ws"],
                                         "idx": r["idx"], "label": r["label"],
                                         "btype": r["btype"], "chars": r["chars"],
                                         "pos": r["pos"], "part": r["parts"][0],
                                         "snippet": r["snippet"], "href": r["href"]})
                            if len(hits) >= limit:
                                return True
                        return False
                    if st_f == "done":
                        skip_prefilter = True
                if not skip_prefilter and not _file_may_contain(path, local_spec[0], local_spec[1]):
                    return False
        if in_cache or heavy or not lean:
            d = STORE.get(s["id"])
            ctx, calls, turns = d["ctx"], d["calls"], d["turns"]
        else:
            ctx, calls, meta, turns = G.build(
                path, full=True, tokens=False, file_hint=s.get("file"))
        return _search_session(ctx, calls, turns, s["id"], s["ws"], q, rx, scope, limit,
                               hits, cap=cap)

    if not targets:
        pass
    elif sid:
        scan(targets[0])
    elif (scope == "blocks" and not no_linescan and local_spec is not None):
        # 只查块时直接走行级早停；已在 LRU 的会话直接扫内存，不重复读盘。
        needles, fold = local_spec
        for s in targets:
            if s["id"] in STORE._cache:
                if scan(s):
                    truncated = True
                    break
                continue
            if not _bloom_may_hit(s, "blocks"):
                n_scan[0] += 1
                continue
            rem = limit - len(hits)
            want = min(cap, rem) if cap else rem
            st_f, rows = _line_search_blocks_early(
                s, q, needles, fold, max_rows=want, hit_cap=1)
            if st_f == "fallback":
                if scan(s):
                    truncated = True
                    break
                continue
            n_scan[0] += 1
            n0 = len(hits)
            for r in rows:
                hits.append({"kind": "block", "sid": r["sid"], "ws": r["ws"],
                             "idx": r["idx"], "label": r["label"],
                             "btype": r["btype"], "chars": r["chars"],
                             "pos": r["pos"], "part": r["parts"][0],
                             "snippet": r["snippet"], "href": r["href"]})
                if len(hits) >= limit:
                    truncated = True
                    break
                if cap and len(hits) - n0 >= cap:
                    break
            if truncated:
                break
    else:
        t0 = time.time()
        n = len(targets)
        for idx, s in enumerate(targets):
            if scan(s):
                truncated = True
                break
            elapsed = time.time() - t0
            if (elapsed >= SEARCH_SERIAL_SWITCH_SEC
                    and n - idx - 1 >= SEARCH_PARALLEL_MIN):
                if hits and elapsed * (limit - len(hits)) / len(hits) <= 1.5:
                    continue
                # 切并行前先走零 I/O Bloom / SQLite 倒排剪枝，避免外部源（Antigravity SQLite / .zst）
                # 绕过 Bloom 整批涌入子进程做全量 build()。
                rest = [s for s in targets[idx + 1:]
                        if s["id"] in STORE._cache or _bloom_may_hit(s, scope)]
                rest, _pruned = _prefilter(rest, q)
                if ext_spec is not None:
                    rest = [s for s in rest
                            if "://" not in (s.get("path") or "")
                            or _block_rows_ext(s, q, ext_spec[0], ext_spec[1], rx) is None]
                flat = _search_parallel(rest, q, scope, limit - len(hits), cap) if rest \
                    else ([], False)
                if flat is not None:
                    hits.extend(flat[0])
                    truncated = flat[1]
                    n_scan[0] = total_targets
                else:
                    for s2 in rest:
                        if scan(s2):
                            truncated = True
                            break
                break
    result = (hits, ("结果超过 %d 条，已截断；可调大匹配总数上限、缩小时间范围或换更具体的词" % limit)
              if truncated else "")
    if stats is not None:
        stats["scanned"] = n_scan[0]
        stats["total"] = total_targets
    if not sid:
        SEARCH_CACHE[key] = (base, now, result, n_scan[0], total_targets,
                             _index_fingerprint(base))
        SEARCH_CACHE.move_to_end(key)
        while len(SEARCH_CACHE) > SEARCH_CACHE_MAX:
            SEARCH_CACHE.popitem(last=False)
    return result


def hl_text(text, term, max_hits=HL_MAX):
    """在**原文**上按命中切段，再逐段 esc。

    先 esc 整段再跑正则会把 &amp; 之类实体从中间切开，拼出坏 HTML；
    切段后每段独立转义就不会。返回 (HTML, 实际高亮处数)。
    """
    if not term:
        return esc(text), 0
    rx = re.compile(re.escape(term), re.I)
    out, pos, n = [], 0, 0
    for m in rx.finditer(text):
        if n >= max_hits:
            break
        out.append(esc(text[pos:m.start()]))
        out.append("<mark>%s</mark>" % esc(m.group(0)))
        pos = m.end()
        n += 1
    out.append(esc(text[pos:]))
    return "".join(out), n


def block_hits(text, term):
    """某块里关键词的全部命中位置（封顶 FIND_MAX_HITS）与它们落在哪些分片。"""
    if not term:
        return [], []
    rx = re.compile(re.escape(term), re.I)
    pos, parts = [], set()
    for m in rx.finditer(text):
        pos.append(m.start())
        parts.add(m.start() // PART_CHARS)
        if len(pos) >= FIND_MAX_HITS:
            break
    return pos, sorted(parts)


FIND_CACHE = OrderedDict()   # (term, sid, src) -> 缓存条目，见 find_blocks
SEARCH_CACHE = OrderedDict()  # (q, scope, sid, src, limit) -> (index, ts, (hits, warn))


def _find_targets(base, sid, src):
    if sid:
        return [STORE.by_id(sid)]
    if src:
        return [s for s in base if (s.get("src") or "workbuddy") == src]
    return base


def _index_fingerprint(index):
    """{sid: 指纹}，用于判断「哪些会话在这期间变了」。

    WorkBuddy 会话用文件 (mtime_ns, size)——纳秒级签名能抓到同一秒内的追加；
    外部源没有独立文件，退回摘要字段（mtime / 轮次 / 调用数 / token），
    任一变化都说明这个会话被重扫过。
    """
    fs = getattr(index, "file_sig", None) or {}
    out = {}
    for s in index:
        sid = s["id"]
        fp = fs.get(sid)
        if fp is None:
            fp = ("ext", s.get("mtime") or 0, s.get("turns") or 0,
                  s.get("calls") or 0, s.get("pin") or 0, s.get("pout") or 0)
        out[sid] = fp
    return out


def _fold_needle(term):
    """term 的大小写折叠 needle；不需要折叠时返回 None。

    只有「有大小写的词」才需要折叠，纯中文/数字/symbol 直接字面匹配。
    """
    low = term.lower()
    if low == term and term.upper() == term:
        return None
    return low


def _hit_positions(text, term, cap=None):
    """块文本里的命中起点（顺次不重叠，最多 cap 个）+ 是否被截断。

    这里不用 `re.I`：实测块文本上 re.I 只有 30 MB/s（70 MB 要 2.4 s），而
    `str.lower()` 折叠后 `find` 是 GB/s 量级，差 30 倍。折叠只在长度不变时
    使用——Unicode 里少数小写映射会变长（İ → i̇），那种文本退回正则，结果与
    re.I 逐字段一致。
    """
    nd = _fold_needle(term)
    if nd is None:
        hay, needle = text, term
    else:
        hay = text.lower()
        if len(hay) != len(text):
            rx = re.compile(re.escape(term), re.I)
            pos = []
            for m in rx.finditer(text):
                pos.append(m.start())
                if cap and len(pos) >= cap:
                    return pos, True
            return pos, False
        needle = nd
    pos = []
    n = len(needle)
    i = 0
    while True:
        i = hay.find(needle, i)
        if i < 0:
            return pos, False
        pos.append(i)
        if cap and len(pos) >= cap:
            return pos, True
        i += n


def _block_rows_for(s, rx, term, *, cache_ok=True):
    """扫一个会话的全部上下文块，命中块一行：位置、分片与首个片段。

    cache_ok=False（或未进 LRU 时）：直接走 G.build(tokens=False) 扫完即弃，
    避免 /find 把全库几百 MB 完整会话顶进 STORE._cache LRU（此前这是 323 MB
    RSS 尖峰的真实来源，同时省掉 est_tokens 与 _derive 开销）。
    """
    if cache_ok and s["id"] in STORE._cache:
        ctx = STORE.get(s["id"])["ctx"]
    else:
        path = s.get("path") or ""
        if path:
            ctx = G.build(path, full=True, tokens=False, file_hint=s.get("file"))[0]
        else:
            ctx = STORE.get(s["id"])["ctx"]
    rows = []
    qenc = urlencode({"q": term})
    for i, b in enumerate(ctx):
        pos, capped = _hit_positions(b["t"], term, FIND_MAX_HITS)
        if not pos:
            continue
        parts = sorted(set(p // PART_CHARS for p in pos))
        lo, hi = max(0, pos[0] - 60), min(len(b["t"]), pos[0] + len(term) + 90)
        rows.append({
            "kind": "block", "sid": s["id"], "ws": s["ws"], "idx": i,
            "label": b["l"], "btype": b["k"], "chars": b["n"],
            "count": len(pos), "capped": capped,
            "positions": pos[:5], "parts": parts[:FIND_MAX_PARTS],
            "parts_total": len(parts), "pos": pos[0],
            "snippet": b["t"][lo:hi],
            "href": "/s/%s/b/%d?part=%d&%s" % (s["id"], i, parts[0], qenc),
        })
    return rows


def _find_result(entry, targets, ms):
    """按索引顺序把逐会话结果拼成一张表，并给出 capped 提示。"""
    by_sid = entry["by_sid"]
    rows = [r for s in targets for r in by_sid.get(s["id"], ())]
    warn = ("部分块命中超过 %d 处，只记录前 %d 处位置" % (FIND_MAX_HITS, FIND_MAX_HITS)
            if any(r["capped"] for r in rows) else "")
    return rows, warn, len(targets), ms


def _reuse_find(entry, base, term, targets):
    """复用既有结果：只重扫指纹变了的会话；变化太多时返回 None 让调用方全扫。

    这一步是低内存场景的关键——缓存装不下全部会话时，全库重扫要 20 秒，
    而实际变动的通常只有 1~3 个正在写的会话，增量后是几百毫秒。
    """
    old = entry["fp"]
    new = _index_fingerprint(base)
    changed = [k for k, v in new.items() if old.get(k) != v]
    removed = [k for k in old if k not in new]
    if len(changed) + len(removed) > max(8, len(new) // 3):
        return None                     # 大面积变动：增量不如整扫
    if not changed and not removed:
        if entry.get("base") is base and "cached_result" in entry:
            return entry["cached_result"]
        res = _find_result(entry, targets, 0)
        entry["base"] = base
        entry["cached_result"] = res
        return res
    by_sid = dict(entry["by_sid"])
    for k in removed:
        by_sid.pop(k, None)
    smap = {s["id"]: s for s in targets}
    rx = re.compile(re.escape(term), re.I)
    t0 = time.time()
    for k in changed:
        by_sid.pop(k, None)
        s = smap.get(k)
        if s is None:                   # 不在本次范围（被 sid/src 过滤掉）
            continue
        rows = _block_rows_for(s, rx, term)
        if rows:
            by_sid[k] = rows
    entry.update(by_sid=by_sid, fp=new, ts=time.time(), base=base)
    res = _find_result(entry, targets, int((time.time() - t0) * 1000))
    entry["cached_result"] = (res[0], res[1], res[2], 0)
    return res


def find_blocks(term, sid=None, refresh=False, src=None, dfrom="", dto=""):
    """按块聚合的精确检索：一个块一行，记下全部命中位置与分片分布。

    支持按会话 mtime 时间范围 [dfrom, dto] 过滤；若全范围结果已在缓存中且未过期，
    直接 0ms 切片复用，避免重复扫描。
    """
    term = (term or "").strip()
    if len(term) < 2:
        return [], "关键词至少 2 个字", 0, 0
    if len(term) > 200:
        return [], "关键词过长", 0, 0
    dfrom = "" if sid else _norm_date(dfrom)
    dto = "" if sid else _norm_date(dto)
    if dfrom and dto and dfrom > dto:
        return [], "起始日期不能晚于结束日期", 0, 0
    full_key = (term, sid or "", src or "")
    key = full_key if (not dfrom and not dto) else (term, sid or "", src or "", dfrom, dto)
    now = time.time()
    with SEARCH_LOCK:
        base = STORE.sessions(light_ok=True)
        _idx_fp = [None]

        def _get_fp():
            if _idx_fp[0] is None:
                _idx_fp[0] = _index_fingerprint(base)
            return _idx_fp[0]

        targets = _find_targets(base, sid, src)
        if not sid and (dfrom or dto):
            targets = _filter_sessions_mtime(targets, dfrom, dto, sorted_desc=False)
        entry = FIND_CACHE.get(key)
        if entry is not None and not refresh and now - entry["ts"] < FIND_CACHE_TTL:
            reused = _reuse_find(entry, base, term, targets)
            if reused is not None:
                FIND_CACHE.move_to_end(key)
                return reused
        if key != full_key and not refresh:
            full_entry = FIND_CACHE.get(full_key)
            if full_entry is not None and now - full_entry["ts"] < FIND_CACHE_TTL:
                if full_entry["fp"] == _get_fp():
                    FIND_CACHE.move_to_end(full_key)
                    return _find_result(full_entry, targets, 0)
        if not targets:
            return [], "", 0, 0
        t0 = time.time()
        rx = re.compile(re.escape(term), re.I)
        by_sid = {}
        no_linescan = bool(os.environ.get("TRACE_NO_LINESCAN")
                           or os.environ.get("TRACE_NO_PREFILTER"))
        no_extscan = bool(os.environ.get("TRACE_NO_EXTSCAN")
                          or os.environ.get("TRACE_NO_PREFILTER"))
        spec = None if (no_linescan and no_extscan) else _prefilter_needles(term)
        needles, fold = spec if spec is not None else (None, False)
        cached_targets = []
        uncached_targets = []
        bchecks = () if os.environ.get("TRACE_NO_PREFILTER") else bloom_mod.query_checks(term)
        ic_cand = (
            _IC.candidate_sids(term, _get_fp(), require_all_scope=False)
            if (not sid and _IC.enabled() and not os.environ.get("TRACE_NO_PREFILTER"))
            else None
        )
        for s in targets:
            if s["id"] in STORE._cache or not s.get("path"):
                cached_targets.append(s)
            elif ic_cand is not None and s["id"] in ic_cand[1] and s["id"] not in ic_cand[0]:
                # 可选持久化 SQLite n-gram 倒排表精确剪枝：确定不含该词，直接跳过
                continue
            elif bchecks and s.get("bloom") and not bloom_mod.may_contain(s["bloom"], bchecks):
                # 4 KB 会话级 3-gram/2-gram Bloom 确定不含该词：直接跳过，零 I/O（覆盖 SQLite / .zst）
                continue
            else:
                uncached_targets.append(s)
        for s in cached_targets:
            rows = _block_rows_for(s, rx, term)
            if rows:
                by_sid[s["id"]] = rows
        ran_parallel = False
        if (not sid and len(uncached_targets) >= 8
                and G._can_spawn_pool()
                and not os.environ.get("TRACE_NO_FIND_PARALLEL")):
            try:
                import multiprocessing
                from concurrent.futures import ProcessPoolExecutor
                workers = min(8, len(uncached_targets), G._cpu_workers())
                avail = mem.available_mb()
                if avail is not None and avail < 1500:
                    workers = min(workers, 2)
                if workers >= 2 and not multiprocessing.current_process().daemon:
                    qenc = urlencode({"q": term})

                    def _est_sz(s):
                        sz = s.get("source_bytes") or 0
                        if not sz and s.get("file"):
                            try:
                                sz = os.path.getsize(s["file"])
                            except OSError:
                                sz = 0
                        return sz or (s.get("calls") or 0) * 4096

                    def _job_item(s):
                        p = s.get("path") or ""
                        pre_pack = None
                        if p and "://" not in p:
                            ent = LINE_CACHE.get(p)
                            if ent is not None:
                                pre_pack = (ent[0], ent[1], ent[2].tobytes(), ent[3].tobytes())
                        return (s["id"], s["ws"], p, s.get("file"), pre_pack)

                    ordered = sorted(uncached_targets, key=lambda s: -_est_sz(s))
                    big = [s for s in ordered if _est_sz(s) >= 512 * 1024]
                    small = [s for s in ordered if _est_sz(s) < 512 * 1024]
                    jobs = []
                    for s in big:
                        jobs.append(([_job_item(s)],
                                     term, needles, fold, FIND_MAX_HITS, FIND_MAX_PARTS,
                                     PART_CHARS, qenc, no_linescan, no_extscan))
                    for i in range(0, len(small), 4):
                        chunk = [_job_item(s) for s in small[i:i + 4]]
                        jobs.append((chunk, term, needles, fold, FIND_MAX_HITS, FIND_MAX_PARTS,
                                     PART_CHARS, qenc, no_linescan, no_extscan))
                    with ProcessPoolExecutor(
                            workers, mp_context=multiprocessing.get_context("spawn")) as pool:
                        futs = [pool.submit(G._find_worker, job) for job in jobs]
                        for fut in futs:
                            for r_sid, r_rows in fut.result():
                                if r_rows:
                                    by_sid[r_sid] = r_rows
                    ran_parallel = True
            except (ImportError, OSError, RuntimeError):
                ran_parallel = False
        if not ran_parallel:
            if spec is None:
                scan_targets, _pruned = _prefilter(uncached_targets, term) if not sid else (uncached_targets, 0)
                for s in scan_targets:
                    rows = _block_rows_for(s, rx, term)
                    if rows:
                        by_sid[s["id"]] = rows
            else:
                for s in uncached_targets:
                    rows = None if no_linescan else _block_rows_line(s, term, needles, fold, rx)
                    if rows is None:
                        rows = _block_rows_ext(s, term, needles, fold, rx)
                    if rows is None:
                        rows = _block_rows_for(s, rx, term)
                    if rows:
                        by_sid[s["id"]] = rows
        entry = {"ts": now, "fp": _index_fingerprint(base), "by_sid": by_sid, "base": base}
        res = _find_result(entry, targets, int((time.time() - t0) * 1000))
        entry["cached_result"] = (res[0], res[1], res[2], 0)
        FIND_CACHE[key] = entry
        FIND_CACHE.move_to_end(key)
        while len(FIND_CACHE) > FIND_CACHE_MAX:
            FIND_CACHE.popitem(last=False)
        return res


SHELL_TOOLS = ("Bash", "Shell", "execute_command")
SHELL_SKIP = {"sudo", "env", "time", "nohup", "command", "exec", "eval", "builtin"}
SHELL_CTRL = {"cd", "export", "set", "source", ".", "for", "if", "while",
              "case", "do", "done", "then", "else", "fi", "esac", "[", "{"}
SHELL_DECOR = {"echo", "printf", ":"}


def prog_of(cmd):
    """从 shell 命令摘要里 best-effort 抽「实际程序名」——唯一实现在 gen_trace。

    保留这个名字是历史原因（很多调用点都写 prog_of）；实际逻辑搬到
    gen_trace 是因为索引扫描时就要按**完整**命令算好存起来：截到 120 字后
    管道尾部的程序（sort / awk / head）会被砍掉，progs 表会少算。
    """
    return G.prog_of(cmd)


def trend_rows(d, granularity="call"):
    """逐调用的可见上下文演化，返回 (rows, max_chars, max_delta)。

    用「按类型字数前缀和」把每次调用的构成压到 O(1)：否则每次调用都遍历
    ctx[0:ctxN] 会退化成 O(C^2)。不新增索引、不落盘。
    """
    ctx, pref, calls = d["ctx"], d["pref"], d["calls"]
    acc = {k: [0] * (len(ctx) + 1) for k in ORDER}
    for i, b in enumerate(ctx):
        for k in acc:
            acc[k][i + 1] = acc[k][i]
        if b["k"] in acc:
            acc[b["k"]][i + 1] += b["n"]
    cold = set(d["cold"])
    compact_seqs = set()
    for i, c in enumerate(calls):
        if i and c.get("vf", 0) != calls[i - 1].get("vf", 0):
            compact_seqs.add(c["seq"])
    sid = d["s"]["id"]
    rows = []
    for i, c in enumerate(calls):
        n, lo = c["ctxN"], min(c.get("vf", 0), c["ctxN"])
        rows.append({
            "seq": c["seq"], "turn": c["turn"], "blocks": n - lo,
            "chars": pref[n] - pref[lo], "pin": c["pin"], "hit": c["hit"],
            "rate": c["hit"] / c["pin"] if c["pin"] else 0,
            "credit": c.get("credit") or 0, "ts": c.get("ts") or 0,
            "comp": {k: acc[k][n] - acc[k][lo] for k in ORDER},
            "cold": c["seq"] in cold,
            "compact": c["seq"] in compact_seqs,
            "href": "/s/%s/c/%d" % (sid, i + 1),
        })
    if granularity == "turn":
        by = {}
        for r in rows:
            by[r["turn"]] = r
        rows = list(by.values())
    prev = None
    for r in rows:
        if prev is None:
            r["delta"] = {"blocks": 0, "chars": 0, "rate": 0.0, "credit": 0.0}
        else:
            r["delta"] = {"blocks": r["blocks"] - prev["blocks"],
                          "chars": r["chars"] - prev["chars"],
                          "rate": r["rate"] - prev["rate"],
                          "credit": round(r["credit"] - prev["credit"], 3)}
        prev = r
    mx = max((r["chars"] for r in rows), default=1) or 1
    mxd = max((abs(r["delta"]["chars"]) for r in rows), default=1) or 1
    return rows, mx, mxd


def compact_rows(d):
    """压缩事件校验表：真实账单 vs 修正前/修正后的可见字数，逐条并列。

    只读取 rawUsage 的真实值 + pref 前缀和，不做任何估算；方向一致性由调用方判断。
    """
    calls, pref, ctx = d["calls"], d["pref"], d["ctx"]
    sid = d["s"]["id"]
    out = []
    for k, cp in enumerate(d.get("compacts", []), 1):
        at = cp["at"]
        # 压缩后第一条调用：第一个 vf >= at 的位置；真实 usage 取之后首个 pin>0 的
        first_i = next((i for i, c in enumerate(calls) if c.get("vf", 0) >= at), None)
        before_i = cp["before_seq"] - 1
        prev_billed = next((i for i in range(min(before_i, len(calls) - 1), -1, -1)
                            if calls[i]["pin"]), None)
        next_billed = next((i for i in range(first_i or 0, len(calls))
                            if calls[i]["pin"]), None)
        b = calls[prev_billed] if prev_billed is not None else None
        a = calls[next_billed] if next_billed is not None else None
        def vis(c, fixed):
            n, lo = c["ctxN"], (c.get("vf", 0) if fixed else 0)
            return pref[n] - pref[lo]
        rec = {
            "n": k, "at_block": at, "summary_chars": cp["chars"],
            "kind": cp["kind"], "is_summary": cp["is_summary"], "ts": cp["ts"],
            "before_seq": (b["seq"] if b else None), "after_seq": (a["seq"] if a else None),
            "before": ({"pin": b["pin"], "hit": b["hit"],
                        "rate": b["hit"] / b["pin"] if b["pin"] else 0,
                        "credit": b.get("credit") or 0,
                        "chars_old": vis(b, False), "chars_new": vis(b, True)} if b else None),
            "after": ({"pin": a["pin"], "hit": a["hit"],
                       "rate": a["hit"] / a["pin"] if a["pin"] else 0,
                       "credit": a.get("credit") or 0,
                       "chars_old": vis(a, False), "chars_new": vis(a, True)} if a else None),
            "block_href": "/s/%s/b/%d" % (sid, at),
        }
        if b and a and b["pin"] and a["pin"]:
            rec["pin_delta_pct"] = 100 * (a["pin"] - b["pin"]) / b["pin"]
            rec["chars_old_delta_pct"] = (100 * (rec["after"]["chars_old"] -
                                                 rec["before"]["chars_old"]) /
                                          max(rec["before"]["chars_old"], 1))
            rec["chars_new_delta_pct"] = (100 * (rec["after"]["chars_new"] -
                                                 rec["before"]["chars_new"]) /
                                          max(rec["before"]["chars_new"], 1))
            # 方向一致：修正后的可见字数与真实 pin 同号变化
            rec["consistent"] = (rec["pin_delta_pct"] * rec["chars_new_delta_pct"] > 0)
        out.append(rec)
    # 连续两次压缩、中间没有调用时，前一次的摘要立刻被后一次覆盖。
    # 数据忠实保留，但页面要标出来，避免看起来像算重了。
    for i, r in enumerate(out):
        r["superseded"] = (i + 1 < len(out) and
                           out[i + 1]["before_seq"] == r["before_seq"])
    return out


def _tool_acc_row(tools, s, c):
    """把一行调用累加进按工具名的聚合（与全 ctx 路径同口径）。"""
    name = c.get("tool") or "最终回答"
    t = tools.get(name)
    if t is None:
        t = tools[name] = {"tool": name, "calls": 0, "credit": 0.0, "cost": 0.0,
                           "pin": 0, "hit": 0, "pout": 0,
                           "sids": set(), "last_ts": 0}
    t["calls"] += 1
    t["credit"] += c.get("credit") or 0
    t["cost"] += call_cost(c)
    t["pin"] += c.get("pin") or 0
    t["hit"] += c.get("hit") or 0
    t["pout"] += c.get("pout") or 0
    t["sids"].add(s["id"])
    ts = c.get("ts") or 0
    if type(ts) not in (int, float):
        ts = _ms(ts)
    if ts > t["last_ts"]:
        t["last_ts"] = ts
    return t


def tool_stats(sid=None, src=None, base=None):
    """按工具名聚合 token / 积分，按 shell 程序名聚合执行次数。

    优先读索引扫描时存下的行（rows_b / rows_c）：旧路径逐个 STORE.get 把全库
    ctx 顶进 LRU（本机 22.6 s / 481 MB）。只有索引里没行的旧会话才现解。
    base 由调用方传入公开索引快照，避免重复取 STORE.sessions()。
    """
    targets = [STORE.by_id(sid)] if sid else _pick_src(src, base)
    tools, progs = {}, {}
    total_calls, total_credit = 0, 0.0
    cost_fn = pricing.cost_cny
    for s in targets:
        rc = s.get("rows_c")
        rb = s.get("rows_b")
        if rc is not None and rb is not None:
            s_id = s["id"]
            if isinstance(rc, G.CallRows):
                c_tool, c_pin, c_hit, c_pout = rc.tool, rc.pin, rc.hit, rc.pout
                c_cr, c_ts, c_cost = rc.credit, rc.ts, rc.cost
                for i in range(len(c_pin)):
                    name = c_tool[i] or "最终回答"
                    t = tools.get(name)
                    if t is None:
                        t = tools[name] = {"tool": name, "calls": 0, "credit": 0.0, "cost": 0.0,
                                           "pin": 0, "hit": 0, "pout": 0,
                                           "sids": set(), "last_ts": 0}
                    pin = c_pin[i]
                    hit = c_hit[i]
                    pout = c_pout[i]
                    cr = c_cr[i]
                    t["calls"] += 1
                    t["credit"] += cr
                    t["cost"] += c_cost[i]
                    t["pin"] += pin
                    t["hit"] += hit
                    t["pout"] += pout
                    t["sids"].add(s_id)
                    ts = c_ts[i]
                    if ts > t["last_ts"]:
                        t["last_ts"] = ts
                    total_calls += 1
                    total_credit += cr
            else:
                for c in rc:
                    name = c["tool"] or "最终回答"
                    t = tools.get(name)
                    if t is None:
                        t = tools[name] = {"tool": name, "calls": 0, "credit": 0.0, "cost": 0.0,
                                           "pin": 0, "hit": 0, "pout": 0,
                                           "sids": set(), "last_ts": 0}
                    pin = c["pin"]
                    hit = c["hit"]
                    pout = c["pout"]
                    cr = c["credit"]
                    t["calls"] += 1
                    t["credit"] += cr
                    t["cost"] += cost_fn(c["model"], pin, hit, pout) or 0.0
                    t["pin"] += pin
                    t["hit"] += hit
                    t["pout"] += pout
                    t["sids"].add(s_id)
                    ts = c["ts"]
                    if ts > t["last_ts"]:
                        t["last_ts"] = ts
                    total_calls += 1
                    total_credit += cr
            if isinstance(rb, G.BlockRows):
                b_p, b_k, b_c, b_n = rb.p, rb.k, rb.c, rb.n
                for i in range(len(b_p)):
                    p = b_p[i]
                    if not p or b_k[i] != "tool_result" or not b_c[i]:
                        continue
                    g = progs.get(p)
                    if g is None:
                        g = progs[p] = {"prog": p, "runs": 0, "chars": 0}
                    g["runs"] += 1
                    g["chars"] += b_n[i]
            else:
                for b in rb:
                    p = b.get("p")
                    if not p:
                        continue
                    if b["k"] != "tool_result" or not b["c"]:
                        continue
                    g = progs.get(p)
                    if g is None:
                        g = progs[p] = {"prog": p, "runs": 0, "chars": 0}
                    g["runs"] += 1
                    g["chars"] += b["n"]
            continue
        d = STORE.get(s["id"])
        for c in d["calls"]:
            _tool_acc_row(tools, s, c)
            total_calls += 1
            total_credit += c.get("credit") or 0
        for b in d["ctx"]:
            if b["k"] != "tool_result" or not b["c"]:
                continue
            if not any(x in b["l"] for x in SHELL_TOOLS):
                continue
            p = prog_of(b["c"])
            if not p:
                continue
            g = progs.get(p)
            if g is None:
                g = progs[p] = {"prog": p, "runs": 0, "chars": 0}
            g["runs"] += 1
            g["chars"] += b["n"]
    for t in tools.values():
        t["session_count"] = len(t["sids"])
        del t["sids"]
        t["rate"] = t["hit"] / t["pin"] if t["pin"] else 0
        t["credit"] = round(t["credit"], 2)
        t["last"] = fmt_ts(t["last_ts"], "%m-%d %H:%M", "")
    return {"tools": sorted(tools.values(), key=lambda x: -x["calls"]),
            "progs": sorted(progs.values(), key=lambda x: -x["runs"]),
            "sessions": len(targets), "total_calls": total_calls,
            "total_credit": round(total_credit, 2),
            "shell_runs": sum(g["runs"] for g in progs.values())}


TOOL_CACHE = OrderedDict()
TOOL_CACHE_TTL = 60


def tool_stats_cached(sid=None, refresh=False, src=None):
    """全库遍历较慢且结果稳定，缓存 60 秒（与会话索引同 TTL，支持指纹复用）。

    快照与聚合都在锁外完成；CALC_LOCK 只包 TOOL_CACHE 的读写，
    避免逐个解析旧会话或重算全库时把其它聚合请求堵在锁上。
    """
    key = (sid or "") + "|" + (src or "")
    now = time.time()
    # 单会话聚合只需轻索引即可定位，不必在冷启动时苦等全库 deep 扫描。
    base = STORE.sessions(light_ok=bool(sid))
    fp = None
    ent = None
    if not refresh:
        with CALC_LOCK:
            ent = TOOL_CACHE.get(key)
        if ent is not None and now - ent[0] < TOOL_CACHE_TTL:
            if ent[1] is base:
                with CALC_LOCK:
                    if TOOL_CACHE.get(key) is ent:
                        TOOL_CACHE.move_to_end(key)
                return ent[3]
            fp = _index_fingerprint(base)
            if ent[2] == fp:
                with CALC_LOCK:
                    if TOOL_CACHE.get(key) is ent:
                        TOOL_CACHE[key] = (now, base, fp, ent[3])
                        TOOL_CACHE.move_to_end(key)
                return ent[3]
    val = tool_stats(sid, src, base=base)
    if fp is None:
        fp = _index_fingerprint(base)
    with CALC_LOCK:
        cur = TOOL_CACHE.get(key)
        if not refresh and cur is not None and cur[1] is base and cur[2] == fp:
            TOOL_CACHE.move_to_end(key)
            return cur[3]
        TOOL_CACHE[key] = (now, base, fp, val)
        TOOL_CACHE.move_to_end(key)
        while len(TOOL_CACHE) > 8:
            TOOL_CACHE.popitem(last=False)
    return val


def tool_calls(sid, tool, offset=0, limit=40, src=None, by_cost=False):
    """某个工具的全部调用行（可跨会话）。WorkBuddy 按积分降序；
    纯外部平台没有积分，改按刊例价估算的成本降序，否则排序键全是 0。

    每行同时带 credit 与 cost，渲染层按行决定显示「X.XX 分」还是「≈¥X.XX」——
    混合视图里两种会话可能出现在同一个工具下，不能按视图一刀切。
    优先读索引行 rows_c，避免点进工具明细时把全库会话现解析一遍（23s -> 毫秒级）。
    """
    entries = []
    idx = 0
    for s in ([STORE.by_id(sid)] if sid else _pick_src(src)):
        rc = s.get("rows_c")
        if isinstance(rc, G.CallRows):
            c_tool, c_seq, c_turn = rc.tool, rc.seq, rc.turn
            c_cr, c_pin, c_hit, c_ts, c_cost = (
                rc.credit, rc.pin, rc.hit, rc.ts, rc.cost)
            s_id, s_ws = s["id"], s["ws"]
            for i in range(len(c_tool)):
                if (c_tool[i] or "最终回答") != tool:
                    continue
                cr, cost = c_cr[i], c_cost[i]
                metric = cost if by_cost else cr
                entries.append((-metric, idx, s_id, s_ws, c_seq[i], c_turn[i],
                                cr, c_pin[i], c_hit[i], c_ts[i], cost, i + 1))
                idx += 1
            continue
        calls = rc if rc is not None else STORE.get(s["id"])["calls"]
        s_id, s_ws = s["id"], s["ws"]
        for i, c in enumerate(calls):
            if (c.get("tool") or "最终回答") != tool:
                continue
            cr = c.get("credit") or 0
            cost = pricing.cost_cny(c.get("model"), c["pin"],
                                    c["hit"], c.get("pout")) or 0.0
            metric = cost if by_cost else cr
            entries.append((-metric, idx, s_id, s_ws, c["seq"], c.get("turn") or 0,
                            cr, c["pin"], c["hit"], c.get("ts") or 0, cost, i + 1))
            idx += 1
    total = len(entries)
    need = offset + limit
    if need < total:
        picked = heapq.nsmallest(need, entries)
    else:
        entries.sort()
        picked = entries
    rows = [{"sid": e[2], "ws": e[3], "seq": e[4], "turn": e[5],
             "credit": e[6], "pin": e[7], "hit": e[8], "ts": e[9],
             "cost": e[10], "href": "/s/%s/c/%d" % (e[2], e[11])}
            for e in picked[offset:offset + limit]]
    return rows, total


# ---------------------------------------------------------------- HTML 外观

# 设计令牌：分类色、语义色与主题。行内 style / SVG 一律引用变量，
# 深浅色只在 CSS 末尾的 media 里切换一次；估算值统一带 ≈ 前缀。
CSS = """
:root{
/* 让仍由浏览器绘制的控件（滚动条等）跟随页面明暗；日期 / 下拉已改为自绘 */
color-scheme:light;
/* 沿用原有舒适的暖调莫兰迪配色：浅白呼吸底 + 暖石顶栏/面板 + 暖宣纸卡片 + 暖燕麦凹槽，
   层次靠明度差与 10px 内嵌托盘间隔拉开，不再把顶栏和页面底做成同色灰。 */
--bg:#F4F3EF;--fg:#2C2C2A;--panel:#FAF9F6;--panel2:#FDFCF9;--track:#ECEAE3;
--line:#DFDDD5;--line2:#EAE8E0;--border:#CFCBC1;--muted:#5F5E5A;--faint:#888780;--dim:#B4B2A9;
--mosaic:#D9D6CC;
/* 主色是低饱和墨青，与五类数据色分开一档；文字链接用近墨灰，
   hover 才浮出墨青与细下划线，避免整页亮蓝/蓝紫的廉价感。 */
--accent:#2E7D74;--accent-d:#245F58;--accent-bg:#E8F2F0;--accent-fg:#1E5550;
--link:#3E4B4D;--link-h:#1D6C64;--rule:#C4D5D1;
--neg:#A32D2D;--neg2:#E24B4A;--neg-bg:#FCEBEB;--credit:#7A5326;
--warn:#C08A2E;--warn-bg:#F8EFE0;--warn-fg:#8A6220;--ok-bg:#E1F0EC;--ok-fg:#1F6155;
--part-bg:#ECEEF2;--part-fg:#59627A;--mark:#F2DFA0;
--p0:#1FA39A;--p1:#EF9F27;--p2:#3B82D6;
--p3:#8A63D2;--p4:#D26A9B;
/* 预计算各平台会话行与徽章莫兰迪配色，切平台时 0 次 color-mix 运行时重算 */
--pw0-bg:#ECF4F1;--pw0-bd:#C0D6CE;--pw0-bar:#68BFB8;--pw0-hbg:#E1F0EC;--pw0-hbd:#87BEB4;--pt0-bg:#DEEFEB;--pt0-bd:#ACD0C7;--pt0-fg:#24766F;
--pw1-bg:#F9F4E9;--pw1-bd:#E5D5B9;--pw1-bar:#F2BD6C;--pw1-hbg:#F9F0DF;--pw1-hbd:#DFBC84;--pt1-bg:#F9EEDC;--pt1-bd:#E6CFA7;--pt1-fg:#A57328;
--pw2-bg:#EEF2F5;--pw2-bd:#C5D0D8;--pw2-bar:#7BA9E0;--pw2-hbg:#E4ECF3;--pw2-hbd:#93B0CD;--pt2-bg:#E1EAF3;--pt2-bd:#B4C6D8;--pt2-fg:#356195;
--pw3-bg:#F3F0F5;--pw3-bd:#D3CAD8;--pw3-bar:#AF95DD;--pw3-hbg:#EDE9F3;--pw3-hbd:#B4A3CC;--pt3-bg:#EBE6F2;--pt3-bd:#CABED7;--pt3-fg:#664E92;
--pw4-bg:#F7F1F1;--pw4-bd:#E0CCCE;--pw4-bar:#DF9AB9;--pw4-hbg:#F5E9EC;--pw4-hbd:#D3A6B5;--pt4-bg:#F5E7EB;--pt4-bd:#DEC0C8;--pt4-fg:#935270;
/* 设置入口专用莫兰迪灰绿与方块开关手柄色：跟纯白主背景拉开，又比数据色低一档 */
--upd-bg:#E8EEE8;--upd-bd:#C9D6CB;--sw-knob:#fff;--sw-bar-on:#2E7D74;
--shadow:0 1px 2px #0000000a,0 2px 8px #00000008;
/* 卡片投影：温和暖灰阴影，把莫兰迪托盘与卡片轻轻托起一层 */
--shadow-card:0 1px 3px rgba(44,42,38,.05),0 6px 18px rgba(44,42,38,.055);
/* 交互缓动：起步利落、收尾缓，hover / 点击反馈共用这条曲线 */
--ease:cubic-bezier(.22,.68,.24,1);
/* 入场缓动：交互曲线起步过猛（前 20% 就走完大半），用在 0.5s 的入场
   动画上会看成「啪一下就结束」。入场改用整段都有可见变化的标准曲线。 */
--ease-in:cubic-bezier(.4,0,.2,1);
--page-motion-duration:.48s;
--page-motion-exit:cubic-bezier(.32,.03,.16,1);
--page-motion-ease:ease-in-out
}
*{box-sizing:border-box}
/* 固定预留滚动条槽位：短平台（如仅 1–2 条会话的 ZCode/Codex）与长平台（全部/WorkBuddy）
   切换或首屏解析时，居中容器 .wrap 不再因滚动条显隐左右横跳 7–8px。 */
html{scrollbar-gutter:stable}
body{margin:0;padding:0 0 84px;font:14px/1.65 system-ui,-apple-system,"Noto Sans CJK SC",sans-serif;color:var(--fg);background:var(--bg)}
/* 全局兜底：提示条 / 折叠内容等内联 <a> 原先落回浏览器默认亮蓝，
   统一为近墨灰 + 淡色细下划线；下面各组件再用更高特异性覆盖。 */
a{color:var(--link);text-decoration-color:var(--rule);text-underline-offset:3px}
a:hover{color:var(--link-h)}
.wrap{max-width:1120px;margin:0 auto;padding:0 26px}
header{background:var(--panel);border-bottom:1px solid var(--line);padding:16px 0 13px;margin-bottom:20px}
header:has(.cfg[open]){position:relative;z-index:25}
header:has(.datepick[open]){position:relative;z-index:26}
header:has(.upd-modal:target,.upd-result:target){position:relative;z-index:55}
header .wrap{display:grid;grid-template-columns:1fr auto;column-gap:24px;align-items:start}
.hd-top{display:contents}
.hdrow{display:contents}
.crumb{grid-column:1;grid-row:1;font-size:11.5px;color:var(--faint);margin:0 0 2px;line-height:1.35}
.crumb a{color:var(--link);text-decoration:none;text-underline-offset:3px}
.crumb a:hover{color:var(--link-h);text-decoration:underline;text-decoration-color:var(--rule)}
.crumb .sep{color:var(--dim);margin:0 6px}
h1{grid-column:1;grid-row:2;font-size:20px;font-weight:550;letter-spacing:-.01em;margin:0;line-height:1.35}
.hdrow h1{margin:0}
.sub{grid-column:1;grid-row:3;color:var(--muted);font-size:12px;margin:3px 0 0 0;text-align:left;max-width:none}
@media(max-width:720px){.sub{margin-left:0;text-align:left;max-width:none}}
/* 首页：平台切换与大标题同栏。这里自带一份分段控件样式，不依赖 CSS_INDEX
   片段是否加载；其余页面不渲染 .platbar，不受影响。 */
.sub.sub-wide{margin-left:0;text-align:left;max-width:none;margin-top:3px}
/* 页眉第 4 行：左侧时间范围、右侧平台切换，副标题下方左右对称 */
.timebar{grid-column:1;grid-row:4;justify-self:start;align-self:start;
 display:flex;align-items:center;flex-wrap:wrap;margin:9px 0 0 0}
.timebar .sfilt-g{justify-content:flex-start}
/* 平台切换与时间控件同排、右对齐 */
.platbar{grid-column:2;grid-row:4;justify-self:end;align-self:start;display:inline-flex;align-items:center;gap:8px;margin:9px 0 0 auto;flex-wrap:wrap}
.platbar .tb-lab{font-size:10.5px;letter-spacing:.06em;color:var(--faint)}
.platbar .tb-seg{display:inline-flex;background:var(--track);border-radius:999px;padding:2px;
 flex-wrap:wrap;justify-content:flex-end}
.platbar .tb-seg a,.platbar .tb-seg .off{display:inline-flex;align-items:center;gap:4px;padding:4px 10px 6px;border-radius:999px;font-size:10.5px;
 font-weight:500;color:var(--muted);white-space:nowrap}
.platbar .plat-ic{width:11px;height:11px;flex:none;color:var(--pc,currentColor);opacity:.85}
.platbar .tb-seg a.on .plat-ic{opacity:1}
.platbar .tb-seg .off .plat-ic{color:currentColor;opacity:.7}
.platbar .tb-seg a{position:relative;text-decoration:none;
 transition:background-color .28s var(--ease),color .28s var(--ease)}
.platbar .tb-seg a:hover{color:var(--link-h)}
.platbar .tb-seg a:active{background:var(--accent-bg);color:var(--accent-d)}
.platbar .tb-seg a.on{background:transparent;color:var(--accent-d);font-weight:500;box-shadow:none}
.plat-mark{position:absolute;inset:auto 9px 3px;height:2px;border-radius:2px;background:var(--pc,var(--accent));pointer-events:none}
/* 平台多、其中两个全称偏长：常规宽度一律显示全称，只有很窄的视口才换短名，
   免得把「大标题 + 平台」这一栏挤成两行；hover 的 title 始终给全称。 */
.platbar .pshort{display:none}
@media(max-width:900px){
 .platbar .pfull{display:none}
 .platbar .pshort{display:inline}
 .platbar .tb-seg a,.platbar .tb-seg .off{padding:4px 8px 6px}
}
/* 本机没有该平台的会话：不可点，靠 title 说明原因（无 X 会话记录） */
.platbar .tb-seg .off{color:var(--faint);opacity:.55;cursor:not-allowed;user-select:none}
@media(max-width:720px){
 header .wrap{display:flex;flex-direction:column;gap:8px}
 .hd-top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
 .hdrow{display:contents}
 .sub{order:2;margin-left:0}
 .timebar{order:3;margin:4px 0 0 0}
 .platbar{order:4;margin:4px 0 0 0}
 .crumb{margin-bottom:0}
}
/* 页眉右上角版本徽章与设置齿轮入口：收起时并排展示当前版本号与「⚙ 设置」按钮 */
/* 版本号与设置按钮下移到标题行（第 2 行）并垂直居中，不再飘在面包屑那一行 */
.updbox{display:inline-flex;align-items:center;gap:7px;
 grid-column:2;grid-row:2;justify-self:end;align-self:center}
.hd-ver{display:inline-flex;align-items:center;height:21px;padding:0 7px;
 border:1px solid var(--line);border-radius:6px;background:var(--panel2);
 color:var(--muted);font:10.5px/1 ui-monospace,SFMono-Regular,Consolas,monospace;
 font-variant-numeric:tabular-nums;white-space:nowrap;letter-spacing:.01em}
.cfg{position:relative;display:inline-block}
.cfg[open]{z-index:25}
.cfg-btn{display:inline-flex;align-items:center;gap:6px;height:28px;padding:0 11px 0 9px;
 border:1px solid var(--upd-bd);border-radius:7px;background:var(--upd-bg);
 box-shadow:var(--shadow);color:var(--fg);font-size:12.5px;font-weight:500;line-height:1;
 cursor:pointer;user-select:none;list-style:none;
 transition:border-color .2s var(--ease),background-color .2s var(--ease),color .2s var(--ease)}
.cfg-btn::-webkit-details-marker{display:none}
.cfg-gear{flex:none;width:16px;height:16px;color:var(--accent-d);
 transition:transform .28s var(--ease),color .2s var(--ease)}
.cfg:not([open])>.cfg-btn:hover{border-color:var(--accent);color:var(--accent-d)}
.cfg:not([open])>.cfg-btn:hover .cfg-gear{transform:rotate(36deg)}
.cfg[open]>.cfg-btn{border-color:var(--accent);background:var(--accent-bg);color:var(--accent-fg)}
.cfg[open]>.cfg-btn .cfg-gear{transform:rotate(60deg);color:var(--accent)}
.cfg[open]>.cfg-btn::before{content:"";position:fixed;inset:0;z-index:24;cursor:default}
.cfg-dot{width:6px;height:6px;border-radius:50%;background:var(--accent);
 box-shadow:0 0 0 2px var(--upd-bg);flex:none}
.cfg[open] .cfg-dot{box-shadow:0 0 0 2px var(--accent-bg)}
.cfg-pop{position:absolute;top:calc(100% + 8px);right:0;z-index:25;width:324px;
 max-width:calc(100vw - 32px);background:var(--panel2);border:1px solid var(--border);
 border-radius:14px;box-shadow:0 16px 40px rgba(0,0,0,.16),0 2px 8px rgba(0,0,0,.08);
 color:var(--fg);overflow:visible}
@keyframes cfgIn{from{opacity:0;transform:translateY(-6px) scale(.985)}to{opacity:1;transform:none}}
.cfg[open] .cfg-pop{animation:cfgIn .2s var(--ease) both}
.cfg-hd{display:flex;align-items:center;justify-content:space-between;gap:10px;
 padding:11px 14px 10px;background:var(--panel);border-bottom:1px solid var(--line);
 border-radius:13px 13px 0 0}
.cfg-title{font-size:13px;font-weight:600;color:var(--fg);letter-spacing:.01em}
.cfg-sec{padding:9px 8px 8px}
.cfg-sec+.cfg-sec{border-top:1px solid var(--line2)}
.cfg-lab{padding:0 8px 5px;font-size:10.5px;font-weight:600;letter-spacing:.06em;color:var(--faint)}
.cfg-item{display:flex;align-items:center;gap:9px;
 padding:7px 8px;border-radius:9px;color:var(--fg);text-decoration:none;
 transition:background-color .16s var(--ease),color .16s var(--ease)}
.cfg-item:hover{background:var(--track)}
.cfg-item:hover>.cfg-ic{color:var(--accent-d)}
.cfg-meta{display:flex;flex-direction:column;gap:2px;min-width:0;flex:1}
.cfg-name,.sw-t,.sw-link{font-size:12.5px;font-weight:500;color:var(--fg);line-height:1.35}
.sw-link{text-decoration:none;transition:color .16s var(--ease)}
.sw-link:hover{color:var(--accent-d)}
.cfg-sub{font-size:11px;color:var(--faint);line-height:1.35}
.cfg-link{display:flex;align-items:center;gap:9px;padding:7px 8px;border-radius:9px;
 text-decoration:none;color:var(--fg);
 transition:background-color .16s var(--ease),color .16s var(--ease)}
.cfg-link:hover{background:var(--track);color:var(--accent-d)}
.cfg-link:hover .cfg-name,.cfg-link:hover .cfg-ic,.cfg-link:hover .cfg-ar{color:var(--accent-d)}
.cfg-row{padding:6px 8px}
.cfg-row .cfg-name{font-size:12px;font-weight:450}
.cfg-ic{flex:none;color:var(--faint);transition:color .16s var(--ease)}
.cfg-tail{margin-left:auto;flex:none;display:inline-flex;align-items:center;gap:5px;
 font-size:11px;color:var(--faint);white-space:nowrap}
.cfg-ar{font-size:15px;line-height:1;color:var(--dim);transition:color .16s var(--ease)}
.cfg-tag{display:inline-flex;align-items:center;gap:4px;padding:1px 7px;border-radius:999px;
 font-size:10.5px;font-weight:500;background:var(--accent-bg);color:var(--accent-fg)}
.cfg-ft{display:flex;align-items:center;justify-content:space-between;gap:12px;
 padding:8px 14px;background:var(--panel);border-top:1px solid var(--line);
 border-radius:0 0 13px 13px;font-size:11.5px}
.cfg-ft-a{color:var(--muted);text-decoration:none;transition:color .16s var(--ease)}
.cfg-ft-a:hover{color:var(--accent-d)}
.cfg-ft-a.cfg-danger:hover{color:var(--neg)}
/* 开关：有竖柄的方块风格，轨道与滑块均用利落小圆角方块，滑块内置居中竖柄指示状态 */
.sw{display:inline-flex;align-items:center;text-decoration:none;white-space:nowrap}
.cfg-item.sw{display:flex;white-space:normal}
.sw:hover .sw-t{color:var(--accent-d)}
.sw:not(.sw-dis):hover .sw-tg{border-color:var(--accent)}
.sw-tg{position:relative;display:inline-block;flex:none;width:36px;height:20px;border-radius:5px;
 background:var(--track);border:1px solid var(--border);
 box-shadow:inset 0 1px 2px rgba(0,0,0,.07);
 transition:background-color .2s var(--ease),border-color .2s var(--ease)}
.sw-tg i{position:absolute;left:2px;top:2px;width:14px;height:14px;border-radius:3px;
 background:var(--sw-knob);border:1px solid var(--border);
 box-shadow:0 1px 2px rgba(0,0,0,.14);
 transition:transform .2s var(--ease),background-color .2s var(--ease),border-color .2s var(--ease)}
.sw-tg i::after{content:"";position:absolute;left:50%;top:2px;bottom:2px;width:2px;
 transform:translateX(-50%);border-radius:1px;background:var(--faint);
 transition:background-color .2s var(--ease)}
.sw.on .sw-tg{background:var(--accent);border-color:var(--accent);box-shadow:inset 0 1px 2px rgba(0,0,0,.12)}
.sw.on .sw-tg i{transform:translateX(16px);border-color:transparent;box-shadow:0 1px 3px rgba(0,0,0,.22)}
.sw.on .sw-tg i::after{background:var(--sw-bar-on)}
.sw-dis{cursor:not-allowed;opacity:.55}
.sw-dis:hover{background:transparent}
.perf-main{display:inline-flex;align-items:center;gap:5px}
.perf-dot{width:5px;height:5px;border-radius:50%;background:var(--accent);flex:none}
.tip-wrap{position:relative;display:inline-flex;align-items:center;outline:none}
.tip-ic{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;
 border-radius:50%;border:1px solid var(--border);background:var(--track);color:var(--faint);
 font-size:10px;font-weight:600;line-height:1;cursor:help;user-select:none;
 transition:border-color .16s var(--ease),color .16s var(--ease),background-color .16s var(--ease)}
.tip-wrap:hover .tip-ic,.tip-wrap:focus-within .tip-ic{border-color:var(--accent);color:var(--accent);background:var(--accent-bg)}
.tip-pop{position:absolute;top:calc(100% + 9px);left:-92px;width:288px;max-width:calc(100vw - 56px);
 padding:10px 12px;border-radius:9px;background:var(--panel);border:1px solid var(--border);
 box-shadow:0 8px 24px rgba(0,0,0,.16);color:var(--muted);font-size:11.5px;line-height:1.65;
 white-space:normal;text-align:left;z-index:40;opacity:0;visibility:hidden;pointer-events:none;
 transform:translateY(-4px);transition:opacity .16s var(--ease),transform .16s var(--ease),visibility .16s}
.tip-pop::before{content:"";position:absolute;top:-5px;left:95px;width:8px;height:8px;
 background:var(--panel);border-left:1px solid var(--border);border-top:1px solid var(--border);
 transform:rotate(45deg)}
.tip-pop::after{content:"";position:absolute;top:-11px;left:0;right:0;height:12px}
.tip-pop code{font-family:ui-monospace,monospace;font-size:11px;background:var(--track);
 color:var(--accent-d);padding:0 4px;border-radius:3px}
.tip-wrap:hover .tip-pop,.tip-wrap:focus-within .tip-pop{opacity:1;visibility:visible;pointer-events:auto;transform:none}
/* 手动检查更新药丸：跟版本号 code 块统一成灰底 + 细边框，有新版本时填实主色 */
.upd-ver{display:inline-flex;align-items:center;flex:none;padding:3px 10px;
 border:1px solid var(--upd-bd);border-radius:6px;background:var(--track);
 color:var(--accent-d);font-size:11.5px;font-weight:500;text-decoration:none;white-space:nowrap;
 transition:background-color .2s var(--ease),color .2s var(--ease),
 border-color .2s var(--ease)}
.upd-ver:hover{background:var(--accent);color:var(--bg);border-color:var(--accent)}
.upd-ver.upd-new{background:var(--accent);color:var(--bg);border-color:var(--accent);font-weight:600}
/* 当前版本只是设置顶栏的状态说明，用最轻的一档 */
.upd-cur{font-size:11.5px;color:var(--faint);font-variant-numeric:tabular-nums;white-space:nowrap}
/* 确认层：:target 显隐，遮罩与「取消」都是 href="#" 清掉 fragment 即收起，零脚本。
   遮罩单独成层（可点空白关闭），背景轻模糊；卡片只做一次轻微上浮，收尾克制。 */
.upd-modal{display:none;position:fixed;inset:0;z-index:30;
 align-items:center;justify-content:center;padding:20px}
.upd-modal:target{display:flex}
/* 检查结果浮窗：与确认层同款 :target 显隐，共用 .upd-scrim/.upd-card 皮肤 */
.upd-result{display:none;position:fixed;inset:0;z-index:31;
 align-items:center;justify-content:center;padding:20px}
.upd-result:target{display:flex}
.upd-scrim{position:absolute;inset:0;background:#0009;
 backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);
 animation:updFade .26s ease both}
.upd-card{position:relative;z-index:1;width:min(100%,392px);
 background:var(--panel2);border:1px solid var(--border);border-radius:16px;
 padding:24px 26px 20px;color:var(--fg);
 box-shadow:0 22px 60px #0004,0 2px 10px #0002,inset 0 1px 0 #ffffff66;
 animation:updRise .3s var(--ease-in) both}
@keyframes updFade{from{opacity:0}to{opacity:1}}
@keyframes updRise{from{opacity:0;transform:translateY(10px) scale(.98)}
 to{opacity:1;transform:none}}
.upd-eyebrow{display:flex;align-items:center;gap:7px;font-size:10.5px;
 letter-spacing:.14em;color:var(--accent-fg)}
.upd-dot{width:7px;height:7px;border-radius:50%;background:var(--accent);
 box-shadow:0 0 0 3px var(--accent-bg);flex:none}
.upd-title{font-size:17px;font-weight:600;line-height:1.4;
 margin:11px 0 8px;color:var(--fg)}
.upd-card p{font-size:12.5px;line-height:1.85;color:var(--muted);margin:0}
.upd-acts{display:flex;gap:9px;justify-content:flex-end;
 margin-top:20px;padding-top:16px;border-top:1px solid var(--line2)}
.upd-acts .btn{font-size:12px;padding:6px 16px;border-radius:8px;
 min-width:78px;text-align:center}
@media(prefers-reduced-motion:reduce){
 .sw-tg,.sw-tg i,.sw-tg i::after,.cfg-gear{transition:none}
 .cfg[open] .cfg-pop,.upd-scrim,.upd-card{animation:none}}
.badge{display:inline-block;font-size:10.5px;color:var(--ok-fg);background:var(--ok-bg);border-radius:9px;padding:0 8px;line-height:17px;margin-left:8px;vertical-align:2px}
h2{font-size:13px;font-weight:500;margin:24px 0 9px;padding-bottom:6px;border-bottom:1px solid var(--line);color:var(--fg)}
h2 small{font-weight:400;color:var(--dim);font-size:11.5px;margin-left:8px}
h3{font-size:12.5px;font-weight:500;margin:18px 0 7px;color:var(--fg)}
/* KPI 是一条连续数字带：1px 网格间隙露出底色当分隔线，换行也自动对齐，
   不再是一排各自带阴影的小方块。首页 hero 再覆盖成无边界版本。
   列宽不用等分：由 kpi() 按每格「文字宽度估算」算出 fr 表（--kcols），
   两位数的「会话」不会占掉和九位 token 一样的位置。 */
.kpi{display:grid;grid-template-columns:var(--kcols,repeat(6,minmax(0,1fr)));gap:1px;
 background:var(--line2);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin-bottom:16px;box-shadow:var(--shadow-card)}
.kpi div{background:var(--panel2);padding:10px 14px;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:2px}
.kpi b{display:block;font-size:18px;font-weight:550;line-height:1.35;letter-spacing:-.02em;
 font-variant-numeric:tabular-nums;white-space:nowrap}
/* 独立 KPI 带（如 /stats）切入时数字轻量上浮入场，带细微错峰；结束后释放合成层。 */
@keyframes tt-kpi-in{from{opacity:.18;transform:translateY(8px)}to{opacity:1;transform:none}}
.kpi b.kpi-value{animation:tt-kpi-in .46s var(--ease-in) backwards}
.kpi>div:nth-child(2) b.kpi-value{animation-delay:.02s}
.kpi>div:nth-child(3) b.kpi-value{animation-delay:.04s}
.kpi>div:nth-child(4) b.kpi-value{animation-delay:.06s}
.kpi>div:nth-child(5) b.kpi-value{animation-delay:.08s}
.kpi>div:nth-child(6) b.kpi-value{animation-delay:.1s}
.kpi>div:nth-child(n+7) b.kpi-value{animation-delay:.12s}
.hero .kpi b.kpi-value{animation:none}
.kpi span{font-size:12.5px;line-height:1.4;letter-spacing:.015em;color:var(--muted);
 display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* KPI 标签前的小图标盒：选择器特异性高于 .kpi span，确保 inline-flex 与间距生效 */
.kpi .kpi-lb{display:inline-flex;align-items:center;justify-content:center;gap:9px;
 vertical-align:middle;max-width:100%}
.kpi .kpi-ic{display:inline-flex;align-items:center;justify-content:center;flex:none;
 width:20px;height:20px;border-radius:6px;background:var(--track);
 color:var(--kc,var(--accent-d))}
.kpi .kpi-ic svg{width:12px;height:12px;display:block}
.hero .kpi .kpi-ic{width:20px;height:20px;border-radius:6px}
@media(max-width:980px){.kpi{grid-template-columns:repeat(auto-fit,minmax(140px,1fr))}.kpi .kpi-span{grid-column:auto!important}}
@media(max-width:640px){.kpi{grid-template-columns:repeat(2,minmax(0,1fr))}}
.compose{display:flex;height:19px;border-radius:5px;overflow:hidden;background:var(--track);margin-bottom:6px}
.compose i{display:block;height:100%;transform-origin:left center;animation:tt-bar .62s var(--ease-in) backwards}
@keyframes tt-bar{from{transform:scaleX(.02)}}
.legend{font-size:11px;color:var(--muted);margin-bottom:12px;display:flex;gap:12px;flex-wrap:wrap}
.legend span{display:inline-flex;align-items:center;gap:5px}
.legend i{display:inline-block;width:9px;height:9px;border-radius:2px}
.legend b{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px;vertical-align:-1px}
.note{background:var(--accent-bg);border-left:2px solid var(--accent);padding:9px 13px;border-radius:0 7px 7px 0;font-size:12px;color:var(--accent-fg);margin-bottom:16px}
.warn{background:var(--warn-bg);border-left:2px solid var(--warn);padding:9px 13px;border-radius:0 7px 7px 0;font-size:12px;color:var(--credit);margin-bottom:16px}
.fine{color:var(--faint);font-size:11px}
/* 检索区：无外框、单行——匹配方式 / 范围在左，输入框吃掉剩余宽度，按钮贴右。
   窄屏放不下时 sb-main 整体折到下一行，不会把输入框压成一条缝。 */
form.searchbox{display:flex;flex-direction:row;align-items:center;gap:10px;
 flex-wrap:wrap;background:transparent;border:0;padding:0;margin:0 0 18px}
.sb-tools{display:flex;align-items:center;gap:9px;flex-wrap:wrap;flex:none}
.sb-main{display:flex;gap:8px;align-items:center;flex:1 1 340px;min-width:0;flex-wrap:nowrap}
form.searchbox input[type=text],form.searchbox input[type=password]{flex:1;min-width:220px;padding:11px 16px;
 border:1px solid transparent;border-radius:11px;font:13px inherit;
 background:var(--track);color:var(--fg);box-shadow:inset 0 1px 2px #0000000a;
 transition:border-color .28s var(--ease),background-color .28s var(--ease),box-shadow .28s var(--ease)}
form.searchbox input[type=text]::placeholder{color:var(--faint)}
form.searchbox input[type=text]:focus,form.searchbox input[type=password]:focus{outline:none;border-color:var(--accent);background:var(--bg);box-shadow:0 0 0 3px var(--accent-bg)}
/* 自绘下拉：原生 <select> 的弹层由浏览器绘制，黑边 / 直角改不掉；
   details + 链接菜单零脚本，圆角、阴影、选中态都可控。 */
.sb-lab{font-size:10.5px;color:var(--faint);font-weight:500;letter-spacing:.03em}
.pick{position:relative;display:inline-block}
.pick>summary{display:flex;align-items:center;list-style:none;cursor:pointer;
 padding:6px 28px 6px 12px;border:1px solid transparent;border-radius:999px;
 background:var(--track);color:var(--muted);font-size:11px;position:relative;user-select:none}
.pick>summary::-webkit-details-marker{display:none}
.pick>summary::after{content:"";position:absolute;right:11px;top:50%;width:6px;height:6px;
 border-right:1.4px solid currentColor;border-bottom:1.4px solid currentColor;
 transform:translateY(-70%) rotate(45deg);transition:transform .24s var(--ease)}
.pick[open]>summary::after{transform:translateY(-30%) rotate(-135deg)}
.pick>summary:hover{border-color:var(--line);color:var(--fg)}
.pick[open]>summary{border-color:var(--accent);color:var(--fg);background:var(--bg)}
.pickmenu{position:absolute;z-index:30;top:calc(100% + 5px);left:0;
 min-width:max(100%,150px);padding:5px;background:var(--panel);
 border:1px solid var(--line);border-radius:11px;
 box-shadow:0 10px 28px #00000024,0 2px 6px #00000014;
 display:flex;flex-direction:column;gap:1px}
.pickmenu a{padding:7px 11px;border-radius:7px;color:var(--fg);
 text-decoration:none;font-size:12px;white-space:nowrap}
.pickmenu a:hover{background:var(--accent-bg);color:var(--accent-fg)}
.pickmenu a.on{background:var(--accent);color:var(--bg);font-weight:500}
@keyframes pick-in{from{opacity:0;transform:translateY(-5px)}to{opacity:1;transform:none}}
.pick[open] .pickmenu{animation:pick-in .28s var(--ease-in) backwards}
.modepick{display:inline-flex;gap:2px;background:var(--track);border-radius:999px;padding:3px}
.modepick label{position:relative;cursor:pointer}
.modepick input{position:absolute;opacity:0;width:0;height:0}
.modepick label>span{display:block;padding:5px 14px;border-radius:999px;font-size:11px;
 color:var(--muted);transition:background-color .28s var(--ease),color .28s var(--ease),box-shadow .28s var(--ease)}
.modepick input:checked + span{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
.modepick input:focus-visible + span{outline:2px solid var(--accent);outline-offset:2px}
form.searchbox button{background:var(--accent);color:var(--panel2);border:1px solid var(--accent);
 padding:10px 22px;border-radius:11px;font:12px inherit;font-weight:500;box-shadow:0 1px 2px rgba(44,42,38,.12),0 3px 10px color-mix(in srgb,var(--accent) 22%,transparent)}
form.searchbox button:hover{background:var(--link-h);border-color:var(--link-h);color:var(--bg)}
/* 自绘日期选择：原生 <input type=date> 的日历弹层由浏览器绘制，
   那圈直角黑边是浏览器 UI 层，color-scheme 只能改配色、改不掉边框。
   改成 details + 链接日历：零脚本，圆角 / 阴影 / 选中态完全可控。 */
.datepick{position:relative;display:inline-block}
.datepick[open]{z-index:40}
.datepick>summary{list-style:none;cursor:pointer;padding:6px 12px;
 border:1px solid transparent;border-radius:999px;background:var(--track);
 color:var(--muted);font-size:11px;white-space:nowrap;user-select:none;
 font-variant-numeric:tabular-nums;line-height:1.5}
.datepick>summary::-webkit-details-marker{display:none}
.datepick>summary:hover{border-color:var(--line);color:var(--fg)}
.datepick[open]>summary{border-color:var(--accent);color:var(--fg);background:var(--bg)}
.calpop{position:absolute;z-index:40;top:calc(100% + 6px);left:0;width:226px;
 padding:10px;background:var(--panel);border:1px solid var(--line);
 border-radius:11px;box-shadow:0 10px 28px #00000024,0 2px 6px #00000014;
 animation:pick-in .24s var(--ease-in) backwards}
.calhd{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}
.calhd b{font-size:11.5px;font-weight:600}
.calhd a{display:inline-flex;align-items:center;justify-content:center;
 width:22px;height:22px;border-radius:6px;color:var(--muted);text-decoration:none;font-size:15px}
.calhd a:hover{background:var(--accent-bg);color:var(--accent-fg)}
.calgrid{display:grid;grid-template-columns:repeat(7,1fr);gap:2px}
.calw,.cald{display:flex;align-items:center;justify-content:center;height:26px;
 font-size:11px;border-radius:6px}
.calw{color:var(--faint);font-size:10px}
.cald{color:var(--fg);text-decoration:none;font-variant-numeric:tabular-nums}
.cald:hover{background:var(--accent-bg);color:var(--accent-fg)}
.cald.out{color:var(--dim);opacity:.55}
.cald.today{box-shadow:inset 0 0 0 1px var(--accent)}
.cald.on{background:var(--accent);color:var(--bg);font-weight:600}
.cald.on:hover{background:var(--accent-d);color:var(--bg)}
.calft{display:flex;justify-content:space-between;margin-top:8px;padding-top:7px;
 border-top:1px solid var(--line2)}
.calft a{font-size:11px;color:var(--link);text-decoration:none}
.calft a:hover{color:var(--link-h)}
.sb-sep{color:var(--faint);font-size:11px}
.sfilt{display:flex;align-items:center;gap:8px 10px;flex-wrap:wrap;margin:-8px 0 14px;
 padding:8px 12px;border:1px solid var(--line2);border-radius:10px;background:var(--panel2)}
.sfilt-g{display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap}
.sfilt-sep{width:1px;height:14px;background:var(--line);flex:none}
.pick.on>summary,.datepick.on>summary{border-color:var(--accent);color:var(--accent-fg);background:var(--accent-bg);font-weight:500}
.pick-custom{display:flex;align-items:center;gap:4px;margin-top:4px;padding-top:5px;border-top:1px solid var(--line2)}
.pick-custom input{width:64px;height:26px;padding:0 6px;border:1px solid var(--line);border-radius:6px;
 background:var(--bg);color:var(--fg);font:11.5px inherit;font-variant-numeric:tabular-nums}
.pick-custom input:focus{outline:none;border-color:var(--accent)}
.pick-custom button{height:26px;padding:0 9px;border-radius:6px;font-size:11px;background:var(--accent);
 color:var(--bg);border-color:var(--accent)}
.pick-custom button:hover{background:var(--link-h);border-color:var(--link-h);color:var(--bg)}
.tquick{display:inline-flex;background:var(--track);border-radius:999px;padding:2px}
.tquick a{padding:3px 9px;border-radius:999px;font-size:11px;color:var(--muted);text-decoration:none;
 white-space:nowrap;transition:background-color .2s var(--ease),color .2s var(--ease)}
.tquick a:hover{color:var(--link-h)}
.tquick a.on{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
.sfilt-reset{margin-left:auto;font-size:11px;color:var(--muted);text-decoration:none;padding:3px 10px;
 border:1px solid var(--line);border-radius:999px;white-space:nowrap}
.sfilt-reset:hover{color:var(--link-h);border-color:var(--accent)}
button,.btn{display:inline-block;padding:6px 13px;border:1px solid var(--border);border-radius:7px;background:var(--bg);color:var(--fg);font:12px inherit;text-decoration:none;cursor:pointer}
button:hover,.btn:hover{border-color:var(--accent);color:var(--link-h);background:var(--accent-bg)}
.btn.on{background:var(--accent);color:var(--bg);border-color:var(--accent)}
.tabs{display:flex;gap:6px;margin:14px 0;flex-wrap:wrap}
.row{display:grid;grid-template-columns:var(--cols,1fr);align-items:center;gap:9px;padding:7px 11px;border:1px solid var(--line);border-radius:7px;margin-bottom:4px;background:var(--panel2);color:var(--fg);font-size:12px;contain:layout style;content-visibility:auto;contain-intrinsic-size:auto 38px}
.row.srow{display:block;padding:9px 12px;content-visibility:auto;contain-intrinsic-size:auto 96px}
@media(max-width:760px){.row{grid-template-columns:1fr auto!important;gap:6px;flex-wrap:wrap}.row .grow{grid-column:1/-1}}
.row:hover{border-color:var(--accent);background:var(--panel);color:var(--fg);box-shadow:var(--shadow)}
.row .grow{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row a,.row a:visited{color:var(--link);text-decoration:none;text-underline-offset:3px}
.row a:hover{color:var(--link-h);text-decoration:underline;text-decoration-color:var(--rule)}
.row .num{font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.row .num.credit{color:var(--credit);font-weight:500}
.row.bad{border-left:3px solid var(--neg2)}
.row.warn2{border-left:3px solid var(--warn)}
.attrib{margin:0 0 16px;border:1px solid var(--line);border-radius:9px;
 background:var(--panel2);overflow:hidden}
.attrib>summary{list-style:none;cursor:pointer;display:flex;flex-wrap:wrap;
 align-items:center;gap:5px;padding:8px 12px;font-size:12px;color:var(--muted)}
.attrib>summary::-webkit-details-marker{display:none}
.attrib>summary::before{content:"▸";color:var(--faint);font-size:10px}
.attrib[open]>summary::before{content:"▾"}
.attrib>summary b{color:var(--fg);font-weight:600}
.attrib>summary small{margin-left:auto;color:var(--faint);font-size:11px}
.attrib-in{padding:0 12px 10px}
.attrib .row{background:var(--bg);border-color:var(--line2)}
.attrib .row:hover{border-color:var(--line2);background:var(--bg)}
.attrib .row.hd{background:none;border-color:transparent;padding:1px 11px;
 margin-bottom:2px;font-size:10.5px;color:var(--faint)}
.attrib .row.hd .num{font-size:10.5px;color:var(--faint)}
.idx{color:var(--faint);font-size:11.5px;min-width:38px;font-variant-numeric:tabular-nums}
.bar{height:9px;background:var(--track);border-radius:3px;overflow:hidden;display:flex;min-width:60px}
.bar i{display:block;height:100%}
.bar .h{background:var(--accent)}.bar .m{background:var(--warn)}
a:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.trow{display:grid;grid-template-columns:56px 44px 56px 82px 76px 64px 68px 68px;gap:7px;padding:5px 9px;border-bottom:1px solid var(--line2);font-size:11.5px;contain:layout style}
.trow.hd{color:var(--muted);font-weight:500;background:var(--panel)}
.trow .num{text-align:right;font-variant-numeric:tabular-nums}
.chip{display:inline-block;font-size:10.5px;padding:0 7px;border-radius:9px;line-height:17px;white-space:nowrap}
.chip.hit{background:var(--accent-bg);color:var(--accent-d)}.chip.miss{background:var(--warn-bg);color:var(--warn-fg)}
.chip.part{background:var(--part-bg);color:var(--part-fg)}.chip.none{background:var(--track);color:var(--faint)}
.chip.cold{background:var(--neg-bg);color:var(--neg)}
.chip.t{background:var(--track);color:var(--muted)}
/* 轮来源标签：真人输入用实心主色，其余按来源淡底区分 */
.chip.ku{background:var(--accent);color:var(--bg);font-weight:600}
.chip.kt{background:var(--warn-bg);color:var(--warn-fg)}
.chip.kc{background:var(--part-bg);color:var(--part-fg)}
.chip.ki,.chip.ko{background:var(--track);color:var(--muted)}
/* 会话列表：子代理会话与其派生主会话；平台徽章自带线性 logo 与低饱和同系底色 */
.chip.ks{background:var(--part-bg);color:var(--part-fg)}
.chip.km{background:var(--accent-bg);color:var(--accent-fg)}
.chip.plat-tag{display:inline-flex;align-items:center;gap:4px;padding:0 7px 0 5px;height:18px;
 line-height:1;border-radius:999px;font-weight:500;letter-spacing:.01em;vertical-align:middle;
 background:var(--pt-bg,var(--part-bg));border:1px solid var(--pt-bd,var(--line));color:var(--pt-fg,var(--part-fg))}
.chip.plat-tag .plat-ic{width:11px;height:11px;flex:none;opacity:.92}
[data-plat="workbuddy"]{--pc:var(--p0);--pt-bg:var(--pt0-bg);--pt-bd:var(--pt0-bd);--pt-fg:var(--pt0-fg)}
[data-plat="zcode"]{--pc:var(--p1);--pt-bg:var(--pt1-bg);--pt-bd:var(--pt1-bd);--pt-fg:var(--pt1-fg)}
[data-plat="codex"]{--pc:var(--p2);--pt-bg:var(--pt2-bg);--pt-bd:var(--pt2-bd);--pt-fg:var(--pt2-fg)}
[data-plat="dsh"]{--pc:var(--p3);--pt-bg:var(--pt3-bg);--pt-bd:var(--pt3-bd);--pt-fg:var(--pt3-fg)}
[data-plat="antigravity"]{--pc:var(--p4);--pt-bg:var(--pt4-bg);--pt-bd:var(--pt4-bd);--pt-fg:var(--pt4-fg)}
/* 块类型标签：与全库画像图例 / 上下文趋势带共用 --p0..--p4，
   tool_result / injected / user / tool_call / assistant 各一色，深浅主题自动跟随。
   color-mix 只把 16% 的主色混进面板底色做背景，文字用 72% 主色混近墨色，
   保证浅色主题下也够对比；前面留 var(--track) 兜底不支持 color-mix 的浏览器。 */
.chip.bk0{background:var(--track);background:color-mix(in srgb,var(--p0) 16%,var(--panel));
 color:var(--muted);color:color-mix(in srgb,var(--p0) 72%,var(--fg))}
.chip.bk1{background:var(--track);background:color-mix(in srgb,var(--p1) 16%,var(--panel));
 color:var(--muted);color:color-mix(in srgb,var(--p1) 72%,var(--fg))}
.chip.bk2{background:var(--track);background:color-mix(in srgb,var(--p2) 16%,var(--panel));
 color:var(--muted);color:color-mix(in srgb,var(--p2) 72%,var(--fg))}
.chip.bk3{background:var(--track);background:color-mix(in srgb,var(--p3) 16%,var(--panel));
 color:var(--muted);color:color-mix(in srgb,var(--p3) 72%,var(--fg))}
.chip.bk4{background:var(--track);background:color-mix(in srgb,var(--p4) 16%,var(--panel));
 color:var(--muted);color:color-mix(in srgb,var(--p4) 72%,var(--fg))}
/* 多选种类下拉：勾标记让「已选中的多类」一眼可辨，不再像单选 */
.pickmenu a.on::before{content:"✓";margin-right:6px;font-weight:600}
.row.subagent{border-left:2px solid var(--p3)}
/* 首页子代理树：父行下缩进挂载，纯 details 折叠，零脚本 */
.subtree{margin:2px 0 7px 16px;padding-left:14px;border-left:1px solid var(--line2)}
.subtree>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:8px;font-size:10.5px;color:var(--faint);padding:3px 0 5px}
.subtree>summary::-webkit-details-marker{display:none}
.subtree>summary .st-n:before{content:"▸ ";color:var(--p3)}
.subtree[open]>summary .st-n:before{content:"▾ "}
.subtree>summary .st-h{margin-left:auto}
.subtree[open]>summary .st-h{font-size:0}
.subtree[open]>summary .st-h:after{content:"收起";font-size:10px}
.subtree .row.subagent{margin-bottom:3px;background:var(--panel2)}
.subtree .row .branch{color:var(--p3);font-weight:600;margin-right:6px}
.row .grow>.chip{margin-right:7px;vertical-align:1px}
.row .grow>.chip.plat-tag{vertical-align:middle}
.session-row .shead{display:flex;align-items:center;gap:7px;min-width:0}
.session-row .shead>.chip,.session-row .shead>.branch{flex:none;margin-right:0}
.session-row .shead>b{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.note .chip{margin-right:9px;vertical-align:1px}
.cmd{display:block;font:11px/1.5 ui-monospace,"Noto Sans Mono CJK SC",monospace;color:var(--muted);word-break:break-all;margin-top:3px}
.pager{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:16px 0 6px;font-size:12px;color:var(--muted)}
.pager .info{margin:0 8px;font-variant-numeric:tabular-nums}
.pager .btn{min-width:64px;text-align:center}
.pager .btn.off{opacity:.35;pointer-events:none}
.pager .pgset{display:inline-flex;align-items:center;gap:3px;flex-wrap:wrap}
.pager .pg{display:inline-flex;align-items:center;justify-content:center;
 min-width:26px;height:24px;padding:0 7px;border:1px solid var(--line2);
 border-radius:6px;color:var(--link);text-decoration:none;
 font-variant-numeric:tabular-nums;white-space:nowrap}
.pager .pg:hover{background:var(--track);border-color:var(--upd-bd)}
.pager .pg.on{background:var(--accent);border-color:var(--accent);
 color:var(--bg);font-weight:600}
.pager .pg.off{opacity:.35;pointer-events:none}
.pager .pg-gap{color:var(--dim);padding:0 2px;user-select:none}
.pager .pgjump{display:inline-flex;align-items:center;gap:5px;margin-left:4px}
.pager .pgjump input{width:58px;height:24px;padding:0 6px;border:1px solid var(--line2);
 border-radius:6px;background:var(--panel2);color:var(--fg);font:inherit;
 font-variant-numeric:tabular-nums}
.pager .pgjump button{height:24px;padding:0 9px;border:1px solid var(--line2);
 border-radius:6px;background:var(--panel2);color:var(--fg);font:inherit;cursor:pointer}
.pager .pgjump button:hover{background:var(--track)}
pre.text{margin:12px 0;padding:13px 15px;background:var(--panel);border:1px solid var(--line);border-radius:8px;
  font:12px/1.7 ui-monospace,"Noto Sans Mono CJK SC",monospace;white-space:pre-wrap;word-break:break-word;overflow:auto;max-height:70vh}
mark{background:var(--mark);color:var(--fg);padding:0 1px;border-radius:2px}
.snip{font:11.5px/1.6 ui-monospace,"Noto Sans Mono CJK SC",monospace;color:var(--muted);
  background:var(--panel);border-radius:5px;padding:6px 9px;margin-top:4px;word-break:break-word}
.split{display:flex;align-items:center;gap:8px;font-size:11px;color:var(--warn-fg);margin:10px 0}
.split:before,.split:after{content:"";flex:1;height:1px;background:var(--warn);opacity:.5}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{text-align:left;padding:6px 9px;border-bottom:1px solid var(--line2);font-variant-numeric:tabular-nums}
th{color:var(--muted);font-weight:500;font-size:11.5px;background:var(--panel)}
td.r,th.r{text-align:right}
footer{margin-top:26px;padding-top:10px;border-top:1px solid var(--line2);font-size:11px;color:var(--dim);display:flex;gap:14px;flex-wrap:wrap}
.foot-copy{font-size:10.5px;color:var(--faint)}
/* 品牌签名与左侧说明文字隔离：细竖线 + 自动外边距推到右侧，
   项目名等宽加粗、版本号做细边框胶囊，不靠大字或高饱和抢主内容。 */
.foot-brand{display:inline-flex;align-items:center;gap:9px;margin-left:auto;
 padding-left:16px;border-left:1px solid var(--border);white-space:nowrap}
.foot-brand b{font:600 12px/1.3 ui-monospace,"Noto Sans Mono CJK SC",monospace;
 letter-spacing:.04em;color:var(--fg)}
.foot-brand i{font:500 10.5px/1.4 ui-monospace,"Noto Sans Mono CJK SC",monospace;
 font-style:normal;color:var(--accent-fg);background:var(--accent-bg);
 border:1px solid var(--rule);border-radius:999px;padding:1px 9px}
footer a{color:var(--faint);text-decoration:none}
.foot-stop{margin-left:10px}
.foot-stop a:hover{color:var(--credit)}
footer a:hover{color:var(--link-h)}
/* 更新提示：只在真的查到新版本时出现，一条可点的窄条，不占固定高度。
   没有新版时 update_banner() 返回空串，整条 CSS 不产生任何盒子。 */
.upd{display:flex;align-items:center;gap:9px;margin:0 0 14px;padding:8px 12px;
 border:1px solid var(--accent);border-radius:8px;background:var(--panel2);
 font-size:11.5px;color:var(--fg);text-decoration:none;
 transition:background-color .2s var(--ease)}
.upd b{font-weight:600;color:var(--accent)}
.upd span{color:var(--muted)}
.upd i{margin-left:auto;font-style:normal;color:var(--accent)}
.upd:hover{background:var(--track)}
details.grp{margin-bottom:12px;border:1px solid var(--line);border-radius:11px;overflow:hidden;background:var(--panel2)}
details.grp>summary{padding:10px 14px;cursor:pointer;list-style:none;background:var(--panel);border-bottom:1px solid var(--line2);font-size:12.5px;font-weight:500}
details.grp:not([open])>summary{border-bottom-color:transparent}
details.grp>summary::-webkit-details-marker{display:none}
details.grp>summary small{color:var(--dim);font-weight:400;margin-left:8px}
details.grp .in{padding:9px 11px 5px}
code{font:11.5px ui-monospace,monospace;background:var(--track);padding:1px 4px;border-radius:3px}
/* 胶囊里的版本号走 markdown 行内代码那套：等宽字 + 灰底小块 + 1px 细边框。
   沿用全局 code 的 --track 灰底，收紧圆角与 padding 让它紧凑；描边用胶囊
   边框色，把小块从灰绿底上轻轻托起；字色用主色，像一段被引用的代码。 */
.upd-cur code{background:var(--track);color:var(--accent-d);padding:0 4px;
 border:1px solid var(--upd-bd);border-radius:2px}
.apirow{display:grid;grid-template-columns:minmax(260px,1.15fr) 1.85fr;gap:10px 18px;align-items:start;padding:8px 10px;border-bottom:1px solid var(--line2);font-size:12px}
.apirow>*{min-width:0}
.apirow code{background:none;padding:0;color:var(--link);overflow-wrap:anywhere;line-height:1.5}
.apirow>span{overflow-wrap:break-word;line-height:1.55}
@media(max-width:760px){.apirow{grid-template-columns:1fr;gap:4px}}
/* 平台标记、图表和读数共用一段过渡。月历和环图随三列图表一起移动。 */
@media screen and (prefers-reduced-motion:no-preference){
 @view-transition{navigation:auto}
 :root{view-transition-name:none}
 .kpi{view-transition-name:trace-kpi}
 .plat-mark{view-transition-name:trace-platform}
 .ovgrid{view-transition-name:trace-overview}
 ::view-transition{pointer-events:none}
 ::view-transition-group(trace-overview){animation-duration:var(--page-motion-duration);animation-timing-function:var(--page-motion-ease)}
 ::view-transition-old(trace-overview){animation:tt-overview-out .16s cubic-bezier(.4,0,1,1) both;mix-blend-mode:normal}
 ::view-transition-new(trace-overview){animation:tt-overview-in .34s .06s var(--page-motion-ease) both;mix-blend-mode:normal}
 ::view-transition-old(trace-overview):only-child{animation-duration:.16s}
 ::view-transition-group(trace-kpi){animation-duration:.24s;animation-timing-function:var(--ease)}
 :root:has(.hero)::view-transition-group(trace-kpi),::view-transition-group(trace-platform){
  animation-duration:var(--page-motion-duration);animation-timing-function:var(--page-motion-ease)
 }
 ::view-transition-old(trace-platform){animation:none;opacity:0}
 ::view-transition-old(trace-platform):only-child{animation:tt-overview-out .16s var(--ease) both}
 ::view-transition-new(trace-platform){animation:none}
 :root:active-view-transition .hero{transition:none;opacity:1;transform:none}
 /* 切平台过渡期间 .ovgrid 作为整体快照交叉淡入，期间跳过环图扫圈避免双动画打架，
    首开或无过渡时仍完整顺时针扫圈。 */
 :root:active-view-transition .ovgrid .donut-arcs{animation:none;--tt-sweep:360deg}
 @supports (view-transition-class:metric-value){
  .hero .kpi,.kpi[data-anim="1"]{view-transition-name:none}
  .kpi-value{view-transition-name:var(--metric-name);view-transition-class:metric-value}
  ::view-transition-group(.metric-value){animation-duration:var(--page-motion-duration);animation-timing-function:var(--page-motion-ease)}
  ::view-transition-old(.metric-value){animation:none;opacity:0;mix-blend-mode:normal}
  ::view-transition-new(.metric-value){animation:none;opacity:1;mix-blend-mode:normal}
  /* 旧读数 140ms 内干脆淡出，新读数延迟 80ms 接力滑入，彻底避免新旧数字叠在一起形成残影。 */
  ::view-transition-old(.metric-value):only-child{animation:tt-value-out .14s cubic-bezier(.4,0,1,1) both}
  ::view-transition-new(.metric-value):only-child{animation:tt-value-in .32s .08s var(--ease) both}
 }
 /* 设置弹层 / 弹窗 / 下拉打开时撤销底部读数与图表的 view-transition-name，
    避免切换页面或合成层提升时把 .kpi-value / .ovgrid 提到顶层穿透盖在菜单上。 */
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .kpi,
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .kpi-value,
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .plat-mark,
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .ovgrid{view-transition-name:none}
}
@keyframes tt-overview-out{from{opacity:1}to{opacity:0}}
@keyframes tt-overview-in{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}
@keyframes tt-value-out{from{opacity:1;transform:none}to{opacity:0;transform:translateY(-28%)}}
@keyframes tt-value-in{from{opacity:0;transform:translateY(28%)}to{opacity:1;transform:none}}
/* 导航卡和详情分组错峰入场，结束后释放合成层。 */
@keyframes tt-in{from{opacity:.78;transform:translateY(8px)}to{opacity:1;transform:none}}
.navcard,details.grp{animation:tt-in .52s var(--ease-in) backwards}
.navcard:nth-child(2){animation-delay:.05s}.navcard:nth-child(3){animation-delay:.1s}
.navcard:nth-child(4){animation-delay:.15s}
details.grp:nth-of-type(2){animation-delay:.05s}
details.grp:nth-of-type(3){animation-delay:.1s}
details.grp:nth-of-type(n+4){animation-delay:.14s}
.row,.chip,footer a,.crumb a{transition-property:border-color,background-color,color;
 transition-duration:.24s;transition-timing-function:var(--ease)}
.btn,button{transition-property:border-color,background-color,color,transform,opacity;
 transition-duration:.24s;transition-timing-function:var(--ease)}
.btn:active,button:active{transform:translateY(1px)}
@supports (interpolate-size:allow-keywords){
 details.grp{interpolate-size:allow-keywords}
 details.grp::details-content{block-size:0;overflow:hidden;transition:block-size .48s var(--ease),content-visibility .48s var(--ease) allow-discrete}
 details.grp[open]::details-content{block-size:auto}
}
/* 返回上一层：链接从面包屑倒数第二项自动推导，长内容页也始终可见 */
.back{position:fixed;right:20px;bottom:20px;z-index:20;display:inline-flex;align-items:center;gap:8px;
 padding:9px 16px;border-radius:999px;background:var(--fg);color:var(--bg);border:1px solid var(--line);
 font-size:12px;font-weight:500;text-decoration:none;box-shadow:0 4px 16px #0000002e;opacity:.94;
 transition:transform .32s var(--ease),opacity .32s var(--ease)}
.back:hover{opacity:1;transform:translateY(-2px);color:var(--bg)}
.back:active{transform:translateY(0)}
.back .ar{font-size:15px;line-height:1}
@media print{.back{display:none}.workspace-group,.session-row,.subtree,.row,.row.srow{content-visibility:visible!important}.donut-arcs{--tt-sweep:360deg!important}*{animation:none!important;transition:none!important}}
@media(prefers-reduced-motion:reduce){
 *{animation:none!important;transition:none!important}
 .donut-arcs{--tt-sweep:360deg!important}
 ::view-transition-group(*),::view-transition-old(*),::view-transition-new(*){animation:none!important}
}
@media(prefers-color-scheme:dark){:root{
color-scheme:dark;
--bg:#15171A;--fg:#E4E6E8;--panel:#1C1F23;--panel2:#202429;--track:#262A30;
--line:#33383F;--line2:#2B3036;--border:#3A4048;--muted:#A7ACB3;--faint:#838B93;--dim:#666E77;
--accent:#6FC2B4;--accent-d:#9EDBD0;--accent-bg:#1A302D;--accent-fg:#A9DDD4;
--link:#C4CECD;--link-h:#8AD6C8;--rule:#3A4B48;
--neg:#E87777;--neg2:#E26363;--neg-bg:#3A1F1F;--credit:#D9A441;
--warn:#D9A441;--warn-bg:#332A18;--warn-fg:#E3BC72;--ok-bg:#173029;--ok-fg:#7FCFB2;
--part-bg:#262B35;--part-fg:#AAB6CC;--mark:#6B5417;
--p0:#4FCFC2;--p1:#E0AE4B;--p2:#6BA9EE;
--p3:#B292F0;--p4:#E88FB8;
--pw0-bg:#243337;--pw0-bd:#39595C;--pw0-bar:#419E95;--pw0-hbg:#273E40;--pw0-hbd:#448583;--pt0-bg:#263A3D;--pt0-bd:#3B6264;--pt0-fg:#88D8D0;
--pw1-bg:#31302C;--pw1-bd:#595242;--pw1-bar:#A98640;--pw1-hbg:#3D392E;--pw1-hbd:#8A7549;--pt1-bg:#39362D;--pt1-bd:#635942;--pt1-fg:#E2C387;
--pw2-bg:#27303B;--pw2-bd:#3F5166;--pw2-bar:#5582B5;--pw2-hbg:#2B3847;--pw2-hbd:#527298;--pt2-bg:#2A3543;--pt2-bd:#435870;--pt2-fg:#99C0EC;
--pw3-bg:#2D2E3B;--pw3-bd:#4F4C66;--pw3-bar:#8872B7;--pw3-hbg:#363447;--pw3-hbd:#746799;--pt3-bg:#333243;--pt3-bd:#575171;--pt3-fg:#C5B2ED;
--pw4-bg:#322E36;--pw4-bd:#5B4B5A;--pw4-bar:#AF708E;--pw4-hbg:#3E343E;--pw4-hbd:#8E667E;--pt4-bg:#3A323C;--pt4-bd:#665061;--pt4-fg:#E6B0CA;
--upd-bg:#2A3731;--upd-bd:#41524A;--sw-knob:#E4E6E8;--sw-bar-on:#1E5550;
--mosaic:#363B42;
--shadow:0 1px 2px #00000040,0 2px 8px #00000030;
--shadow-card:0 1px 2px #00000048,0 6px 18px #00000038
}
mark{color:#F5E6B8}}
"""

# 图表样式按页面需要注入：列表 / 检索 / 全文页只带基础 CSS，
# 不会为环形图、热力图或块地图的样式买单。判定只是一次子串扫描，微秒级。
CSS_VIZ = """
.viz{background:linear-gradient(170deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:11px;padding:12px 14px;margin:0 0 16px;box-shadow:var(--shadow-card)}
/* 全局统计页：两张各占整行、内容都挤在左边的卡片并排成左右两栏。
   等高铺满（stretch）：早先用 align-items:start 让各自按内容定高，结果右栏
   换成 7 行日历后比左栏高出一截，上下边框错开，看着就是「没对齐」。 */
.viz2{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:stretch;margin:0 0 16px}
.viz2>.viz{margin-bottom:0;min-width:0;display:flex;flex-direction:column}
.viz2 .donut-row{flex:1;align-items:center}
.viz2 .hmw{flex:1;display:flex;flex-direction:column;justify-content:center;width:100%}
/* 回退必须和定义同在 CSS_VIZ 里：CSS_INDEX 只在首页注入，/stats 页窄屏会漏。 */
@media(max-width:900px){.viz2{grid-template-columns:1fr}}
.viz-hd{display:flex;align-items:baseline;gap:9px;flex-wrap:wrap;margin:0 0 10px}
.viz-hd b{font-size:12.5px;font-weight:600}.viz-hd small{font-size:10.5px;color:var(--faint)}
.viz-hd .fine{margin-left:auto}
.empty{padding:16px;text-align:center;color:var(--faint);font-size:11.5px;background:var(--track);border-radius:6px}
/* 悬浮说明：祖先链路不能有任何 overflow 裁切。.hm 早期写了 overflow-x:auto，
   按 CSS 规范会把 overflow-y 一并算成 auto，气泡上半截被容器直接切掉。 */
[data-tip]{position:relative}
[data-tip]:hover,[data-tip]:focus-visible{z-index:6}
/* 气泡宽度必须 max-content：绝对定位元素的收缩宽度按「包含块宽度 - left」算，
   挂在 19px 的小格子上会被压成两个字一行的竖条（之前误判成容器裁切）。 */
[data-tip]:hover::after,[data-tip]:focus-visible::after{content:attr(data-tip);position:absolute;left:50%;bottom:calc(100% + 6px);
 transform:translateX(-50%);z-index:50;background:var(--fg);color:var(--bg);font-size:10.5px;line-height:1.45;
 padding:5px 8px;border-radius:5px;white-space:pre-line;width:max-content;max-width:250px;min-width:90px;
 box-shadow:var(--shadow);pointer-events:none}
/* 首列 / 末列的格子让气泡贴边，避免横向越出卡片；最上面一行（周一）改为向下弹，
   否则贴顶那一行会顶出卡片上沿。用 nth-of-type 而不是 nth-child：星期标签是
   <b>，不参与 i 的同类计数，7 行与 HM_ROWS 一致。 */
.hm i:nth-of-type(-n+7)::after{left:0;transform:none}
.hm i:nth-last-of-type(-n+7)::after{left:auto;right:0;transform:none}
.hm i:nth-of-type(7n+1)::after{bottom:auto;top:calc(100% + 6px)}
/* 环形图改纯 CSS conic-gradient + 静态径向遮罩：彻底避开 SVG 大圆弧 / stroke-dasharray
   在 Chromium/Skia GPU 光栅化下的弦线三角粘连；扫圈用 @property --tt-sweep 顺时针揭开，
   并把重绘隔离在 84px/112px 的 contain:strict 容器内，不失效整块 .ovgrid。 */
@property --tt-sweep{syntax:"<angle>";inherits:false;initial-value:360deg}
.donut-row{display:flex;align-items:center;gap:22px;flex-wrap:wrap}
.donut-wrap{position:relative;width:112px;height:112px;flex:none;contain:layout style paint;isolation:isolate}
.donut{position:relative;width:112px;height:112px;border-radius:50%;background:var(--track);contain:strict;
 -webkit-mask-image:radial-gradient(closest-side,transparent 62.8%,#000 63.8% 87.7%,transparent 88.7%);
 mask-image:radial-gradient(closest-side,transparent 62.8%,#000 63.8% 87.7%,transparent 88.7%)}
.donut-arcs{position:absolute;inset:0;border-radius:50%;
 -webkit-mask-image:conic-gradient(#000 var(--tt-sweep,360deg),transparent var(--tt-sweep,360deg));
 mask-image:conic-gradient(#000 var(--tt-sweep,360deg),transparent var(--tt-sweep,360deg));
 animation:tt-ring-sweep .54s 0s var(--ease-in) backwards}
@keyframes tt-ring-sweep{from{--tt-sweep:0deg}to{--tt-sweep:360deg}}
.donut-wrap .ctr{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;pointer-events:none}
.donut-wrap .ctr b{font-size:16px;font-weight:600;line-height:1.2;font-variant-numeric:tabular-nums;white-space:nowrap}
.donut-wrap .ctr span{font-size:10px;color:var(--faint)}
.slice{flex:1;min-width:200px}
.slice .sl{display:flex;align-items:center;gap:7px;padding:3px 0;font-size:11.5px;border-bottom:1px solid var(--line2)}
.slice .sl:last-child{border-bottom:0}
.slice .sl i{width:9px;height:9px;border-radius:2px;flex:none}
.slice .sl .g{flex:1;color:var(--muted)}
.slice .sl b{font-weight:500;font-variant-numeric:tabular-nums}
.slice .sl em{font-style:normal;color:var(--faint);font-size:10.5px;min-width:46px;text-align:right;font-variant-numeric:tabular-nums}
.reserve{display:flex;height:14px;border-radius:4px;overflow:hidden;background:var(--track);margin:7px 0 4px}
.reserve .used{background:var(--accent)}
.reserve .retired{background:repeating-linear-gradient(45deg,var(--dim) 0 4px,var(--track) 4px 8px)}
/* 折线图的绘制：polyline 用 clip 从左往右揭开，读起来像笔尖描过一遍；
   面积延后淡入并轻微上浮，两者错开半拍。裁剪只改可见区域，不碰描边几何，
   因此 non-scaling-stroke 的等宽描边在任何缩放下都成立。 */
.spark{width:100%;height:38px;display:block;contain:strict}
.spark polyline{fill:none;stroke:var(--accent);stroke-width:1.6;vector-effect:non-scaling-stroke;
 animation:tt-draw .82s var(--ease-in) backwards}
.spark polygon{fill:var(--accent);opacity:.11;animation:tt-area .72s .18s var(--ease-in) backwards}
/* 空档：没有会话的那几桶沿底部用虚线连过去，与「用量真的掉到 0」区分开。
   dasharray 用 viewBox 单位，不参与描线动画、直接显示。 */
.spark polyline.gap{stroke-dasharray:1.8 1.4;stroke-width:1.3;opacity:.62;animation:none}
/* 描线用 clip 从左往右揭开，不用 dashoffset：non-scaling-stroke 下 Chromium 会
   按屏幕像素解释 dasharray（pathLength 归一化被忽略），一条 330px 的折线会被
   画成「实线 100px → 空 100px → 实线」——这就是之前 Codex 曲线断成两截、
   单平台最后 1/4 没有线的原因。clip 只裁可见区域，描边粗细与缩放无关。 */
@keyframes tt-draw{from{clip-path:inset(0 100% 0 0);opacity:.55}to{clip-path:inset(0 0 0 0);opacity:1}}
@keyframes tt-area{from{opacity:0;transform:translateY(4px)}to{opacity:.11;transform:none}}
/* 首页「按时间」：按月日历，每月一块 7 列（周一→周日）× 6 行的方块阵。
   颜色连续靠内层 <i> 的 opacity（0.10→1.00）：纯色透出白底就是同一种色的
   深浅渐变，两套主题自动跟随，不写死分档色；0 值只留 --track 底。
   放大写在 i 上、气泡挂在外层 div——直接 scale 外层会把气泡一起放大成糊字。
   .pad（月初补位）与 .fut（本月未到）都不显示任何底色或边框，只占位保对齐；
   「有格子但没记录」才是 --track 实底。 */
/* 格子定宽 14px：月历块数（1/2/3 个月）变化时不再把格子撑大或压扁，
   切「今天 / 近 7 天」时仍保持与「全部」完全一致的方块尺寸。 */
.cal{display:flex;gap:14px;margin-top:3px;contain:layout style}
.cal-m{flex:0 0 auto;min-width:0}
.cal-t{display:flex;align-items:baseline;gap:5px;font-size:10px;line-height:1;
 color:var(--faint);margin:0 0 6px;letter-spacing:.04em;white-space:nowrap}
.cal-t em{font-style:normal;margin-left:auto;font-size:9.5px;opacity:.8;
 font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis}
.cal-g{display:grid;grid-template-columns:repeat(7,14px);gap:2.5px}
.cal-c{position:relative;width:14px;height:14px;border-radius:2.5px;background:var(--track)}
.cal-c i{display:block;width:100%;height:100%;border-radius:2.5px;
 background:var(--cal-c,var(--accent));opacity:0;
 transition:transform .12s var(--ease)}
.cal-c:hover i{transform:scale(1.18);box-shadow:0 0 0 1px var(--fg)}
/* 未来日期直接留白：不要细边框，否则月末会多出一片空心格子抢视觉 */
.cal-c.pad,.cal-c.fut{background:transparent}
/* 不在当前时间筛选范围内的日期：棋盘马赛克底，与「范围内无调用」的纯 --track
   及「有调用」的连续色阶明确区分，避免把被筛掉的日期误读成零用量。 */
.cal-c.out{background-color:var(--track);background-image:
 repeating-linear-gradient(45deg,var(--mosaic) 0 2px,transparent 2px 5px)}
@media(max-width:560px){
 .cal{gap:9px}.cal-t{font-size:9px}.cal-g{grid-template-columns:repeat(7,12px);gap:2px}
 .cal-c{width:12px;height:12px}}
"""

CSS_HM = """
/* GitHub 式贡献图：7 行 = 周一..周日，26 列 = 最近 26 周，每格一天。
   第一列 18px 留给星期标签（一 / 三 / 五），其余列 1fr 均分，格子 aspect-ratio:1
   跟着容器长到约 20px。26 周 × 20px + 25 × 4px 间距 + 标签列 ≈ 640px，
   .hmw 就封顶 640px 居中：超宽单栏也不会把格子撑成马赛克。
   行数必须显式声明，否则 grid-auto-flow:column 下每格各占一列、横向冲出卡片。
   align-items:start 让 aspect-ratio 生效（默认 stretch 会把格子拉成横条）。
   容器不能设 overflow：祖先链路上任何 overflow 都会把悬浮气泡裁掉（踩过一次）。 */
.hmw{--hmc:26;--hmg:4px;max-width:640px;margin:0 auto;contain:layout style}
.hm{display:grid;grid-auto-flow:column;grid-template-rows:repeat(7,auto);
 grid-template-columns:18px repeat(var(--hmc),minmax(0,1fr));gap:var(--hmg);align-items:start}
.hm-mon{display:grid;grid-template-columns:18px repeat(var(--hmc),minmax(0,1fr));
 gap:var(--hmg);margin:0 0 5px}
.hm-mon span{grid-row:1;font-size:9.5px;line-height:1.2;color:var(--faint);white-space:nowrap}
.hm b.wk{font-size:9px;font-weight:400;line-height:1;color:var(--faint);
 align-self:center;display:flex;align-items:center;white-space:nowrap}
.hm i{aspect-ratio:1;border-radius:3px;background:var(--track);display:block;
 transition:transform .16s var(--ease-in)}
/* 色阶用 color-mix 把 accent 混进面板底色，而不是给整格加 opacity：
   opacity 会连带把格子里的 ::after 气泡一起变淡（踩过），混色不会。
   每条前面留一个 var(--track) 兜底：不认 color-mix 的浏览器退化成灰格子，
   而不是整片透明。 */
.hm i.h1{background:var(--track);background:color-mix(in srgb,var(--accent) 26%,var(--panel))}
.hm i.h2{background:var(--track);background:color-mix(in srgb,var(--accent) 46%,var(--panel))}
.hm i.h3{background:var(--track);background:color-mix(in srgb,var(--accent) 68%,var(--panel))}
.hm i.h4{background:var(--track);background:color-mix(in srgb,var(--accent) 92%,var(--panel))}
/* 预留：若以后改成非整周窗口，补位格仍不占视觉（当前 7 × N 恒整除，不产生） */
.hm i.pad{background:none;pointer-events:none}
.hm i:hover{transform:scale(1.18);box-shadow:0 2px 7px rgba(0,0,0,.18);position:relative;z-index:3}
.hm-lg{display:flex;gap:4px;align-items:center;font-size:10px;color:var(--faint);margin-top:9px}
.hm-lg i{width:10px;height:10px;border-radius:2px;background:var(--track)}
.hm-lg i.l1{background:var(--track);background:color-mix(in srgb,var(--accent) 26%,var(--panel))}
.hm-lg i.l2{background:var(--track);background:color-mix(in srgb,var(--accent) 46%,var(--panel))}
.hm-lg i.l3{background:var(--track);background:color-mix(in srgb,var(--accent) 68%,var(--panel))}
.hm-lg i.l4{background:var(--track);background:color-mix(in srgb,var(--accent) 92%,var(--panel))}
/* 26 列在 520px 以下会被挤到 14px，缩间距让格子尽量保住 */
@media(max-width:520px){.hmw{--hmg:3px}}
"""

CSS_MAP = """
.map{width:100%;height:auto;display:block;border-radius:6px;background:var(--track)}
.map rect{rx:3;stroke:var(--bg);stroke-width:1.5}
.map a:hover rect,.map a:focus-visible rect{stroke:var(--fg);stroke-width:2}
.map text{fill:var(--fg);font:10px system-ui,sans-serif;pointer-events:none}
.map text.sub{opacity:.72;font-size:9px}
.map-cap{display:flex;gap:12px;flex-wrap:wrap;font-size:10.5px;color:var(--faint);margin-top:8px}
"""

CSS_TREND = """
.chart{position:relative;padding-left:46px;margin:14px 0 6px}
.chart-y{position:absolute;left:0;top:0;bottom:0;width:42px;display:flex;flex-direction:column;justify-content:space-between;
 font-size:10px;color:var(--faint);text-align:right;font-variant-numeric:tabular-nums;padding-bottom:2px}
.trend{position:relative;display:flex;align-items:flex-end;gap:2px;height:172px;border-bottom:1px solid var(--line);contain:layout style paint;
 background:repeating-linear-gradient(to top,transparent 0,transparent 24.6%,var(--line2) 24.6%,var(--line2) 25%)}
.trend a{flex:1;min-width:3px;height:100%;display:flex;flex-direction:column-reverse;justify-content:flex-start;
 text-decoration:none;position:relative;transform-origin:bottom;animation:tt-rise .55s var(--ease-in) backwards}
.trend a i{display:block;width:100%;min-height:0;border-radius:2px 2px 0 0;background:var(--track);
 background:linear-gradient(to top,var(--p0) 0,var(--p0) var(--s0),var(--p1) var(--s0),var(--p1) var(--s1),var(--p2) var(--s1),var(--p2) var(--s2),var(--p3) var(--s2),var(--p3) var(--s3),var(--p4) var(--s3),var(--p4) var(--s4))}
.trend a:hover,.trend a:focus-visible{outline:1px solid var(--accent);outline-offset:1px}
.trend a .mk{position:absolute;top:-3px;left:50%;transform:translateX(-50%);font-size:9px;line-height:1;color:var(--neg2)}
.trend a .mk.c{color:var(--warn-fg)}
.trend .ovl{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
/* 命中率折线在柱子起势之后再描出来，否则两条动画同时起步会互相抢注意力。
   同样用 clip 而不是 dash：这里也有 non-scaling-stroke，dash 会被按屏幕
   像素切段。 */
.trend .ovl polyline{fill:none;stroke:var(--fg);stroke-width:1.2;opacity:.42;
 vector-effect:non-scaling-stroke;animation:tt-draw .92s .3s var(--ease-in) backwards}
@keyframes tt-rise{from{transform:scaleY(.02);opacity:.35}to{transform:scaleY(1);opacity:1}}
"""

# 命中块折叠：只在按调用浏览 / 调用详情这类有块清单的页面注入。
CSS_FOLD = """
/* 折叠行：默认是「一枚安静的胶囊」，展开后才拉出带边框的内容区，
   箭头随之旋转。mini 版贴附在调用行下方，不另起一张卡片。 */
.hitfold{margin:0 0 6px;border-radius:10px}
.hitfold>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;gap:10px;
 width:auto;padding:7px 15px;font-size:11.5px;border:1px solid var(--line);border-radius:999px;
 background:var(--panel2);color:var(--muted);
 transition:background-color .24s var(--ease),border-color .24s var(--ease),color .24s var(--ease)}
.hitfold>summary::-webkit-details-marker{display:none}
.hitfold>summary:before{content:"";width:0;height:0;flex:none;
 border-left:5px solid var(--accent);border-top:4px solid transparent;border-bottom:4px solid transparent;
 transition:transform .34s var(--ease)}
.hitfold[open]>summary:before{transform:rotate(90deg)}
.hitfold>summary .hf-dot{display:none}
.hitfold>summary b{font-weight:600;color:var(--fg)}
.hitfold>summary .hf-n{color:var(--muted);font-variant-numeric:tabular-nums;font-size:10.5px;
 padding:1px 8px;border-radius:999px;background:var(--track)}
.hitfold>summary small{margin-left:4px;color:var(--faint);font-size:10.5px}
.hitfold[open]>summary small{margin-left:auto}
.hitfold>summary:hover{background:var(--accent-bg);border-color:var(--accent);color:var(--accent-fg)}
.hitfold[open]>summary{display:flex;width:100%;padding:9px 13px;
 border-radius:10px 10px 0 0;background:var(--accent-bg);border-color:var(--accent)}
.hitfold .in{padding:8px 10px 2px;background:var(--bg);border:1px solid var(--line);
 border-top:0;border-radius:0 0 10px 10px}
.hitfold.mini{margin:-2px 0 8px}
.hitfold.mini>summary{display:inline-flex;width:auto;padding:4px 12px;border-radius:999px;
 background:var(--track);border-color:transparent;font-size:10.5px}
.hitfold.mini[open]>summary{width:auto;padding:4px 12px;border-radius:999px}
.hitfold.mini>summary:before{border-left-width:4px;border-top-width:3.5px;border-bottom-width:3.5px}
.hitfold.mini[open]>summary{border-radius:999px;background:var(--accent-bg)}
.hitfold.mini .in{display:inline-block;border:0;background:transparent;padding:6px 12px 0;font-size:11px}
@supports (interpolate-size:allow-keywords){
 .hitfold{interpolate-size:allow-keywords}
 .hitfold::details-content{block-size:0;overflow:hidden;
  transition:block-size .4s var(--ease),content-visibility .4s var(--ease) allow-discrete}
 .hitfold[open]::details-content{block-size:auto}
}
"""

# 首页全库画像：只有索引页带这些规则。
CSS_INDEX = """
details.grp{animation:none}
/* 首开时面板平滑入场（切平台由跨文档视图过渡接管）；列表不再给整块可能含 20–32 行的
   .workspace-group 建巨型合成层，只让首屏可见的前 6 行轻量落位，同时给每条 .session-row
   与 .subtree 启用 content-visibility:auto，让「全部 / WorkBuddy」的 20+ 离屏行及其
   SVG 图标、隐私表单在切页首帧完全跳过布局与绘制。 */
.hero{
 transition:opacity var(--page-motion-duration) var(--page-motion-ease),
  transform var(--page-motion-duration) var(--page-motion-ease)
}
@starting-style{.hero{opacity:.52;transform:translateY(5px)}}
.session-list>.workspace-group:nth-child(-n+2) .in>.session-row:nth-child(-n+6){
 transition:opacity .32s var(--ease),transform .32s var(--ease)
}
@starting-style{.session-list>.workspace-group:nth-child(-n+2) .in>.session-row:nth-child(-n+6){opacity:.68;transform:translateY(4px)}}
.session-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:5px;margin-bottom:5px;
 contain:layout style paint;content-visibility:auto;contain-intrinsic-size:auto 60px}
.subtree{contain:layout style}
.session-row>.row{margin:0;border-left-width:3px;
 transition:border-color .16s var(--ease),background-color .16s var(--ease)}
/* 不同平台的会话采用预计算的莫兰迪低饱和底色 + 左侧色条（零 color-mix 运行时开销） */
.session-row[data-src="workbuddy"]{--pc:var(--p0);--pw-bg:var(--pw0-bg);--pw-bd:var(--pw0-bd);--pw-bar:var(--pw0-bar);--pw-hbg:var(--pw0-hbg);--pw-hbd:var(--pw0-hbd)}
.session-row[data-src="zcode"]{--pc:var(--p1);--pw-bg:var(--pw1-bg);--pw-bd:var(--pw1-bd);--pw-bar:var(--pw1-bar);--pw-hbg:var(--pw1-hbg);--pw-hbd:var(--pw1-hbd)}
.session-row[data-src="codex"]{--pc:var(--p2);--pw-bg:var(--pw2-bg);--pw-bd:var(--pw2-bd);--pw-bar:var(--pw2-bar);--pw-hbg:var(--pw2-hbg);--pw-hbd:var(--pw2-hbd)}
.session-row[data-src="dsh"]{--pc:var(--p3);--pw-bg:var(--pw3-bg);--pw-bd:var(--pw3-bd);--pw-bar:var(--pw3-bar);--pw-hbg:var(--pw3-hbg);--pw-hbd:var(--pw3-hbd)}
.session-row[data-src="antigravity"]{--pc:var(--p4);--pw-bg:var(--pw4-bg);--pw-bd:var(--pw4-bd);--pw-bar:var(--pw4-bar);--pw-hbg:var(--pw4-hbg);--pw-hbd:var(--pw4-hbd)}
.session-row[data-src]>.row{background:var(--pw-bg,var(--panel2));border-color:var(--pw-bd,var(--line));border-left-color:var(--pw-bar,var(--border))}
.session-row[data-src]>.row:hover{background:var(--pw-hbg,var(--panel));border-color:var(--pw-hbd,var(--accent));border-left-color:var(--pc);box-shadow:none}
.session-row[data-src]>.row.subagent{border-left-style:dashed}
.privacy-form{margin:0;align-self:center}
.privacy-toggle{display:inline-flex;align-items:center;gap:5px;padding:4px 7px;border:1px solid var(--line);
 border-radius:6px;background:var(--bg);color:var(--muted);font:inherit;font-size:11px;cursor:pointer;white-space:nowrap}
.privacy-toggle:hover,.privacy-toggle:focus-visible{border-color:var(--accent);color:var(--fg)}
.privacy-toggle i{display:grid;place-items:center;width:13px;height:13px;border:1px solid var(--dim);border-radius:3px;font-style:normal}
.privacy-toggle[aria-checked=true]{border-color:var(--accent);color:var(--accent-fg);background:var(--accent-bg)}
.privacy-toggle[aria-checked=true] i{border-color:currentColor}
.privacy-toggle[aria-checked=true] i:after{content:"✓"}
.workspace-group{position:relative;content-visibility:auto;contain-intrinsic-size:auto 260px}
.workspace-group .row{content-visibility:visible}
.workspace-group>form{position:absolute;z-index:1;top:4px;right:8px}
.workspace-group>details.grp>summary{padding-right:126px;overflow-wrap:anywhere}
@media(max-width:480px){.session-row{grid-template-columns:minmax(0,1fr);gap:3px}.session-row>form{justify-self:end}}
/* 首页概览：暖燕麦外层托盘承托两块独立莫兰迪内卡——上层暖宣纸 KPI 数字带、
   下层暖石全库画像，中间留出 10px 呼吸槽并各带细边框与柔影，彻底告别生硬直拼感。 */
.hero{position:relative;background:var(--track);
 border:1px solid var(--line);border-radius:16px;margin:0 0 20px;padding:10px;box-shadow:var(--shadow-card)}
.hero:before{content:"";position:absolute;left:12px;right:12px;top:0;height:2px;border-radius:0 0 2px 2px;
 background:linear-gradient(90deg,var(--p0),var(--p1),var(--p2),var(--p3),var(--p4));opacity:.65}
.hero .kpi{display:grid;grid-template-columns:var(--kcols,repeat(6,minmax(0,1fr)));gap:0;margin:0 0 10px;
 background:var(--panel2);border:1px solid var(--line);border-radius:11px;
 box-shadow:inset 0 1px 0 rgba(255,255,255,.75),0 1px 2px rgba(44,42,38,.045);padding:15px 4px 16px}
.hero .kpi>div{background:transparent;border:0;border-right:1px solid var(--line2);
 border-radius:0;min-width:0;padding:4px 12px;box-shadow:none;
 align-items:center;text-align:center;gap:6px}
.hero .kpi>div:last-child{border-right:0}
.hero .kpi b{font-size:22px;font-weight:600;letter-spacing:-.025em;line-height:1.3;color:var(--fg)}
.hero .kpi .kpi-value{width:max-content;max-width:100%}
.hero .kpi span{font-size:12.5px;line-height:1.4;letter-spacing:.015em;
 color:var(--muted);font-weight:500}
.hero .viz{background:var(--panel);border:1px solid var(--line2);
 border-radius:11px;box-shadow:inset 0 1px 0 rgba(255,255,255,.55);margin:0;padding:16px 18px 18px}
@media(prefers-color-scheme:dark){
 .hero{background:var(--panel)}
 .hero .kpi{background:var(--panel2);border-color:var(--line);box-shadow:inset 0 1px 0 rgba(255,255,255,.04),0 1px 2px #00000040}
 .hero .viz{background:var(--bg);border-color:var(--line2);box-shadow:none}}
.hero .viz-hd{margin-bottom:14px}
.hero .viz-hd b{font-size:12px;font-weight:600;letter-spacing:.02em}
/* 三列按 0.9 / 1.3 / 0.95 分：中间那条折线一天一个点，66 天要画得开，
   平分三列时一天只有 4px，折线和悬停热区都会挤在一起 */
.ovgrid{display:grid;grid-template-columns:.98fr 1.26fr .91fr;gap:0}
.ovcell{min-width:0;padding:0 18px;border-right:1px solid var(--line2);display:flex;flex-direction:column}
.ovcell:first-child{padding-left:0}
.ovcell:last-child{border-right:0;padding-right:0}
/* 三列内容区等高对齐：环图纵向居中，月历底栏与右侧工作区摘要卡片底边齐平 */
.ovbody{flex:1;display:flex;flex-direction:column;min-width:0;min-height:0}
.ovt{display:flex;align-items:center;gap:6px;font-size:10.5px;font-weight:600;
 letter-spacing:.06em;color:var(--faint);margin-bottom:12px}
.ovt:before{content:"";width:5px;height:5px;border-radius:50%;background:var(--accent);opacity:.75;flex:none}
.ovgrid .donut-row{gap:10px;flex:1;align-items:center;flex-wrap:nowrap}
.ovgrid .donut-wrap,.ovgrid .donut{width:84px;height:84px}
/* 扫圈与 .hero 同帧启动（--page-motion-duration .48s）；切平台 View Transition 期间跳过扫圈避免双动画打架 */
.ovgrid .donut-arcs{animation-duration:.48s;animation-delay:0s}
.ovgrid .donut-wrap .ctr b{font-size:13px}
.ovgrid .slice{min-width:0;flex:1}
.ovgrid .sl{font-size:10.5px;padding:3.5px 0;gap:6px}
.ovgrid .sl .g{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ovgrid .sl b{white-space:nowrap}
.ovgrid .sl em{min-width:34px}
/* 说明紧跟月历底部，与右侧摘要卡底边对齐 */
.ovaxis{display:flex;justify-content:space-between;gap:2px 10px;flex-wrap:wrap;
 font-size:10px;color:var(--faint);margin-top:auto;padding-top:6px}
.ovaxis span{white-space:nowrap}
.wsrow{display:grid;grid-template-columns:minmax(80px,1fr) 72px 28px;gap:7px;align-items:center;font-size:10.5px;padding:2px 0}
.wsrow.top{font-weight:600;color:var(--fg);margin-top:3px}
.wsrow.sub{color:var(--muted);padding-left:9px}
.wsname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wsbar{height:6px;background:var(--track);border-radius:3px;overflow:hidden}
.wsbar i{display:block;height:100%;background:var(--accent);opacity:.72}
.wsrow.top .wsbar i{opacity:1}
.wsn{text-align:right;color:var(--faint);font-variant-numeric:tabular-nums}
/* 递归关系收起时是三行树状摘要：parent 目录 → 工作区 → 会话，逐层右移，
   展开才铺开完整递归树；箭头旋转与 hover 沿用全站缓动。 */
.wsfold{flex:1;display:flex;flex-direction:column}
.wsfold>summary{list-style:none;cursor:pointer;display:flex;align-items:flex-start;gap:8px;
 padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--panel2);
 font-size:10.5px;color:var(--muted);
 transition:border-color .28s var(--ease),background-color .28s var(--ease),color .28s var(--ease)}
.wsfold:not([open])>summary{flex:1;align-items:stretch}
.wsfold:not([open]) .wsmain{display:flex;flex-direction:column}
.wsfold:not([open]) .wsdist{margin-top:auto}
.wsfold>summary::-webkit-details-marker{display:none}
.wsfold>summary:before{content:"";flex:none;width:0;height:0;margin-top:4px;
 border-left:5px solid var(--faint);
 border-top:4px solid transparent;border-bottom:4px solid transparent;transition:transform .28s var(--ease)}
.wsfold[open]>summary:before{transform:rotate(90deg)}
.wsfold>summary:hover{border-color:var(--accent);color:var(--fg)}
.wsfold-h{margin-left:auto;margin-top:3px;color:var(--faint);font-size:10px}
.wsfold[open] .wsfold-h{font-size:0}
.wsfold[open] .wsfold-h:after{content:"收起";font-size:10px}
/* summary 里三行统计 + 按 parent 目录的会话分布带；展开后色带让位给完整树。
   段宽直接由 flex 比例给出（= 会话数），不写死高度；色深按排名递减，跟月历
   的单色连续明度是同一套语言。hover 只加描边，不用 transform —— 元素自带
   [data-tip] 气泡，缩放会把气泡一起拉糊（旧 .hcell 踩过这个坑）。 */
.wsmain{flex:1;min-width:0;display:block}
.wsdist{display:block;margin-top:9px;padding-top:8px;border-top:1px solid var(--line2)}
.wsdist-h{display:block;font-size:9px;letter-spacing:.04em;color:var(--faint);margin-bottom:6px}
.wsband{display:flex;gap:2px;height:9px;width:100%}
.wsband i{display:block;min-width:2px;border-radius:2px;
 transition:outline-color .12s var(--ease)}
.wsband i:hover{outline:1px solid var(--fg);outline-offset:1px}
.wsband i.rest{background:var(--track);box-shadow:inset 0 0 0 1px var(--line)}
.wsfold[open] .wsdist{display:none}
/* 连接符用等宽字体固定宽度，三行的数字才各自对齐成一条竖线 */
.wstree{display:flex;flex-direction:column;gap:3px;line-height:1.3;min-width:0}
.wsl{display:block;white-space:nowrap;font-variant-numeric:tabular-nums}
.wsl i{font-style:normal;display:inline-block;color:var(--dim);
 font-family:ui-monospace,SFMono-Regular,Consolas,monospace}
.wsl.l0 i{width:0}.wsl.l1 i{width:24px}.wsl.l2 i{width:48px}
.wsl b{font-weight:600;color:var(--fg)}
.wsfold .in{padding-top:9px}
.wsrow.more{color:var(--faint);padding-left:9px;font-size:10px}
/* 首页工具条：文字导航（细分隔）+ 右侧排序分段控件 + 元信息，一条横带三个分区。
   取代原先两行大小不一的 pill 按钮堆，与下方会话列表用一条细线分开。 */
.toolbar{display:flex;align-items:center;gap:16px;flex-wrap:wrap;
 padding:2px 2px 12px;margin:0 0 14px;border-bottom:1px solid var(--line2)}
/* 导航入口做成轻质感小按钮：浅底 + 细边框 + 柔影 + 线性小图标，
   不再是透明纯文字；hover 轻上浮并浮出墨青描边。 */
.tb-nav{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.tb-nav a{display:inline-flex;align-items:center;gap:5px;padding:5px 11px;
 font-size:11.5px;color:var(--muted);text-decoration:none;border:1px solid var(--line);
 border-radius:8px;background:var(--panel2);box-shadow:var(--shadow);
 transition:color .22s var(--ease),background-color .22s var(--ease),
  border-color .22s var(--ease),transform .22s var(--ease)}
.tb-nav a svg{width:13px;height:13px;flex:none;color:var(--faint);
 transition:color .22s var(--ease)}
.tb-nav a:hover{color:var(--accent-d);background:var(--accent-bg);
 border-color:var(--accent);transform:translateY(-1px)}
.tb-nav a:hover svg{color:var(--accent-d)}
/* 外链（同机用量监视）：只在对端探测通过时才出现，颜色比站内导航轻一点 */
.tb-nav a.tb-ext{color:var(--link)}
.tb-ext:hover{color:var(--link-h)}
.tb-sort{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-left:auto}
.tb-lab{font-size:10.5px;letter-spacing:.06em;color:var(--faint)}
.tb-seg{display:inline-flex;background:var(--track);border-radius:999px;padding:2px}
.tb-seg a{padding:4px 13px;border-radius:999px;font-size:11px;color:var(--muted);
 text-decoration:none;transition:background-color .28s var(--ease),color .28s var(--ease)}
.tb-seg a:hover{color:var(--link-h)}
.tb-seg a.on{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
.tb-clear{font-size:11px;color:var(--muted);text-decoration:none;padding:4px 11px;
 border:1px solid var(--line);border-radius:999px}
.tb-clear:hover{color:var(--link-h);border-color:var(--accent)}
.tb-meta{font-size:10.5px;color:var(--faint);white-space:nowrap}
@media(max-width:900px){
 .hero .kpi{grid-template-columns:repeat(3,1fr)}
 .hero .kpi>div:nth-child(3){border-right:0}
 .hero .kpi>div:nth-child(-n+3){border-bottom:1px solid var(--line2);padding-bottom:10px;margin-bottom:8px}
 .ovgrid{grid-template-columns:1fr}
 .ovcell{border-right:0;border-top:1px solid var(--line2);padding:14px 0 0;margin-top:14px}
 .ovcell:first-child{border-top:0;margin-top:0;padding-top:0}
 .tb-sort{margin-left:0}.tb-meta{display:none}
}
/* 置于 900px 规则之后：窄屏首页 hero 降到 2 列，长 token 数字不被裁切 */
@media(max-width:640px){
 .hero .kpi{grid-template-columns:repeat(2,minmax(0,1fr))}
 .hero .kpi>div:nth-child(3){border-right:1px solid var(--line2)}
 .hero .kpi>div:nth-child(2n){border-right:0}
 .hero .kpi>div:nth-child(-n+3){border-bottom:1px solid var(--line2)}
 .hero .kpi>div:nth-child(n+4){border-bottom:0;padding-bottom:2px;margin-bottom:0}
}
"""

# 会话页入口卡片与分段控件：只在有 navgrid 的页面注入。
CSS_NAV = """
/* 入口卡片：无边框、柔和渐变底，只靠左侧分类色细条区分，hover 时色条展开。 */
.navgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0 10px}
.navcard{position:relative;display:flex;flex-direction:column;gap:4px;padding:14px 16px 13px;
 border:1px solid var(--line2);border-radius:12px;background:linear-gradient(150deg,var(--panel2),var(--panel));box-shadow:var(--shadow);
 text-decoration:none;color:var(--fg);overflow:hidden;
 transition:transform .3s var(--ease),box-shadow .3s var(--ease)}
.navcard:before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;border-radius:2px;
 background:var(--nc,var(--accent));opacity:.85;transform:scaleY(.52);transform-origin:center;
 transition:transform .34s var(--ease),opacity .34s var(--ease)}
.navcard:hover{transform:translateY(-2px);box-shadow:var(--shadow-card);border-color:var(--line)}
.navcard:hover:before{transform:scaleY(1);opacity:1}
.navcard b{font-size:12px;font-weight:600;letter-spacing:.01em}
.navcard span{font-size:10.5px;color:var(--muted);line-height:1.45}
.navcard i{position:absolute;right:14px;top:12px;font-style:normal;font-size:13px;
 color:var(--faint);opacity:.5;transition:transform .3s var(--ease),opacity .3s var(--ease),color .3s var(--ease)}
.navcard:hover i{transform:translate(2px,-2px);opacity:1;color:var(--link-h)}
/* 轮来源筛选：胶囊链接组，只在会话页按轮浏览出现 */
.tkfilter{display:flex;gap:6px;flex-wrap:wrap;margin:14px 0 8px}
.tkfilter a{padding:4px 12px;border-radius:999px;font-size:11px;color:var(--muted);
 text-decoration:none;background:var(--track);
 transition:background-color .28s var(--ease),color .28s var(--ease)}
.tkfilter a:hover{color:var(--link-h)}
.tkfilter a.on{background:var(--accent);color:var(--bg);font-weight:600}
.segrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:12px 0 4px;padding-bottom:10px;border-bottom:1px solid var(--line2)}
.seg{display:inline-flex;background:var(--track);border-radius:999px;padding:3px}
.seg a{padding:5px 15px;border-radius:999px;font-size:11.5px; color:var(--muted);text-decoration:none;
 transition:background-color .28s var(--ease),color .28s var(--ease)}
.seg a:hover{color:var(--link-h)}
.seg a.on{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
.seglink{margin-left:auto;font-size:11px;color:var(--faint);text-decoration:none}
.seglink:hover{color:var(--link-h)}
@media(max-width:820px){.navgrid{grid-template-columns:repeat(2,1fr)}}
"""

# 首页「会话 · 子代理关系」：只有存在子代理会话时才注入。


def crumb(items):
    out = []
    for i, (label, href) in enumerate(items):
        if i:
            out.append('<span class="sep">/</span>')
        out.append('<a href="%s">%s</a>' % (esc(href), esc(label)) if href
                   else '<span>%s</span>' % esc(label))
    return '<div class="crumb">' + "".join(out) + "</div>"


def back_link(crumbs, footer=False):
    """父级 = 面包屑里从倒数第二项往前找的第一个带链接的层级；首页不渲染。

    有些页面中间一级是没有链接的纯文字（例如不带 ref 的块全文页，
    「调用 #N」无处可去），这时应继续往回退到会话概览，而不是整个返回入口消失。
    所有视图都不用各自加「返回」按钮，也不用浏览器回退：悬浮胶囊在长内容页
    始终可见，页脚再给一份纯文字链接作为无 fixed 定位时的兜底。
    """
    for label, href in reversed(crumbs[:-1]):
        if not href:
            continue
        name = str(label)
        text = "返回 " + cut(name, 12)
        if footer:
            return '<a href="%s">← %s</a>' % (esc(href), esc(text))
        return ('<a class="back" href="%s" title="%s">'
                '<span class="ar" aria-hidden="true">←</span><span>%s</span></a>' %
                (esc(href), esc("返回上一层：" + name), esc(text)))
    return ""


# ---------------------------------------------------------------- 同机工具互链
#
# 零脚本页面没法由浏览器判断「对面那个服务还在不在」，死链又比没有入口更烦。
# 所以由服务端探一次 loopback：只连本机、不走 http_proxy、150 ms 超时，
# 结果缓存 MONITOR_TTL 秒（成功失败都缓存），翻页时不会每页都去连一次。
_MON = {"at": 0.0, "ok": False, "url": "", "probing": False}
_MON_LOCK = threading.Lock()


def _probe_monitor(url, done_ev=None):
    """后台探测本机用量监视器；只连本机、150ms 超时，绝不阻塞页面渲染。"""
    ok = False
    try:
        u = urlsplit(url)
        conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                          u.port or 80, timeout=0.15)
        try:
            conn.request("GET", "/api/ping")
            resp = conn.getresponse()
            ok = resp.status == 200 and b'"ok"' in resp.read(160)
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError):
        ok = False
    with _MON_LOCK:
        _MON.update(at=time.time(), ok=ok, url=url, probing=False)
    if done_ev is not None:
        done_ev.set()


def monitor_url():
    """返回可点击的用量监视地址；过期时后台异步刷新（stale-while-revalidate），不阻塞渲染。"""
    url = MONITOR_URL
    if not url:
        return ""
    now = time.time()
    need_probe = False
    first_cold = False
    with _MON_LOCK:
        same = _MON["url"] == url
        if same and now - _MON["at"] < MONITOR_TTL:
            return url if _MON["ok"] else ""
        cached_ok = same and _MON["ok"]
        first_cold = not same or _MON["at"] == 0.0
        if not _MON["probing"]:
            _MON["probing"] = True
            need_probe = True
    if need_probe:
        ev = threading.Event() if first_cold else None
        threading.Thread(target=_probe_monitor, args=(url, ev),
                         name="monitor-probe", daemon=True).start()
        if ev is not None:
            # 首次冷态最多等 40ms（本机存活服务通常 <2ms 应答），避免 Windows 拒连 1-2s 卡死
            ev.wait(timeout=0.04)
            with _MON_LOCK:
                return url if (_MON["url"] == url and _MON["ok"]) else ""
    return url if cached_ok else ""


def monitor_link(cls="tb-ext"):
    """工具条 / 页脚里的外链。只有探测到对方在跑才返回 HTML。"""
    url = monitor_url()
    if not url:
        return ""
    return ('<a class="%s" href="%s" target="_blank" rel="noopener" '
            'title="打开 WorkBuddy 用量监视：今日消耗、生成速度、缓存命中率">'
            '实时用量 ↗</a>' % (cls, esc(url)))


_CSS_MIN = {}


def _squeeze_css(css):
    """去掉注释、把连续空白折成一个空格。

    只动字符串之外的内容：选择器、声明、@media 的空格一个不改，因此不会
    破坏 `content:"…"`、`calc(100% - 1px)` 这类需要精确空白的写法。
    样式片段在进程内只有几种组合，压缩结果按原串缓存，运行期只多一次字典查找。
    """
    hit = _CSS_MIN.get(css)
    if hit is not None:
        return hit
    out, i, n = [], 0, len(css)
    quote = ""
    while i < n:
        c = css[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(css[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "\"'":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and css[i + 1] == "*":
            j = css.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in " \t\r\n":
            j = i
            while j < n and css[j] in " \t\r\n":
                j += 1
            out.append(" ")
            i = j
            continue
        out.append(c)
        i += 1
    res = "".join(out).replace("; }", "}").replace(";} ", "}").replace(";} ", "}")
    res = res.replace("} ", "}")
    _CSS_MIN[css] = res
    return res


# 流式响应的分段标记：page() 在页眉与正文之间留一个注释，Handler 才能把
# 「先画页眉 + 骨架，再补正文」拆成两段发。放在模板里而不是在 Handler 里找
# 字符串，是为了以后调模板时拆分点不会悄悄漂走。
PAGE_SPLIT = "<!--ttbody-->"

# 骨架样式：只在真的要等的时候出现。
# ① opacity 从 0 起、延迟 140ms 才淡入 —— 20~100ms 的会话根本看不到它，
#    不会出现「闪一下白屏」；
# ② 唯一动的东西是进度条的 transform:scaleX()，走合成层，不触发布局与重绘
#    （不用 width / background-position，也不给 will-change，避免常驻显存）；
# ③ contain:strict 把骨架与正文的重排范围隔开，正文流式到达不带动骨架；
# ④ 撤场用 0.14s 的 opacity→0 + visibility:hidden，动画结束即释放合成层，
#    比 display:none 少一次硬切。
BOOT_CSS = (
    "@view-transition{navigation:none}"
    "#ttboot{position:fixed;inset:0;z-index:99;display:grid;place-items:center;"
    "font:14px/1.65 system-ui,-apple-system,\"Noto Sans CJK SC\",sans-serif;"
    "background:var(--bg,#F4F3EF);color:var(--fg,#2C2C2A);contain:strict;opacity:0;"
    "animation:ttboot-in .18s var(--ease,cubic-bezier(.22,.68,.24,1)) .14s both}"
    "#ttboot.now{opacity:1;animation:none}"
    "#ttboot .bx{box-sizing:border-box;display:flex;flex-direction:column;gap:14px;align-items:center;"
    "width:min(76vw,360px);padding:26px 28px;border-radius:12px;"
    "background:var(--panel,#FAF9F6);border:1px solid var(--line,#DFDDD5);"
    "box-shadow:var(--shadow,0 1px 2px #0000000a,0 2px 8px #00000008)}"
    "#ttboot .bd{display:flex;align-items:center;gap:8px;font-size:15px;"
    "font-weight:600;letter-spacing:.01em;color:var(--fg,#2C2C2A)}"
    "#ttboot .dot{width:8px;height:8px;border-radius:50%;background:var(--accent,#2E7D74);"
    "animation:ttboot-dot 1.2s var(--ease-in,cubic-bezier(.4,0,.2,1)) infinite}"
    "#ttboot .bar{position:relative;width:100%;height:3px;border-radius:3px;"
    "background:var(--track,#F1EFE8);overflow:hidden}"
    "#ttboot .bar i{position:absolute;inset:0;background:var(--accent,#2E7D74);"
    "transform-origin:0 50%;animation:ttboot-run 1.1s var(--ease-in,cubic-bezier(.4,0,.2,1)) infinite}"
    "#ttboot .tx{font-size:12px;line-height:1.65;color:var(--muted,#5F5E5A);text-align:center}"
    "#ttboot .k{font-family:ui-monospace,monospace;color:var(--fg,#2C2C2A)}"
    "@keyframes ttboot-in{from{opacity:0}to{opacity:1}}"
    "@keyframes ttboot-dot{0%,100%{opacity:.35;transform:scale(.85)}"
    "50%{opacity:1;transform:scale(1.15)}}"
    "@keyframes ttboot-run{0%{transform:translateX(-30%) scaleX(.18)}"
    "55%{transform:translateX(35%) scaleX(.55)}"
    "100%{transform:translateX(105%) scaleX(.25);opacity:.4}}"
    "@keyframes ttboot-out{to{opacity:0;visibility:hidden}}"
    "@keyframes ttboot-done{from{transform:translateX(0) scaleX(.62);opacity:1}"
    "to{transform:translateX(0) scaleX(1);opacity:1}}"
    "@keyframes ttboot-bx-out{to{opacity:0;transform:translateY(-12px) scale(.97)}}"
    "@keyframes ttboot-hd-in{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:none}}"
    "@keyframes ttboot-pg-in{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}"
    "@media(prefers-color-scheme:dark){#ttboot{background:var(--bg,#15171A);color:var(--fg,#E4E6E8)}"
    "#ttboot .bx{background:var(--panel,#1C1F23);border-color:var(--line,#33383F);"
    "box-shadow:var(--shadow,0 1px 2px #00000040,0 2px 8px #00000030)}"
    "#ttboot .bd,#ttboot .k{color:var(--fg,#E4E6E8)}#ttboot .tx{color:var(--muted,#A7ACB3)}"
    "#ttboot .bar{background:var(--track,#262A30)}#ttboot .dot,#ttboot .bar i{background:var(--accent,#6FC2B4)}}"
    "@media(prefers-reduced-motion:reduce){#ttboot{animation:ttboot-in .12s both}"
    "#ttboot.now{animation:none;opacity:1}"
    "#ttboot .bar i{animation:none;transform:scaleX(.45)}"
    "#ttboot .dot{animation:none;opacity:1}}")

# 撤场样式跟在正文末尾：正文已经解析并排好版，这一帧才撤骨架。
# 全屏冷启动（#ttboot.now）走三段衔接：进度条平滑冲顶 → 骨架卡片轻抬淡出 → 页眉与正文上浮显现；
# 动画采用 backwards，结束后释放合成层，不影响下拉菜单与弹窗层叠。
BOOT_OFF = (
    '<style>'
    '#ttboot{animation:ttboot-out .14s var(--ease,cubic-bezier(.22,.68,.24,1)) forwards;pointer-events:none}'
    '#ttboot .bar i,#ttboot .dot{animation:none}'
    '#ttboot.now{animation:ttboot-out .22s var(--ease,cubic-bezier(.22,.68,.24,1)) .1s forwards;pointer-events:none}'
    '#ttboot.now .bar i{animation:ttboot-done .16s var(--ease,cubic-bezier(.22,.68,.24,1)) forwards}'
    '#ttboot.now .dot{animation:none;opacity:1;transform:scale(1)}'
    '#ttboot.now .bx{animation:ttboot-bx-out .2s var(--ease-in,cubic-bezier(.4,0,.2,1)) .08s forwards}'
    '#ttboot.now~header{animation:ttboot-hd-in .36s var(--ease-in,cubic-bezier(.4,0,.2,1)) .12s backwards}'
    '#ttboot.now~.wrap{animation:ttboot-pg-in .44s var(--ease-in,cubic-bezier(.4,0,.2,1)) .14s backwards}'
    '#ttboot.now~.wrap .hero .kpi b.kpi-value{animation:tt-kpi-in .46s var(--ease-in,cubic-bezier(.4,0,.2,1)) .24s backwards}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(2) b.kpi-value{animation-delay:.27s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(3) b.kpi-value{animation-delay:.3s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(4) b.kpi-value{animation-delay:.33s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(5) b.kpi-value{animation-delay:.36s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(n+6) b.kpi-value{animation-delay:.39s}'
    '#ttboot.now~.wrap .ovgrid .donut-arcs{animation:tt-ring-sweep .62s .26s var(--ease-in,cubic-bezier(.4,0,.2,1)) backwards}'
    '#ttboot.now~.wrap .ovgrid .cal-m{animation:tt-kpi-in .44s var(--ease-in,cubic-bezier(.4,0,.2,1)) .28s backwards}'
    '#ttboot.now~.wrap .ovgrid .cal-m:nth-child(2){animation-delay:.33s}'
    '#ttboot.now~.wrap .ovgrid .cal-m:nth-child(3){animation-delay:.38s}'
    '@media(prefers-reduced-motion:reduce){#ttboot.now{animation:ttboot-out .12s forwards}'
    '#ttboot.now .bar i,#ttboot.now .bx,#ttboot.now~header,#ttboot.now~.wrap,'
    '#ttboot.now~.wrap .hero .kpi b.kpi-value,#ttboot.now~.wrap .ovgrid .cal-m{animation:none}'
    '#ttboot.now~.wrap .ovgrid .donut-arcs{animation:none;--tt-sweep:360deg}}'
    '</style>'
)


def boot_html(hint, immediate=False):
    """等待期盖在正文位置上的骨架：合成层进度条 + 一行说明。

    immediate=True 供冷启动 / 刷新等全屏等待页使用：0ms 立即显形，不再白屏卡顿；
    默认 immediate=False 保留 140ms 淡入延迟，确保快请求完全不闪。
    aria-live=polite 让读屏在骨架出现时播报一次，不再是「没有反应的页面」。
    """
    cls = ' class="now"' if immediate else ''
    head = '<div class="bd"><span class="dot" aria-hidden="true"></span>Token 轨迹</div>' if immediate else ''
    return ('<div id="ttboot"%s role="status" aria-live="polite"><div class="bx">%s'
            '<div class="bar"><i></i></div><div class="tx">%s</div></div></div>'
            % (cls, head, hint))


def _safe_local_target(path, qs=""):
    """只允许本站绝对路径：拒 //host（协议相对跳转）与反斜杠。

    Referer 为 http://127.0.0.1:8765//evil.com/x 时 urlsplit 的 host 校验会通过，
    但 path 是 //evil.com/x，直接放进 Location 就是开放重定向。
    """
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        path = "/"
    return path + qs


CSS_PERF = """
.perf-msg{display:flex;align-items:flex-start;gap:9px;padding:11px 14px;border-radius:10px;margin:0 0 16px;font-size:13px;line-height:1.55;border:1px solid var(--border)}
.perf-msg svg{flex:none;margin-top:2px}
.perf-msg.ok{background:var(--ok-bg);color:var(--ok-fg);border-color:var(--rule)}
.perf-msg.err{background:var(--neg-bg);color:var(--neg);border-color:var(--neg2)}
.perf-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:0 0 18px}
@media(max-width:780px){.perf-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.perf-kpi{background:var(--panel2);box-shadow:var(--shadow);border:1px solid var(--line);border-radius:11px;padding:12px 14px;display:flex;flex-direction:column;gap:4px}
.perf-kpi-top{display:flex;align-items:center;justify-content:space-between;gap:8px}
.perf-kpi .kl{font-size:11.5px;color:var(--faint);font-weight:500}
.perf-kpi .ki{width:24px;height:24px;border-radius:7px;display:inline-flex;align-items:center;justify-content:center;
 background:var(--track);color:var(--muted);flex:none}
.perf-kpi.is-ok .ki{background:var(--ok-bg);color:var(--ok-fg)}
.perf-kpi.is-accent .ki{background:var(--accent-bg);color:var(--accent-d)}
.perf-kpi .kv{font-size:15px;font-weight:600;color:var(--fg);font-variant-numeric:tabular-nums;word-break:break-word;line-height:1.3}
.perf-kpi .ks{font-size:11.5px;color:var(--muted);line-height:1.45}
.perf-form{margin:0}
.perf-sec{background:var(--panel2);border:1px solid var(--line);border-radius:13px;margin:0 0 16px;box-shadow:var(--shadow-card);overflow:hidden}
.perf-sec-mem{border-top:3px solid var(--ok-fg)}
.perf-sec-disk{border-top:3px solid var(--accent)}
.perf-sec-hd{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
 padding:14px 18px;background:var(--panel);border-bottom:1px solid var(--line2)}
.perf-sec-title{display:flex;align-items:center;gap:10px;min-width:0}
.perf-ic{width:32px;height:32px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;flex:none;
 background:var(--track);color:var(--muted)}
.perf-sec-mem .perf-ic{background:var(--ok-bg);color:var(--ok-fg)}
.perf-sec-disk .perf-ic{background:var(--accent-bg);color:var(--accent-d)}
.perf-sec-hd h2{margin:0;padding:0;border:0;font-size:15px;font-weight:600;color:var(--fg);line-height:1.3}
.perf-sec-sub{font-size:12px;color:var(--muted);margin-top:2px;line-height:1.45}
.perf-sec-bd{padding:16px 18px}
.perf-pill{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:500;white-space:nowrap}
.perf-pill.ok{background:var(--ok-bg);color:var(--ok-fg)}
.perf-pill.disk{background:var(--accent-bg);color:var(--accent-fg)}
.perf-pill.off{background:var(--track);color:var(--muted)}
.perf-toggle-row{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:13px 15px;
 background:var(--panel);border:1px solid var(--line2);border-radius:10px;cursor:pointer;
 transition:border-color .16s var(--ease),background-color .16s var(--ease)}
.perf-toggle-row:hover{border-color:var(--accent)}
.perf-toggle-copy{min-width:0;flex:1}
.perf-toggle-copy b{display:inline-flex;align-items:center;gap:7px;font-size:13.5px;color:var(--fg);line-height:1.4}
.perf-toggle-copy small{display:block;font-size:12px;color:var(--muted);margin-top:3px;line-height:1.55}
.perf-sw{position:relative;flex:none;display:inline-flex;align-items:center}
.perf-sw input{position:absolute;opacity:0;width:38px;height:22px;margin:0;cursor:pointer}
.perf-sw-track{position:relative;display:inline-block;width:38px;height:22px;border-radius:6px;
 background:var(--track);border:1px solid var(--border);box-shadow:inset 0 1px 2px rgba(0,0,0,.07);
 transition:background-color .2s var(--ease),border-color .2s var(--ease)}
.perf-sw-track i{position:absolute;left:2px;top:2px;width:16px;height:16px;border-radius:4px;
 background:var(--sw-knob);border:1px solid var(--border);box-shadow:0 1px 2px rgba(0,0,0,.14);
 transition:transform .2s var(--ease),border-color .2s var(--ease)}
.perf-sw-track i::after{content:"";position:absolute;left:50%;top:3px;bottom:3px;width:2px;
 transform:translateX(-50%);border-radius:1px;background:var(--faint);transition:background-color .2s var(--ease)}
.perf-sw input:checked+.perf-sw-track{background:var(--accent);border-color:var(--accent)}
.perf-sw input:checked+.perf-sw-track i{transform:translateX(16px);border-color:transparent}
.perf-sw input:checked+.perf-sw-track i::after{background:var(--sw-bar-on)}
.perf-sw input:focus-visible+.perf-sw-track{box-shadow:0 0 0 3px var(--accent-bg)}
.perf-sw input:disabled+.perf-sw-track{opacity:.5;cursor:not-allowed}
.perf-builtin{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:12px}
@media(max-width:720px){.perf-builtin{grid-template-columns:1fr}}
.perf-bi{display:flex;align-items:flex-start;gap:9px;padding:10px 12px;border-radius:9px;
 background:var(--bg);border:1px dashed var(--line)}
.perf-bi svg{flex:none;color:var(--ok-fg);margin-top:2px}
.perf-bi b{display:block;font-size:12.5px;color:var(--fg);line-height:1.35}
.perf-bi span{display:block;font-size:11.5px;color:var(--muted);margin-top:2px;line-height:1.5}
.perf-disk-sub{margin-top:14px;padding:14px 0 0 16px;border-left:2px solid var(--accent);display:flex;flex-direction:column;gap:16px;
 transition:border-color .18s var(--ease)}
.perf-disk-sub>div{transition:opacity .18s var(--ease),filter .18s var(--ease)}
/* 总开关关闭时，下方配置整体锁定为灰：不随 hover / 聚焦恢复，鼠标点不到也调不了；
   勾选开关后由 :has 在同一页内即时解锁（零脚本），表单值仍随提交原样保留。 */
.perf-sec-disk:has(#cache-enabled:not(:checked)) .perf-disk-sub{border-left-color:var(--line);cursor:not-allowed}
.perf-sec-disk:has(#cache-enabled:not(:checked)) .perf-disk-sub>div{opacity:.42;filter:grayscale(1);pointer-events:none;user-select:none}
.perf-sec-disk:has(#cache-enabled:not(:checked)) .perf-disk-sub::before{content:"开启上方「启用磁盘索引缓存」后才可配置以下选项";
 display:block;margin:-4px 0 -6px;font-size:11.5px;color:var(--faint)}
.perf-step-hd{display:flex;align-items:center;gap:8px;margin:0 0 8px}
.perf-step-n{width:20px;height:20px;border-radius:6px;background:var(--track);color:var(--muted);
 font-size:11px;font-weight:700;display:inline-flex;align-items:center;justify-content:center;flex:none;
 font-variant-numeric:tabular-nums}
.perf-lab{display:block;font-size:13px;font-weight:600;color:var(--fg);margin:0}
.perf-input{width:100%;padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--fg);
 font:13px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.perf-input:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-bg)}
.perf-hint{font-size:11.5px;color:var(--faint);margin-top:6px;line-height:1.55}
.perf-hint code{font-family:ui-monospace,monospace;font-size:11px;background:var(--track);color:var(--accent-d);padding:0 4px;border-radius:3px}
.perf-radios,.perf-subchks{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
@media(max-width:780px){.perf-radios,.perf-subchks{grid-template-columns:1fr}}
.perf-radio,.perf-subchk{display:flex;align-items:flex-start;gap:9px;padding:11px 12px;border:1px solid var(--border);
 border-radius:10px;background:var(--bg);cursor:pointer;font-size:12.5px;line-height:1.5;color:var(--fg);
 transition:border-color .16s var(--ease),background-color .16s var(--ease),box-shadow .16s var(--ease)}
.perf-radio:hover,.perf-subchk:hover{border-color:var(--accent)}
.perf-radio:has(input:checked),.perf-subchk:has(input:checked){border-color:var(--accent);background:var(--accent-bg)}
.perf-radio input,.perf-subchk input{margin-top:3px;accent-color:var(--accent);flex:none}
.perf-opt-body{min-width:0;flex:1}
.perf-opt-top{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:3px}
.perf-radio b,.perf-subchk b{font-size:13px;color:var(--fg);line-height:1.35}
.perf-radio span,.perf-subchk span{display:block;font-size:11.5px;color:var(--muted);line-height:1.5}
.perf-meta{display:inline-block;margin-top:6px;padding:1px 6px;border-radius:5px;background:var(--panel);
 border:1px solid var(--line2);font-size:10.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.perf-savebar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;
 padding:13px 18px;background:var(--panel2);border:1px solid var(--line);border-radius:12px;margin:0 0 18px;box-shadow:var(--shadow)}
.perf-acts{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
.perf-acts form{display:inline;margin:0}
.perf-save-note{font-size:12px;color:var(--faint)}
.perf-split{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr);gap:14px;margin:0 0 16px}
@media(max-width:820px){.perf-split{grid-template-columns:1fr}}
.perf-card{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:0 0 16px;box-shadow:var(--shadow-card)}
.perf-split .perf-card{margin:0;display:flex;flex-direction:column;justify-content:space-between}
.perf-card-hd{display:flex;align-items:center;gap:8px;margin:0 0 8px}
.perf-card-hd svg{color:var(--accent-d);flex:none}
.perf-card h2{margin:0;padding:0;border:0;font-size:14.5px;font-weight:600;color:var(--fg)}
.perf-desc{margin:0 0 12px;font-size:12.5px;color:var(--muted);line-height:1.6}
.perf-btn-danger{border-color:var(--neg2);color:var(--neg)}
.perf-btn-danger:hover{background:var(--neg);color:#fff;border-color:var(--neg)}
.perf-tbl-wrap{overflow-x:auto;border:1px solid var(--line2);border-radius:10px}
.perf-tbl{width:100%;border-collapse:collapse;font-size:12.5px;line-height:1.55}
.perf-tbl th,.perf-tbl td{padding:9px 11px;border-bottom:1px solid var(--line2);text-align:left;vertical-align:top}
.perf-tbl th{font-size:11.5px;font-weight:600;color:var(--muted);background:var(--panel);white-space:nowrap}
.perf-tbl tr:last-child td{border-bottom:none}
.perf-tbl .grp td{background:var(--panel);font-size:11.5px;font-weight:600;color:var(--muted);padding:6px 11px;letter-spacing:.02em}
.perf-tag{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;white-space:nowrap}
.perf-tag.on{background:var(--ok-bg);color:var(--ok-fg)}
.perf-tag.off{background:var(--track);color:var(--muted)}
.perf-tag.warn{background:var(--warn-bg);color:var(--warn-fg)}
.perf-cmd{margin:8px 0 0;padding:10px 12px;border-radius:8px;background:var(--panel);border:1px solid var(--line2);
 font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--fg);overflow-x:auto}
.perf-tips{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:12px}
@media(max-width:720px){.perf-tips{grid-template-columns:1fr}}
.perf-tip{padding:9px 12px;border-radius:8px;background:var(--panel);border:1px solid var(--line2);
 font-size:12px;color:var(--muted);line-height:1.55}
.perf-tip b{color:var(--fg)}
"""

_COMPOSED_CSS_CACHE = {}
_STATIC_CSS_URLS = {}
_STATIC_CSS_FILES = {}
_NO_MOTION_CSS = ("\n@view-transition{navigation:none}"
                  "\n.hero,.session-list,.session-row,.donut-arcs{animation:none;transition:none;--tt-sweep:360deg}")
_NO_CV_CSS = "\n.workspace-group,.session-row,.subtree,.row,.row.srow{content-visibility:visible}"


def _css_mods(need=(), body=""):
    need = set(need or ())
    mods = []
    if "viz" in need or 'class="viz' in body or 'class="cal"' in body:
        mods.append("viz")
    if "hm" in need or 'class="hm"' in body:
        mods.append("hm")
    if "map" in need or 'class="map"' in body:
        mods.append("map")
    if "chart" in need or 'class="chart"' in body:
        mods.append("chart")
    if "fold" in need or 'class="hitfold' in body:
        mods.append("fold")
    if "nav" in need or 'class="navgrid"' in body:
        mods.append("nav")
    if "index" in need or 'class="ovgrid"' in body:
        mods.append("index")
    if "perf" in need or 'class="perf-card"' in body:
        mods.append("perf")
    return tuple(mods)


def _mod_css_text(mods):
    parts = []
    _map = {
        "viz": CSS_VIZ, "hm": CSS_HM, "map": CSS_MAP,
        "chart": CSS_TREND, "fold": CSS_FOLD, "nav": CSS_NAV,
        "index": CSS_INDEX, "perf": CSS_PERF,
    }
    for m in mods:
        parts.append(_map[m])
    return "".join(parts)


def _compose_css(need=(), body="", with_motion=True):
    mods = _css_mods(need, body)
    key = (mods, bool(with_motion))
    hit = _COMPOSED_CSS_CACHE.get(key)
    if hit is not None:
        return hit
    css = CSS + _mod_css_text(mods)
    if not with_motion:
        css += _NO_MOTION_CSS
    out = _squeeze_css(css)
    _COMPOSED_CSS_CACHE[key] = out
    return out


def _static_css_url(mods=()):
    """按内容哈希注册同源不可变 CSS 静态资源（按需懒预压缩 gzip），供 Blink MemoryCache 跨页复用。"""
    key = tuple(mods)
    url = _STATIC_CSS_URLS.get(key)
    if url is not None:
        return url
    raw = _squeeze_css(CSS if not key else _mod_css_text(key)).encode("utf-8")
    raw_gz = gzip.compress(raw, compresslevel=6, mtime=0) if GZIP_STATIC else None
    digest = hashlib.sha256(raw).hexdigest()[:10]
    name = "base" if not key else ("mod-" + "-".join(key))
    url = "/static/%s-%s.css" % (name, digest)
    _STATIC_CSS_URLS[key] = url
    _STATIC_CSS_FILES[url] = [raw, raw_gz, '"%s"' % digest]
    return url


def _css_head_tags(need=(), body="", with_motion=True, extra_inline=""):
    """性能优化开启时输出同源强缓存 <link>，关闭或 ?standalone=1 时全量内联 <style> 并恢复可见渲染。"""
    if PERF_OPT and not INLINE_CSS.get():
        mods = _css_mods(need, body)
        tags = '<link rel="stylesheet" href="%s">' % _static_css_url(())
        if mods:
            tags += '<link rel="stylesheet" href="%s">' % _static_css_url(mods)
        inline = ("" if with_motion else _squeeze_css(_NO_MOTION_CSS)) + (extra_inline or "")
        if inline:
            tags += '<style>%s</style>' % inline
        return tags
    return '<style>%s%s%s</style>' % (
        _compose_css(need, body, with_motion),
        _squeeze_css(_NO_CV_CSS),
        extra_inline or "")


def page(title, crumbs, body, sub="", extra_head="", need=(), topbar="",
         timebar="", with_motion=True):
    """need 显式声明本页需要的图表样式片段（"viz"/"hm"/"map"/"chart"/
    "fold"/"nav"/"index"），与 body 探测取并集。

    探测靠扫 body 里的 class 子串，只在「图形一定有输出」时可靠：空库时
    index_overview() 返回空串，.ovgrid 不出现，而 .hero / .toolbar 照常渲染，
    整页就会裸样式。这类边界由调用方显式声明，探测继续兜住其余页面。
    """
    # rel="expect" 放在 <title> 之前（离线导出 standalone=1 时省略）：
    # 1) 整页直出时（如切平台），让支持跨文档视图过渡的浏览器等完整正文解析到 #tt-ready
    #    再触发首帧与 pagereveal，彻底消除大页（全部 / WorkBuddy 约 80 KB）在 32 KB 首包处
    #    半截绘制、导致搜索框 / 工具条白闪重绘的问题；
    # 2) 流式骨架页（boot_page_head / page_head_block）不走 page()，而 page_from_header()
    #    从 </title> 之后截取样式与正文，因此不会干扰冷启动骨架 0ms 立即显形。
    expect_tag = ('' if INLINE_CSS.get()
                  else '<link rel="expect" blocking="render" href="#tt-ready">')
    head = ('<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '%s<title>%s · Token 轨迹</title>%s' %
            (expect_tag, esc(title), _css_head_tags(need, body, with_motion)))
    back = back_link(crumbs)
    h1 = '<h1>%s</h1>' % esc(title)
    # 更新控件独占页眉顶行的右上角（面包屑在左），平台切换留在标题行右侧；
    # 两行分开，不再和「平台」挤在同一段里。说明文字再另起一行左对齐。
    top = '<div class="hd-top">%s%s</div>' % (crumb(crumbs), update_tools())
    hd = ('<div class="hdrow">%s%s</div>' % (h1, topbar) +
          ('<div class="sub sub-wide">%s</div>' % esc(sub) if sub else '') +
          timebar)
    sprite = PLAT_DEFS_SVG if ('tt-p-' in topbar or 'tt-p-' in body) else ''
    doc = (head + sprite + '<header><div class="wrap">' + top + hd +
           '</div></header>' + PAGE_SPLIT + '<div class="wrap">' +
           update_banner() + extra_head + body +
           '<span id="tt-ready" hidden></span>' +
           '<footer><span>本页 HTML @@KB@@ KB</span>' +
           '<span>只读本地数据 · 服务端渲染</span>' +
           back_link(crumbs, footer=True) +
           monitor_link("ext") + version_link() +
           '<span class="foot-copy">© 大晋帝国之谶 · '
           '<a href="%s" target="_blank" rel="noopener">知乎 ↗</a> · '
           '<a href="%s" target="_blank" rel="noopener">GitHub ↗</a></span>' %
           (esc(ZHIHU_URL), esc(GITHUB_URL)) + stop_control() + '</footer>' +
           back + '</div></html>')
    # 页脚口径与 96 KB 硬闸对齐：算整页响应字节（含内联 CSS 与 header），
    # 不是只算 body。@@KB@@ 为 6 字节纯 ASCII，替换后的 kb 也是纯 ASCII，
    # 只需对 doc 做一次 UTF-8 编码即可用整数运算迭代到精确字节数。
    base_bytes = len(doc.encode("utf-8")) - 6
    kb = "0.0"
    for _ in range(6):
        nxt = "%.1f" % ((base_bytes + len(kb)) / 1024.0)
        if nxt == kb:
            break
        kb = nxt
    return doc.replace("@@KB@@", kb, 1)


# 流式第一段要带全量图形样式：正文还没算出来，page() 的样式探测无从下手。
# 多出的几 KB CSS 相对详情页正文（几十到几百 KB）可忽略，而第二段不再带 CSS，
# 整页总字节只比原来多这一小截。
_STREAM_NEED = ("viz", "hm", "map", "chart", "fold", "nav")


def boot_page_head(title, crumbs, hint, need=None, immediate=True):
    """冷启动 / 刷新 / 检索页面的流式第一段：文档头 + 自包含加载动画，**不含渲染阻塞 CSS 与 header**。

    首段仅内联极小的自包含 BOOT_CSS（自带浅/深色回退），浏览器收到首包即可 0ms
    绘出加载动画，无需等待 /static/*.css 往返与后端索引锁竞争；整页所需样式表随
    page_from_header() 紧贴在 <header> 之前发出，样式就绪后再撤掉骨架，零闪烁。
    """
    head = ('<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s · Token 轨迹</title><style>%s</style>' %
            (esc(title), BOOT_CSS))
    return head + boot_html(hint, immediate=immediate)


def _fix_footer_kb(rest, head_bytes):
    if not head_bytes:
        return rest
    total = head_bytes + len(rest.encode("utf-8"))
    for _ in range(3):
        kb = "%.1f" % (total / 1024.0)
        new = re.sub(r"(<footer><span>本页 HTML )[\d.]+( KB</span>)",
                     r"\g<1>" + kb + r"\g<2>", rest, count=1)
        if new == rest:
            break
        total += len(new.encode("utf-8")) - len(rest.encode("utf-8"))
        rest = new
    return rest


def page_from_header(doc, head_bytes=0):
    """流式第二段：页面样式标签（<link>/<style>）+ <header> 起到底。

    与 page_tail 的区别是分割点：详情页从 PAGE_SPLIT（页眉之后）切，全屏等待页从
    <header> 切并补发 doc 头部生成的精确样式标签——首段不发外链 CSS 以保证加载动画
    0ms 落屏，此处样式表位于 <header> 与 BOOT_OFF 之前，浏览器会先应用样式再撤场。
    """
    i = doc.find("<header>")
    if i < 0:
        return page_tail(doc, head_bytes)
    t_end = doc.find("</title>", 0, i)
    css_part = doc[t_end + 8:i] if t_end >= 0 else ""
    rest = css_part + doc[i:]
    # 先插撤场样式再报口径：BOOT_OFF 也占真实字节，先算后插会少报 0.15~0.2 KB。
    if "</html>" in rest:
        rest = rest.replace("</html>", BOOT_OFF + "</html>", 1)
    else:
        rest = rest + BOOT_OFF
    return _fix_footer_kb(rest, head_bytes)


def page_head_block(title, crumbs, hint, sub="", topbar="", need=None):
    """流式页面第一段：文档头 + 页眉 + 骨架，正文留到解析完再补。

    直接拼 <head> + <header>，不构造丢弃的页脚。
    """
    use_need = _STREAM_NEED if need is None else need
    head = ('<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s · Token 轨迹</title>%s' %
            (esc(title), _css_head_tags(use_need, extra_inline=BOOT_CSS)))
    h1 = '<h1>%s</h1>' % esc(title)
    top = '<div class="hd-top">%s%s</div>' % (crumb(crumbs), update_tools())
    hd = ('<div class="hdrow">%s%s</div>' % (h1, topbar) +
          ('<div class="sub sub-wide">%s</div>' % esc(sub) if sub else ''))
    return head + '<header><div class="wrap">' + top + hd + '</div></header>' + boot_html(hint)


def page_tail(doc, head_bytes=0):
    """流式页面第二段：正文起到底，末尾附骨架撤场样式。

    doc 不是本模板生成的（异常分支手拼）时原样返回，避免 split 把内容吃掉。
    """
    if PAGE_SPLIT not in doc:
        return BOOT_OFF + doc
    rest = doc.split(PAGE_SPLIT, 1)[1]
    # 先插撤场样式再报口径：BOOT_OFF 也占真实字节，先算后插会少报 0.15~0.2 KB。
    if "</html>" in rest:
        rest = rest.replace("</html>", BOOT_OFF + "</html>", 1)
    else:
        rest = rest + BOOT_OFF
    return _fix_footer_kb(rest, head_bytes)


def _detail_stream_need(path):
    """按详情子路由精确声明所需 CSS 模块，避免流式首段携带十几 KB 无用样式。"""
    if "/map" in path:
        return ("viz", "map")
    if "/trend" in path:
        return ("viz", "chart")
    if "/c/" in path or "/calls" in path:
        return ("fold",)
    if any(seg in path for seg in ("/b/", "/o/", "/t/", "/compact", "/tools", "/search", "/find")):
        return ()
    return ("viz", "nav", "fold")


def stream_head(sid, path=""):
    """判断这次要不要先发骨架；不需要时返回 None 走原来的整页响应。

    覆盖本地与全部外部源（Codex / Antigravity / DSH .zst / ZCode）：
    - 本地/外部文件均检查 source_bytes 与 s["file"] 磁盘体积；
    - .zst/.zstd 压缩流按 6× 估算解压后体积；
    - 无单文件体积的外部源（如 ZCode SQLite）按调用数估算；
    - 阈值降到 1 MB（骨架自带 140ms 淡入延迟，快于 140ms 的会话用户完全看不到闪屏，
      慢于 140ms 或排在 DETAIL_GATE 后的会话都能平滑展示进度条）。
    """
    s = STORE.by_id(sid)
    if not s or STORE.is_cached(sid):
        return None
    size = s.get("source_bytes") or 0
    src = s.get("path") or ""
    fhint = s.get("file") or ""
    if not size and src and "://" not in src:
        try:
            size = os.path.getsize(src)
        except OSError:
            size = 0
    if not size and fhint and "://" not in fhint:
        try:
            size = os.path.getsize(fhint)
        except OSError:
            size = 0
    est_size = size
    if est_size and fhint.lower().endswith((".zst", ".zstd")):
        est_size *= 6
    if not est_size and "://" in src:
        est_size = (s.get("raw_calls") or s.get("calls") or 0) * 16384
    if est_size < 1 * 1024 * 1024:
        if os.environ.get("TRACE_VERBOSE"):
            sys.stderr.write("  stream? %s %.1fMB cached=%s -> off\n"
                             % (sid[:8], est_size / 1048576.0, STORE.is_cached(sid)))
        return None
    if os.environ.get("TRACE_VERBOSE"):
        sys.stderr.write("  stream? %s %.1fMB -> on\n" % (sid[:8], est_size / 1048576.0))
    title = s.get("ai") or s.get("title") or sid
    what = "定位目标块" if "/b/" in path or "/c/" in path or "/o/" in path else "解析会话全文"
    size_desc = ("%.1f MB" % (size / 1048576.0)) if size else ("%d 次调用" % (s.get("calls") or 0))
    hint = ('正在%s <b class="k">%s</b><br>首次打开需要重建索引（%s），完成后会进缓存'
            % (what, esc(title[:26]), size_desc))
    return page_head_block(title, [("索引", "/"), (title[:30], "")], hint,
                           need=_detail_stream_need(path))


def stream_tail(view, q, m, head_bytes=0):
    """算出流式第二段：调用视图函数，把整页拆成「正文起到底」。

    这里已经发出 200，视图再报 404/500 也改不了状态码，只能把错误画进页面；
    对不存在的 sid，stream_head 阶段就返回 None 走了正常状态码路径，所以
    真正会走到这里的只有「解析中途出错」这一类。
    """
    try:
        out = view(q, m)
        doc = out[2] if isinstance(out, tuple) else out
    except KeyError as e:
        doc = page("404", [("索引", "/"), ("未找到", "")],
                   '<div class="warn">%s</div><a class="btn" href="/">回索引</a>' % esc(str(e)))
    except Exception:
        traceback.print_exc()
        doc = page("500", [("索引", "/"), ("错误", "")],
                   '<div class="warn">服务端出错，详见终端日志。</div>')
    return page_tail(doc, head_bytes)


# 详情页解析串行化：GIL 下多线程解析只是互相拖慢（本机实测 4 个大会话并发，
# 单页 p50 从 0.97s 涨到 3.6s，总墙钟几乎不变）。串行后先点的先出结果，其余
# 请求在各自浏览器里跑骨架，而不是四页一起慢四倍。预热线程不走这道闸，
# 所以不会与等待中的请求互等成环。
DETAIL_GATE = threading.Semaphore(1)
# 首个 HTML 页面已经发给浏览器（首页或详情页都算）。
# 全量索引等它才开工：冷启动时两边抢 8 个核，实测会把首页从 3.7s 拖到 5.1s。
FIRST_HOME = threading.Event()


def gated_tail(view, q, m, head_bytes=0):
    """流式第二段入口：占住解析闸门后再算正文。"""
    with DETAIL_GATE:
        return stream_tail(view, q, m, head_bytes)


def clamp_p(q, total, size):
    """与 pager() 同步夹取页码：p 越界时不出现「页码显示最后一页但列表为空」。

    p 是内部 0 基页码；跳转表单提交 p1（用户看到的 1 基页码），优先读它。
    """
    pages = max(1, (total + size - 1) // size)
    if q.get("p1"):
        p = qint(q, "p1", 1, 1, 1000000) - 1
    else:
        p = qint(q, "p")
    return max(0, min(p, pages - 1))


def _page_numbers(p, pages, radius=2):
    """页码窗口：首尾 + 当前页两侧，空档用 None 表示省略号。

    页数多时只渲染最多 7 个页码，避免一页几百个链接把 DOM 撑大。
    """
    nums = {0, pages - 1}
    nums.update(range(max(0, p - radius), min(pages - 1, p + radius) + 1))
    out, prev = [], None
    for n in sorted(nums):
        if prev is not None and n - prev > 1:
            out.append(None)
        out.append(n)
        prev = n
    return out


def pager(base, q, p, size, total, label="条"):
    """分页条：首页 / 尾页 / 页码窗口 / 跳页表单，全链链接零脚本。

    base 是路径，q 是已解析的 query dict（保留除 p、p1 外的参数）。
    跳页表单提交 1 基的 p1，服务端 clamp_p 优先读它。
    """
    pages = max(1, (total + size - 1) // size)
    p = max(0, min(p, pages - 1))
    if pages <= 1:
        # 只有一页时不渲染分页条：四个禁用按钮 + 单页码 + 跳页表单全是死控件，
        # 而会话页一次能挂五个分页条（调用 / 轮次 / 块 / 上下文趋势），纯噪音。
        return ""
    # 翻页链接不传播一次性动作/状态参数，避免点完刷新或导出后每翻一页都重复触发。
    _skip = ("p", "p1", "refresh", "_upd", "_desktop", "_privacy_changed",
             "standalone", "download")
    rest = {k: v[0] for k, v in q.items() if k not in _skip and v}

    def link(n):
        d = dict(rest)
        if n:
            d["p"] = n
        return base + ("?" + urlencode(d) if d else "")

    nums = _page_numbers(p, pages) if pages > 7 else list(range(pages))
    chips = []
    for n in nums:
        if n is None:
            chips.append('<span class="pg-gap" aria-hidden="true">…</span>')
        elif n == p:
            chips.append('<span class="pg on" aria-current="page">%d</span>' % (n + 1))
        else:
            chips.append('<a class="pg" href="%s">%d</a>' % (esc(link(n)), n + 1))
    hidden = "".join('<input type="hidden" name="%s" value="%s">' %
                     (esc(k), esc_attr(v)) for k, v in rest.items())
    jump = ('<form class="pgjump" method="get" action="%s" role="search" '
            'aria-label="跳转页码">%s<label>跳至</label>'
            '<input type="number" name="p1" min="1" max="%d" value="%d" '
            'inputmode="numeric"><button type="submit">页</button></form>' %
            (esc(base), hidden, pages, p + 1))
    return ('<div class="pager">'
            '<a class="pg %s" href="%s" aria-label="首页">« 首页</a>' %
            ("off" if p == 0 else "", esc(link(0))) +
            '<a class="btn %s" href="%s">← 上一页</a>' %
            ("off" if p == 0 else "", esc(link(p - 1))) +
            '<span class="pgset">%s</span>' % "".join(chips) +
            '<a class="btn %s" href="%s">下一页 →</a>' %
            ("off" if p >= pages - 1 else "", esc(link(p + 1))) +
            '<a class="pg %s" href="%s" aria-label="尾页">尾页 »</a>' %
            ("off" if p >= pages - 1 else "", esc(link(pages - 1))) +
            '<span class="info">第 %d / %d 页 · 共 %s %s · 本页 %s</span>' %
            (p + 1, pages, nfmt(total), label,
             nfmt(min(size, max(0, total - p * size)))) +
            jump + '</div>')


def qint(q, key, default=0, lo=0, hi=1000000):
    try:
        return max(lo, min(hi, int(q.get(key, [default])[0])))
    except (ValueError, TypeError):
        return default


def qstr(q, key, default=""):
    return (q.get(key) or [default])[0]


def kpi_cols(n):
    """数字带的列数：优先让每行填满，避免最后一行只剩一两格、右边空一片。

    6 列 ≈ 178 px / 7 列 ≈ 152 px（1120 容器内），足够容纳 9 位带千分位的数字
    加单位；8 项拆成 4×2 而不是挤成一行 8 格。列宽由 kpi_weights 再细分。
    """
    if n <= 7:
        return max(1, n)
    if n % 7 == 0:
        return 7
    if n % 6 == 0:
        return 6
    if n % 5 == 0:
        return 5
    if n % 4 == 0:
        return 4
    return min(6, n)


def _text_px(s, fs):
    """粗估一段文字的显示宽度（px）：CJK 记 1em，西文 0.56em，逗号/空格更窄。

    只用来分配 KPI 列宽，不需要精确：误差在几十 px 内，靠后面的底盘吸收。
    """
    w = 0.0
    for ch in s:
        if ch == " ":
            w += fs * .28
        elif ord(ch) < 128:
            w += fs * (.30 if ch in ",.:·%|" else .56)
        else:
            w += fs
    return w


# 首页 KPI 的线性小图标：与 /perf 的 .perf-kpi .ki 同款 24×24 stroke SVG，
# 颜色按指标语义给，避免一排纯数字显得干巴。
KPI_ICONS = {
    "会话": ('<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/>'
             '<circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/>'
             '<path d="M16 3.13a4 4 0 0 1 0 7.75"/>', "var(--p0)"),
    "工作区": ('<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9'
               'a2 2 0 0 1 2 2z"/>', "var(--p1)"),
    "模型调用": ('<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
                 "var(--p2)"),
    "WB 积分": ('<path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88'
                'L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z"/>',
                "var(--credit)"),
    "累计积分": ('<path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88'
                 'L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z"/>',
                 "var(--credit)"),
    "估算成本": ('<path d="M21 12V7H5a2 2 0 0 1 0-4h14v4"/>'
                 '<path d="M3 5v14a2 2 0 0 0 2 2h16v-5"/>'
                 '<path d="M18 12a2 2 0 0 0 0 4h4v-4z"/>', "var(--warn-fg)"),
    "累计输入 token": ('<polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>'
                       '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>',
                       "var(--accent-d)"),
    "累计输出 token": ('<polyline points="7 8 12 3 17 8"/><line x1="12" y1="3" x2="12" y2="15"/>'
                       '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>',
                       "var(--accent-d)"),
}


def kpi_weights(items, cols, fs=18, pad=32, last_span=1, icon_pad=0):
    """按内容宽度给每列一个 fr 权重，替代「每格一样宽」。

    「会话 11」只要 60 px，而「177,353,380 token」要 160 px；等分的结果就是
    左边一片空白、右边数字贴着边框。这里以每列最宽的那格为基准，加一个
    固定底盘（保证短格不贴边），再压到 2.6 倍以内（避免一个长数字吃掉半行）。
    同一列的多行取最大值，所以 12 项 6 列的两行也仍然对齐；末尾跨多列的宽格按跨度均摊。
    """
    need = [0.0] * cols
    last_i = len(items) - 1
    for i, (k, v) in enumerate(items):
        n = max(_text_px(str(v), fs), _text_px(str(k), 12.5) + icon_pad) + pad
        if i == last_i and last_span > 1:
            per = n / float(last_span)
            start = i % cols
            for s in range(last_span):
                if start + s < cols:
                    need[start + s] = max(need[start + s], per)
        else:
            need[i % cols] = max(need[i % cols], n)
    raw = [n + 46.0 for n in need]
    lo = min(raw) or 1.0
    return " ".join("minmax(0,%.2ffr)" % min(r / lo, 2.6) for r in raw)


def kpi(items, fs=18, pad=32, animate_values=False, icons=False):
    """KPI 数字带。fs/pad 由调用方按版面给：首页 hero 用 21px 字号、18px 内边距。
    icons=True 时在标签前挂一枚与 /perf 同风格的线性 SVG 小图标（按标签查 KPI_ICONS）。
    """
    n = len(items)
    cols = kpi_cols(n)
    rem = n % cols if n > cols else 0
    last_span = (cols - rem + 1) if rem else 1
    cells = []
    for idx, (label, value) in enumerate(items):
        attrs = ""
        if animate_values:
            # 按指标和值匹配快照。数值变化时，旧值和新值各自进出。
            metric = "累计积分" if label == "WB 积分" else label
            key = hashlib.sha256(("%s\0%s" % (metric, value)).encode("utf-8")).hexdigest()[:12]
            attrs = ' class="kpi-value" style="--metric-name:stat-%s"' % key
        span_attr = (' class="kpi-span" style="grid-column:span %d"' % last_span
                     if (idx == n - 1 and last_span > 1) else '')
        lb = esc(label)
        if icons and label in KPI_ICONS:
            path, color = KPI_ICONS[label]
            lb = ('<span class="kpi-lb">%s<i class="kpi-ic" style="--kc:%s">'
                  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                  'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" '
                  'aria-hidden="true">%s</svg></i></span>' % (lb, color, path))
        cells.append('<div%s><b%s>%s</b><span>%s</span></div>' %
                     (span_attr, attrs, esc(value), lb))
    kpi_attr = ' data-anim="1"' if animate_values else ''
    return ('<div class="kpi"%s style="--kcols:%s">' %
            (kpi_attr, kpi_weights(items, cols, fs, pad, last_span, 29 if icons else 0))
            + "".join(cells) + '</div>')


# ---------------------------------------------------------------- 可视化原语
#
# 全部是「数字 -> CSS/SVG 属性字符串」的纯函数：不引入 <script>、不引入图片、
# 不新增索引、不缓存大对象。数据一律来自已解析会话或已缓存的会话索引，
# 因此只在被请求的那一屏产生开销，且复杂度对块数 / 调用数是线性的。
# 字数是原文统计、token 来自 API usage，二者不同口径，页面统一用 ≈ 标注估算项。

def search_box(action, term="", mode="text", scope="all", placeholder="关键词", extra=""):
    """统一搜索框：「按字符匹配 / 按块匹配」由 v_search 在服务端分流。

    零 JS 下 form 的 action 是固定的，所以用 mode 参数让 /search 决定交给
    全文检索还是按块检索，而不是靠脚本改 action。
    """
    # 分段开关用 radio + label：无需 id（同页可能有多个搜索框）、无需脚本，
    # 提交时照样带 mode=text|blocks，由 v_search 在服务端分流。
    mode_pick = ('<span class="modepick" role="group" aria-label="匹配方式">'
                 '<label><input type="radio" name="mode" value="text" %s><span>按字符匹配</span></label>'
                 '<label><input type="radio" name="mode" value="blocks" %s><span>按块匹配</span></label>'
                 '</span>' % ("checked" if mode == "text" else "",
                              "checked" if mode == "blocks" else ""))
    scope_pick = ""
    if mode == "text":
        scope_pick = ('<span class="modepick" role="group" aria-label="检索范围">' +
                      "".join(
                          '<label><input type="radio" name="scope" value="%s" %s>'
                          '<span>%s</span></label>' %
                          (k, "checked" if scope == k else "", lab)
                          for k, lab in (("all", "全部"), ("blocks", "上下文块"),
                                         ("outputs", "模型输出"), ("turns", "提问")))
                      + '</span>')
    return ('<form class="searchbox" method="get" action="%s">%s'
            '<span class="sb-tools">%s%s</span>'
            '<span class="sb-main"><input type="text" name="q" value="%s" placeholder="%s">'
            '<button type="submit">%s</button></span></form>' %
            (esc(action), extra, mode_pick, scope_pick, esc(term), esc(placeholder),
             "检索" if mode == "blocks" else "搜索"))


def plat_badge(src, short=True):
    """平台小徽章：统一渲染图标 + 名称，供会话行区分来源。"""
    key = src if src in PLAT_NAME else "workbuddy"
    full = PLAT_NAME.get(key, key)
    label = PLAT_SHORT.get(key, key) if short else full
    icon = PLAT_ICON.get(key, "")
    return ('<span class="chip ks plat-tag" data-plat="%s" title="%s">%s<span>%s</span></span>'
            % (esc_attr(key), esc_attr(full), icon, esc(label)))


def plat_switch(ss_all, src, path, keep=()):
    """平台切换控件：本机没有该平台会话时置灰，不做死链。

    path 是当前页路径，keep 是链接里需要保留的其余查询参数（排序、检索词…）。
    """
    if not any((s.get("src") or "workbuddy") != "workbuddy" for s in ss_all):
        return ""
    have = Counter(s.get("src") or "workbuddy" for s in ss_all)
    items = []
    for k, full, short, _color in (("", "全部", "全部", ""),) + PLATFORMS:
        n = have.get(k, 0) if k else sum(have.values())
        title = ("%s · %d 个会话" % (full, n) if k
                 else "全部平台 · %d 个会话" % n)
        # 宽屏给全称，窄屏由 CSS 换成短名；hover 的 title 始终是全称。
        icon = PLAT_ICON.get(k, "")
        pstyle = (' data-plat="%s"' % esc_attr(k)) if k else ""
        lab = ('%s<span class="pfull">%s</span><span class="pshort">%s</span>'
               % (icon, esc(full), esc(short)))
        if k and not have.get(k):
            items.append('<span class="off"%s title="无 %s 会话记录">%s</span>'
                         % (pstyle, esc(full), lab))
            continue
        qs = ([("src", k)] if k else []) + [(kk, vv) for kk, vv in keep if vv]
        href = path + ("?" + urlencode(qs) if qs else "")
        active = src == k
        mark = '<span class="plat-mark" aria-hidden="true"></span>' if active else ""
        items.append('<a class="%s" href="%s"%s title="%s"%s>%s%s</a>'
                     % ("on" if active else "", esc(href), pstyle, esc(title),
                        ' aria-current="page"' if active else "", lab, mark))
    return ('<div class="platbar"><span class="tb-lab">平台</span>'
            '<span class="tb-seg">%s</span></div>' % "".join(items))


def kh(n):
    """紧凑数字：图表内的轴标签与块标签，避免长数字撑破小矩形。"""
    n = int(n or 0)
    if n >= 1000000:
        return "%.1fM" % (n / 1000000.0)
    if n >= 10000:
        return "%.1fw" % (n / 10000.0)
    if n >= 1000:
        return "%.1fk" % (n / 1000.0)
    return str(n)


def _donut_svg(segments, label):
    """segments 为 (圆周百分比, 颜色)。

    使用纯 CSS conic-gradient + radial-gradient 静态环遮罩渲染，彻底消除 SVG
    大圆弧 (<path A>) 或 stroke-dasharray 在 Chromium/Skia 下的弦线三角粘连；
    扫圈动画由 @property --tt-sweep 驱动。
    """
    stops = []
    offset = 0.0
    valid = [(frac, color) for frac, color in segments if frac > 0]
    single_full = (len(valid) == 1 and valid[0][0] >= 99.9)
    for frac, color in valid:
        if single_full:
            stops.append("%s 0deg 360deg" % color)
            break
        span = min(frac, 100.0 - offset)
        if span <= 0:
            break
        gap = min(0.6, span * 0.2)
        draw = span - gap
        start_deg = offset * 3.6
        end_deg = (offset + draw) * 3.6
        seg_end_deg = (offset + span) * 3.6
        if draw > 0:
            stops.append("%s %.2fdeg %.2fdeg" % (color, start_deg, end_deg))
        if gap > 0:
            stops.append("transparent %.2fdeg %.2fdeg" % (end_deg, seg_end_deg))
        offset += frac
    if stops:
        arcs = ('<div class="donut-arcs" style="background:conic-gradient(%s)"></div>'
                % ",".join(stops))
    else:
        arcs = '<div class="donut-arcs"></div>'
    return ('<div class="donut" role="img" aria-label="%s">%s</div>' %
            (esc(label), arcs))


def compose_bar(comp):
    """上下文构成：SVG 环 + 明细行。"""
    total = sum(comp.values()) or 1
    parts = [(k, comp[k]) for k in ORDER if comp.get(k)]
    if not parts:
        return '<div class="empty">这个范围内没有可统计的上下文块</div>'
    segments, rows = [], []
    for k, v in parts:
        length = v / total * 100.0
        segments.append((length, PALETTE[k]))
        rows.append('<div class="sl"><i style="background:%s"></i>'
                    '<span class="g">%s</span><b>≈ %s 字</b><em>%.1f%%</em></div>' %
                    (PALETTE[k], esc(TYPES[k]), nfmt(v), length))
    svg = _donut_svg(segments, "上下文文本构成环形图")
    return ('<div class="viz"><div class="viz-hd"><b>进入上下文的文本构成</b>'
            '<small>按字符数 · 非官方 tokenizer</small></div>'
            '<div class="donut-row"><div class="donut-wrap">%s'
            '<div class="ctr"><b>%s</b><span>字 · 5 类</span></div></div>'
            '<div class="slice">%s</div></div></div>' %
            (svg, kh(total), "".join(rows)))


def tool_attrib(tools):
    """按工具归因未命中 token。默认折叠成一行摘要，点开才展开表格。

    不新开卡片：/stats 已经很长，这里只在「最贵的调用」之前占一行，
    摘要直接给出最大来源与占比，扫一眼即可，不展开也不丢结论。
    """
    if not tools:
        return ""
    total = sum(v["fresh"] for v in tools.values()) or 1
    ranked = sorted(tools.items(), key=lambda kv: (-kv[1]["fresh"], kv[0]))
    top, rest = ranked[:8], ranked[8:]
    if rest:
        agg = {"calls": 0, "pin": 0, "hit": 0, "pout": 0, "fresh": 0, "cost": 0.0}
        for _, v in rest:
            for k in agg:
                agg[k] += v[k]
        top = top + [("其他 %d 个工具" % len(rest), agg)]
    cols = "--cols:1fr 58px 86px 92px 74px 64px 76px"
    cells = "".join(
        '<div class="row" style="%s"><span class="grow">%s</span>'
        '<span class="num">%s</span><span class="num">%s</span>'
        '<span class="num">%s</span><span class="num">%.1f%%</span>'
        '<span class="num">%.1f%%</span><span class="num credit">¥%.2f</span></div>'
        % (cols, esc(name), nfmt(v["calls"]), nfmt(v["pin"]), nfmt(v["fresh"]),
           v["fresh"] / total * 100,
           (v["hit"] / v["pin"] * 100) if v["pin"] else 0.0, v["cost"])
        for name, v in top)
    head, hv = ranked[0]
    return ('<details class="attrib"><summary>未命中 token 归因 · '
            '<b>%s</b> 占 <b>%.1f%%</b>'
            '<small>按工具累计，只统计未命中部分</small></summary>'
            '<div class="attrib-in">'
            '<div class="row hd" style="%s"><span>工具</span>'
            '<span class="num">调用</span><span class="num">输入</span>'
            '<span class="num">未命中</span><span class="num">占未命中</span>'
            '<span class="num">命中率</span><span class="num">估算</span></div>'
            '%s</div></details>' % (esc(head), hv["fresh"] / total * 100, cols, cells))


def reserve_bar(st):
    """归档原文里「仍可能被带上」与「压缩后已退役」的比例，斜纹表示已退役。"""
    total = st["chars"] or 1
    retired = min(st.get("retired_chars", 0), total)
    live = total - retired
    return ('<div class="reserve"><i class="used" style="width:%.2f%%"></i>'
            '<i class="retired" style="width:%.2f%%"></i></div>'
            '<div class="legend"><span><i style="background:var(--accent)"></i>归档活跃 ≈ %s 字</span>'
            '<span><i style="background:var(--dim)"></i>已退役 ≈ %s 字</span>'
            '<span>可见峰值 ≈ %s 字</span></div>' %
            (live / total * 100, retired / total * 100,
             kh(live), kh(retired), kh(st.get("visible_peak", 0))))


def visible_series(d, buckets=48):
    """可见上下文字数序列：直接读 _derive 的前缀和与单调序列，O(C/step)，不建新索引。"""
    calls, pref = d["calls"], d["pref"]
    n = len(calls)
    if not n:
        return []
    step = max(1, n // buckets)
    out = []
    for i in range(0, n, step):
        c = calls[i]
        lo = min(c.get("vf", 0), c["ctxN"])
        out.append(pref[c["ctxN"]] - pref[lo])
    if (n - 1) % step:
        c = calls[-1]
        out.append(pref[c["ctxN"]] - pref[min(c.get("vf", 0), c["ctxN"])])
    return out


def sparkline_svg(series):
    """整段会话的可见上下文走势：一个 polygon + 一个 polyline，无 DOM 列表。"""
    if len(series) < 2:
        return '<div class="empty">调用数不足，暂无走势</div>'
    mx = max(series) or 1
    pts = " ".join("%.2f,%.2f" % (i * 100.0 / (len(series) - 1), 36 - v / mx * 33)
                   for i, v in enumerate(series))
    return ('<svg class="spark" viewBox="0 0 100 38" preserveAspectRatio="none" '
            'role="img" aria-label="可见上下文字数走势">'
            '<polygon points="0,38 %s 100,38"/>'
            '<polyline points="%s"/></svg>' % (pts, pts))


HM_ROWS = 7          # 周一..周日，与 GitHub 贡献图一致
HM_WEEKS = 26        # 半年。7 × 26 = 182 天正好整除 7 行，不用补位格；
                     # 26 列 × 20px + 标签列 ≈ 640px，正好是卡片能容下的宽度


def activity_heatmap(ss, weeks=HM_WEEKS):
    """活动日历：按每次调用的真实发生日分色，只消费已缓存的会话索引。

    scan_all 已把每个会话的调用按日拆进 days（YYYY-MM-DD -> [输入 token, 调用数]），
    这里逐日聚合，不再把整个会话压到 mtime（文件最后修改日）那一天——长会话
    常跨多天，按 mtime 会让前几天全空、最后一天虚高。老索引 / 外部构造的
    sessions 没有 days 时退回 mtime + calls 兜底。

    排版是 7 行 × 26 列的 GitHub 式贡献图：列 = 周，行 = 周一..周日，每格一天。
    网格按周对齐（最后一列是本周，第一列是 25 周前的周一），第一列额外留给
    「一 / 三 / 五」星期标签；其余列 1fr 均分，格子 aspect-ratio:1 跟着容器长到
    约 20px。列号随时间单调递增，顶部按月打刻度。7 行是星期语义，20px 的格子
    靠 26 周把宽度摊开——早先 7 行 × 12px × 10 周只有 147px 宽，整块贴在卡片
    左边，右边空一大片。窗口天数恒为 7 的倍数，因此不需要补位格；本周剩下的
    未来日期留空即可，看起来就是 GitHub 末尾那几格空白。
    """
    agg = Counter()
    for s in ss:
        bins = s.get("days")
        if bins:
            for day, pair in bins.items():
                agg[day] += pair[1]
        else:
            day = fmt_ts(s["mtime"], "%Y-%m-%d", "")
            if day:
                agg[day] += s["calls"]
    # 用 date 运算而不是 +i*86400：有夏令时的地区跨切换日不会错位一格。
    today = datetime.date.today()
    # 周一对齐：weekday() 周一是 0，本周日 = today + (6 - weekday)。
    end = today + datetime.timedelta(days=6 - today.weekday())
    days = weeks * HM_ROWS
    start = end - datetime.timedelta(days=days - 1)
    # 色阶只按窗口内的日期取峰值，否则窗口外某天的历史高值会把整张图压淡。
    window = [(start + datetime.timedelta(days=i)).strftime("%Y-%m-%d")
              for i in range(days)]
    mx = max([agg.get(d, 0) for d in window], default=0) or 1
    cols = -(-days // HM_ROWS)          # = weeks，换周数不用手改
    cells = []
    marks = []                          # [(起始列, 月份标签)]，用来画顶部刻度
    active = 0
    last_mon = ""
    for i, day in enumerate(window):
        col = i // HM_ROWS              # 周序，单调不减，月份刻度才对得上
        mon = day[5:7]
        if mon != last_mon:
            marks.append((col, "%d月" % int(mon)))
            last_mon = mon
        v = agg.get(day, 0)
        if not v:
            cells.append("<i></i>")
            continue
        active += 1
        lv = 1 if v / mx <= .25 else (2 if v / mx <= .5 else (3 if v / mx <= .75 else 4))
        cells.append('<i class="h%d" data-tip="%s · %s 次调用"></i>' %
                     (lv, esc(day), nfmt(v)))
    # 星期标签和格子同处一个 grid：先占满第一列的 7 行，格子自然从第二列开始。
    # 用 <b> 而不是 <i>，气泡贴边规则才能用 nth-of-type 只数格子。
    wk_html = "".join('<b class="wk">%s</b>' % (x or "")
                      for x in ("一", "", "三", "", "五", "", ""))
    # 月份刻度：每段从本月起始列占到下月起始列；+2 是让开第一列星期标签。
    mon_html = ""
    if len(marks) > 1:
        parts = []
        for k, (col, label) in enumerate(marks):
            endc = marks[k + 1][0] if k + 1 < len(marks) else cols
            span = max(1, endc - col)
            # 首月若只露出 1 列，标签会和紧邻的下月标签重叠，直接略过
            if k == 0 and span < 2:
                continue
            parts.append('<span style="grid-column:%d/span %d">%s</span>'
                         % (col + 2, span, label))
        mon_html = '<div class="hm-mon">%s</div>' % "".join(parts)
    # 「N 天有活动」只数窗口里有色的格子：按真实日期分桶后，窗口外的历史
    # 日期会进 agg，用 len(agg) 会标出比画面更多的天数。
    return ('<div class="viz"><div class="viz-hd"><b>会话活动日历</b>'
            '<small>最近 %d 周 · 每格一天，按当日调用数分色</small></div>'
            '<div class="hmw" style="--hmc:%d">%s<div class="hm">%s%s</div>'
            '<div class="hm-lg">少 <i></i><i class="l1"></i>'
            '<i class="l2"></i><i class="l3"></i><i class="l4"></i> 多'
            '<span style="margin-left:auto">%d 天有活动</span></div></div></div>' %
            (weeks, cols, mon_html, wk_html, "".join(cells), active))


# 子代理会话是独立的 agent-* jsonl。首选的父子关系键是子会话记录里的
# rootRequestId —— 它等于派发该子代理的那次 Agent 调用的 conversationRequestId，
# scan_all 已按会话收集成 agent_reqs。字段缺失（老记录、跨项目根）时再退回
# 「子会话首条时间 ↔ 父会话 Agent 调用时间」的 5 秒就近窗口。
SUBAGENT_WINDOW_MS = 5000


def _ms(v):
    """时间戳归一：jsonl 里 timestamp 可能是 int / float / 字符串 / None。

    统一成 float 毫秒，解析不了或非正值一律返回 0 —— 0 表示「没有可用时间」，
    不参与任何就近匹配（否则 first_ts=0 会被挂到同样是 0 的调用上）。
    """
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x > 0 else 0.0


def subagent_relations(ss):
    """返回 (父会话 id -> [子代理会话], 未匹配的子代理)。

    先用 rootRequestId 精确匹配（O(子代理数)），匹配不到再做时间窗兜底
    （O(子代理数 × 未命中父会话的 Agent 调用数)）。父会话也可以是子代理，
    嵌套派发因此能挂到最近的一层，而不是全部拍平到主会话上。
    """
    subs = [s for s in ss if s.get("is_sub")]
    mains = [s for s in ss if not s.get("is_sub")]
    by_req = {}
    for m in ss:
        for rid in m.get("agent_reqs") or ():
            by_req.setdefault(rid, m)
    timed = [m for m in mains if m.get("agent_calls")]
    timed_ts = None
    timed_meta = None
    rel, unmatched = OrderedDict(), []
    for sub in subs:
        best = by_req.get(sub.get("root") or "")
        if best is not None and best["id"] == sub["id"]:
            best = None
        if best is None and timed:
            ts = _ms(sub.get("first_ts"))      # 0 = 没有可用时间，不做就近匹配
            if ts:
                # 仅在确实出现未精确命中且带时间的子代理时才展开排序一次，
                # 把 O(子代理数 × 总 Agent 调用数) 降到 O(log M)，避免「全部 ↔ WB」每次重算卡顿。
                if timed_ts is None:
                    flat = []
                    for mi, m in enumerate(timed):
                        for raw_at in m["agent_calls"]:
                            at = _ms(raw_at)
                            if at:
                                flat.append((at, mi, m))
                    flat.sort(key=lambda x: (x[0], x[1]))
                    timed_ts = [x[0] for x in flat]
                    timed_meta = [(x[1], x[2]) for x in flat]
                if timed_ts:
                    pos = bisect.bisect_left(timed_ts, ts)
                    best_d = SUBAGENT_WINDOW_MS
                    best_mi = None
                    i = pos - 1
                    while i >= 0:
                        d = ts - timed_ts[i]
                        if d > best_d:
                            break
                        mi, m = timed_meta[i]
                        if d < best_d or best_mi is None or mi < best_mi:
                            best, best_d, best_mi = m, d, mi
                        i -= 1
                    j = pos
                    n_ts = len(timed_ts)
                    while j < n_ts:
                        d = timed_ts[j] - ts
                        if d > best_d:
                            break
                        mi, m = timed_meta[j]
                        if d < best_d or best_mi is None or mi < best_mi:
                            best, best_d, best_mi = m, d, mi
                        j += 1
        if best is None:
            unmatched.append(sub)
        else:
            rel.setdefault(best["id"], []).append(sub)
    return rel, unmatched


_SUBAGENT_REL_CACHE = OrderedDict()


def _subagent_relations_cached(ss_all):
    """按「全量公开索引对象」缓存子代理归属，切 src/ws/sort/order 不再重算。

    关系基于全量公开索引计算：筛选视图里父在视图外时仍能标出真实父级，
    子代理也不会被误标成孤立；隐私会话已由 STORE.sessions() 的公开视图剔除。
    LRU 上限 24，超出逐出最旧条目而不是整表清空。
    """
    key = id(ss_all)
    with CALC_LOCK:
        hit = _SUBAGENT_REL_CACHE.get(key)
        if hit is not None and hit[0] is ss_all and hit[2] == len(ss_all):
            _SUBAGENT_REL_CACHE.move_to_end(key)
            return hit[1]
    res = subagent_relations(ss_all)
    with CALC_LOCK:
        cur = _SUBAGENT_REL_CACHE.get(key)
        if cur is not None and cur[0] is ss_all and cur[2] == len(ss_all):
            _SUBAGENT_REL_CACHE.move_to_end(key)
            return cur[1]
        _SUBAGENT_REL_CACHE[key] = (ss_all, res, len(ss_all))
        _SUBAGENT_REL_CACHE.move_to_end(key)
        while len(_SUBAGENT_REL_CACHE) > 24:
            _SUBAGENT_REL_CACHE.popitem(last=False)
    return res



CAL_MONTHS = 3            # 首页日历窗口：本月 + 前两个自然月（3 块月历并排）


def _month_list(right, n=CAL_MONTHS):
    """从 right 所在月起往前数 n 个自然月，返回 [(年, 月)]，升序。"""
    y, m = right.year, right.month
    out = []
    for _ in range(n):
        out.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return list(reversed(out))


def _month_span(months):
    """窗口的日期串区间 [起, 止]，用来判断窗口里到底有没有数据。"""
    y0, m0 = months[0]
    y1, m1 = months[-1]
    return ("%04d-%02d-01" % (y0, m0),
            "%04d-%02d-%02d" % (y1, m1, calendar.monthrange(y1, m1)[1]))


def _cal_block(per_day, months, today, color, short=None, unit=None,
               dfrom="", dto=""):
    """按月日历热力图：每月一块 7 列（周一→周日）× 6 行的方块。

    per_day = {"YYYY-MM-DD": {分组键: 输入 token}}，缺的日期当无记录。
    short   给了映射字典时按 short 翻译分组键（「全部」视图按平台拆开）；
            传 unit（如 "模型"）时直接拿分组键作展示名（单平台视图按模型拆开）；
            两者都不传时不列明细，只显示日期 + 合计。
    dfrom/dto 为当前时间筛选范围：范围外的日期画成棋盘马赛克（.out），
            与范围内「无记录」的纯 --track 和「有调用」的连续色阶区分；
            峰值和月度合计只统计范围内日期。
    返回 (html, 单日峰值)，峰值给底部说明行用。

    颜色连续：`opacity = 0.10 + 0.90 * √(v/峰值)`，取 √ 是因为日用量重尾
    （WorkBuddy 峰值 2.2 亿、平常 5000 万，线性映射会把大半月压成同一个浅色）。
    三个月共用**同一个**峰值，否则同一块日历内深浅不可比；代价是某月用量
    整体偏小时会偏浅，气泡里一律给绝对 token 数。
    """
    in_range = lambda k: _in_range_day(k, dfrom, dto)
    mx = 0.0
    for y, m in months:
        for d in range(1, calendar.monthrange(y, m)[1] + 1):
            day = datetime.date(y, m, d)
            if day > today:
                continue
            k = day.strftime("%Y-%m-%d")
            if not in_range(k):
                continue
            v = sum((per_day.get(k) or {}).values())
            if v > mx:
                mx = v
    mx = mx or 1.0

    out = ['<div class="cal" style="--cal-c:%s">' % color]
    for y, m in months:
        first = datetime.date(y, m, 1)
        ndays = calendar.monthrange(y, m)[1]
        # 周日/周六开头各有 6 / 5 个空位：用空白格补齐，日期才落在正确的星期列
        cells = ['<div class="cal-c pad"></div>'] * first.weekday()
        mon_tot = 0.0
        for d in range(1, ndays + 1):
            day = datetime.date(y, m, d)
            k = day.strftime("%Y-%m-%d")
            if day > today:
                cells.append('<div class="cal-c fut"></div>')
                continue
            if not in_range(k):
                cells.append('<div class="cal-c out" data-tip="%s&#10;不在当前时间范围"></div>'
                             % k)
                continue
            rec = per_day.get(k) or {}
            v = sum(rec.values())
            mon_tot += v
            if v <= 0:
                cells.append('<div class="cal-c" data-tip="%s&#10;无记录">'
                             '<i></i></div>' % k)
                continue
            tip = [k, "%s token" % kh(v)]
            if short is not None or unit:
                u = unit or "平台"
                hits = [(pk, pv) for pk, pv in
                        sorted(rec.items(), key=lambda x: -x[1]) if pv > 0]
                if len(hits) == 1:
                    # 当天只有一个分组（平台或模型）：合计就是它，把名字并到数字行。
                    # 原先「只有一份明细就不列」让气泡只剩裸 token，看不出归属。
                    lbl = short.get(hits[0][0], hits[0][0]) if short else hits[0][0]
                    tip[1] = "%s %s" % (esc(cut(lbl, 26)), tip[1])
                elif len(hits) > 1:
                    for pk, pv in hits[:4]:
                        lbl = short.get(pk, pk) if short else pk
                        tip.append("　%s %s" % (esc(cut(lbl, 26)), kh(pv)))
                    if len(hits) > 4:
                        tip.append("　其余 %d 个%s" % (len(hits) - 4, u))
            cells.append('<div class="cal-c" data-tip="%s">'
                         '<i style="opacity:%.2f"></i></div>'
                         % ("&#10;".join(tip),
                            0.10 + 0.90 * (v / mx) ** .5))
        # 补齐到整行，再补到 42 格（6 行）：三块月历高度一致，底部才平齐
        cells += ['<div class="cal-c pad"></div>'] * (7 - len(cells) % 7)
        cells += ['<div class="cal-c pad"></div>'] * (42 - len(cells))
        out.append('<div class="cal-m"><span class="cal-t">%d月<em>%s</em></span>'
                   '<div class="cal-g">%s</div></div>'
                   % (m, kh(mon_tot), "".join(cells)))
    out.append('</div>')
    return "".join(out), mx


def _by_day(ss, key_of):
    """把会话索引摊成 {平台: {日期: 输入 token}}，逐日累加。

    `days` 是 scan_all 预聚合的「每次调用真实发生日」，没有它的老索引 /
    外部构造的会话退回到 mtime + pin 兜底（与旧口径一致）。
    """
    out = {}
    for s in ss:
        bins = s.get("days") or {}
        if not bins and not s.get("pin"):
            # 空会话（只有元数据、0 次调用）：mtime 可能很新也可能很旧，
            # 拿它当一天会把窗口左界拉出去，却不贡献任何用量。
            continue
        pairs = bins.items() if bins else [(fmt_ts(s["mtime"], "%Y-%m-%d", ""),
                                            (s["pin"], 0))]
        k = key_of(s)
        bucket = out.setdefault(k, {})
        for day, pair in pairs:
            if day:
                bucket[day] = bucket.get(day, 0.0) + pair[0]
    return out


def _by_day_model(ss, canon_disp=None):
    """把会话索引摊成 {日期: {模型展示名: 输入 token}}，供单平台月历气泡分模型展示。

    优先消费 scan_all 逐调用预聚合的 `day_models`（精确到每次调用的实际日期与模型，
    跨天或中途换模型不串桶）；某天有未标模型的调用时，差额归入「未知模型」。
    老索引或外部构造的会话缺少 `day_models` 时，按 `models` 占比分摊或回退主模型 `model`，
    无 `days` 时回退 `mtime + pin` 兜底，保证单日合计与 `_by_day()` 完全一致。
    """
    canon_disp = canon_disp or {}

    norm_cache = {}

    def _norm(name):
        hit = norm_cache.get(name)
        if hit is not None:
            return hit
        c = G.canon_model(name)
        res = "未知模型" if not c else canon_disp.get(c, name)
        norm_cache[name] = res
        return res

    out = {}
    for s in ss:
        bins = s.get("days") or {}
        if not bins and not s.get("pin"):
            continue
        pairs = bins.items() if bins else [(fmt_ts(s["mtime"], "%Y-%m-%d", ""),
                                            (s["pin"], 0))]
        has_dm = "day_models" in s
        dm_map = s.get("day_models") or {}
        s_models = [(m, v) for m, v in (s.get("models") or {}).items() if v > 0]
        s_msum = sum(v for _, v in s_models)
        fallback = _norm(s.get("model") or "")
        for day, pair in pairs:
            day_pin = pair[0]
            if not day or day_pin <= 0:
                continue
            bucket = out.setdefault(day, {})
            dm = dm_map.get(day)
            if dm:
                assigned = 0.0
                for m, v in dm.items():
                    if v > 0:
                        nm = _norm(m)
                        bucket[nm] = bucket.get(nm, 0.0) + v
                        assigned += v
                rem = day_pin - assigned
                if rem > 0:
                    bucket["未知模型"] = bucket.get("未知模型", 0.0) + rem
            elif has_dm:
                # 已有逐日模型字段但当天无模型记录：全会话都缺模型时（如老数据由 db 补
                # 主模型）走 fallback，否则说明当天调用本身未标模型，归入「未知模型」。
                nm = "未知模型" if s_models else fallback
                bucket[nm] = bucket.get(nm, 0.0) + day_pin
            elif s_models and s_msum > 0:
                for m, v in s_models:
                    nm = _norm(m)
                    bucket[nm] = bucket.get(nm, 0.0) + day_pin * (v / s_msum)
            else:
                bucket[fallback] = bucket.get(fallback, 0.0) + day_pin
    for day in list(out):
        merged = {k: v for k, v in G.merge_model_counter(out[day]).items() if v > 0}
        if merged:
            out[day] = merged
        else:
            out.pop(day, None)
    return out


def _cal_window(per_day, today):
    """日历窗口：默认近 3 个自然月。窗口里一次都没跑就把右端挪到最后一个
    活跃月——ZCode / Antigravity 这类只在一段时间内用过的平台，否则整块日历
    全是空格子，那才是真的「什么也看不到」。返回 (月份列表, 右端日期)。
    """
    months = _month_list(today)
    lo, hi = _month_span(months)
    if any(lo <= d <= hi and sum(r.values()) > 0 for d, r in per_day.items()):
        return months, today
    last = max((d for d, r in per_day.items() if d and sum(r.values()) > 0),
               default="")
    try:
        y, m = int(last[:4]), int(last[5:7])
        month_end = datetime.date(y, m, calendar.monthrange(y, m)[1])
    except (ValueError, TypeError):
        return months, today
    return _month_list(month_end), month_end


def _in_range_day(day, dfrom, dto):
    """日期桶是否落在自定义时间范围 [dfrom, dto] 内。"""
    return (not dfrom or day >= dfrom) and (not dto or day <= dto)


def _cal_window_fixed(per_day_all, dfrom, dto, today):
    """月历恒为 CAL_MONTHS 个自然月：切时间范围时格子尺寸不变，范围外日期
    由 _cal_block 画成马赛克。仅当筛选范围与默认近 3 个月完全无交集时，
    把窗口平移到范围的右端（仍取 3 个月），免得整片全是马赛克看不见数据。
    """
    months, right = _cal_window(per_day_all, today)
    dfrom, dto = _norm_date(dfrom), _norm_date(dto)
    if dfrom or dto:
        lo, hi = _month_span(months)
        rlo, rhi = dfrom or "0000-00-00", dto or today.isoformat()
        if rhi < lo or rlo > hi:
            try:
                a = datetime.date.fromisoformat(min(rhi, today.isoformat()))
                months, right = _month_list(a), a
            except ValueError:
                pass
    return months, right


def _platform_charts(ss, total, raw_total, dfrom="", dto=""):
    """「全部」视图：按平台拼接环 + 三平台三色折线。"""
    # 1) 按平台：输入 token 拼接环。三个平台各占一段，不再把 WorkBuddy 的
    #    模型分布和 Codex/ZCode 混进同一个「跨平台全量聚合模型」环。
    #    颜色与下面的折线、图例共用同一组变量，两套主题各有取值。
    platforms = [(k, full, color) for k, full, _s, color in PLATFORMS]
    by_src = Counter()
    for s in ss:
        by_src[s.get("src") or "workbuddy"] += s["pin"]
    segs = [(k, name, color, by_src[k])
            for k, name, color in platforms if by_src.get(k)]
    # 与单平台「按模型」环一致：按输入 token 降序，不让 PLATFORMS 的声明顺序
    # 把用量小的平台顶到前面。颜色随平台走，不按名次重分配。
    segs.sort(key=lambda x: -x[3])
    residual = raw_total - sum(v for _, _, _, v in segs)
    if residual > 0:
        segs.append(("other", "其他", "var(--p4)", residual))
    fracs = [val / total * 100.0 for _, _, _, val in segs]
    # 弧宽对 <1.2% 的段做视觉保底：Codex 实测只占 0.2%，严格按比例会细到
    # 看不见，「三段拼接」就退化成两段。图例仍给真实占比，弧宽只是可读性
    # 补偿；保底后整体等比归一，环始终闭合。
    vis = [max(f, 1.2) for f in fracs]
    vsum = sum(vis) or 1.0
    vis = [v * 100.0 / vsum for v in vis]
    segments, legend = [], []
    for (_key, name, color, val), frac, vfrac in zip(segs, fracs, vis):
        segments.append((vfrac, color))
        legend.append('<div class="sl" title="%s"><i style="background:%s"></i>'
                      '<span class="g">%s</span><b>%s</b><em>%.1f%%</em></div>' %
                      (esc(name), color, esc(name), kh(val), frac))
    donut = _donut_svg(segments, "按平台的输入 token 构成")

    # 2) 按时间：近 3 个自然月的月历方块，格子涂的是**全平台合计**，气泡里
    #    再按平台拆开。不做「一平台一行」——五行 15px 长条既难看又读不出星期，
    #    平台维度的信息已经由左边的环 + 图例承担了。
    today = datetime.date.today()
    keys = [k for k, _, _ in platforms] + ["other"]

    def key_of(s):
        k = s.get("src") or "workbuddy"
        return k if k in keys else "other"

    per_day = {}
    for k, days in _by_day(ss, key_of).items():
        for d, v in days.items():
            if v > 0:
                b = per_day.setdefault(d, {})
                b[k] = b.get(k, 0.0) + v
    months, right = _cal_window_fixed(per_day, dfrom, dto, today)
    heat, peak = _cal_block(per_day, months, right, "var(--accent)",
                            dict(PLAT_NAME, other="其他"),
                            dfrom=dfrom, dto=dto)
    mid_tip = ("格 = 日 · 斜纹 = 范围外 · 最深 = 单日 %s" if (dfrom or dto)
               else "格 = 日 · 横向周一→周日 · 最深 = 单日 %s") % kh(peak)
    axis = ('<div class="ovaxis"><span>%d年%d月起</span>'
            '<span>%s</span><span>%s</span></div>' %
            (months[0][0], months[0][1], mid_tip,
             "今天" if right == today else right.strftime("%Y-%m")))
    ovt2 = "按时间 · 近 %d 个月 · 输入 token" % len(months)
    return donut, legend, heat, axis, ovt2


def _workspace_cell(ss, total):
    """三列共用的工作区递归树，跟随当前视图的会话集合。"""
    # 工作区：按路径最后两段聚成「父目录 → 工作区」两层树
    leaf = OrderedDict()
    for s in ss:
        parts = [p for p in re.split(r"[\\/]+", s["ws"]) if p]
        parent = parts[-2] if len(parts) >= 2 else (parts[0] if parts else "?")
        name = parts[-1] if parts else "?"
        a = leaf.setdefault(parent + "/" + name, [parent, name, 0.0, 0])
        a[2] += s["pin"]
        a[3] += 1
    parents = OrderedDict()
    for parent, name, pin, n in sorted(leaf.values(), key=lambda x: -x[2]):
        parents.setdefault(parent, []).append((name, pin, n))
    tree = []
    shown_leaf = 0
    for parent, kids in list(parents.items())[:8]:
        ppin = sum(k[1] for k in kids)
        tree.append('<div class="wsrow top"><span class="wsname">%s</span>'
                    '<span class="wsbar"><i style="width:%.1f%%"></i></span>'
                    '<span class="wsn">%d</span></div>' %
                    (esc(cut(parent, 18)), min(ppin / total * 100, 100),
                     sum(k[2] for k in kids)))
        for name, pin, n in kids[:4]:
            tree.append('<div class="wsrow sub"><span class="wsname">└ %s</span>'
                        '<span class="wsbar"><i style="width:%.1f%%"></i></span>'
                        '<span class="wsn">%d</span></div>' %
                        (esc(cut(name, 20)), min(pin / total * 100, 100), n))
        shown_leaf += min(len(kids), 4)
        if len(kids) > 4:
            tree.append('<div class="wsrow sub more">└ 其余 %d 个…</div>' % (len(kids) - 4))
    if len(parents) > 8:
        tree.append('<div class="wsrow more">另有 %d 个父目录…</div>' % (len(parents) - 8))
    # 收起状态不再把三层数量挤成一行：按 parent 目录 → 工作区 → 会话分三行、
    # 逐层右移成一棵小树；展开后仍是完整递归树。
    # 下半段换成「会话按 parent 目录的分布」色带：段宽就是该目录下的会话数，
    # 色深按排名连续递减，与月历共用同一套单色连续明度语言。这样三块分别是
    # 「按平台 / 按时间 / 按目录」三种切分，右列不再靠截断目录名的残缺文字
    # 凑高度；悬停给目录名与绝对会话数，展开时让位给完整递归树。
    ranked = [(p, sum(k[2] for k in kids)) for p, kids in parents.items()]
    head = ranked[:5]
    rest_n = sum(n for _, n in ranked[5:])
    segs = []
    for i, (p, n) in enumerate(head):
        segs.append('<i style="flex:%d;background:var(--accent);opacity:%.2f" '
                    'data-tip="%s&#10;%d 个会话"></i>'
                    % (max(n, 1), .92 - .13 * i, esc(cut(p, 24)), n))
    if rest_n:
        segs.append('<i class="rest" style="flex:%d" '
                    'data-tip="其余 %d 个 parent 目录&#10;%d 个会话"></i>'
                    % (max(rest_n, 1), len(ranked) - 5, rest_n))
    dist = ('<span class="wsdist"><span class="wsdist-h">按 parent 目录 · 会话分布</span>'
            '<span class="wsband">%s</span></span>' % "".join(segs))
    ws_cell = ('<details class="wsfold"><summary>'
               '<span class="wsmain"><span class="wstree">'
               '<span class="wsl l0"><i></i><b>%d</b> 个 parent 目录</span>'
               '<span class="wsl l1"><i>├─</i><b>%d</b> 个工作区</span>'
               '<span class="wsl l2"><i>│ └─</i><b>%d</b> 个会话</span>'
               '</span>%s</span>'
               '<span class="wsfold-h">展开</span></summary>'
               '<div class="in">%s</div></details>' %
               (len(parents), len(leaf), len(ss), dist, "".join(tree)))
    return ws_cell


def _model_charts(ss, total, raw_total, focus="", dfrom="", dto=""):
    """单平台视图：接多平台前的口径——按模型输入 token 环 + 按天单条折线。"""
    by_model = Counter()
    for s in ss:
        mm = s.get("models") or {}
        if mm:
            by_model.update(mm)
        else:
            by_model[s.get("model") or "未知模型"] += s["pin"]
    by_model = Counter(G.merge_model_counter(by_model))
    # 只有模型名、没有输入 token 的条目（外部平台偶有 0 值记录）不画进图例：
    # 会多出一行「其他 1 个模型 0 0.0%」，纯噪声。
    by_model = Counter(dict((k, v) for k, v in by_model.items() if v > 0))
    residual = raw_total - sum(by_model.values())
    if residual > 0:
        by_model["未知模型"] += residual
    models = sorted(by_model.items(), key=lambda x: -x[1])
    # 环图与旁边 3 个月月历同高（约 136px），图例控制在 5 行以内视觉最整齐：
    # 不超过 5 个模型直接全列，不再把单个模型折成「其他 1 个模型」；
    # 超过 5 个时保留占比最高的最多 4 个（且 >=1%，至少保留第 1 个），其余合并进「其他 N 个模型」。
    max_rows = 5
    if len(models) > max_rows:
        big = [(nm, v) for nm, v in models if v / total * 100.0 >= 1.0][:max_rows - 1]
        if not big:
            big = models[:1]
        rest = models[len(big):]
        models = big + [("其他 %d 个模型" % len(rest), sum(v for _, v in rest))]
    usable = bool(by_model) and not (len(by_model) == 1 and "未知模型" in by_model)
    colors = ("var(--p0)", "var(--p1)", "var(--p2)", "var(--p3)",
              "var(--p4)", "var(--accent)")
    segments, legend = [], []
    for i, (name, val) in enumerate(models):
        frac = val / total * 100.0
        color = colors[i % len(colors)]
        segments.append((frac, color))
        legend.append('<div class="sl" title="%s"><i style="background:%s"></i>'
                      '<span class="g">%s</span><b>%s</b><em>%.1f%%</em></div>' %
                      (esc(name), color, esc(cut(name, 20)), kh(val), frac))
    donut = _donut_svg(segments, "按模型的输入 token 构成")

    # 按时间：与「全部」视图同一套月历（近 3 个自然月），格子用该平台的颜色，
    # 气泡按模型拆开列明细（无模型名时只显示合计）。窗口内无记录则右端挪到最后活跃月。
    today = datetime.date.today()
    canon_disp = {}
    for nm in by_model:
        c = G.canon_model(nm)
        if c:
            canon_disp[c] = nm
    per_day = _by_day_model(ss, canon_disp)
    months, right = _cal_window_fixed(per_day, dfrom, dto, today)
    heat, peak = _cal_block(per_day, months, right,
                            PLAT_COLOR.get(focus, "var(--accent)"),
                            unit="模型" if usable else None,
                            dfrom=dfrom, dto=dto)
    mid_tip = ("格 = 日 · 斜纹 = 范围外 · 最深 = 单日 %s" if (dfrom or dto)
               else "格 = 日 · 横向周一→周日 · 最深 = 单日 %s") % kh(peak)
    axis = ('<div class="ovaxis"><span>%d年%d月起</span>'
            '<span>%s</span><span>%s</span></div>' %
            (months[0][0], months[0][1], mid_tip,
             "今天" if right == today else right.strftime("%Y-%m")))
    return (donut, (legend if usable else []), heat, axis,
            "按时间 · 近 %d 个月 · 输入 token" % len(months))


def _donut_cell(donut, legend, total, empty_msg):
    """环 + 图例的外壳；环心按字数收字号，保证长数字不压到环上。"""
    if not legend:
        return '<div class="empty">%s</div>' % empty_msg
    ctr_txt = kh(total)
    ctr_fs = max(9.0, min(13.0, 13.0 * 6.0 / max(1, len(ctr_txt))))
    return ('<div class="donut-row"><div class="donut-wrap">%s'
            '<div class="ctr"><b style="font-size:%.1fpx">%s</b>'
            '<span>token</span></div></div>'
            '<div class="slice">%s</div></div>' %
            (donut, ctr_fs, ctr_txt, "".join(legend)))


def _overview_shell(cell, ovt1, ovt2, line, axis, ws_cell, note):
    return ('<div class="viz"><div class="viz-hd"><b>全库画像</b>'
            '<small>%s</small></div>'
            '<div class="ovgrid">'
            '<div class="ovcell"><div class="ovt">%s</div><div class="ovbody">%s</div></div>'
            '<div class="ovcell"><div class="ovt">%s</div><div class="ovbody">%s%s</div></div>'
            '<div class="ovcell"><div class="ovt">工作区 · 递归关系</div>'
            '<div class="ovbody">%s</div></div>'
            '</div></div>' % (note, ovt1, cell, ovt2, line, axis, ws_cell))


_OVERVIEW_CACHE = OrderedDict()


def _index_overview_cached(ss_all, ss, focus="", dfrom="", dto=""):
    """首页全库画像按 (索引对象身份, 平台筛选, 时间范围, 本地日期) 缓存。

    索引刷新 / 后台全量 swap / 隐私规则变更都会产生新的 ss_all 对象，
    不会出现陈旧内容；命中时省去 3 个月 126 格日历 strftime 与 SVG 拼接。
    LRU 上限 16，超出逐出最旧条目而不是整表清空。
    """
    today = time.strftime("%Y-%m-%d")
    key = (id(ss_all), focus, dfrom, dto, today)
    with CALC_LOCK:
        hit = _OVERVIEW_CACHE.get(key)
        if hit is not None and hit[0] is ss_all:
            _OVERVIEW_CACHE.move_to_end(key)
            return hit[1]
    html_out = index_overview(ss_all if not focus else ss, focus=focus,
                              dfrom=dfrom, dto=dto)
    with CALC_LOCK:
        cur = _OVERVIEW_CACHE.get(key)
        if cur is not None and cur[0] is ss_all:
            _OVERVIEW_CACHE.move_to_end(key)
            return cur[1]
        _OVERVIEW_CACHE[key] = (ss_all, html_out)
        _OVERVIEW_CACHE.move_to_end(key)
        while len(_OVERVIEW_CACHE) > 16:
            _OVERVIEW_CACHE.popitem(last=False)
    return html_out


_HEATMAP_CACHE = OrderedDict()


def _activity_heatmap_cached(ss_all, ss, src=""):
    today = time.strftime("%Y-%m-%d")
    key = (id(ss_all), src, today)
    with CALC_LOCK:
        hit = _HEATMAP_CACHE.get(key)
        if hit is not None and hit[0] is ss_all:
            _HEATMAP_CACHE.move_to_end(key)
            return hit[1]
    html_out = activity_heatmap(ss)
    with CALC_LOCK:
        cur = _HEATMAP_CACHE.get(key)
        if cur is not None and cur[0] is ss_all:
            _HEATMAP_CACHE.move_to_end(key)
            return cur[1]
        _HEATMAP_CACHE[key] = (ss_all, html_out)
        _HEATMAP_CACHE.move_to_end(key)
        while len(_HEATMAP_CACHE) > 16:
            _HEATMAP_CACHE.popitem(last=False)
    return html_out


def index_overview(ss, focus="", dfrom="", dto=""):
    """首页画像分发：全部 = 平台拼接环 + 三色线；单平台 = 模型环 + 按天单线。

    只消费 STORE.sessions() 已缓存的索引字段，不解析会话全文、不新增一次
    全库遍历。调用方在「全部」时传全量 sessions，筛到某平台时传该平台
    的 sessions，环 / 线 / 工作区树自然跟随当前视图。
    """
    if not ss:
        return ""
    raw_total = sum(s["pin"] for s in ss)
    total = raw_total or 1
    ws_cell = _workspace_cell(ss, total)
    if focus:
        donut, legend, line, axis, ovt2 = _model_charts(ss, total, raw_total, focus,
                                                        dfrom=dfrom, dto=dto)
        cell = _donut_cell(donut, legend, total, "会话记录未写模型名，此图暂不可用")
        label = PLAT_NAME.get(focus, focus)
        return _overview_shell(cell, "按模型 · 输入 token", ovt2, line, axis,
                               ws_cell, "输入 token 口径 · %s 平台内 · 只读索引" % esc(label))
    donut, legend, line, axis, ovt2 = _platform_charts(ss, total, raw_total,
                                                       dfrom=dfrom, dto=dto)
    cell = _donut_cell(donut, legend, total, "暂无输入 token 记录，此图暂不可用")
    return _overview_shell(cell, "按平台 · 输入 token", ovt2, line, axis,
                           ws_cell, "输入 token 口径 · 按平台拆分 · 只读索引")


def _tile(items, x, y, w, h, out, depth=0):
    """交替方向二分铺砖：按权重把矩形切成两块，长边优先，得到接近方形的分块。
    比 squarify 更短、更可预测，且不依赖浮点最优化。"""
    if not items:
        return
    if len(items) == 1 or depth > 12 or w < 1 or h < 1:
        for v, payload in items:
            out.append((payload, x, y, w, h))
        return
    total = sum(v for v, _ in items) or 1
    acc, k = 0.0, 0
    for k, (v, _) in enumerate(items):
        acc += v
        if acc >= total / 2.0:
            break
    cut = k + 1
    ratio = acc / total
    if w >= h:
        w1 = w * ratio
        _tile(items[:cut], x, y, w1, h, out, depth + 1)
        _tile(items[cut:], x + w1, y, w - w1, h, out, depth + 1)
    else:
        h1 = h * ratio
        _tile(items[:cut], x, y, w, h1, out, depth + 1)
        _tile(items[cut:], x, y + h1, w, h - h1, out, depth + 1)


def block_treemap(d, sid, limit=24, kind=None):
    """上下文块地图：面积 ∝ 字数，颜色 = 块类型，同色深浅 = 块内相对大小。
    只铺最大的 limit 块并把面积归一到这 N 块，其余不画、只在说明里给出覆盖率
    （否则「其他」会占掉大半画布、把有效信息压成一条边）；点块直跳已有全文路由。
    kind 非空时只铺一类，等价于零脚本的类别钻取。"""
    ctx = d["ctx"]
    if not ctx:
        return '<div class="empty">这个会话没有上下文块</div>'
    ranked = sorted(((b["n"], i, b) for i, b in enumerate(ctx)
                     if kind is None or b["k"] == kind), reverse=True)
    if not ranked:
        return '<div class="empty">这个类型下没有上下文块</div>'
    picked = ranked[:limit]
    items = [(max(n, 1), (n, i, b)) for n, i, b in picked]
    laid = []
    _tile(items, 0, 0, 800, 300, laid)
    covered = sum(n for n, _, _ in picked)
    total_arch = d["stats"]["chars"] or 1
    body = []
    for (n, idx, b), x, y, w, h in laid:
        k = b["k"]
        # 同类深浅二次编码：越大的块越实，避免小格抢视觉重心
        alpha = .46 + .44 * (min(n / (picked[0][0] or 1), 1.0) ** .5)
        label = TYPES.get(k, k)
        tip = "#%d · %s · %s 字" % (idx, label, nfmt(n))
        color = PALETTE.get(k, PALETTE["tool_result"])
        inner = ('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" '
                 'style="fill:%s;fill-opacity:%.2f"/>' % (x, y, w, h, color, alpha))
        if w >= 58 and h >= 38:
            inner += ('<text x="%.1f" y="%.1f">%s</text>' %
                      (x + 5, y + 15, esc(cut(label, max(4, int(w / 10))))))
            inner += ('<text class="sub" x="%.1f" y="%.1f">≈ %s 字</text>' %
                      (x + 5, y + 28, kh(n)))
        elif w >= 34 and h >= 16:
            inner += ('<text class="sub" x="%.1f" y="%.1f">%s</text>' %
                      (x + 4, y + 12, kh(n)))
        body.append('<a href="/s/%s/b/%d"><title>%s · 点开看全文</title>%s</a>' %
                    (esc(sid), idx, esc(tip), inner))
    legend = "".join('<span><i style="background:%s"></i>%s</span>' %
                     (PALETTE[k], esc(TYPES[k])) for k in ORDER)
    return ('<svg class="map" viewBox="0 0 800 300" role="img" '
            'aria-label="上下文块地图，面积与字数成正比">%s</svg>'
            '<div class="map-cap"><div class="legend">%s</div>'
            '<span>· 面积 ∝ 字数，颜色 = 类型，深浅 = 相对大小</span>'
            '<span>· 最大的 %d 块占归档原文 %.1f%%；点击块查看原文明细</span></div>' %
            ("".join(body), legend, len(picked), covered / total_arch * 100))


def gradient_segments(r):
    """只输出 5 个累计百分比作为 CSS 变量；渐变本体常驻 .trend a i。
    一根柱 = 1 个 <i> + 约 70 字节，而不是 5 个 <i> + 约 250 字节。"""
    total = r["chars"] or 1
    acc, out = 0.0, []
    for j, k in enumerate(ORDER):
        acc += r["comp"][k]
        out.append("--s%d:%.2f%%" % (j, min(acc / total * 100.0, 100.0)))
    return ";".join(out)


def trend_overlay(rows):
    """命中率折线：单个 SVG polyline 叠在柱上，40 个点约 400 字节。"""
    n = len(rows)
    if n < 2:
        return ""
    pts = " ".join("%.2f,%.2f" % ((i + .5) * 100.0 / n, 100 - r["rate"] * 100)
                   for i, r in enumerate(rows))
    return ('<svg class="ovl" viewBox="0 0 100 100" preserveAspectRatio="none" '
            'aria-hidden="true"><polyline points="%s"/></svg>' % pts)


def rate_bar(c, width=True):
    r = (c["hit"] / c["pin"]) if c["pin"] else None
    if r is None:
        return '<span class="fine">并列 · 无独立 usage</span>'
    return ('<span class="bar" style="%s"><i class="h" style="width:%.2f%%"></i>'
            '<i class="m" style="width:%.2f%%"></i></span>' %
            ("flex:1" if width else "width:100px", r * 100, (1 - r) * 100))


def cache_hit_span(d, i):
    """第 i 次调用的缓存命中前缀 [lo, hi]（绝对块号，含端点），O(log B)。

    口径与 call_state / call_outline 完全一致：按可见区间内的相对字数二分。
    不逐块遍历，所以「按调用浏览」给 40 行各算一次也不增加可感知开销。
    hi 这一块可能正好跨缓存边界（part），展开后按真实状态 chip 显示。
    """
    c = d["calls"][i]
    n = min(c["ctxN"], len(d["ctx"]))
    lo = min(c.get("vf", 0), n)
    if not c["pin"] or n <= lo:
        return lo, None
    pref = d["pref"]
    b = bisect.bisect_left(
        pref, pref[lo] + (pref[n] - pref[lo]) * c["hit"] / c["pin"], lo, n + 1)
    return lo, max(lo, min(n - 1, b - 1))


def block_row_html(d, i, sid, seq, j, st):
    """上下文块清单里的一行（抽出来供折叠 / 展开两种路径共用）。"""
    b = d["ctx"][j]
    # 行内保持「X 字」不挤，时间 / 估算 token / 携带次数放 title 悬停可见；
    # 块全文页的 KPI 里则三项都直接展示。
    tip = ("%s · ≈ %s token · 被带上 %s 次" %
           (fmt_ts(b.get("ts"), "%Y-%m-%d %H:%M", "时间未知"),
            nfmt(b.get("e") or G.est_tokens(b["t"])),
            nfmt(len(block_users(d, j)))))
    return ('<a class="row" title="%s" href="/s/%s/b/%d?ref=%d" '
            'style="--cols:52px 64px 92px 1fr 84px 62px">'
            '<span class="idx">#%d</span><span class="chip %s">%s</span>'
            '%s'
            '<span class="grow"><b style="font-weight:500">%s</b>%s</span>'
            '<span class="num">%s 字</span><span class="num" style="color:var(--link-h)">全文 →</span></a>' %
            (esc(tip), esc(sid), j, seq, j, st, G.CHIP[st], type_chip(b["k"]),
             esc(b["l"]), G.cmd_html(b, 140), nfmt(b["n"])))


def hit_fold_html(lo, hi, rows):
    """把连续命中块折成一行「#lo–#hi 块缓存命中」，点开逐块查看。原生 details，零 JS。"""
    return ('<details class="hitfold"><summary><span class="hf-dot"></span>'
            '<b>#%d–#%d 块缓存命中</b><span class="hf-n">%d 块</span>'
            '<small>点开逐块查看</small></summary><div class="in">%s</div></details>' %
            (lo, hi, hi - lo + 1, "".join(rows)))


def call_hit_fold(d, i, sid):
    """「按调用浏览」列表里的折叠摘要：只算区间，不展开块行。

    零 JS 下 <details> 内容仍占 HTML 字节，每页 40 行必须写得很短；
    逐块清单交给调用详情（那里同样有折叠），不在这里重复铺开。
    """
    lo, hi = cache_hit_span(d, i)
    if hi is None or hi < lo:
        return ""
    return ('<details class="hitfold mini"><summary><span class="hf-dot"></span>'
            '<b>#%d–#%d 块缓存命中</b><span class="hf-n">%d 块</span></summary>'
            '<div class="in"><a href="/s/%s/c/%d">展开逐块清单 →</a></div></details>' %
            (lo, hi, hi - lo + 1, esc(sid), i + 1))


def money_label(credit, cost=None):
    """列表里那一格「钱」：WorkBuddy 显示真实积分，其他平台显示金额估算。

    credit 只有 WorkBuddy 的会话记录里有；外部平台写死 "0.00 分" 会被读成
    「用了但没扣钱」。拿不到估算金额时宁可留破折号，也不摆一个假的 0。
    """
    cr = credit or 0
    if cr > 0:
        return "%.2f 分" % cr
    if cost and cost > 0:
        return "≈¥%.2f" % cost
    return "—"


def call_cost(c):
    """一次调用的刊例价估算，供各个列表行复用。"""
    return pricing.cost_cny(c.get("model"), c.get("pin"), c.get("hit"),
                            c.get("pout")) or 0.0


def call_row(d, c, sid, show_turn=True):
    r = (c["hit"] / c["pin"]) if c["pin"] else None
    cls = "bad" if (r is not None and r < 0.5) else ("warn2" if (r is not None and r < 0.8) else "")
    pct = "%.1f%%" % (r * 100) if r is not None else "—"
    return ('<a class="row %s" href="/s/%s/c/%d" style="--cols:40px 90px 1fr 78px 78px 78px 66px 60px 92px">'
            '<span class="idx">#%d</span>%s'
            '<span class="grow"><b style="font-weight:500">%s</b>%s</span>'
            '<span class="num">输入 %s</span><span class="num">未命中 %s</span>'
            '<span class="num">输出 %s</span><span class="num">%s</span>'
            '<span class="num credit">%s</span><span class="num">%s</span></a>' %
            (cls, esc(sid), c["seq"], c["seq"], rate_bar(c),
             esc(c["tool"] or "—"),
             ('<span class="chip t" style="margin-left:6px">轮 %d</span>' % c["turn"]) if show_turn and c["turn"] else "",
             nfmt(c["pin"]), nfmt(c["pin"] - c["hit"]), nfmt(c["pout"]), pct,
             money_label(c.get("credit"), call_cost(c)),
             '<span style="color:var(--link-h)">详情 →</span>'))


def turn_row(d, t, sid):
    b = turn_brief(d, t)
    return ('<a class="row" href="/s/%s/t/%d" style="--cols:52px 1fr 68px 92px 72px 90px 74px 62px">'
            '<span class="idx">轮 %d</span>'
            '<span class="grow">%s<b style="font-weight:500">%s</b>%s</span>'
            '<span class="num">%d 次</span><span class="num">输入 %s</span>'
            '<span class="num">命中 %s</span><span class="num">输出 %s</span>'
             '<span class="num credit">%s</span>'
             '<span class="num" style="color:var(--link-h)">展开 →</span></a>' %
             (esc(sid), b["i"], b["i"], turn_chip(b["kind"]),
              esc(b["disp"] or "（只有系统注入）"),
              '<span class="chip cold" style="margin-left:6px">冷启动</span>' if b["cold"] else "",
              b["calls"], nfmt(b["pin"]), "%.1f%%" % (b["rate"] * 100),
              nfmt(b["pout"]), money_label(b["credit"], b.get("cost"))))


# ---------------------------------------------------------------- HTML 视图

def human_size(n):
    """字节数转可读体积：首页「源文件」这类会随数据增长的量，不写死。"""
    n = float(n or 0)
    if n >= 1024 ** 3:
        return "%.1f GB" % (n / 1024 ** 3)
    if n >= 1024 ** 2:
        return "%.0f MB" % (n / 1024 ** 2)
    return "%.0f KB" % (n / 1024.0)


INDEX_FILTERS = ("src", "ws", "sort", "order", "from", "to", "p")


def index_query(q):
    return urlencode([(key, qstr(q, key)) for key in INDEX_FILTERS if qstr(q, key)])


def privacy_toggle(action, target, key, enabled, inherits=False):
    workspace = target == "workspace"
    title = ("此工作区的现有和后续会话默认开启隐私模式" if workspace else
             "启用后后端 API 将屏蔽该会话数据，网页只显示统计")
    if inherits:
        title += "（跟随工作区）"
    if enabled:
        title += "。关闭时需要输入隐私密码"
    label = "工作区隐私模式" if workspace else "隐私模式"
    return ('<form class="privacy-form" method="post" action="%s">'
            '<input type="hidden" name="%s" value="%s">'
            '<button type="submit" class="privacy-toggle" role="checkbox" aria-checked="%s" '
            'title="%s" name="enabled" value="%d"><i aria-hidden="true"></i>%s</button></form>' %
            (esc_attr(action), target, esc_attr(key), "true" if enabled else "false", title,
             0 if enabled else 1, label))


def privacy_password_page(target, key, filters, message, prompt):
    query = "?" + filters if filters else ""
    back = esc_attr("/" + query)
    workspace = target == "workspace"
    label = "工作区" if workspace else "会话"
    title = "关闭%s隐私模式" % label
    detail = "继承此设置的会话将恢复公开。" if workspace else "验证后，此会话的详情和 API 将恢复公开。"
    body = '<p>%s <b>%s</b>。%s</p><p>%s</p>' % (label, esc(key), detail, esc(message))
    if prompt:
        body += ('<form class="searchbox" method="post" action="%s">'
                 '<input type="hidden" name="%s" value="%s"><input type="hidden" name="enabled" value="0">'
                 '<label for="privacy-password">隐私密码</label>'
                 '<input id="privacy-password" type="password" name="password" '
                 'autocomplete="current-password" required autofocus>'
                 '<button type="submit" class="btn">验证并关闭</button></form>' %
                 (esc_attr("/session-privacy" + query), target, esc_attr(key)))
    else:
        command = "TokenTrace.bat privacy-password" if os.name == "nt" else "token-trace privacy-password"
        body += ('<p>安装版运行 <code>%s</code>。从源码运行时，在仓库目录执行 '
                 '<code>%s -B trace_server.py --set-privacy-password</code>。</p>' %
                 (command, "py -3" if os.name == "nt" else "python3"))
    body += '<a class="btn" href="%s">返回会话列表</a>' % back
    return page(title, [("索引", "/" + query), (title, "")], body)


def v_index(q, can_manage=True):
    want_refresh = qstr(q, "refresh") == "1"
    ss_all = STORE.sessions(refresh=want_refresh, light_ok=True, stale_ok=not want_refresh)
    dfrom = _norm_date(qstr(q, "from"))
    dto = _norm_date(qstr(q, "to"))
    # 按会话 mtime 筛整段会话（与 /stats?from/to 同口径，call_time_filtered=false），
    # KPI / 会话列表 / 环图 / 月历热力图全部跟随同一筛选，避免各区块口径分叉。
    if dfrom or dto:
        ss_all = _filter_sessions_mtime(ss_all, dfrom, dto)
    rules = STORE.privacy
    filter_query = index_query(q)
    privacy_action = "/session-privacy" + ("?" + filter_query if filter_query else "")
    ws = qstr(q, "ws")
    src = qstr(q, "src")
    sort = qstr(q, "sort", "mtime")
    order = qstr(q, "order", "desc")
    asc = order == "asc"
    # 平台筛选：不传 = 全部（WorkBuddy 与 Codex/ZCode 合并视图）
    ss = [s for s in ss_all if not src or (s.get("src") or "workbuddy") == src]
    shown = [s for s in ss if not ws or s["ws"] == ws]
    if sort == "credit":
        shown = sorted(shown, key=lambda s: s["credit"], reverse=not asc)
    elif sort == "calls":
        shown = sorted(shown, key=lambda s: s["calls"], reverse=not asc)
    else:
        shown = sorted(shown, key=lambda s: s["mtime"], reverse=not asc)

    # 首页也分页：会话列表随使用线性增长，全量渲染迟早会顶破 96 KB 硬闸
    # （实测 132 个会话 94.8 KB）。分页后单页体积与总会话数无关。
    total_shown = len(shown)
    pg = clamp_p(q, total_shown, PAGE_SESSIONS)
    lo = pg * PAGE_SESSIONS
    page_items = shown[lo:lo + PAGE_SESSIONS]

    total_cr = sum(s["credit"] for s in ss)
    total_calls = sum(s["calls"] for s in ss)
    has_ext = any((s.get("src") or "workbuddy") != "workbuddy" for s in ss_all)
    # 首页金额一律走 sc 快速扫口径（G.session_cost 按模型 token 占比分摊），
    # 与上面的 calls/pin/pout/credit 同源于 _scan_acc，避免一排 KPI 混两本账：
    # 一旦某数据源把 usage 记到最终回答上，digest 会多算一遍而 sc 不会。
    # /api/sessions[].cost 与 /stats 仍用 digest 逐调用精确汇总，口径各自标清。
    _cost_memo = {}

    def _sess_cost(s):
        sid_k = s["id"]
        v = _cost_memo.get(sid_k)
        if v is None:
            v = G.session_cost(s)
            _cost_memo[sid_k] = v
        return v

    total_cost = 0.0
    if has_ext:
        total_cost = sum(_sess_cost(s) for s in ss)
    kpis = [("会话", nfmt(len(ss))), ("工作区", nfmt(len(set(s["ws"] for s in ss)))),
            ("模型调用", nfmt(total_calls))]
    if has_ext:
        # 积分只有 WorkBuddy 有；外部平台按刊例价估算，两套账并列但各自标清口径。
        # 切到没有积分的平台时，这一项直接不出现——显示 0 会被读成「用了但没扣钱」。
        if total_cr > 0:
            kpis.append(("WB 积分" if not src else "累计积分", "%.1f" % total_cr))
        kpis.append(("估算成本", "¥%.2f" % total_cost))
    else:
        kpis.append(("累计积分", "%.1f" % total_cr))
    kpis += [("累计输入 token", nfmt(sum(s["pin"] for s in ss))),
             ("累计输出 token", nfmt(sum(s["pout"] for s in ss)))]
    # 「全部」用全量会话画平台拼接环 + 三色线；切到单个平台则回到该平台
    # 自己的按模型环 + 单条按天折线。KPI 与会话列表始终跟随筛选。
    body = ('<div class="hero">' +
            kpi(kpis, fs=21, pad=46, animate_values=True, icons=True) +
            _index_overview_cached(ss_all, ss, focus=src, dfrom=dfrom, dto=dto) + '</div>')
    # 子代理关系基于全量公开索引算（父/子在筛选视图或其它页时也保留归属）；按索引对象缓存，
    # 切平台 / 工作区 / 排序不再重扫数百会话与子代理时间窗。
    rel, _unmatched = _subagent_relations_cached(ss_all)
    sub_count = {k: len(v) for k, v in rel.items()}
    page_ids = set(s["id"] for s in page_items)
    parent_of, children_of, nested_ids = {}, {}, set()
    for p, kids in rel.items():
        for k in kids:
            parent_of[k["id"]] = p
            if p in page_ids and k["id"] in page_ids:
                children_of.setdefault(p, []).append(k)
                nested_ids.add(k["id"])
    need_titles = page_ids | {parent_of[sid] for sid in page_ids if sid in parent_of}
    ptitle = {s["id"]: "隐私会话" if rules.enabled(s) else s["title"]
              for s in ss_all if s["id"] in need_titles}
    meta_warn = ""
    if any(not s.get("meta_ok", True) for s in ss):
        meta_warn = ('<div class="warn">workbuddy.db 未读到：会话标题与工作区已退回路径兜底；'
                     '模型名、token 与积分来自会话记录，不受影响。详情见服务端终端输出。</div>')
    body += search_box("/search", "", "text", "all",
                       "搜上下文块 / 输出 / 提问原文（跨全部会话）")
    # 一条分区工具条：左侧文字导航（细分隔线）、右侧排序分段控件，
    # 取代原先两行大小不一的 pill 按钮堆。窄屏时分区自动折行。
    sort_opts = [("mtime", "最近修改")]
    if any((s.get("credit") or 0) > 0 for s in shown):
        sort_opts.append(("credit", "积分"))
    sort_opts.append(("calls", "调用数"))
    def _sort_link(k, lab):
        cur = sort == k
        nxt = ("asc" if not asc else "desc") if cur else order
        qs = [("sort", k)]
        if nxt != "desc":
            qs.append(("order", nxt))
        if src:
            qs.append(("src", src))
        if ws:
            qs.append(("ws", ws))
        if dfrom:
            qs.append(("from", dfrom))
        if dto:
            qs.append(("to", dto))
        arrow = (" ↑" if asc else " ↓") if cur else ""
        return ('<a class="%s" href="/?%s" title="%s（点击切换正序 / 倒序）">%s%s</a>' %
                ("on" if cur else "", urlencode(qs),
                 "按" + lab + "排序", lab, arrow))
    sort_links = "".join(_sort_link(k, lab) for k, lab in sort_opts)
    clear_q = [("sort", sort)] if sort != "mtime" else []
    if asc:
        clear_q.append(("order", "asc"))
    if src:
        clear_q.append(("src", src))
    if dfrom:
        clear_q.append(("from", dfrom))
    if dto:
        clear_q.append(("to", dto))
    clear_href = "/?" + urlencode(clear_q) if clear_q else "/"
    clear_ws = (('<a class="tb-clear" href="%s">清除工作区筛选：%s ✕</a>' %
                 (esc(clear_href), esc(ws))) if ws else "")
    # 时间范围控件：复用搜索页那套零脚本日历（预设 + 自定义起止），默认「全部」。
    # 链接保留当前平台 / 工作区 / 排序，切日期不丢其它筛选；翻月状态 cal/calfield 一并透传。
    time_base = dict((k, qstr(q, k)) for k in ("src", "ws", "sort", "order")
                     if qstr(q, k))
    time_ctrl = _search_time_controls(q, "/", time_base, dfrom, dto,
                                      group_name="index-cal")
    # 平台切换挂到大标题同一栏（header 里的 .platbar）；只在检测到外部源时出现。
    # 本机没有某个平台的会话时（没装、或还没写过记录），那一项不再可点：
    # 渲染成置灰的 span 并挂 title 说明，避免点进去看到一页空白。
    plat = plat_switch(ss_all, src, "/",
                       keep=(("sort", "" if sort == "mtime" else sort),
                             ("order", "asc" if asc else ""),
                             ("from", dfrom), ("to", dto)))
    src_bytes = sum(s.get("source_bytes", 0) for s in ss)
    def nav_btn(href, label, icon_path):
        return ('<a href="%s"><svg viewBox="0 0 24 24" fill="none" '
                'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
                'stroke-linejoin="round" aria-hidden="true">%s</svg>%s</a>' %
                (esc(href), icon_path, esc(label)))
    nav_links = (
        # 工具 / 刷新图标的弧段预采样为高密度折线（误差 <0.02px），
        # 避开 Chromium/Skia 在工具条 hover 过渡重光栅化时把 A/C 弧线短时退化成粗折线。
        nav_btn("/tools", "工具与命令",
                '<path d="M14.70 6.30L14.49 6.62L14.41 7.00L14.49 7.38L14.70 7.70L16.30 9.30L16.62 9.51'
                'L17.00 9.59L17.38 9.51L17.70 9.30L21.47 5.53L21.85 6.68L22.00 7.87L21.91 9.08'
                'L21.57 10.24L21.01 11.31L20.25 12.25L19.31 13.01L18.24 13.57L17.08 13.91L15.87 14.00'
                'L14.68 13.85L13.53 13.47L6.62 20.38L6.08 20.77L5.45 20.98L4.79 20.98L4.16 20.77'
                'L3.62 20.38L3.23 19.84L3.02 19.21L3.02 18.55L3.23 17.92L3.62 17.38L10.53 10.47'
                'L10.15 9.32L10.00 8.13L10.09 6.92L10.43 5.76L10.99 4.69L11.75 3.75L12.69 2.99'
                'L13.76 2.43L14.92 2.09L16.13 2.00L17.32 2.15L18.47 2.53L14.71 6.29Z"/>') +
        nav_btn("/stats", "全局统计",
                '<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/>'
                '<line x1="6" y1="20" x2="6" y2="14"/>') +
        nav_btn("/rank", "筛选与排序",
                '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/>'
                '<line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/>'
                '<line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/>'
                '<line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/>'
                '<line x1="17" y1="16" x2="23" y2="16"/>') +
        nav_btn("/api", "API 文档",
                '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>'
                '<path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>') +
        nav_btn("/?refresh=1", "刷新",
                '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/>'
                '<path d="M3.51 9L4.08 7.73L4.83 6.55L5.76 5.51L6.84 4.63L8.04 3.92L9.33 3.40L10.69 3.10'
                'L12.09 3.00L13.47 3.12L14.83 3.46L16.11 4.00L17.30 4.73L18.36 5.64L23 10"/>'
                '<path d="M20.49 15L19.92 16.27L19.17 17.45L18.24 18.49L17.16 19.37L15.96 20.08L14.67 20.60L13.31 20.90'
                'L11.91 21.00L10.53 20.88L9.17 20.54L7.89 20.00L6.70 19.27L5.64 18.36L1 14"/>'))
    body += ('<div class="toolbar"><nav class="tb-nav">%s%s</nav>'
             '<div class="tb-sort">%s<span class="tb-lab">排序</span>'
             '<span class="tb-seg">%s</span></div>'
             '<span class="tb-meta">源文件 %s · 只读</span></div>' %
             (nav_links, monitor_link(), clear_ws, sort_links,
              human_size(src_bytes) if src_bytes else "体积未知"))

    groups = OrderedDict()
    for s in page_items:
        if s["id"] in nested_ids:
            continue                      # 已收编到父会话的子树，不再平铺一次
        groups.setdefault(s["ws"], []).append(s)
    # 分组标题按「该工作区的全部会话」统计，不能拿本页切片算：分页条写「共 60」，
    # 标题写「本页 40 个会话 · 40.0 分」，同一屏两套口径。工作区被分页切开时
    # 才追加「本页 N」，说明为什么这一组只显示了一部分。
    # 同时累一份金额估算：积分只有 WorkBuddy 有，非 WB 平台的工作区改显示
    # 「≈¥x.xx」，摆一行「0.0 分」纯属噪声。
    ws_stat = {}
    for s in shown:
        a = ws_stat.setdefault(s["ws"], [0, 0.0, 0.0])
        a[0] += 1
        a[1] += s["credit"]
        a[2] += _sess_cost(s)

    has_multi_plat = any((s.get("src") or "workbuddy") != "workbuddy" for s in ss_all)

    def session_row(s, tag, rowcls, note="", branch=False, title=None):
        """会话列表一行；note 追加在第二行说明里，branch 画树状连接符。"""
        t = fmt_ts(s["mtime"], "%m-%d %H:%M", "")
        br = '<span class="branch">└</span>' if branch else ""
        label = title if title is not None and not rules.enabled(s) else ptitle[s["id"]]
        src = s.get("src") or "workbuddy"
        plat_key = src if src in PLAT_NAME else "workbuddy"
        if src != "workbuddy":
            # 外部平台没有积分字段，用快速扫口径的刊例价估算代替，避免整列显示 0.0 分
            cost = _sess_cost(s)
            money = ("≈¥%.2f" % cost) if cost > 0 else "—"
            tag = plat_badge(plat_key) + tag
        else:
            money = "%.1f 分" % s["credit"]
            if has_multi_plat:
                tag = plat_badge("workbuddy") + tag
        control = (privacy_toggle(privacy_action, "session", s["id"], rules.enabled(s),
                                  inherits=s["id"] not in rules.sessions and s["ws"] in rules.workspaces)
                   if can_manage else "")
        return ('<div class="session-row" data-src="%s"><a class="%s" href="/s/%s" style="--cols:1fr 76px 90px 82px 82px 72px 68px">'
                '<span class="grow"><span class="shead">%s%s<b style="font-weight:500">%s</b></span>'
                '<span class="fine" style="display:block">%s · %s%s</span></span>'
                '<span class="num">%d 轮</span><span class="num">%d 次调用</span>'
                '<span class="num">输入 %s</span><span class="num">输出 %s</span>'
                '<span class="num credit">%s</span>'
                '<span class="num">%s</span></a>%s</div>' %
                (esc_attr(plat_key), rowcls, esc(s["id"]), br, tag, esc(label[:70]),
                 esc(s["id"][:8]), esc(s["model"] or "?"), note,
                 s["turns"], s["calls"], kh(s["pin"]),
                 kh(s["pout"]), money, t, control))

    def sub_row(k, parent, nested):
        tag = '<span class="chip ks">子代理</span>' if rules.enabled(k) else (
            '<span class="chip ks" title="子代理会话 · %s">子代理 · %s</span>' %
            (esc(k["agent"] or "?"), esc(k["agent"] or "?")))
        title = "派生子代理" if k["title"] == "(无标题)" else None
        if nested:
            note = ' · 派生自「%s」' % esc(cut(ptitle[parent["id"]], 20))
            return session_row(k, tag, "row subagent child", note, True, title)
        par = parent_of.get(k["id"])
        if par:
            note = ' · 派生自「%s」（父级不在本页）' % esc(cut(ptitle.get(par, "?"), 18))
        else:
            note = " · 未能定位父级"
        return session_row(k, tag, "row subagent", note, False, title)

    def sub_tree(kids, parent, total_n):
        more = (" · 另有 %d 个在其它页" % (total_n - len(kids))) if total_n > len(kids) else ""
        rows = "".join(sub_row(k, parent, True) for k in kids)
        return ('<details class="subtree"%s><summary>'
                '<span class="st-n">由本会话派生%s</span>'
                '<span class="st-h">展开</span></summary>'
                '<div class="in">%s</div></details>' %
                (" open" if len(kids) <= 3 else "", more, rows))

    group_html = []
    for name in sorted(groups, key=lambda w: -max(x["mtime"] for x in groups[w])):
        items = groups[name]
        cards = []
        for s in items:
            kids = children_of.get(s["id"]) or []
            if s.get("is_sub"):
                cards.append(sub_row(s, None, False))
            else:
                n = sub_count.get(s["id"], 0)
                tag = ('<span class="chip km" title="派生了 %d 个子代理会话">%d 个子代理</span>' %
                       (n, n)) if n else ""
                cards.append(session_row(s, tag, "row"))
                if kids:
                    cards.append(sub_tree(kids, s, n))
        n_all, cr_all, cost_all = ws_stat.get(name) or (
            len(items), sum(s["credit"] for s in items),
            sum(_sess_cost(s) for s in items))
        part = "" if len(items) >= n_all else " · 本页 %d" % len(items)
        n_kids = sum(len(children_of.get(s["id"]) or []) for s in items)
        kid_note = " · 含 %d 个子代理" % n_kids if n_kids else ""
        if cr_all > 0:
            money_note = " · %.1f 分" % cr_all
        elif cost_all > 0:
            money_note = " · ≈¥%.2f" % cost_all
        else:
            money_note = ""
        control = privacy_toggle(privacy_action, "workspace", name, name in rules.workspaces) if can_manage else ""
        # 起始占位高度按该组实际行数估算：固定 260px 对长分组严重低估，会让
        # content-visibility:auto 滚动时反复改高度；行高与 .session-row 的 60px 对齐。
        est_h = 64  # 分组标题（padding 10×2 + 行高）与 .in 内边距
        for s in items:
            est_h += 60
            kids_s = children_of.get(s["id"]) or []
            if kids_s and not s.get("is_sub"):
                est_h += 30  # 折叠条 subtree>summary；≤3 个默认展开
                if len(kids_s) <= 3:
                    est_h += 60 * len(kids_s)
        group_html.append(
            '<div class="workspace-group" style="contain-intrinsic-size:auto %dpx">%s'
            '<details class="grp" open>'
            '<summary>%s<small>%d 个会话%s%s%s</small></summary>'
            '<div class="in">%s</div></details></div>' %
            (est_h, control, esc(name), n_all, money_note, part, kid_note, "".join(cards)))
    if group_html:
        body += '<div class="session-list">' + "".join(group_html) + '</div>'
    if total_shown > PAGE_SESSIONS:
        page_q = {k: v for k, v in q.items()
                  if k not in ("_upd", "_desktop", "_privacy_changed", "cal", "calfield")}
        body += pager("/", page_q, pg, PAGE_SESSIONS, total_shown, "个会话")
    # 元数据降级提示放在列表之后：它不影响会话列表本身，不该抢占首屏
    body += meta_warn
    rng_sub = ("%s ~ %s · " % (dfrom or "最早", dto or "今天")) if (dfrom or dto) else ""
    return page("会话索引", [("索引", "")], body,
                sub="%s%d 个会话 · 点击会话进入完整调用轨迹" % (rng_sub, total_shown),
                need=("index",), topbar=plat,
                timebar='<div class="timebar">%s</div>' % time_ctrl,
                with_motion=qstr(q, "_privacy_changed") != "1")


def privacy_stats(sessions):
    labels = (("对话轮次", "turns"), ("模型调用", "calls"), ("累计输入 token", "pin"),
              ("缓存命中 token", "hit"), ("累计输出 token", "pout"))
    return [(label, nfmt(sum(s[key] for s in sessions))) for label, key in labels]


def v_private_summary(summary):
    body = kpi(privacy_stats([summary]))
    body += '<div class="note">隐私模式已开启。网页仅显示统计，详情与 API 读取均已屏蔽。</div>'
    return page("隐私会话", [("索引", "/"), ("会话统计", "")], body,
                sub="%s · %s" % (summary["ws"], summary["id"][:8]))


def v_session(q, sid):
    d = STORE.get(sid)
    s, st = d["s"], d["stats"]
    p = qint(q, "p")
    view = qstr(q, "view", "turns")
    crumbs = [("索引", "/"), (d["title"][:30], "")]
    items = [("对话轮次", nfmt(st["turns"])), ("模型调用", nfmt(st["calls"])),
             ("上下文块", nfmt(st["blocks"])), ("归档原文", nfmt(st["chars"]) + " 字"),
             ("可见峰值", nfmt(st["visible_peak"]) + " 字"),
             ("压缩次数", nfmt(st["compactions"])),
             ("累计输入 token", nfmt(st["pin"])), ("缓存命中", "%.1f%%" % (st["rate"] * 100)),
             ("未命中（计费）", nfmt(st["miss"])), ("输出 token", nfmt(st["pout"]))]
    if st["credit"] > 0:      # 积分只有 WorkBuddy 有，其他平台不显示 0
        items.append(("累计积分", "%.2f" % st["credit"]))
    items.append(("冷启动断点", nfmt(st["cold"])))
    body = kpi(items)
    # 模型切换提示：换模型等于换缓存池，之前缓存的上下文要按未命中价重读一遍。
    # 实测 132 个会话里 38 个切过模型（最多 5 个），这些会话命中率明显偏低
    # （Ling 71.5% / gemini-3.8-flash 80.7%），值得在会话页直接点出来。
    mnames, mseen = [], set()
    for c in d["calls"]:
        raw = c.get("model") or ""
        key = G.canon_model(raw)
        if not key or key in mseen:
            continue
        nm = display_model(raw) or raw
        # 占位名不算一个模型：unknown / ? 是解析兜底值，不是用户真的切过
        if nm.strip().lower() in ("unknown", "?", "none", "default", "n/a"):
            continue
        mseen.add(key)
        mnames.append(nm)
    if len(mnames) > 1:
        shown = "、".join(esc(x) for x in mnames[:4])
        if len(mnames) > 4:
            shown += " 等"
        body += ('<div class="warn">本会话切换过 <b>%d 个模型</b>（%s），'
                 '换模型会重建提示缓存，命中率 <b>%.1f%%</b>。</div>' %
                 (len(mnames), shown, st["rate"] * 100))
    if st["compactions"]:
        body += ('<div class="warn">本会话发生过 <b>%d 次上下文压缩</b>：'
                 '历史被摘要替换，%s 字旧块已退役（仍可查全文，但不再计入后续调用）。'
                 '<b>归档原文</b>是全部块总字数，<b>可见峰值</b>才是单次请求真正带上的最大值。'
                 '<a href="/s/%s/compact">打开压缩事件校验页核对</a></div>' %
                 (st["compactions"], nfmt(st["retired_chars"]), esc(sid)))
    body += compose_bar(st["compose"])
    body += ('<div class="viz"><div class="viz-hd"><b>上下文规模与走势</b>'
             '<small>归档 / 退役 · 可见字数走势按调用降采样 · ≈ 为原文统计</small></div>' +
             reserve_bar(st) + sparkline_svg(visible_series(d)) + '</div>')
    if st.get("skipped_lines"):
        body += ('<div class="warn">源文件有 %d 行无法解析（多半是 WorkBuddy 写入中途被读到），'
                 '已跳过；本页统计与上下文不含这些行。刷新页面可重试。</div>' % st["skipped_lines"])
    body += ('<div class="note">这个会话的 %s 次调用、%s 个上下文块、%s 字原文<b>全部可查</b>：'
             '按轮 / 按调用翻页，点任意一次调用看它当时带上的完整块列表，'
             '可点击任意块查看原文明细（超长块自动分片展示）。</div>' %
             (nfmt(st["calls"]), nfmt(st["blocks"]), nfmt(st["chars"])))
    biggest = max((b["n"] for b in d["ctx"]), default=0)
    hint = ("含 %.1f 万字的长块" % (biggest / 1e4)) if biggest >= 1e4 else "含长块"
    body += search_box("/s/%s/search" % sid, "", "text", "all",
                       "只在这个会话里搜（%s）" % hint)
    tool_sub = ("按工具看积分与调用频次"
                if (s.get("src") or "workbuddy") == "workbuddy"
                else "按工具看估算金额与调用频次")
    body += ('<div class="navgrid">'
             '<a class="navcard" style="--nc:var(--p0)" href="/s/%s/map"><i>↗</i><b>上下文块地图</b>'
             '<span>面积 ∝ 字数 · 点块看全文</span></a>'
             '<a class="navcard" style="--nc:var(--p2)" href="/s/%s/trend"><i>↗</i><b>上下文趋势</b>'
             '<span>逐调用构成 / 净变化 / 命中率</span></a>'
             '<a class="navcard" style="--nc:var(--p1)" href="/s/%s/tools"><i>↗</i><b>工具与命令</b>'
             '<span>%s</span></a>'
             '<a class="navcard" style="--nc:var(--accent)" href="/s/%s/compact"><i>↗</i><b>压缩事件校验</b>'
             '<span>真实账单与修正前后口径</span></a></div>'
             % (esc(sid), esc(sid), esc(sid), tool_sub, esc(sid)))
    body += ('<div class="segrow"><span class="fine">浏览方式</span>'
             '<span class="seg"><a class="%s" href="/s/%s?view=turns">按轮浏览</a>'
             '<a class="%s" href="/s/%s?view=calls">按调用浏览</a></span>'
             '<a class="seglink" href="/api/s/%s">这个会话的 JSON ↗</a></div>' %
             ("on" if view == "turns" else "", esc(sid),
              "on" if view == "calls" else "", esc(sid), esc(sid)))

    if view == "calls":
        total = len(d["calls"])
        p = clamp_p(q, total, PAGE_CALLS)
        lo = p * PAGE_CALLS
        body += '<h2>全部 %s 次调用 <small>每页 %d 条</small></h2>' % (nfmt(total), PAGE_CALLS)
        for k in range(lo, min(lo + PAGE_CALLS, total)):
            body += call_row(d, d["calls"][k], sid)
            body += call_hit_fold(d, k, sid)
        pq = dict(q)
        pq["view"] = ["calls"]
        body += pager("/s/%s" % sid, pq, p, PAGE_CALLS, total, "次调用")
    else:
        # 按来源筛选：session 里一条 role=user 消息就是一轮，其中混着后台任务通知、
        # 压缩摘要与系统提醒。默认全看，可只看「用户消息」。
        kind = qstr(q, "kind", "all")
        if kind != "all" and kind not in TURN_KIND:
            kind = "all"
        all_turns = d["turns"]
        counts = Counter(t.get("kind") or "other" for t in all_turns)
        flt = ['<a class="%s" href="/s/%s?kind=all">全部 %s</a>' %
               ("on" if kind == "all" else "", esc(sid), nfmt(len(all_turns)))]
        for k, (lab, _, why) in TURN_KIND.items():
            if counts.get(k):
                flt.append('<a class="%s" href="/s/%s?kind=%s" title="%s">%s %d</a>' %
                           ("on" if kind == k else "", esc(sid), k, esc(why), esc(lab), counts[k]))
        body += '<div class="tkfilter">' + "".join(flt) + '</div>'
        body += ('<div class="fine" style="margin:0 0 12px">「用户消息」为用户发起的对话；'
                 '后台任务、压缩摘要与系统提醒由客户端自动写入，同样计入轮次。</div>')
        shown_turns = all_turns if kind == "all" else [
            t for t in all_turns if (t.get("kind") or "other") == kind]
        total = len(shown_turns)
        p = clamp_p(q, total, PAGE_TURNS)
        lo = p * PAGE_TURNS
        title = ("全部 %s 轮" % nfmt(total) if kind == "all" else
                 "「%s」%s 轮" % (TURN_KIND[kind][0], nfmt(total)))
        body += '<h2>%s <small>每页 %d 轮%s</small></h2>' % (
            title, PAGE_TURNS, " · 已筛选" if kind != "all" else "")
        for t in shown_turns[lo:lo + PAGE_TURNS]:
            body += turn_row(d, t, sid)
        body += pager("/s/%s" % sid, q, p, PAGE_TURNS, total, "轮")
        if d["cold"]:
            body += '<h3>缓存冷启动断点 <small>上一次 &gt;80% 命中、这一次 &lt;50%</small></h3>'
            for i in d["cold"][:10]:
                c = d["calls"][i]
                body += ('<a class="row bad" href="/s/%s/c/%d" style="--cols:56px 1fr 100px 92px 82px">'
                         '<span class="idx">#%d</span><span class="grow">轮 %d · 命中率从 &gt;80%% 掉到 %.1f%%</span>'
                          '<span class="num">输入 %s</span><span class="num">未命中 %s</span>'
                          '<span class="num credit">%s</span></a>' %
                          (esc(sid), c["seq"], c["seq"], c["turn"], c["hit"] / c["pin"] * 100,
                           nfmt(c["pin"]), nfmt(c["pin"] - c["hit"]),
                           money_label(c.get("credit"), call_cost(c))))
    return page(d["title"][:50], crumbs, body,
                sub="%s · %s · 模型 %s · 解析 %d ms" %
                    (s["ws"], os.path.basename(s["path"]), st["model"], d["parse_ms"]))


def v_turn(q, sid, turn):
    d = STORE.get(sid)
    idxs = d["by_turn"].get(turn, [])
    if turn and not idxs:
        raise KeyError("no such turn")
    label = "轮 %d" % turn if turn else "开场（首条用户消息之前）"
    tb = turn_brief(d, d["turns"][turn - 1]) if turn and turn <= len(d["turns"]) else None
    crumbs = [("索引", "/"), (d["title"][:24], "/s/%s" % sid), (label, "")]
    body = ""
    if tb:
        body += kpi([("调用次数", nfmt(tb["calls"])), ("输入 token", nfmt(tb["pin"])),
                     ("命中率", "%.1f%%" % (tb["rate"] * 100)), ("输出 token", nfmt(tb["pout"])),
                     ("系统注入", nfmt(tb["inj"]) + " 字")] +
                    ([("积分", "%.2f" % tb["credit"])] if tb["credit"] > 0 else []))
        kind = tb["kind"]
        heads = {"user": "用户消息：",
                 "task": "后台任务通知：",
                 "compact": "上下文压缩摘要：",
                 "injected": "系统提示：",
                 "other": "内部消息："}
        body += ('<div class="note">%s<b>%s</b> %s</div>' %
                 (turn_chip(kind), heads.get(kind, heads["other"]), esc(tb["disp"])))
        if kind != "user":
            body += ('<div class="fine" style="margin:-8px 0 16px">WorkBuddy 会把后台任务通知、'
                     '压缩摘要与系统提醒也以 user 消息写入会话记录，所以它们各占一轮；'
                     '带「用户消息」标签的才是你输入的内容。</div>')
        if tb["cold"]:
            body += '<div class="warn">这一轮首次调用命中率 &lt;50%，是缓存冷启动：整段历史按全价重算。</div>'
    # 一轮可能含几百次调用：不分页会把单页撑过 96 KB 硬闸（长会话实测 89 KB）。
    p = clamp_p(q, len(idxs), PAGE_CALLS)
    lo = p * PAGE_CALLS
    body += '<h2>这一轮的 %s 次调用 <small>每页 %d 条</small></h2>' % (
        nfmt(len(idxs)), PAGE_CALLS)
    for i in idxs[lo:lo + PAGE_CALLS]:
        body += call_row(d, d["calls"][i], sid, show_turn=False)
    body += pager("/s/%s/t/%d" % (sid, turn), q, p, PAGE_CALLS, len(idxs), "次调用")
    return page(label + " · " + d["title"][:28], crumbs, body,
                sub="点击调用查看当次完整上下文")


def v_call(q, sid, seq):
    d = STORE.get(sid)
    if seq < 1 or seq > len(d["calls"]):
        raise KeyError("no such call")
    i = seq - 1
    c = d["calls"][i]
    o = call_outline(d, i)
    state = qstr(q, "state", "all")
    if state not in ("all", "hit", "miss", "part"):
        state = "all"
    p = qint(q, "p")
    crumbs = [("索引", "/"), (d["title"][:20], "/s/%s" % sid),
              ("轮 %d" % c["turn"] if c["turn"] else "开场", "/s/%s/t/%d" % (sid, c["turn"])),
              ("调用 #%d" % seq, "")]
    r = (c["hit"] / c["pin"]) if c["pin"] else None
    body = kpi([("接口输入 token", nfmt(c["pin"])), ("缓存命中 token", nfmt(c["hit"])),
                ("未命中 token", nfmt(c["pin"] - c["hit"])),
                ("命中率", "%.1f%%" % (r * 100) if r is not None else "—"),
                ("输出 token", nfmt(c["pout"])),
                ("可见上下文", "%s 块 / %s 字" % (nfmt(o["n"]), kh(o["chars"]))),
                ("缓存边界", "#%s" % (o["boundary"] + 1) if o["boundary"] is not None else "—")] +
                ([("积分", "%.2f" % c["credit"])] if (c.get("credit") or 0) > 0 else []))
    if o["compacted"]:
        body += ('<div class="warn">这次调用之前发生过<b>上下文压缩</b>：'
                 '前 %s 个块已被摘要替换，不再计入本次可见上下文，'
                 '但仍可点开查全文（历史原文没有删除）。'
                 '<a href="/s/%s/compact">看本会话的压缩事件</a></div>' %
                 (nfmt(o["lo"]), esc(sid)))
    body += ('<div class="note">工具 <b>%s</b> · 模型 %s · %s<br>'
             '下面列出这次请求<b>实际带上的全部 %s 个块</b>，每行徽章标注命中 / 未命中 / 跨边界，'
             '颜色只作辅助。<b>连续命中块默认折叠成一行「#a–#b 块缓存命中」，'
             '点一下再逐块展开</b>；点击任意行可查看对应块的完整内容。</div>' %
             (esc(c["tool"] or "最终回答"), esc(c["model"]),
              fmt_ts(c["ts"]),
              nfmt(o["n"])))

    filt = []
    for k, lab in (("all", "全部"), ("miss", "只看未命中"), ("hit", "只看命中"), ("part", "跨边界")):
        filt.append('<a class="btn %s" href="/s/%s/c/%d?state=%s">%s</a>' %
                    ("on" if state == k else "", esc(sid), seq, k, lab))
    body += '<div class="tabs">' + "".join(filt) + '</div>'

    if state == "all":
        chosen = list(range(o["lo"], o["hi"]))
    else:
        chosen = [j for j in range(o["lo"], o["hi"]) if call_state(d, i, j) == state]
    p = clamp_p(q, len(chosen), PAGE_BLOCKS)
    lo = p * PAGE_BLOCKS
    page_idx = chosen[lo:lo + PAGE_BLOCKS]
    body += '<h2>上下文块 <small>共 %s 个，当前筛选 %s 个 · 每页 %d</small></h2>' % (
        nfmt(o["n"]), nfmt(len(chosen)), PAGE_BLOCKS)
    # 连续的缓存命中块默认折成一行「#a–#b 块缓存命中」，点开逐块查看；
    # 用户主动选「只看命中」时全部展开，不再折叠。
    fold = state == "all"
    span_lo, span_hi = cache_hit_span(d, i) if fold else (0, None)
    plain, folded = [], []
    for j in page_idx:
        st = call_state(d, i, j)
        row = block_row_html(d, i, sid, seq, j, st)
        if span_hi is not None and span_lo <= j <= span_hi:
            folded.append((j, row))
        else:
            plain.append(row)
    if folded:
        body += hit_fold_html(folded[0][0], folded[-1][0], [r for _, r in folded])
    body += "".join(plain)
    body += pager("/s/%s/c/%d" % (sid, seq), q, p, PAGE_BLOCKS, len(chosen), "块")

    if c["out"]:
        body += '<h2>本次输出 <small>不占输入上下文；每段全文可分片查看</small></h2>'
        for k, seg in enumerate(c["out"]):
            body += ('<a class="row" href="/s/%s/o/%d?seg=%d" style="--cols:70px 1fr 100px 70px">'
                     '<span class="chip t">%s</span><span class="grow">%s</span>'
                     '<span class="num">%s 字</span><span class="num" style="color:var(--link-h)">全文 →</span></a>' %
                     (esc(sid), seq, k, esc(seg["kind"]), esc(seg["label"]),
                      nfmt(len(seg["text"]))))
    nav = ('<div class="tabs">'
           '<a class="btn %s" href="/s/%s/c/%d">← 上一次调用</a>' %
           ("off" if seq <= 1 else "", esc(sid), seq - 1) +
           '<a class="btn %s" href="/s/%s/c/%d">下一次调用 →</a>' %
           ("off" if seq >= len(d["calls"]) else "", esc(sid), seq + 1) +
           '<a class="btn" href="/api/s/%s/calls/%d">这次调用的 JSON</a></div>' % (esc(sid), seq))
    return page("调用 #%d" % seq, crumbs, body + nav,
                sub="%s · %s" % (d["title"][:30], c["tool"] or "最终回答"))


def v_block(q, sid, idx):
    d = STORE.get(sid)
    if idx < 0 or idx >= len(d["ctx"]):
        raise KeyError("no such block")
    b = d["ctx"][idx]
    ref = qint(q, "ref")
    part = qint(q, "part")
    raw = qstr(q, "raw") == "1"
    term = qstr(q, "q").strip()
    text = b["t"]
    total_parts = max(1, (len(text) + PART_CHARS - 1) // PART_CHARS)
    part = min(part, total_parts - 1)
    chunk = text[part * PART_CHARS:(part + 1) * PART_CHARS]
    if raw:
        return 200, "text/plain; charset=utf-8", chunk.encode("utf-8")

    qenc = urlencode({"q": term}) if term else ""

    def blk_url(p, keep_term=True):
        u = "/s/%s/b/%d?part=%d&ref=%d" % (sid, idx, p, ref)
        if keep_term and qenc:
            u += "&" + qenc
        return esc(u)

    hit_pos, hit_parts = block_hits(text, term)
    users = block_users(d, idx)
    crumbs = [("索引", "/"), (d["title"][:20], "/s/%s" % sid),
              ("调用 #%d" % ref if ref else "上下文块", "/s/%s/c/%d" % (sid, ref) if ref else ""),
              ("块 #%d 全文" % idx, "")]
    # 估算 token 在解析期已存进块（gen_trace.est_tokens）；旧索引没有该字段时
    # 用当前全文现算一次兜底。≈ 表示非官方 tokenizer，口径见 README 已知限制。
    est = b.get("e") or G.est_tokens(text)
    body = kpi([("写入时间", fmt_ts(b.get("ts"), "%m-%d %H:%M", "时间未知")),
                ("原文长度", nfmt(b["n"]) + " 字"),
                ("估算 token", "≈ " + nfmt(est)),
                ("类型", TYPES.get(b["k"], b["k"])),
                ("分片", "%d / %d" % (part + 1, total_parts)),
                ("本片字数", nfmt(len(chunk))),
                ("被带上", "%s 次调用" % nfmt(len(users)))])
    if b["c"]:
        body += '<div class="note"><b>产生这个结果的原始指令</b><span class="cmd">$ %s</span></div>' % esc(b["c"])
    body += ('<div class="tabs"><a class="btn" href="%s">本片纯文本</a>' %
             esc("/s/%s/b/%d?raw=1&part=%d" % (sid, idx, part)) +
             '<a class="btn" href="%s">这一片的 JSON</a>' %
             esc("/api/s/%s/blocks/%d?offset=%d&limit=%d" %
                 (sid, idx, part * PART_CHARS, PART_CHARS)) +
             '<a class="btn %s" href="%s">← 上一片</a>' %
             ("off" if part == 0 else "", blk_url(part - 1)) +
             '<a class="btn %s" href="%s">下一片 →</a>' %
             ("off" if part >= total_parts - 1 else "", blk_url(part + 1)) + '</div>')

    if term:
        body += ('<div class="warn">关键词 <b>%s</b>：本块共 <b>%s</b> 处命中，'
                 '分布在 %d 个分片。点片号直接跳过去，命中处已高亮。</div>' %
                 (esc(term), nfmt(len(hit_pos)), len(hit_parts)))
        if hit_parts:
            links = "".join('<a class="btn %s" href="%s">片 %d</a>' %
                            ("on" if p == part else "", blk_url(p), p + 1)
                            for p in hit_parts[:FIND_MAX_PARTS])
            nxt = next((p for p in hit_parts if p > part), None)
            if nxt is not None:
                links += '<a class="btn" href="%s">下一处命中 →</a>' % blk_url(nxt)
            body += '<div class="tabs">%s</div>' % links
    html_chunk, hl_n = hl_text(chunk, term)
    body += '<pre class="text">%s</pre>' % html_chunk
    if term and hl_n >= HL_MAX:
        body += ('<div class="warn">本片命中超过 %d 处，只高亮前 %d 处；'
                 '用上面的分片导航或 API 继续看。</div>' % (HL_MAX, HL_MAX))
    if total_parts > 1:
        body += ('<div class="fine">这是第 %d/%d 片（每片 %s 字）。全文共 %s 字，'
                 '一片都不缺，用「下一片」翻完，或用 API 一次取全文。</div>' %
                 (part + 1, total_parts, nfmt(PART_CHARS), nfmt(len(text))))

    body += '<h3>哪些调用带上了这个块 <small>共 %s 次，列最近 12 次</small></h3>' % nfmt(len(users))
    for k in list(users)[-12:][::-1]:
        c = d["calls"][k]
        body += ('<a class="row" href="/s/%s/c/%d" style="--cols:64px 1fr 100px 80px">'
                 '<span class="idx">#%d</span><span class="grow">轮 %d · %s</span>'
                  '<span class="num">输入 %s</span><span class="num credit">%s</span></a>' %
                  (esc(sid), c["seq"], c["seq"], c["turn"], esc(c["tool"] or "最终回答"),
                   nfmt(c["pin"]), money_label(c.get("credit"), call_cost(c))))
    ref_qs = ("?ref=%d" % ref) if ref else ""
    nav = ('<div class="tabs"><a class="btn %s" href="/s/%s/b/%d%s">← 上一块</a>' %
           ("off" if idx == 0 else "", esc(sid), idx - 1, ref_qs) +
           '<a class="btn %s" href="/s/%s/b/%d%s">下一块 →</a>' %
           ("off" if idx >= len(d["ctx"]) - 1 else "", esc(sid), idx + 1, ref_qs) + '</div>')
    return page("块 #%d · %s" % (idx, b["l"]), crumbs, body + nav,
                sub="原文明细 · 共 %s 字" % nfmt(b["n"]))


def v_output(q, sid, seq):
    d = STORE.get(sid)
    if seq < 1 or seq > len(d["calls"]):
        raise KeyError("no such call")
    c = d["calls"][seq - 1]
    seg = qint(q, "seg")
    part = qint(q, "part")
    raw = qstr(q, "raw") == "1"
    term = qstr(q, "q").strip()
    if not c["out"]:
        if raw:
            return 200, "text/plain; charset=utf-8", b""
        body = '<div class="warn">这次调用没有单独记录的输出（并行工具调用常这样）。</div>'
        return page("输出 #%d" % seq, [("索引", "/"), ("会话", "/s/%s" % sid), ("输出", "")], body)
    seg = min(seg, len(c["out"]) - 1)
    o = c["out"][seg]
    text = o["text"]
    parts = max(1, (len(text) + PART_CHARS - 1) // PART_CHARS)
    part = min(part, parts - 1)
    chunk = text[part * PART_CHARS:(part + 1) * PART_CHARS]
    if raw:
        return 200, "text/plain; charset=utf-8", chunk.encode("utf-8")
    qenc = urlencode({"q": term}) if term else ""

    def out_url(p_idx, seg_idx=None, keep_term=True):
        s_i = seg if seg_idx is None else seg_idx
        u = "/s/%s/o/%d?seg=%d&part=%d" % (sid, seq, s_i, p_idx)
        if keep_term and qenc:
            u += "&" + qenc
        return esc(u)

    hit_pos, hit_parts = block_hits(text, term)
    crumbs = [("索引", "/"), (d["title"][:20], "/s/%s" % sid),
              ("调用 #%d" % seq, "/s/%s/c/%d" % (sid, seq)), ("输出全文", "")]
    body = ('<div class="tabs">' + "".join(
        '<a class="btn %s" href="%s">%s %s 字</a>' %
        ("on" if k == seg else "", out_url(0, seg_idx=k), esc(x["label"]), nfmt(len(x["text"])))
        for k, x in enumerate(c["out"])) +
        '<a class="btn" href="%s">本片纯文本</a></div>' %
        esc("/s/%s/o/%d?raw=1&seg=%d&part=%d" % (sid, seq, seg, part)))
    if term:
        body += ('<div class="warn">关键词 <b>%s</b>：本段输出共 <b>%s</b> 处命中，'
                 '分布在 %d 个分片。点片号直接跳过去，命中处已高亮。</div>' %
                 (esc(term), nfmt(len(hit_pos)), len(hit_parts)))
        if hit_parts:
            links = "".join('<a class="btn %s" href="%s">片 %d</a>' %
                            ("on" if p == part else "", out_url(p), p + 1)
                            for p in hit_parts[:FIND_MAX_PARTS])
            nxt = next((p for p in hit_parts if p > part), None)
            if nxt is not None:
                links += '<a class="btn" href="%s">下一处命中 →</a>' % out_url(nxt)
            body += '<div class="tabs">%s</div>' % links
    body += ('<div class="fine">第 %d/%d 片 · 每片 %s 字 · 全文 %s 字</div>' %
             (part + 1, parts, nfmt(PART_CHARS), nfmt(len(text))))
    html_chunk, hl_n = hl_text(chunk, term)
    body += '<pre class="text">%s</pre>' % html_chunk
    if term and hl_n >= HL_MAX:
        body += ('<div class="warn">本片命中超过 %d 处，只高亮前 %d 处；'
                 '用上面的分片导航或 API 继续看。</div>' % (HL_MAX, HL_MAX))
    body += ('<div class="tabs"><a class="btn %s" href="%s">← 上一片</a>' %
             ("off" if part == 0 else "", out_url(part - 1)) +
             '<a class="btn %s" href="%s">下一片 →</a>' %
             ("off" if part >= parts - 1 else "", out_url(part + 1)) + '</div>')
    return page("调用 #%d 的输出" % seq, crumbs, body,
                sub="%s · 不占输入上下文" % o["label"])


def _date_pick_widget(q, field, label, cur, date_href_fn, cal_href_fn,
                      group_name="cal-pick"):
    """自绘日历弹层：零脚本，与 /rank 共用一套样式与翻月状态。"""
    today = datetime.date.today()
    cal_raw = qstr(q, "cal", "")
    cal_field = qstr(q, "calfield", "")
    if cal_field not in ("from", "to"):
        cal_field = ""
    try:
        cy, cm = (int(x) for x in cal_raw.split("-")[:2])
        datetime.date(cy, cm, 1)
    except (ValueError, TypeError):
        if cur:
            try:
                cy, cm = (int(x) for x in cur.split("-")[:2])
                datetime.date(cy, cm, 1)
            except (ValueError, TypeError):
                cy, cm = today.year, today.month
        else:
            cy, cm = today.year, today.month
    first_wd = datetime.date(cy, cm, 1).weekday()
    days_in = (datetime.date(cy + (cm == 12), cm % 12 + 1, 1)
               - datetime.timedelta(days=1)).day
    prev_last = (datetime.date(cy, cm, 1) - datetime.timedelta(days=1)).day
    prev_ym = "%04d-%02d" % (cy - (cm == 1), 12 if cm == 1 else cm - 1)
    next_ym = "%04d-%02d" % (cy + (cm == 12), 1 if cm == 12 else cm + 1)
    prev_y = "%04d-%02d" % (cy - 1, cm)
    next_y = "%04d-%02d" % (cy + 1, cm)
    cells = ['<span class="cald out">%d</span>' % (prev_last - first_wd + 1 + i)
             for i in range(first_wd)]
    for day in range(1, days_in + 1):
        ds = "%04d-%02d-%02d" % (cy, cm, day)
        cls = "cald"
        if ds == cur:
            cls += " on"
        if ds == today.isoformat():
            cls += " today"
        cells.append('<a class="%s" href="%s">%d</a>' %
                     (cls, date_href_fn(field, ds), day))
    tail = (7 - len(cells) % 7) % 7
    cells.extend('<span class="cald out">%d</span>' % i
                 for i in range(1, tail + 1))
    week = "".join('<span class="calw">%s</span>' % w for w in "一二三四五六日")
    opened = " open" if (cal_field == field and cal_raw) else ""
    dcls = "datepick on" if cur else "datepick"
    return ('<details name="%s" class="%s"%s><summary>%s</summary>'
            '<div class="calpop">'
            '<div class="calhd"><a href="%s" aria-label="上一年">«</a>'
            '<a href="%s" aria-label="上个月">‹</a>'
            '<b>%d 年 %d 月</b><a href="%s" aria-label="下个月">›</a>'
            '<a href="%s" aria-label="下一年">»</a></div>'
            '<div class="calgrid">%s%s</div>'
            '<div class="calft"><a href="%s">今天</a><a href="%s">清除</a></div>'
            '</div></details>' %
            (esc(group_name), dcls, opened, esc(cur or label),
             cal_href_fn(prev_y, field), cal_href_fn(prev_ym, field),
             cy, cm,
             cal_href_fn(next_ym, field), cal_href_fn(next_y, field),
             week, "".join(cells),
             date_href_fn(field, today.isoformat()), date_href_fn(field, "")))


def _search_time_controls(q, base_path, base_params, dfrom, dto, group_name="search-cal"):
    """渲染时间快捷预设（全部/今天/近7天/近30天）+ 自绘起止日历。"""
    today = datetime.date.today()
    iso_today = today.isoformat()
    iso_7d = (today - datetime.timedelta(days=6)).isoformat()
    iso_30d = (today - datetime.timedelta(days=29)).isoformat()

    def _href(extra):
        d = dict(base_params)
        for k, v in extra.items():
            if v is None or v == "":
                d.pop(k, None)
            else:
                d[k] = v
        return esc(base_path + ("?" + urlencode(d) if d else ""))

    presets = (
        ("全部", "", ""),
        ("今天", iso_today, iso_today),
        ("近 7 天", iso_7d, iso_today),
        ("近 30 天", iso_30d, iso_today),
    )
    qlinks = []
    for lab, pf, pt in presets:
        on = (dfrom == pf and dto == pt)
        qlinks.append('<a class="%s" href="%s">%s</a>' %
                      ("on" if on else "", _href({"from": pf, "to": pt}), lab))

    def _date_href(field, val):
        return _href({field: val})

    def _cal_href(ym, field):
        return _href({"cal": ym, "calfield": field})

    return ('<span class="sfilt-g">'
            '<b class="sb-lab" title="按会话最近修改时间（mtime）筛选">时间</b>'
            '<span class="tquick">%s</span>%s<span class="sb-sep">至</span>%s</span>' %
            ("".join(qlinks),
             _date_pick_widget(q, "from", "起始日期", dfrom, _date_href, _cal_href, group_name),
             _date_pick_widget(q, "to", "结束日期", dto, _date_href, _cal_href, group_name)))


def v_search(q, sid=None):
    # 搜索框选「按块匹配」时服务端直接转交 v_find：form action 固定也能分流，零 JS。
    if qstr(q, "mode", "text") == "blocks":
        return v_find(q, sid)
    term = qstr(q, "q")
    scope = qstr(q, "scope", "all")
    if scope not in ("all", "blocks", "outputs", "turns"):
        scope = "all"
    src = "" if sid else qstr(q, "src")
    limit, per, dfrom, dto = _parse_search_opts(q, sid=sid)
    d = STORE.get(sid) if sid else None
    t0 = time.time()
    st = {}
    with SEARCH_LOCK:
        hits, warn = search(term, sid=sid, scope=scope, limit=limit, src=src,
                            stats=st, per_session=per, dfrom=dfrom, dto=dto)
    ms = int((time.time() - t0) * 1000)
    action = "/s/%s/search" % sid if sid else "/search"
    crumbs = [("索引", "/")] + ([(d["title"][:24], "/s/%s" % sid)] if d else []) + [("搜索", "")]

    # 当前查询公共参数（供下拉菜单、日历、自定义表单、分页共享，跳过 p/cal）
    base_params = {}
    if term:
        base_params["q"] = term
    if scope != "all":
        base_params["scope"] = scope
    if src:
        base_params["src"] = src
    if limit != SEARCH_MAX:
        base_params["limit"] = str(limit)
    if not sid and per != SEARCH_PER_SESSION:
        base_params["per"] = str(per)
    if dfrom:
        base_params["from"] = dfrom
    if dto:
        base_params["to"] = dto

    def _link_with(**chg):
        p2 = dict(base_params)
        for k, v in chg.items():
            if v is None or v == "":
                p2.pop(k, None)
            else:
                p2[k] = str(v)
        return esc(action + ("?" + urlencode(p2) if p2 else ""))

    def _hidden_inputs(skip=()):
        return "".join('<input type="hidden" name="%s" value="%s">' %
                       (esc(k), esc_attr(v))
                       for k, v in base_params.items() if k not in skip)

    form_hidden = _hidden_inputs(skip=("q", "scope"))
    body = search_box(action, term, "text", scope, "全文关键词 · 可切换「按块匹配」",
                      extra=form_hidden)

    # 匹配总数上限（limit）与单会话匹配上限（SEARCH_PER_SESSION / per）+ 会话时间范围筛选栏
    lim_items = []
    for lv in SEARCH_LIMIT_PRESETS:
        lab = "%d 条%s" % (lv, "（默认）" if lv == SEARCH_MAX else "")
        lim_items.append('<a class="%s" href="%s">%s</a>' %
                         ("on" if limit == lv else "",
                          _link_with(limit="" if lv == SEARCH_MAX else lv), lab))
    lim_custom = ('<form class="pick-custom" method="get" action="%s">%s'
                  '<input type="number" name="limit" min="1" max="%d" value="%d" '
                  'inputmode="numeric" aria-label="自定义匹配总数">'
                  '<button type="submit">应用</button></form>' %
                  (esc(action), _hidden_inputs(skip=("limit",)), API_MAX_LIMIT, limit))
    lim_pick = ('<details class="pick%s"><summary>总数 %d 条</summary>'
                '<div class="pickmenu">%s%s</div></details>' %
                (" on" if limit != SEARCH_MAX else "", limit,
                 "".join(lim_items), lim_custom))

    filt_parts = ['<span class="sfilt-g"><b class="sb-lab">配额</b>' + lim_pick]
    if not sid:
        per_items = []
        for pv in SEARCH_PER_PRESETS:
            lab = ("不限（0）" if pv == 0 else
                   "%d 条 / 会话%s" % (pv, "（默认）" if pv == SEARCH_PER_SESSION else ""))
            per_items.append('<a class="%s" href="%s">%s</a>' %
                             ("on" if per == pv else "",
                              _link_with(per="" if pv == SEARCH_PER_SESSION else pv), lab))
        per_custom = ('<form class="pick-custom" method="get" action="%s">%s'
                      '<input type="number" name="per" min="0" max="%d" value="%d" '
                      'inputmode="numeric" aria-label="自定义单会话上限（0 为不限）">'
                      '<button type="submit">应用</button></form>' %
                      (esc(action), _hidden_inputs(skip=("per",)), API_MAX_LIMIT, per))
        per_label = "单会话 不限" if per == 0 else "单会话 %d 条" % per
        per_pick = ('<details class="pick%s"><summary>%s</summary>'
                    '<div class="pickmenu">%s%s</div></details>' %
                    (" on" if per != SEARCH_PER_SESSION else "", per_label,
                     "".join(per_items), per_custom))
        filt_parts[0] += per_pick + '</span>'
        filt_parts.append('<span class="sfilt-sep" aria-hidden="true"></span>')
        filt_parts.append(_search_time_controls(q, action, base_params, dfrom, dto,
                                                group_name="search-cal"))
    else:
        filt_parts[0] += '</span>'

    has_custom = (limit != SEARCH_MAX or (not sid and per != SEARCH_PER_SESSION)
                  or bool(dfrom) or bool(dto))
    if has_custom:
        reset_p = {}
        if term:
            reset_p["q"] = term
        if scope != "all":
            reset_p["scope"] = scope
        if src:
            reset_p["src"] = src
        filt_parts.append('<a class="sfilt-reset" href="%s">重置筛选</a>' %
                          esc(action + ("?" + urlencode(reset_p) if reset_p else "")))
    body += '<div class="sfilt">%s</div>' % "".join(filt_parts)
    body += ('<div class="fine" style="margin:-6px 0 14px">切到「按块匹配」会按块聚合，'
             '给出块内命中总数并直跳命中分片；跨会话检索按最近修改时间（mtime）降序扫描。</div>')
    if warn:
        body += '<div class="warn">%s</div>' % esc(warn)
    if term:
        ss_idx = STORE.sessions(light_ok=True)
        mtime_map = {s["id"]: s.get("mtime") or 0 for s in ss_idx}
        if sid:
            scan_label = "这个会话"
            quota_note = "上限 %d" % limit
        else:
            total_in = st.get("total")
            if total_in is None:
                total_in = len(_pick_src(src)) if src else len(ss_idx)
            scope_txt = "范围内 %d" % total_in if (dfrom or dto) else "共 %d" % total_in
            scan_label = "已扫 %d / %s 个会话" % (st.get("scanned", 0), scope_txt)
            quota_note = "上限 %d · 单会话 %s" % (limit, "不限" if per == 0 else str(per))
        body += '<h2>命中 %d 条 <small>扫描 %s · %s · %d ms</small></h2>' % (
            len(hits), scan_label, quota_note, ms)
        rx = re.compile(re.escape(term), re.I)
        p = clamp_p(q, len(hits), SEARCH_PAGE)
        shown = hits[p * SEARCH_PAGE:(p + 1) * SEARCH_PAGE]
        for h in shown:
            kind = h["kind"]
            chip = (type_chip(h.get("btype") or "") if kind == "block"
                    else type_chip("tool_result" if kind == "output" else "user"))
            raw = h["snippet"]
            parts, pos = [], 0
            for m in rx.finditer(raw):
                parts.append(esc(raw[pos:m.start()]))
                parts.append("<mark>%s</mark>" % esc(m.group(0)))
                pos = m.end()
            parts.append(esc(raw[pos:]))
            sn = "".join(parts)
            mt = fmt_ts(mtime_map.get(h["sid"]), "%m-%d %H:%M", "")
            mt_txt = (" · " + mt) if mt else ""
            body += ('<a class="row srow" href="%s">'
                     '%s <b style="font-weight:500">%s</b> '
                     '<span class="fine">%s 字 · 命中位置 %s · %s%s</span>'
                     '<div class="snip">…%s…</div></a>' %
                     (esc(h["href"]), chip, esc(h["label"]),
                      nfmt(h["chars"]), nfmt(h["pos"]), esc(h["ws"]), esc(mt_txt), sn))
        pager_q = {k: v for k, v in q.items() if k not in ("cal", "calfield")}
        body += pager(action, pager_q, p, SEARCH_PAGE, len(hits), "条命中")
    else:
        body += '<div class="note">输入关键词检索；可调节匹配总数、单会话上限与时间范围，点击结果项查看原文明细。</div>'
    plat_keep = [(k, v) for k, v in base_params.items() if k != "src"]
    if scope != "all" and ("scope", scope) not in plat_keep:
        plat_keep.append(("scope", scope))
    return page("全文搜索", crumbs, body,
                sub="全库原文实时逐行检索 · 按会话 mtime 降序",
                topbar="" if sid else plat_switch(
                    STORE.sessions(light_ok=True), src, "/search",
                    keep=plat_keep))


def v_find(q, sid=None):
    """按块聚合的精确检索：列出所有命中块，并直接跳到命中所在分片。"""
    term = qstr(q, "q")
    p = qint(q, "p")
    src = "" if sid else qstr(q, "src")
    dfrom = "" if sid else _norm_date(qstr(q, "from", ""))
    dto = "" if sid else _norm_date(qstr(q, "to", ""))
    d = STORE.get(sid) if sid else None
    with SEARCH_LOCK:
        rows, warn, nsessions, ms = find_blocks(
            term, sid=sid, refresh=qstr(q, "refresh") == "1", src=src,
            dfrom=dfrom, dto=dto)
    total = len(rows)
    p = clamp_p(q, total, FIND_MAX_BLOCKS)
    lo = p * FIND_MAX_BLOCKS
    shown = rows[lo:lo + FIND_MAX_BLOCKS]
    action = "/s/%s/search" % sid if sid else "/search"
    base = "/s/%s/find" % sid if sid else "/find"
    crumbs = [("索引", "/")] + ([(d["title"][:24], "/s/%s" % sid)] if d else []) + [("块检索", "")]
    base_params = {}
    if term:
        base_params["q"] = term
    if src:
        base_params["src"] = src
    if dfrom:
        base_params["from"] = dfrom
    if dto:
        base_params["to"] = dto
    hidden = "".join('<input type="hidden" name="%s" value="%s">' %
                     (esc(k), esc_attr(v)) for k, v in base_params.items() if k != "q")
    body = search_box(action, term, "blocks", placeholder="关键词：列出所有命中的上下文块",
                      extra=hidden)
    if not sid:
        f_parts = [_search_time_controls(q, base, base_params, dfrom, dto,
                                         group_name="find-cal")]
        if dfrom or dto:
            rst = {k: v for k, v in base_params.items() if k not in ("from", "to")}
            f_parts.append('<a class="sfilt-reset" href="%s">重置时间</a>' %
                           esc(base + ("?" + urlencode(rst) if rst else "")))
        body += '<div class="sfilt">%s</div>' % "".join(f_parts)
    search_link_p = {k: v for k, v in base_params.items()}
    search_href = ("/s/%s/search" % sid if sid else "/search") + (
        "?" + urlencode(search_link_p) if search_link_p else "")
    body += ('<div class="note">按<b>块</b>聚合：一个块只列一行，给出块内命中总数与它们落在'
             '哪些 %s 字分片。点片号直接跳到该片并高亮，超长块不用手翻几十页。'
             '与<a href="%s">全文搜索</a>共用同一数据源。</div>' %
             (nfmt(PART_CHARS), esc(search_href)))
    ref_qs = dict(base_params)
    ref_qs["refresh"] = "1"
    body += ('<div class="fine">结果按关键词缓存 %d 秒，翻页与回看不重扫；源文件有新增会话时'
             '点<a href="%s">强制重检</a>。首次检索需解析未缓存的会话文件，后续直接命中内存缓存。</div>' %
             (FIND_CACHE_TTL, esc(base + "?" + urlencode(ref_qs))))
    if warn:
        body += '<div class="warn">%s</div>' % esc(warn)
    if term:
        body += '<h2>命中 %s 个块 <small>共 %s 处 · 扫描 %d 个会话 · %d ms</small></h2>' % (
            nfmt(total), nfmt(sum(r["count"] for r in rows)), nsessions, ms)
        max_chips = 8
        for r in shown:
            furl = "/s/%s/b/%d?" % (r["sid"], r["idx"])
            chips = "".join(
                '<a class="btn" href="%s">片 %d</a>' %
                (esc(furl + urlencode({"part": pt, "q": term})), pt + 1)
                for pt in r["parts"][:max_chips])
            if r["parts_total"] > max_chips:
                chips += '<a class="btn" href="%s">全部 %d 片 →</a>' % (
                    esc(r["href"]), r["parts_total"])
            sn, _ = hl_text(r["snippet"], term, max_hits=20)
            body += ('<div class="row srow">'
                     '%s '
                     '<a href="%s"><b style="font-weight:500">块 #%d · %s</b></a> '
                     '<span class="fine">%s 字 · 命中 %s 处 · 首处 %s · %s</span>'
                     '<div class="tabs" style="margin-top:6px">%s</div>'
                     '<div class="snip">…%s…</div></div>' %
                     (type_chip(r["btype"]), esc(r["href"]),
                      r["idx"], esc(r["label"]), nfmt(r["chars"]), nfmt(r["count"]),
                      nfmt(r["pos"]), esc(r["ws"]), chips, sn))
        pager_q = {k: v for k, v in q.items()
                   if k not in ("cal", "calfield", "mode", "limit", "per", "scope", "refresh")}
        body += pager(base, pager_q, p, FIND_MAX_BLOCKS, total, "个块")
    else:
        body += '<div class="note">输入至少 2 个字开始检索。</div>'
    plat_keep = [(k, v) for k, v in base_params.items() if k != "src"]
    return page("块检索", crumbs, body, sub="按块聚合 · 命中分片快速跳转",
                topbar="" if sid else plat_switch(STORE.sessions(light_ok=True), src, "/find", keep=plat_keep))


def v_tools(q, sid=None):
    """工具与命令聚合：按工具看 token / 积分，按 shell 程序看执行频次。"""
    raw_q = qstr(q, "q")
    term = raw_q.strip().lower()
    tool = qstr(q, "tool").strip()
    view = qstr(q, "view", "tools")
    if view not in ("tools", "progs"):
        view = "tools"
    p = qint(q, "p")
    src = "" if sid else qstr(q, "src")
    st = tool_stats_cached(sid=sid, refresh=qstr(q, "refresh") == "1", src=src)
    base = "/s/%s/tools" % sid if sid else "/tools"
    base_q = {"src": src} if src else {}
    d = STORE.get(sid) if sid else None
    tools_home = base + ("?" + urlencode(base_q) if base_q else "")
    crumbs = ([("索引", "/")]
              + ([(d["title"][:24], "/s/%s" % sid)] if d else [])
              + ([("工具与命令", tools_home), (tool, "")] if tool else [("工具与命令", "")]))
    hidden = (('<input type="hidden" name="src" value="%s">' % esc_attr(src)) if src else "")
    if view != "tools" and not tool:
        hidden += '<input type="hidden" name="view" value="%s">' % esc_attr(view)
    body = ('<form class="searchbox" method="get" action="%s">'
            '%s'
            '<input type="text" name="q" value="%s" placeholder="筛选工具名 / 程序名">'
            '<button type="submit">筛选</button></form>' % (base, hidden, esc(raw_q)))
    body += kpi([("工具种类", nfmt(len(st["tools"]))),
                 ("总调用", nfmt(st["total_calls"])),
                 ("Shell 执行", nfmt(st["shell_runs"])),
                 ("程序种类", nfmt(len(st["progs"])))] +
                ([("累计积分", "%.2f" % st["total_credit"])] if st["total_credit"] > 0 else []) +
                [("范围", "%d 个会话" % st["sessions"])])
    has_cr = st["total_credit"] > 0
    body += ('<div class="note">工具统计来自每次调用的 usage%s；程序名只从 '
             '<b>Bash / Shell 类工具</b>的命令摘要里 best-effort 提取：跳过 '
             '<code>cd / export / 控制流</code> 前缀段与装饰性 <code>echo</code>，'
             '取第一个实际程序。URL、搜索词、生图描述等不参与；'
             '纯控制流命令归入「(shell 控制流)」。点工具名可下钻到它的全部调用。</div>'
             % (" 与积分" if has_cr else "，金额按公开刊例价估算（非账单）"))
    if tool:
        req_p = qint(q, "p", 0, 0)
        rows, total = tool_calls(sid, tool, req_p * PAGE_CALLS, PAGE_CALLS,
                                 src=src, by_cost=not has_cr)
        p = clamp_p(q, total, PAGE_CALLS)
        if p != req_p and total > 0:
            rows, total = tool_calls(sid, tool, p * PAGE_CALLS, PAGE_CALLS,
                                     src=src, by_cost=not has_cr)
        body += ('<div class="tabs"><a class="btn" href="%s">← 返回工具列表</a></div>' %
                 esc(tools_home))
        body += '<h2>工具 %s 的调用 <small>共 %s 次 · 按%s降序</small></h2>' % (
            esc(tool), nfmt(total), "积分" if has_cr else "估算成本")
        for r in rows:
            money = ("%.2f 分" % r["credit"]) if r["credit"] > 0 else (
                "≈¥%.2f" % (r.get("cost") or 0.0))
            body += ('<a class="row" href="%s" style="--cols:74px 1fr 70px 92px 88px 82px">'
                     '<span class="idx">#%d</span><span class="grow">%s</span>'
                     '<span class="num">轮 %d</span><span class="num">输入 %s</span>'
                     '<span class="num credit">%s</span><span class="num">%s</span></a>' %
                     (esc(r["href"]), r["seq"], esc(r["ws"]), r["turn"], nfmt(r["pin"]),
                      money,
                      fmt_ts(r["ts"], "%m-%d %H:%M", "")))
        body += pager(base, q, p, PAGE_CALLS, total, "次调用")
    else:
        body += '<div class="tabs">' + "".join(
            '<a class="btn %s" href="%s">%s</a>' %
            ("on" if view == v else "",
             esc(base + "?" + urlencode(dict(base_q, view=v, q=raw_q))), lab)
            for v, lab in (("tools", "按工具"), ("progs", "按程序"))) + '</div>'
        if view == "tools":
            rows = [x for x in st["tools"] if term in x["tool"].lower()]
            p = clamp_p(q, len(rows), PAGE_CALLS)
            mx = max((x["calls"] for x in st["tools"]), default=1) or 1
            body += '<h2>工具调用 <small>共 %s 种</small></h2>' % nfmt(len(rows))
            for x in rows[p * PAGE_CALLS:(p + 1) * PAGE_CALLS]:
                body += ('<div class="row" style="--cols:142px 1fr 76px 84px 88px 68px 82px">'
                         '<span class="grow"><a href="%s">%s</a></span>'
                         '<span class="bar"><i class="h" style="width:%.1f%%"></i></span>'
                         '<span class="num">%s 次</span><span class="num">命中 %.1f%%</span>'
                          '<span class="num credit">%s</span>'
                          '<span class="num">%d 会话</span><span class="num">%s</span></div>' %
                          (esc(base + "?" + urlencode(dict(base_q, tool=x["tool"]))), esc(x["tool"]),
                           x["calls"] / mx * 100, nfmt(x["calls"]), x["rate"] * 100,
                           money_label(x["credit"], x.get("cost")),
                           x["session_count"], esc(x["last"])))
        else:
            rows = [x for x in st["progs"] if term in x["prog"].lower()]
            p = clamp_p(q, len(rows), PAGE_CALLS)
            mx = max((x["runs"] for x in st["progs"]), default=1) or 1
            body += '<h2>Shell 程序 <small>共 %s 种</small></h2>' % nfmt(len(rows))
            for x in rows[p * PAGE_CALLS:(p + 1) * PAGE_CALLS]:
                body += ('<div class="row" style="--cols:180px 1fr 88px 110px">'
                         '<span class="grow">%s</span>'
                         '<span class="bar"><i class="h" style="width:%.1f%%"></i></span>'
                         '<span class="num">%s 次</span>'
                         '<span class="num">结果 %s 字</span></div>' %
                         (esc(x["prog"]), x["runs"] / mx * 100,
                          nfmt(x["runs"]), nfmt(x["chars"])))
        body += pager(base, q, p, PAGE_CALLS, len(rows), "种")
    plat_keep = [("view", view)]
    if tool:
        plat_keep.append(("tool", tool))
    if raw_q:
        plat_keep.append(("q", raw_q))
    return page("工具与命令", crumbs, body,
                sub="工具 usage 聚合 · Shell 程序 best-effort 提取",
                topbar="" if sid else plat_switch(STORE.sessions(), src, "/tools", keep=plat_keep))


def v_map(q, sid):
    """上下文块地图：按需页面，块排序只在这一屏发生，不影响其它路由的体积与耗时。"""
    d = STORE.get(sid)
    st = d["stats"]
    kind = qstr(q, "k")
    if kind not in ORDER:
        kind = ""
    limit = qint(q, "n", 24, 4, 48)
    base = "/s/%s/map" % sid
    crumbs = [("索引", "/"), (d["title"][:24], "/s/%s" % sid), ("上下文块地图", "")]
    biggest = max((b["n"] for b in d["ctx"]), default=0)
    tabs = '<div class="tabs"><a class="btn %s" href="%s">全部类型</a>' % (
        "on" if not kind else "", esc(base))
    for k in ORDER:
        tabs += '<a class="btn %s" href="%s">%s</a>' % (
            "on" if kind == k else "", esc(base + "?" + urlencode({"k": k})), esc(TYPES[k]))
    tabs += '</div>'
    body = kpi([("上下文块", nfmt(st["blocks"])),
                ("归档原文", nfmt(st["chars"]) + " 字"),
                ("最大单块", nfmt(biggest) + " 字"),
                ("本页铺砖", "%d 块" % limit)])
    body += tabs
    body += ('<div class="viz"><div class="viz-hd"><b>上下文块地图</b>'
             '<small>面积 ∝ 原文字符数 · 点击查看块详情</small></div>' +
             block_treemap(d, sid, limit, kind or None) + '</div>')
    body += ('<div class="note"><b>口径与边界</b>：面积是块的原文字符数，不是官方 token 归因；'
             '本图按「归档全文」口径统计，<b>不等于某次请求真正带上的上下文</b>。'
             '要看单次调用的可见块与缓存边界，去<a href="/s/%s/trend">上下文趋势</a>点柱，'
             '或直接打开该次调用的块清单。WorkBuddy 会话记录不含逐消息 token 拆分、'
             '工具 schema 体积与上下文替换（surfaceOp）事件，因此无法像 dsh 那样'
             '重建任意历史时刻的上下文快照；这里只做可得数据范围内的近似，缺失项一律不补造。</div>'
             % esc(sid))
    body += ('<div class="tabs"><a class="btn" href="/s/%s">← 会话概览</a>'
             '<a class="btn" href="/s/%s/trend">上下文趋势</a></div>' % (esc(sid), esc(sid)))
    return page("上下文块地图", crumbs, body,
                sub="上下文块构成与分布图 · 字数为原文统计")


def v_trend(q, sid):
    """逐调用上下文演化：纯 CSS 色带柱 + SVG 折线 + 数值表，零 JavaScript。"""
    d = STORE.get(sid)
    g = qstr(q, "g", "call")
    if g not in ("call", "turn"):
        g = "call"
    mode = qstr(q, "mode", "total")
    if mode not in ("total", "delta"):
        mode = "total"
    p = qint(q, "p")
    rows, mx, mxd = trend_rows(d, g)
    p = clamp_p(q, len(rows), PAGE_CALLS)
    shown = rows[p * PAGE_CALLS:(p + 1) * PAGE_CALLS]
    base = "/s/%s/trend" % sid
    crumbs = [("索引", "/"), (d["title"][:24], "/s/%s" % sid), ("上下文趋势", "")]

    def switch(key, val, lab):
        cur = {"g": g, "mode": mode}
        cur[key] = val
        return '<a class="btn %s" href="%s">%s</a>' % (
            "on" if (g if key == "g" else mode) == val else "",
            esc(base + "?" + urlencode(cur)), lab)

    body = ('<div class="tabs">%s%s<span class="fine" style="align-self:center;margin-left:8px">模式</span>%s%s</div>' %
            (switch("g", "call", "按调用"), switch("g", "turn", "按轮"),
             switch("mode", "total", "累计组成"), switch("mode", "delta", "净变化")))
    body += kpi([("采样点", nfmt(len(rows))),
                 ("最大可见字", nfmt(mx)),
                 ("最大单步变化", nfmt(mxd)),
                 ("冷启动断点", nfmt(len(d["cold"])))])
    body += ('<div class="note">每根柱表示一次%s的<b>可见上下文</b>（字数按原文统计）。'
             '累计模式展示各类内容组成，净变化模式显示字数增减；'
             '细折线表示缓存命中率。悬停可看数值，点击柱状图直达对应调用的块清单；'
             '顶部 ● 标记冷启动调用，✂ 标记上下文压缩。</div>' %
             ("模型调用" if g == "call" else "轮（取该轮末次调用）"))
    body += '<div class="legend">' + "".join(
        '<span><b style="background:%s"></b>%s</span>' % (PALETTE[k], esc(TYPES[k]))
        for k in ORDER) + '<span><b style="background:var(--fg);opacity:.45"></b>命中率折线</span></div>'
    # 一根柱 = 一个 <i> + 一条 linear-gradient；网格线交给 .trend 的背景，刻度只输出文字。
    # 纵轴按「本页」重标定：全局峰值常出现在很后面的调用，若用它归一化，
    # 前几页的柱子会被压成底部一条边，看不出构成。KPI 仍保留全局峰值。
    if mode == "total":
        scale = max((r["chars"] for r in shown), default=1) or 1
    else:
        scale = max((abs(r["delta"]["chars"]) for r in shown), default=1) or 1
    ticks = "".join('<span>%s</span>' % kh(scale * f) for f in (1, .75, .5, .25, 0))
    body += '<div class="chart"><div class="chart-y">%s</div><div class="trend">' % ticks
    for r in shown:
        if mode == "total":
            h = r["chars"] / scale * 100
            extra = gradient_segments(r)
            tip = "#%d · %s 字 · 命中 %.1f%%" % (
                r["seq"], nfmt(r["chars"]), r["rate"] * 100)
        else:
            dv = r["delta"]["chars"]
            h = abs(dv) / scale * 100 if dv else 0
            extra = "background:%s" % ("var(--accent)" if dv >= 0 else "var(--neg2)")
            tip = "#%d · Δ %s%s 字" % (
                r["seq"], "+" if dv >= 0 else "-", nfmt(abs(dv)))
        segs = '<i style="height:%.3f%%;%s"></i>' % (max(h, .6), extra)
        mark = ""
        if r.get("compact"):
            mark = '<span class="mk c">✂</span>'
            tip += " · 此处发生上下文压缩"
        elif r["cold"]:
            mark = '<span class="mk">●</span>'
        body += '<a href="%s" title="%s">%s%s</a>' % (esc(r["href"]), esc(tip), segs, mark)
    body += trend_overlay(shown) + '</div></div>'
    # 积分列只在有积分的会话里出现（WorkBuddy）；其他平台不摆一列 0.00。
    show_cr = any((r.get("credit") or 0) > 0 for r in rows)
    body += ('<div class="trow hd"><span>#调用</span><span>轮</span><span>块数</span>'
             '<span class="num">可见字</span><span class="num">Δ 字</span>'
             '<span class="num">命中</span>'
             + ('<span class="num">积分</span><span class="num">Δ 积分</span>' if show_cr else "")
             + '</div>')
    for r in shown:
        dv, dc = r["delta"]["chars"], r["delta"]["credit"]
        row = ('<a class="trow" href="%s" style="text-decoration:none;color:inherit">'
               '<span>#%d%s</span><span>%d</span><span>%s</span>'
               '<span class="num">%s</span>'
               '<span class="num" style="color:%s">%s%s</span>'
               '<span class="num">%.1f%%</span>' %
               (esc(r["href"]), r["seq"],
                " ◆" if r.get("compact") else (" ●" if r["cold"] else ""), r["turn"],
                nfmt(r["blocks"]), nfmt(r["chars"]),
                "var(--accent)" if dv >= 0 else "var(--neg)",
                "+" if dv >= 0 else "-", nfmt(abs(dv)),
                r["rate"] * 100))
        if show_cr:
            row += ('<span class="num">%.2f</span><span class="num">%s%.2f</span>' %
                    (r["credit"], "+" if dc >= 0 else "", dc))
        body += row + '</a>'
    body += pager(base, q, p, PAGE_CALLS, len(rows),
                  "次调用" if g == "call" else "轮")
    return page("上下文趋势", crumbs, body, sub="逐调用演化 · 累计组成与净变化")


def v_compact(q, sid):
    """压缩事件校验页：把真实账单与修正前/后统计并列，供人工核对。"""
    d = STORE.get(sid)
    st = d["stats"]
    rows = compact_rows(d)
    crumbs = [("索引", "/"), (d["title"][:30], "/s/%s" % sid), ("压缩事件", "")]
    body = kpi([("压缩次数", nfmt(len(rows))),
                ("归档原文", nfmt(st["chars"]) + " 字"),
                ("可见峰值", nfmt(st["visible_peak"]) + " 字"),
                ("末次可见", nfmt(st["visible_last"]) + " 字"),
                ("已退役历史", nfmt(st["retired_chars"]) + " 字"),
                ("真实累计输入", nfmt(st["pin"]) + " token")] +
               ([("真实累计积分", "%.2f" % st["credit"])] if st["credit"] > 0 else []))
    body += ('<div class="note"><b>指标说明</b>：上下文压缩将历史内容替换为摘要块，'
             '使得后续调用的实际输入 token 回落。'
             '此处展示压缩前后可见字数与实际账单的变化对照；'
             '点击对应调用可查看当次实际携带的块清单。</div>')
    if not rows:
        body += '<p class="none">这个会话没有发生过上下文压缩，所有可见区间都是 [0, ctxN)。</p>'
        return page("压缩事件", crumbs, body, sub="%s · 未发生压缩" % d["title"][:30])
    bad = [r["n"] for r in rows if r.get("consistent") is False]
    body += ('<div class="%s"><b>方向自检：%d / %d 个压缩点一致</b>%s。'
             '一致 = 修正后可见字数与真实输入 token 同号变化（单位不同，只比方向，不比幅度）。</div>' %
             ("note" if not bad else "warn", len(rows) - len(bad), len(rows),
              "" if not bad else "；不一致的第 %s 个事件需人工复核" % ",".join(map(str, bad))))

    for r in rows:
        t = fmt_ts(r["ts"])
        body += ('<h2>压缩 #%d <small>%s · %s · 摘要块 #%d / %s 字</small></h2>' %
                 (r["n"], esc(t), esc(r["kind"]), r["at_block"], nfmt(r["summary_chars"])))
        if r.get("superseded"):
            body += ('<div class="warn">紧随其后又有一次压缩，这份摘要立刻被覆盖，'
                     '中间没有发生任何模型调用，因此下面两处的对照数字相同 —— '
                     '是真实的连续压缩，不是重复计算。</div>')
        body += ('<div class="tabs"><a class="btn" href="%s">看摘要块全文</a>' %
                 esc(r["block_href"]) +
                 (('<a class="btn" href="/s/%s/c/%d">压缩前调用 #%d</a>' %
                   (esc(sid), r["before_seq"], r["before_seq"])) if r["before_seq"] else "") +
                 (('<a class="btn" href="/s/%s/c/%d">压缩后调用 #%d</a>' %
                   (esc(sid), r["after_seq"], r["after_seq"])) if r["after_seq"] else "") +
                 '<a class="btn" href="/s/%s/trend">看趋势断崖</a></div>' % esc(sid))
        body += ('<div class="trow hd" style="grid-template-columns:150px 1fr 1fr 1fr">'
                 '<span>指标</span><span>压缩前</span><span>压缩后</span><span>变化</span></div>')
        def line(label, bv, av, pct, good):
            return ('<div class="trow" style="grid-template-columns:150px 1fr 1fr 1fr">'
                    '<span>%s</span><span class="num">%s</span><span class="num">%s</span>'
                    '<span class="num" style="color:%s">%s</span></div>' %
                    (label, bv, av, "var(--accent)" if good else "var(--neg)", pct))
        if r["before"] and r["after"]:
            b, a = r["before"], r["after"]
            body += line("真实输入 token（接口原值）", nfmt(b["pin"]), nfmt(a["pin"]),
                         "%+.0f%%" % r["pin_delta_pct"], True)
            body += line("真实缓存命中率", "%.1f%%" % (b["rate"] * 100),
                         "%.1f%%" % (a["rate"] * 100),
                         "%+.0f pp" % ((a["rate"] - b["rate"]) * 100), True)
            body += line("真实积分 credit", "%.2f" % b["credit"], "%.2f" % a["credit"],
                         "%+.2f" % (a["credit"] - b["credit"]), a["credit"] <= b["credit"])
            body += line("修正前 可见字数（旧口径）", nfmt(b["chars_old"]), nfmt(a["chars_old"]),
                         "%+.0f%%" % r["chars_old_delta_pct"], False)
            body += line("修正后 可见字数 [vf,ctxN)", nfmt(b["chars_new"]), nfmt(a["chars_new"]),
                         "%+.0f%%" % r["chars_new_delta_pct"], True)
        else:
            body += '<p class="none">压缩点附近没有带 usage 的调用，无法比对。</p>'
    body += ('<h2>说明与边界</h2><div class="note">'
             '压缩是 WorkBuddy 客户端行为，本工具只读 jsonl，'
             '通过 <code>providerData.isCompacted</code> 标记识别，不猜文本。'
             '旧块<b>没有删除</b>，仍可全文检索与查看，只是不再计入后续调用。'
             '可见字数是字符数、真实输入是 token，两者不可换算，'
             '本页只校验变化方向。缓存边界（命中/未命中切分）仍是估算：'
             '接口只给命中总数，不给切分位置。</div>')
    return page("压缩事件", crumbs, body,
                sub="%s · %d 次压缩 · 真实账单与统计口径对照" % (d["title"][:30], len(rows)))


def v_stats(q):
    t0 = time.time()
    src = qstr(q, "src")
    ss_all = STORE.sessions()
    ss = ss_all if not src else [s for s in ss_all
                                 if (s.get("src") or "workbuddy") == src]
    st = global_stats(ss, tag=src or "", base=ss_all)
    # 找一个「有压缩事件」的会话做示例链接。这里必须只看摘要：以前是
    # STORE.get(s["id"])["compacts"] —— 预热改成只产摘要后，那等于把全库
    # 逐个现解析（实测 /stats 首刷因此从 30 ms 涨到 2.46 s）。
    compact_sid = ""
    for s in ss:
        dg = s.get("digest") or STORE.digest(s["id"])
        if dg and dg["compactions"]:
            compact_sid = s["id"]
            break
    ms = int((time.time() - t0) * 1000)
    # 成本构成：命中率 96% 看着很健康，但缓存读便宜×量极大时仍是主要开销，
    # 只给一个总数会误导「没什么可优化」。三段各占百分比直接摆出来。
    _c = st["cost"] or 1.0
    split_txt = "缓存 %.0f%% · 未命中 %.0f%% · 输出 %.0f%%" % (
        st["cost_cache"] / _c * 100, st["cost_fresh"] / _c * 100,
        st["cost_out"] / _c * 100)
    body = kpi([("会话", nfmt(st["sessions"])), ("工作区", nfmt(st["workspaces"])),
                ("模型调用", nfmt(st["calls"])), ("对话轮次", nfmt(st["turns"])),
                ("上下文块", nfmt(st["blocks"])), ("归档原文", nfmt(st["chars"]) + " 字"),
                ("可见峰值合计", nfmt(st["visible_peak_sum"]) + " 字"),
                ("压缩次数", nfmt(st["compactions"])),
                ("累计输入 token", nfmt(st["pin"])), ("缓存命中率", "%.1f%%" % (st["rate"] * 100)),
                ("未命中 token", nfmt(st["miss"])), ("输出 token", nfmt(st["pout"]))] +
               ([("累计积分", "%.2f" % st["credit"]),
                 ("积分/万未命中", "%.3f" % st["unit_miss"])] if st["credit"] > 0 else []) +
               [("按刊例估算", "¥%.2f" % st["cost"]),
                ("估算/万未命中", "¥%.3f" % st["unit_cost_miss"]),
                ("成本构成", split_txt)], animate_values=True)
    scope = PUBLIC_VIEW.get()
    if scope is not None:
        full = STORE.sessions(all_sessions=True)
        private = [s for s in full if scope["rules"].enabled(s)
                   and (not src or (s.get("src") or "workbuddy") == src)]
        if private:
            body += ('<h2>隐私会话统计</h2>' +
                     kpi([("隐私会话", nfmt(len(private)))] + privacy_stats(private)))
        ss_all = full
    # 两张卡片内容都偏窄，各占整行时右边大片留白；并排成左右两栏（窄屏回落单列）。
    body += ('<div class="viz2">' + compose_bar(st["compose"]) +
             _activity_heatmap_cached(ss_all, ss, src=src) + '</div>')
    body += ('<div class="note"><b>统计说明</b>：耗时 %d ms，覆盖 %d 个会话。'
             '<b>归档原文</b>为全量上下文块字符数汇总（包含保留供检索的历史块）；'
             '<b>可见峰值合计</b>为各会话单次请求可见上下文峰值之和%s。</div>' %
             (ms, st["sessions"],
              ('，<a href="/s/%s/compact">可在压缩事件页查看明细</a>' % esc(compact_sid))
              if compact_sid else ''))
    body += tool_attrib(st["tools"])
    body += '<h2>最贵的 20 次调用 <small>按刊例价估算 · 非账单</small></h2>'
    for x in st["top_calls"]:
        body += ('<a class="row bad" href="/s/%s/c/%d" style="--cols:64px 1fr 104px 84px 84px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">输入 %s</span><span class="num">命中 %.1f%%</span>'
                 '<span class="num credit">¥%.3f</span></a>' %
                 (esc(x["sid"]), x["seq"], x["seq"], esc(x["ws"]), esc(x["tool"] or "最终回答"),
                  nfmt(x["pin"]), x["rate"] * 100, x["cost"]))
    body += '<h2>最大的 20 个上下文块 <small>点进去分片看全文</small></h2>'
    for x in st["top_blocks"]:
        body += ('<a class="row" href="/s/%s/b/%d" style="--cols:64px 1fr 110px 76px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">%s 字</span><span class="num" style="color:var(--link-h)">全文 →</span></a>' %
                 (esc(x["sid"]), x["idx"], x["idx"], TYPES.get(x["kind"], x["kind"]),
                  esc(x["label"]), nfmt(x["chars"])))
    body += ('<h2>成本最高的 20 个块 <small>≈ 估算 token × 被携带次数 · '
             '不是真实账单，只衡量重复携带量</small></h2>')
    for x in st["costly_blocks"]:
        body += ('<a class="row bad" href="/s/%s/b/%d" '
                 'style="--cols:64px 1fr 106px 82px 92px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">≈ %s token</span><span class="num">× %s 次</span>'
                 '<span class="num credit">≈ %s</span></a>' %
                 (esc(x["sid"]), x["idx"], x["idx"], esc(TYPES.get(x["kind"], x["kind"])),
                  esc(x["label"]), nfmt(x["est"]), nfmt(x["users"]), kh(x["cost"])))
    body += '<h2>缓存冷启动断点 <small>共 %d 次；按当次输入量排序，列前 30</small></h2>' % len(st["cold"])
    for x in st["cold"][:30]:
        ts = fmt_ts(x["ts"], "%m-%d %H:%M", "?")
        body += ('<a class="row bad" href="/s/%s/c/%d" style="--cols:64px 1fr 104px 84px 84px 66px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">输入 %s</span><span class="num">命中 %.1f%%</span>'
                  '<span class="num credit">%s</span><span class="num">%s</span></a>' %
                  (esc(x["sid"]), x["seq"], x["seq"], esc(x["ws"]), esc(x["sid"][:8]),
                   nfmt(x["pin"]), x["rate"] * 100,
                   money_label(x["credit"], x.get("cost")), ts))
    body += ('<div class="tabs"><a class="btn" href="/api/stats">同一份数据的 JSON</a>'
             '<a class="btn" href="/">← 回索引</a></div>')
    return page("全局统计", [("索引", "/"), ("全局统计", "")], body,
                sub="跨会话全量聚合 · 实时计算",
                topbar=plat_switch(ss_all, src, "/stats"))


# ------------------------------------------------ 逐块 / 逐调用排行（不做分组）
RANK_WHAT = ("block", "call")
RANK_SORT = {"block": ("token", "count", "product"),
             "call": ("token", "in", "out")}
_RANK_CACHE = OrderedDict()


def rank_rows(what):
    """把每一个块 / 每一次调用本身作为一行，不做会话或日期聚合。

    块行 = (sid, 会话标题, 块号, 块对象, 估算 token, 被携带次数, day_key, src)；
    调用行 = (sid, 会话标题, 调用对象, day_key, canon_model, src)。行内只放引用与已算好的整数，
    展示 HTML 只为当前页拼装——全库 1.5 万块在排序阶段不生成任何字符串。

    快照、构造与旧会话兜底解析都在锁外；CALC_LOCK 只包 _RANK_CACHE 的读写。
    """
    ss = STORE.sessions()
    key = (what, len(ss))
    with CALC_LOCK:
        hit = _RANK_CACHE.get(key)
        if hit is not None and hit[0] is ss:
            _RANK_CACHE.move_to_end(key)
            return hit[1]
    # 只把 id 存进 key 是不够的：旧索引列表一旦被回收，新列表可能分配到同一
    # 地址，刷新后就会误命中旧结果。缓存 value 持有 ss 本身可杜绝 id 复用，
    # `is ss` 再挡一层；把 id 放进 key 则相反——缓存钉住的旧 ss 永不回收，
    # id 必然变，指纹兜底永远走不到（实测该分支是死的）。
    fp = None
    if hit is not None:
        fp = _index_fingerprint(ss)
        if hit[2] == fp:
            with CALC_LOCK:
                cur = _RANK_CACHE.get(key)
                if cur is not None:
                    if cur[0] is ss:
                        _RANK_CACHE.move_to_end(key)
                        return cur[1]
                    if cur[2] == fp:
                        _RANK_CACHE[key] = (ss, cur[1], fp)
                        _RANK_CACHE.move_to_end(key)
                        return cur[1]
    rows = []
    if what == "block":
        day = G.day_key
        append = rows.append
        for s in ss:
            s_id = s["id"]
            title = s["title"] or s_id
            src = s.get("src") or "workbuddy"
            rb, uses = s.get("rows_b"), s.get("uses")
            if rb is not None and uses is not None and len(uses) == len(rb):
                # 索引扫描时已经存好列式块行与携带次数，直接拼成排行行
                if isinstance(rb, G.BlockRows):
                    b_e, b_n, b_ts = rb.e, rb.n, rb.ts
                    _Ref = G._BlockRef
                    prev_bkt = -1
                    prev_day = ""
                    for i in range(len(b_n)):
                        ts = b_ts[i]
                        if 100_000_000_000 < ts < 32_503_680_000_000:
                            bkt = ts // 900_000
                            if bkt != prev_bkt:
                                prev_bkt = bkt
                                prev_day = day(ts)
                            dk = prev_day
                        else:
                            dk = day(ts) if ts else ""
                        append((s_id, title, i, _Ref(rb, i),
                                b_e[i] or (b_n[i] // 3),
                                uses[i], dk, src))
                else:
                    for i, b in enumerate(rb):
                        append((s_id, title, i, b, b["e"] or (b["n"] // 3),
                                uses[i], day(b["ts"]), src))
                continue
            d = STORE.get(s_id)
            uses = block_use_counts(d)
            for i, b in enumerate(d["ctx"]):
                est = b.get("e") or (b["n"] // 3)
                append((s_id, title, i, b, est, uses[i],
                        day(b.get("ts")), src))
    else:
        day, canon = G.day_key, G.canon_model
        canon_cache = {}
        append = rows.append
        for s in ss:
            s_id = s["id"]
            title = s["title"] or s_id
            src = s.get("src") or "workbuddy"
            rc = s.get("rows_c")
            if rc is not None:
                if isinstance(rc, G.CallRows):
                    c_ts, c_mod = rc.ts, rc.model
                    _CRef = G._CallRef
                    prev_bkt = -1
                    prev_day = ""
                    for i in range(len(c_ts)):
                        raw_m = c_mod[i]
                        cm = canon_cache.get(raw_m)
                        if cm is None:
                            cm = canon(raw_m)
                            canon_cache[raw_m] = cm
                        ts = c_ts[i]
                        if 100_000_000_000 < ts < 32_503_680_000_000:
                            bkt = ts // 900_000
                            if bkt != prev_bkt:
                                prev_bkt = bkt
                                prev_day = day(ts)
                            dk = prev_day
                        else:
                            dk = day(ts) if ts else ""
                        append((s_id, title, _CRef(rc, i), dk,
                                cm, src))
                else:
                    for c in rc:
                        raw_m = c["model"]
                        cm = canon_cache.get(raw_m)
                        if cm is None:
                            cm = canon(raw_m)
                            canon_cache[raw_m] = cm
                        append((s_id, title, c, day(c["ts"]), cm, src))
                continue
            d = STORE.get(s_id)
            for c in d["calls"]:
                raw_m = c.get("model")
                cm = canon_cache.get(raw_m)
                if cm is None:
                    cm = canon(raw_m)
                    canon_cache[raw_m] = cm
                append((s_id, title, c, day(c.get("ts")), cm, src))
    if fp is None:
        fp = _index_fingerprint(ss)
    with CALC_LOCK:
        cur = _RANK_CACHE.get(key)
        if cur is not None and cur[0] is ss and cur[2] == fp:
            _RANK_CACHE.move_to_end(key)
            return cur[1]
        _RANK_CACHE[key] = (ss, rows, fp)
        _RANK_CACHE.move_to_end(key)
        while len(_RANK_CACHE) > 8:
            _RANK_CACHE.popitem(last=False)
    return rows

def rank_sort_key(what, sort, order="desc"):
    """降序靠取负；同值按块号 / 轮次稳定收尾，翻页时行序不会抖动。

    正序只翻转主指标的符号，兜底键仍保持升序：若整体 reverse=True，
    同值行会在两页之间来回换位，翻页看起来像抖动。
    """
    sgn = 1 if order == "asc" else -1
    if what == "block":
        if sort == "count":
            return lambda r: (sgn * r[5], -r[4], r[0], r[2])
        if sort == "product":
            return lambda r: (sgn * (r[4] * r[5]), -r[4], r[0], r[2])
        return lambda r: (sgn * r[4], -r[5], r[0], r[2])
    _CRef = G._CallRef
    if sort == "in":
        def _k_in(r):
            c = r[2]
            if type(c) is _CRef:
                t, i = c._t, c._i
                return (sgn * t.pin[i], r[0], t.seq[i])
            return (sgn * c["pin"], r[0], c["seq"])
        return _k_in
    if sort == "out":
        def _k_out(r):
            c = r[2]
            if type(c) is _CRef:
                t, i = c._t, c._i
                return (sgn * t.pout[i], r[0], t.seq[i])
            return (sgn * c["pout"], r[0], c["seq"])
        return _k_out
    def _k_tot(r):
        c = r[2]
        if type(c) is _CRef:
            t, i = c._t, c._i
            return (sgn * (t.pin[i] + t.pout[i]), r[0], t.seq[i])
        return (sgn * (c["pin"] + c["pout"]), r[0], c["seq"])
    return _k_tot


def rank_metric(what, sort, r):
    """当前排序键对应的原始值，用于算占比。"""
    if what == "block":
        if sort == "count":
            return r[5]
        if sort == "product":
            return r[4] * r[5]
        return r[4]
    c = r[2]
    if type(c) is G._CallRef:
        t, i = c._t, c._i
        if sort == "in":
            return t.pin[i]
        if sort == "out":
            return t.pout[i]
        return t.pin[i] + t.pout[i]
    if sort == "in":
        return c["pin"]
    if sort == "out":
        return c["pout"]
    return c["pin"] + c["pout"]


def rank_filter(what, rows, kinds, dfrom, dto, exclude_compact=False, src=""):
    """按种类 / 时间筛选排行行，各维可单独或任意组合。

    kinds 支持单个字符串（兼容旧调用）或逗号分隔的多值 / 集合：块按块类型（k）
    筛选，调用按模型归一键筛选；多选是「任一类命中即保留」，不是交集。
    exclude_compact 为真时排除标题以「压缩摘要」开头的块——它们是上下文压缩
    产生的历史摘要，单块几十万字，会把按 token 排行的前几名全占掉。
    时间按对象时间戳的本地日期做闭区间比较，任一端为空表示该侧不限。
    日期与归一键已在 rank_rows() 里预计算，这里只做字符串比较。
    """
    if src:
        si = 7 if what == "block" else 5
        rows = [r for r in rows if r[si] == src]
    if isinstance(kinds, str):
        kinds = set(x for x in kinds.split(",") if x)
    else:
        kinds = set(kinds or ())
    _BRef = G._BlockRef
    if kinds:
        if what == "block":
            rows = [r for r in rows
                    if (r[3]._t.k[r[3]._i] if type(r[3]) is _BRef else r[3]["k"]) in kinds]
        else:
            rows = [r for r in rows if r[4] in kinds]
    if exclude_compact and what == "block":
        out = []
        for r in rows:
            b = r[3]
            lbl = b._t.l[b._i] if type(b) is _BRef else str(b.get("l") or "")
            if lbl and lbl[0] == "压" and lbl.startswith("压缩摘要"):
                continue
            out.append(r)
        rows = out
    if dfrom or dto:
        di = 6 if what == "block" else 3
        rows = [r for r in rows
                if r[di] and (not dfrom or r[di] >= dfrom)
                and (not dto or r[di] <= dto)]
    return rows


_RANK_FILT = OrderedDict()


def rank_view(what, sort, order, kind, dfrom, dto, exclude_compact, src):
    """筛选 + 正序零值后移的成品行，按（有序基表身份, 全部筛选参数）缓存。

    42 140 个块、22 516 次调用，过滤一次是 80–100 ms；翻页、点「下一页」、
    切回上一组筛选条件时参数完全一样，不缓存等于每翻一页重扫全库。
    返回 (rows, zero_rows, agg)：zero_rows 是正序时被压到末尾的用量为 0 行数，
    agg 是 KPI 用的全量合计（三档 token 之和 + 占比分母 mx）——这些原本每页
    都在重算一遍 4 万行，比过滤本身还贵。LRU 上限 24，超出逐出最旧条目。
    """
    base = rank_sorted(what, sort, order)
    key = (what, sort, order, kind, dfrom, dto, exclude_compact, src)
    with CALC_LOCK:
        hit = _RANK_FILT.get(key)
        if hit is not None and hit[0] is base:
            _RANK_FILT.move_to_end(key)
            return hit[1]
    rows = rank_filter(what, base, kind, dfrom, dto,
                       exclude_compact=exclude_compact, src=src)
    zero_rows = 0
    if order == "asc":
        # 正序时把用量为 0 的对象压到末尾：这类行多是 usage 缺失的调用或空块，
        # 按字面排最前面会连续几十页全是 0，真正的小用量对象反而被埋掉。
        pos, zero = [], []
        for r in rows:
            (pos if rank_metric(what, sort, r) > 0 else zero).append(r)
        rows, zero_rows = pos + zero, len(zero)
    if what == "block":
        a = b = c = mx = 0
        if sort == "count":
            for r in rows:
                e, u = r[4], r[5]
                a += e
                b += e * u
                c += u
                if u > mx:
                    mx = u
        elif sort == "product":
            for r in rows:
                e, u = r[4], r[5]
                p = e * u
                a += e
                b += p
                c += u
                if p > mx:
                    mx = p
        else:
            for r in rows:
                e, u = r[4], r[5]
                a += e
                b += e * u
                c += u
                if e > mx:
                    mx = e
        agg = {"a": a, "b": b, "c": c, "mx": mx or 1}
    else:
        a = b = c = mx = 0
        _CRef = G._CallRef
        if sort == "in":
            for r in rows:
                rc = r[2]
                if type(rc) is _CRef:
                    t, i = rc._t, rc._i
                    pin, pout = t.pin[i], t.pout[i]
                else:
                    pin, pout = rc["pin"], rc["pout"]
                a += pin + pout
                b += pin
                c += pout
                if pin > mx:
                    mx = pin
        elif sort == "out":
            for r in rows:
                rc = r[2]
                if type(rc) is _CRef:
                    t, i = rc._t, rc._i
                    pin, pout = t.pin[i], t.pout[i]
                else:
                    pin, pout = rc["pin"], rc["pout"]
                a += pin + pout
                b += pin
                c += pout
                if pout > mx:
                    mx = pout
        else:
            for r in rows:
                rc = r[2]
                if type(rc) is _CRef:
                    t, i = rc._t, rc._i
                    pin, pout = t.pin[i], t.pout[i]
                else:
                    pin, pout = rc["pin"], rc["pout"]
                tot = pin + pout
                a += tot
                b += pin
                c += pout
                if tot > mx:
                    mx = tot
        agg = {"a": a, "b": b, "c": c, "mx": mx or 1}
    with CALC_LOCK:
        cur = _RANK_FILT.get(key)
        if cur is not None and cur[0] is base:
            _RANK_FILT.move_to_end(key)
            return cur[1]
        _RANK_FILT[key] = (base, (rows, zero_rows, agg))
        _RANK_FILT.move_to_end(key)
        while len(_RANK_FILT) > 24:
            _RANK_FILT.popitem(last=False)
    return rows, zero_rows, agg


_RANK_SORTED = OrderedDict()


def rank_sorted(what, sort, order="desc"):
    """按 (对象, 排序键, 方向) 缓存已排序的行，筛选只是在有序列表上过滤、不必重排。

    缓存锚定在 rank_rows(what) 的返回列表对象上：rank_rows 本身已经按索引对象
    身份 + 内容指纹双层复用，60 秒 TTL 刷新但数据未变时不再白排 9.5 万行。
    排序在锁外完成，CALC_LOCK 只包 _RANK_SORTED 的读写。
    """
    src_rows = rank_rows(what)
    key = (what, sort, order)
    with CALC_LOCK:
        hit = _RANK_SORTED.get(key)
        if hit is not None and hit[0] is src_rows:
            _RANK_SORTED.move_to_end(key)
            return hit[1]
    rows = sorted(src_rows, key=rank_sort_key(what, sort, order))
    with CALC_LOCK:
        cur = _RANK_SORTED.get(key)
        if cur is not None and cur[0] is src_rows:
            _RANK_SORTED.move_to_end(key)
            return cur[1]
        # 2 个对象 × 3 个排序键 × 2 个方向 = 12 种组合，LRU 上限放到 12，
        # 超出逐出最旧条目而不是整表清空、退化成每次重新排序（一次约 98 ms）。
        _RANK_SORTED[key] = (src_rows, rows)
        _RANK_SORTED.move_to_end(key)
        while len(_RANK_SORTED) > 12:
            _RANK_SORTED.popitem(last=False)
    return rows


def v_rank(q):
    what = qstr(q, "what", "block")
    if what not in RANK_WHAT:
        what = "block"
    sorts = RANK_SORT[what]
    sort = qstr(q, "sort", sorts[0])
    if sort not in sorts:
        sort = sorts[0]          # 白名单：非法值一律回落，不拼进 HTML / 排序键
    # 方向白名单：只有 asc 例外，其余（含非法值）一律按降序——默认语义不变
    order = "asc" if qstr(q, "order", "") == "asc" else "desc"
    asc = order == "asc"

    src = qstr(q, "src")

    # ---- 筛选：种类多选（块类型 / 模型归一键）+ 时间闭区间 + 压缩摘要开关 ----
    # k 可以是单个值，也可以是逗号分隔的多个值；单值 URL 与旧版完全兼容。
    valid_kinds = (list(ORDER) if what == "block"
                   else sorted(model_display_map()))
    picked = set(x for x in qstr(q, "k", "").split(",") if x in valid_kinds)
    kinds = [x for x in valid_kinds if x in picked]   # 按规范顺序输出，URL 稳定
    kind = ",".join(kinds)
    show_compact = qstr(q, "cx", "") == "1"

    def _norm_date(s):
        s = (s or "").strip()
        if not s:
            return ""
        try:
            return datetime.datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            return ""

    dfrom = _norm_date(qstr(q, "from", ""))
    dto = _norm_date(qstr(q, "to", ""))

    rows, zero_rows, agg = rank_view(what, sort, order, kind, dfrom, dto,
                                     (what == "block" and not show_compact), src)
    size = PAGE_BLOCKS
    zero_txt = ('正序视图把 <b>%s</b> 行用量为 0 的对象排到了末尾。'
                % nfmt(zero_rows)) if zero_rows else ""
    p = clamp_p(q, len(rows), size)
    shown = rows[p * size:(p + 1) * size]
    mx = agg["mx"]

    filt = {}
    if src:
        filt["src"] = src
    if kind:
        filt["k"] = kind
    if dfrom:
        filt["from"] = dfrom
    if dto:
        filt["to"] = dto
    if show_compact and what == "block":
        filt["cx"] = "1"

    def url(what_, sort_, extra=None, order_=None):
        d = {"what": what_, "sort": sort_}
        if extra:
            d.update(extra)
        # 默认降序不写进 URL，旧链接与默认语义保持一字不差
        if (order if order_ is None else order_) == "asc":
            d["order"] = "asc"
        return esc("/rank?" + urlencode(d))

    def tab_obj(k2):
        # 切换对象时丢掉对象专属的种类，保留时间范围与当前方向，
        # 排序回到新对象默认键
        d = {a: b for a, b in filt.items() if a != "k"}
        return url(k2, RANK_SORT[k2][0], d)

    def tab_sort(sk):
        # 点当前字段＝翻转方向；点其他字段＝换字段并保留当前方向
        if sk == sort:
            return url(what, sk, filt, "desc" if asc else "asc")
        return url(what, sk, filt)

    def sort_tabs(opts):
        """排序标签：当前项带箭头，点了翻转方向；其余项只换字段。"""
        out = []
        for k, lab in opts:
            cur = k == sort
            if cur:
                tip = "当前按" + lab + ("正序" if asc else "降序") + \
                      "，点击切换到" + ("降序" if asc else "正序")
            else:
                tip = "按" + lab + "排序"
            out.append('<a class="btn %s" href="%s" title="%s">%s%s</a>' %
                       ("on" if cur else "", tab_sort(k), esc(tip),
                        lab, (" ↑" if asc else " ↓") if cur else ""))
        return "".join(out)

    def tabs(opts, cur, href_fn):
        return "".join('<a class="btn %s" href="%s">%s</a>' %
                       ("on" if v == cur else "", href_fn(v), lab)
                       for v, lab in opts)

    if what == "block":
        kind_opts = [("", "全部种类")] + [(x, TYPES[x]) for x in ORDER]
        kind_label = "种类"
    else:
        kind_opts = ([("", "全部模型")] +
                     sorted(((a, b) for a, b in model_display_map().items()),
                            key=lambda x: x[1].lower()))
        kind_label = "模型"

    def kind_url(val):
        # 多选：点一次把该类加入集合，再点一次移出；「全部种类」清空集合。
        # 仍是纯链接，零脚本；时间范围、压缩摘要开关、排序都原样保留。
        d = {a: b for a, b in filt.items() if a != "k"}
        cur = set(kinds)
        if not val:
            cur.clear()
        elif val in cur:
            cur.discard(val)
        else:
            cur.add(val)
        ks = ",".join(x for x in valid_kinds if x in cur)
        if ks:
            d["k"] = ks
        return url(what, sort, d)

    if not kinds:
        cur_kind = kind_opts[0][1]
    elif len(kinds) == 1:
        cur_kind = next((lab for v, lab in kind_opts if v == kinds[0]), kinds[0])
    else:
        cur_kind = ("已选 %d 类" if what == "block" else "已选 %d 个模型") % len(kinds)
    kind_menu = "".join(
        '<a class="%s" href="%s">%s</a>' %
        ("on" if ((not v and not kinds) or (v and v in kinds)) else "",
         kind_url(v), esc(lab))
        for v, lab in kind_opts)
    # 原生 <select> 的弹层由浏览器绘制，黑色直角边框无法用 CSS 去掉；
    # 改成 details + 链接菜单：零脚本，圆角 / 阴影 / 选中态完全可控。
    pick_html = ('<details class="pick"><summary>%s</summary>'
                 '<div class="pickmenu">%s</div></details>' %
                 (esc(cur_kind), kind_menu))
    # 自绘日历：原生 <input type=date> 的日历弹层同样由浏览器绘制，那圈
    # 直角黑边在浏览器 UI 层，color-scheme 只能改配色、改不掉边框。改成
    # details + 链接日历，零脚本；每个日期都是带完整筛选条件的链接。
    today = datetime.date.today()
    cal_raw = qstr(q, "cal", "")
    cal_field = qstr(q, "calfield", "")
    if cal_field not in ("from", "to"):
        cal_field = ""
    try:
        cy, cm = (int(x) for x in cal_raw.split("-")[:2])
        datetime.date(cy, cm, 1)
    except (ValueError, TypeError):
        cy, cm = today.year, today.month
    first_wd = datetime.date(cy, cm, 1).weekday()          # 周一 = 0
    days_in = (datetime.date(cy + (cm == 12), cm % 12 + 1, 1)
               - datetime.timedelta(days=1)).day
    prev_last = (datetime.date(cy, cm, 1) - datetime.timedelta(days=1)).day
    prev_ym = "%04d-%02d" % (cy - (cm == 1), 12 if cm == 1 else cm - 1)
    next_ym = "%04d-%02d" % (cy + (cm == 12), 1 if cm == 12 else cm + 1)
    prev_y = "%04d-%02d" % (cy - 1, cm)
    next_y = "%04d-%02d" % (cy + 1, cm)

    def date_href(field, val):
        d = dict(filt)
        if val:
            d[field] = val
        else:
            d.pop(field, None)
        return url(what, sort, d)

    def cal_href(ym, field):
        d = dict(filt)
        d["cal"] = ym
        d["calfield"] = field
        return url(what, sort, d)

    def date_pick(field, label, cur):
        cells = ['<span class="cald out">%d</span>' % (prev_last - first_wd + 1 + i)
                 for i in range(first_wd)]
        for day in range(1, days_in + 1):
            ds = "%04d-%02d-%02d" % (cy, cm, day)
            cls = "cald"
            if ds == cur:
                cls += " on"
            if ds == today.isoformat():
                cls += " today"
            cells.append('<a class="%s" href="%s">%d</a>' %
                         (cls, date_href(field, ds), day))
        tail = (7 - len(cells) % 7) % 7
        cells.extend('<span class="cald out">%d</span>' % i
                     for i in range(1, tail + 1))
        week = "".join('<span class="calw">%s</span>' % w for w in "一二三四五六日")
        # 切月份是链接跳转；带 cal/calfield 回来时让对应弹层保持展开，
        # 连点几个月不用反复打开。
        opened = " open" if (cal_field == field and cal_raw) else ""
        return ('<details name="rank-cal" class="datepick"%s><summary>%s</summary>'
                '<div class="calpop">'
                '<div class="calhd"><a href="%s" aria-label="上一年">«</a>'
                '<a href="%s" aria-label="上个月">‹</a>'
                '<b>%d 年 %d 月</b><a href="%s" aria-label="下个月">›</a>'
                '<a href="%s" aria-label="下一年">»</a></div>'
                '<div class="calgrid">%s%s</div>'
                '<div class="calft"><a href="%s">今天</a><a href="%s">清除</a></div>'
                '</div></details>' %
                (opened, esc(cur or label),
                 cal_href(prev_y, field), cal_href(prev_ym, field),
                 cy, cm,
                 cal_href(next_ym, field), cal_href(next_y, field),
                 week, "".join(cells),
                 date_href(field, today.isoformat()), date_href(field, "")))

    # 压缩摘要开关：默认排除，避免几十万字的历史摘要霸占 token 排行前几名。
    # 同样是纯链接，cx=1 时把开关状态塞进 filt，翻页 / 排序 / 日历都不丢。
    cx_html, cx_hidden = "", ""
    if what == "block":
        d = dict(filt)
        if show_compact:
            d.pop("cx", None)
        else:
            d["cx"] = "1"
        cx_href = url(what, sort, d)
        cx_html = ('<a class="btn %s" href="%s" '
                   'title="上下文压缩产生的历史摘要，单块可达几十万字">%s</a>' %
                   ("on" if show_compact else "", cx_href,
                    "隐藏压缩摘要" if show_compact else "显示压缩摘要"))
        if show_compact:
            cx_hidden = '<input type="hidden" name="cx" value="1">'

    src_hidden = ('<input type="hidden" name="src" value="%s">' % esc(src)) if src else ""
    order_hidden = '<input type="hidden" name="order" value="asc">' if asc else ""
    clear_d = {"what": what, "sort": sort}
    if asc:
        clear_d["order"] = "asc"
    if src:
        clear_d["src"] = src
    filt_html = ('<form class="searchbox" method="get" action="/rank">'
                 '<input type="hidden" name="what" value="%s">'
                 '<input type="hidden" name="sort" value="%s">%s'
                 '%s'
                 '<input type="hidden" name="k" value="%s">%s'
                 '<input type="hidden" name="from" value="%s">'
                 '<input type="hidden" name="to" value="%s">'
                 '<span class="sb-tools">'
                 '<b class="sb-lab">%s</b>%s'
                 '<b class="sb-lab">时间</b>'
                 '%s<span class="sb-sep">至</span>%s%s'
                 '</span>'
                 '<span class="sb-main"><button type="submit">筛选</button>'
                 '<a class="btn" href="%s">清空</a></span></form>' %
                 (esc(what), esc(sort), order_hidden, src_hidden,
                  esc(kind), cx_hidden, esc(dfrom), esc(dto),
                  esc(kind_label), pick_html,
                  date_pick("from", "起始日期", dfrom),
                  date_pick("to", "结束日期", dto), cx_html,
                  esc("/rank?" + urlencode(clear_d))))
    n_label = (("筛选后块数" if filt else "块总数") if what == "block"
               else ("筛选后调用数" if filt else "调用总数"))
    pager_q = {"what": [what], "sort": [sort]}
    if asc:
        pager_q["order"] = ["asc"]
    for a, b in filt.items():
        pager_q[a] = [b]

    # 筛选栏放最上面：自绘日历向下展开约 300px，若夹在 KPI / 说明 / 两行
    # tabs 之后，弹层会越过视口底部，末行与「今天 / 清除」被截掉。
    body = filt_html

    if what == "block":
        arch, carried, uses = agg["a"], agg["b"], agg["c"]
        body += kpi([(n_label, nfmt(len(rows))),
                    ("归档 token 合计", "≈ " + kh(arch)),
                    ("承载 token 合计", "≈ " + kh(carried)),
                    ("被携带合计", nfmt(uses)),
                    ("当前排序", {"token": "块 token", "count": "被携带次数",
                                 "product": "token × 次数"}[sort] +
                                 (" ↑" if asc else " ↓"))])
        body += ('<div class="note"><b>统计说明</b>：展示各上下文块的独立明细。'
                 '<b>块 token</b> 为原文估算量；<b>被携带</b>为被后续请求带入上下文的次数；'
                 '<b>乘积</b> = 块 token × 被携带次数。支持按种类与写入时间筛选；'
                 '默认已过滤上下文压缩摘要块，可通过开关纳入。' + zero_txt + '</div>')
        body += ('<div class="tabs"><b>对象</b>%s</div>' %
                 tabs((("block", "上下文块"), ("call", "调用")), what, tab_obj))
        body += ('<div class="tabs"><b>排序</b>%s</div>' %
                 sort_tabs((("token", "按块 token"), ("count", "按被携带次数"),
                            ("product", "按乘积"))))
        if not rows:
            body += '<div class="note">没有匹配当前筛选条件的块，换个种类或时间范围试试。</div>'
        else:
            cols = "52px 1fr 150px 118px 84px 76px 92px 48px"
            body += ('<div class="row" style="--cols:%s">'
                     '<span class="idx">#</span><span class="grow">块</span>'
                     '<span>来源会话</span><span>写入时间</span>'
                     '<span class="num">块 token</span><span class="num">被携带</span>'
                     '<span class="num">乘积</span><span class="num">占比</span></div>' % cols)
            for n, r in enumerate(shown, p * size + 1):
                sid, title, i, b, est, u, _day = r[:7]
                body += ('<div class="row" style="--cols:%s">'
                         '<span class="idx">#%d</span>'
                         '<span class="grow"><a href="/s/%s/b/%d">'
                         '%s'
                         '<b style="font-weight:500">%s</b></a>%s</span>'
                         '<span><a href="/s/%s" title="%s">%s</a></span>'
                         '<span>%s</span>'
                         '<span class="num">≈ %s</span><span class="num">%s</span>'
                         '<span class="num credit">%s</span>'
                         '<span class="num">%.0f%%</span></div>' %
                         (cols, n, esc(sid), i, type_chip(b["k"]),
                          esc(b["l"]), G.cmd_html(b, 72),
                          esc(sid), esc(title), esc(title[:26]),
                          esc(fmt_ts(b.get("ts"), "%Y-%m-%d %H:%M", "时间未知")),
                          kh(est), nfmt(u), kh(est * u),
                          rank_metric(what, sort, r) / mx * 100))
            body += pager("/rank", pager_q, p, size, len(rows), "块")
        sub = "逐块排行 · 支持按种类与时间筛选 · 按 token、被携带次数或乘积排序，可切换正序 / 倒序"
    else:
        total, tin, tout = agg["a"], agg["b"], agg["c"]
        body += kpi([(n_label, nfmt(len(rows))),
                    ("token 合计", kh(total)),
                    ("输入 / 输出", "%s / %s" % (kh(tin), kh(tout))),
                    ("当前排序", {"token": "合计 token", "in": "输入 token",
                                 "out": "输出 token"}[sort] +
                                 (" ↑" if asc else " ↓"))])
        body += ('<div class="note"><b>统计说明</b>：展示各次模型调用的用量明细。'
                 'token 取自接口原始用量（输入 + 输出 = 合计）。'
                 '支持按模型与调用时间筛选，可在合计、输入、输出三个排序口径间切换。'
                 + zero_txt + '</div>')
        body += ('<div class="tabs"><b>对象</b>%s</div>' %
                 tabs((("block", "上下文块"), ("call", "调用")), what, tab_obj))
        body += ('<div class="tabs"><b>排序</b>%s</div>' %
                 sort_tabs((("token", "按合计"), ("in", "按输入"),
                            ("out", "按输出"))))
        if not rows:
            body += '<div class="note">没有匹配当前筛选条件的调用，换个模型或时间范围试试。</div>'
        else:
            cols = "52px 1fr 150px 128px 82px 82px 92px 48px"
            body += ('<div class="row" style="--cols:%s">'
                     '<span class="idx">#</span><span class="grow">会话 · 轮次</span>'
                     '<span>模型</span><span>时间</span>'
                     '<span class="num">输入</span><span class="num">输出</span>'
                     '<span class="num">合计</span><span class="num">占比</span></div>' % cols)
            for n, r in enumerate(shown, p * size + 1):
                sid, title, c, _day, _canon = r[:5]
                body += ('<div class="row" style="--cols:%s">'
                         '<span class="idx">#%d</span>'
                         '<span class="grow"><a href="/s/%s" title="%s">%s</a> '
                         '<a href="/s/%s/c/%d">#%d</a></span>'
                         '<span>%s</span><span>%s</span>'
                         '<span class="num">%s</span><span class="num">%s</span>'
                         '<span class="num credit">%s</span>'
                         '<span class="num">%.0f%%</span></div>' %
                         (cols, n, esc(sid), esc(title), esc(title[:34]),
                          esc(sid), c["seq"], c["seq"],
                          esc(c.get("model") or "—"),
                          esc(fmt_ts(c.get("ts"), "%Y-%m-%d %H:%M", "时间未知")),
                          nfmt(c["pin"]), nfmt(c["pout"]), nfmt(c["pin"] + c["pout"]),
                          rank_metric(what, sort, r) / mx * 100))
            body += pager("/rank", pager_q, p, size, len(rows), "次")
        sub = "逐调用排行 · 支持按模型与时间筛选 · 按合计、输入或输出 token 排序，可切换正序 / 倒序"

    body += ('<div class="tabs"><a class="btn" href="/stats">← 全局统计</a>'
             '<a class="btn" href="/">← 回索引</a></div>')
    topbar_keep = ([("what", what), ("sort", sort), ("order", "asc" if asc else "")] +
                   [(k, v) for k, v in filt.items() if k != "src"])
    return page("筛选与排序", [("索引", "/"), ("筛选与排序", "")], body, sub=sub,
                topbar=plat_switch(STORE.sessions(), src, "/rank", keep=topbar_keep))


RANK_DEFAULT_LIMIT = 100
RANK_MAX_LIMIT = 500
RANK_UNITS = {
    "block": {
        "ts": "unix_ms",
        "est": "tokens (estimate)",
        "users": "count",
        "product": "tokens*count (est * users)",
        "metric": "tokens / count / tokens*count depending on sort",
        "share": "ratio 0-1 (metric / max_metric)",
    },
    "call": {
        "ts": "unix_ms",
        "pin": "tokens",
        "pout": "tokens",
        "total": "tokens",
        "metric": "tokens (total / pin / pout depending on sort)",
        "share": "ratio 0-1 (metric / max_metric)",
    },
}


def _rank_norm_date(raw, field):
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("invalid %s (expected YYYY-MM-DD): %s" % (field, raw))


def analytics_rank(q):
    """逐块 / 逐调用排行的 JSON 导出，复用 /rank 的筛选、排序与缓存。

    冷请求首次需要构建全库排行行（rank_rows）并对当前 (what, sort, order)
    排序（rank_sorted），真实大库约百毫秒到数百毫秒；之后翻页、换筛选或
    切回同参数均命中缓存。JSON 行由独立格式化层生成，不改 HTML 渲染。
    """
    what = qstr(q, "what", "block").strip()
    if what not in RANK_WHAT:
        return ({"ok": False,
                 "error": "invalid what: %s (allowed: %s)"
                          % (what, ",".join(RANK_WHAT))}, 400)
    sorts = RANK_SORT[what]
    sort = qstr(q, "sort", sorts[0]).strip()
    if sort not in sorts:
        return ({"ok": False,
                 "error": "invalid sort for %s: %s (allowed: %s)"
                          % (what, sort, ",".join(sorts))}, 400)
    order = qstr(q, "order", "desc").strip().lower() or "desc"
    if order not in ("asc", "desc"):
        return {"ok": False, "error": "invalid order: %s (allowed: asc, desc)" % order}, 400
    try:
        dfrom = _rank_norm_date(qstr(q, "from"), "from")
        dto = _rank_norm_date(qstr(q, "to"), "to")
    except ValueError as e:
        return {"ok": False, "error": str(e)}, 400
    if dfrom and dto and dfrom > dto:
        return {"ok": False, "error": "from must not be later than to"}, 400
    cx_raw = qstr(q, "cx", "").strip().lower()
    if cx_raw not in ("", "0", "1"):
        return {"ok": False, "error": "invalid cx: %s (allowed: 0, 1)" % cx_raw}, 400
    show_compact = cx_raw == "1"

    src = qstr(q, "src", "").strip()
    valid_kinds = (list(ORDER) if what == "block"
                   else sorted(model_display_map()))
    raw_k = qstr(q, "k", "").strip()
    toks = [x.strip() for x in raw_k.split(",") if x.strip()]
    bad_k = [x for x in toks if x not in valid_kinds]
    if bad_k:
        return ({"ok": False,
                 "error": "unknown k: %s (allowed: %s)"
                          % (",".join(bad_k), ",".join(valid_kinds))}, 400)
    picked = set(toks)
    kinds = [x for x in valid_kinds if x in picked]
    kind = ",".join(kinds)

    off = qint(q, "offset", 0, 0)
    lim = min(RANK_MAX_LIMIT, qint(q, "limit", RANK_DEFAULT_LIMIT, 1))
    refresh = qstr(q, "refresh") == "1"
    sessions = STORE.sessions(refresh=refresh)
    rows, zero_rows, agg = rank_view(what, sort, order, kind, dfrom, dto,
                                     (what == "block" and not show_compact), src)
    total = len(rows)
    shown = rows[off:off + lim]
    mx = agg["mx"] or 1
    out = []
    if what == "block":
        for n, r in enumerate(shown, off + 1):
            sid, title, idx, b = r[0], r[1], r[2], r[3]
            est, users = r[4], r[5]
            day_v = r[6] if len(r) > 6 else ""
            src_v = r[7] if len(r) > 7 else ""
            metric = rank_metric(what, sort, r)
            out.append({
                "rank": n, "sid": sid, "title": title, "idx": idx,
                "kind": b.get("k") or "", "label": b.get("l") or "",
                "ts": b.get("ts") or 0, "day": day_v,
                "est": est, "users": users, "product": est * users,
                "metric": metric, "share": round(metric / mx, 6),
                "src": src_v,
            })
        totals = {"blocks": total, "archived_tokens": agg["a"],
                  "carried_tokens": agg["b"], "carried": agg["c"],
                  "max_metric": mx}
    else:
        for n, r in enumerate(shown, off + 1):
            sid, title, c = r[0], r[1], r[2]
            day_v = r[3] if len(r) > 3 else ""
            cm = r[4] if len(r) > 4 else ""
            src_v = r[5] if len(r) > 5 else ""
            pin = c.get("pin") or 0
            pout = c.get("pout") or 0
            metric = rank_metric(what, sort, r)
            out.append({
                "rank": n, "sid": sid, "title": title,
                "seq": c.get("seq"),
                "model": display_model(c.get("model") or ""),
                "model_key": cm, "tool": c.get("tool") or "",
                "ts": c.get("ts") or 0, "day": day_v,
                "pin": pin, "pout": pout, "total": pin + pout,
                "turn": c.get("turn", 0),
                "metric": metric, "share": round(metric / mx, 6),
                "src": src_v,
            })
        totals = {"calls": total, "tokens": agg["a"], "pin": agg["b"],
                  "pout": agg["c"], "max_metric": mx}
    q_next = dict((k, v) for k, v in q.items() if k != "refresh")
    resp = paged(out, total, off, lim, "/api/rank", q_next)
    latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
    resp["meta"].update({
        "what": what, "sort": sort, "order": order,
        "k": kinds, "from": dfrom, "to": dto,
        "cx": bool(show_compact and what == "block"), "src": src,
        "zero_rows": zero_rows, "totals": totals, "units": RANK_UNITS[what],
        "ts_unit": "unix_ms", "date_tz": "server local time",
        "model_key": ("canon_model key" if what == "call" else ""),
        "indexed_at": round(STORE._index_at, 3),
        "source_mtime_max": round(latest, 3),
        "data_as_of": fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
        "refreshed": refresh,
    })
    return resp, 200


_PERF_ERR_MSG = {
    "forbid_dir": "缓存路径不能位于项目源码目录或会话只读数据目录内，请改选系统缓存目录或其它独立目录。",
    "bad_path": "缓存路径格式无效，请输入合法的目录或 .sqlite 文件路径。",
    "readonly_missing": "只读模式下目标缓存文件尚不存在：请先用「自动增量」或「手动同步」生成缓存后再切换为只读。",
    "open_fail": "无法打开或初始化目标 SQLite 缓存文件，请检查目录写入权限或磁盘空间。",
    "readonly_sync": "当前处于严格只读模式，不能执行写盘同步；请先切换为「自动增量」或「手动同步」。",
    "cache_off": "磁盘索引缓存尚未开启，请先勾选开启并保存后再执行全库同步。",
    "bad_form": "提交的性能设置参数不合法，请重新确认后保存。",
}

_PERF_MODE_LABEL = {
    "auto": "自动增量",
    "lazy": "仅手动/刷新同步",
    "readonly": "严格只读复用",
}


def warm_local_blooms(sessions, keep_grams=False):
    """在 deep 之后为本地 .jsonl 会话后台构建 4 KB Bloom（零 json.loads，不拖慢 deep 与 /stats）。

    返回 [(sid, fsig, 'all', grams_u32_bytes)]（仅 keep_grams=True 时非空）。
    """
    todo = []
    by_path = {}
    for s in sessions:
        p = s.get("path") or ""
        if not p or "://" in p or STORE.privacy.enabled(s):
            continue
        if not keep_grams and s.get("bloom"):
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        fsig = (st.st_mtime_ns, st.st_size)
        todo.append((s["id"], p, fsig))
        by_path[p] = s
    if not todo:
        return []
    total_bytes = sum(t[2][1] for t in todo)
    results = []
    ran_pool = False
    if (len(todo) >= 4 and total_bytes >= 4 * 1024 * 1024
            and G._can_spawn_pool() and not os.environ.get("TRACE_NO_WARM_PARALLEL")):
        try:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor
            workers = min(4, len(todo), G._cpu_workers())
            if workers >= 2 and not multiprocessing.current_process().daemon:
                ordered = sorted(todo, key=lambda x: -x[2][1])
                chunks = [[] for _ in range(workers)]
                for idx, item in enumerate(ordered):
                    chunks[idx % workers].append(item)
                with ProcessPoolExecutor(
                        workers, mp_context=multiprocessing.get_context("spawn")) as pool:
                    futs = [pool.submit(G._raw_bloom_worker, (ch, keep_grams))
                            for ch in chunks if ch]
                    for fut in futs:
                        results.extend(fut.result())
                ran_pool = True
        except (ImportError, OSError, RuntimeError):
            ran_pool = False
    if not ran_pool:
        results = G._raw_bloom_worker((todo, keep_grams))
    ng_entries = []
    for sid, p, fsig, bf, gbytes in results:
        s = by_path.get(p)
        if s is not None and bf:
            s["bloom"] = bf
            s["bloom_scope"] = "all"
        hit = G._SCAN_FILES.get(p)
        if hit is not None and bf:
            hit[1]["bloom"] = bf
            hit[1]["bloom_scope"] = "all"
        if keep_grams and gbytes is not None:
            ng_entries.append((sid, fsig, "all", gbytes))
    return ng_entries


def _sync_disk_cache_now():
    """快速全库同步到 SQLite 缓存：复用内存 _SCAN_FILES / LINE_CACHE，本地倒排走原始字节零 json.loads。"""
    sessions = STORE.sessions()
    opts = _IC.options()
    priv_sids = [s["id"] for s in sessions if STORE.privacy.enabled(s)]
    if opts.get("save_index"):
        loc_sigs = _IC.cached_local_sigs()
        alive = {s.get("path") for s in sessions if s.get("path") and "://" not in s.get("path")}
        missing_loc = [
            (p, hit[0], hit[1])
            for p, hit in list(G._SCAN_FILES.items())
            if p in alive and loc_sigs.get(p) != hit[0]
        ]
        if missing_loc:
            _IC.save_local_many(missing_loc, alive_paths=alive, explicit=True)
        else:
            _IC.save_local_many([], alive_paths=alive, explicit=True)
        ext_sig = G._EXT_DEEP_CACHE.get("sig")
        ext_out = G._EXT_DEEP_CACHE.get("out")
        ext_nr = bool(G._EXT_DEEP_CACHE.get("no_rows"))
        if ext_sig is not None and ext_out is not None:
            if _IC.load_ext_bundle(ext_sig, ext_nr) is None:
                _IC.save_ext_bundle(ext_sig, ext_nr, ext_out, explicit=True)
    if opts.get("save_lines"):
        for s in sessions:
            p = s.get("path") or ""
            if not p or "://" in p or STORE.privacy.enabled(s):
                continue
            _line_prefix_cached(p, explicit=True)
    if opts.get("save_ngrams"):
        ng_fps = _IC.synced_ngram_fps()
        # 1) 本地会话：仅对尚未同步或指纹变动的走原始字节零 json.loads 构倒排（540 MB ~5 s）
        need_loc = []
        for s in sessions:
            p = s.get("path") or ""
            if not p or "://" in p or STORE.privacy.enabled(s):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            fsig = (st.st_mtime_ns, st.st_size)
            if ng_fps.get(s["id"]) not in ((repr(fsig), "all"), (repr(fsig), "blocks")):
                need_loc.append(s)
        ng_entries = warm_local_blooms(need_loc, keep_grams=True) if need_loc else []
        # 2) 外部源会话：仅对尚未同步的补算 uint32 grams
        need_ext = []
        for s in sessions:
            if not is_ext_summary(s) or STORE.privacy.enabled(s):
                continue
            efp = ("ext", s.get("mtime") or 0, s.get("turns") or 0,
                   s.get("calls") or 0, s.get("pin") or 0, s.get("pout") or 0)
            if ng_fps.get(s["id"]) != (repr(efp), "all"):
                need_ext.append((s, efp))
        if need_ext:
            prev_env = os.environ.get("_TT_CACHE_GRAMS")
            os.environ["_TT_CACHE_GRAMS"] = "1"
            try:
                ext_results = []
                ran_ext_pool = False
                if (len(need_ext) >= 4 and G._can_spawn_pool()
                        and not os.environ.get("TRACE_NO_WARM_PARALLEL")):
                    try:
                        import multiprocessing
                        from concurrent.futures import ProcessPoolExecutor
                        ew = min(6, len(need_ext), G._cpu_workers())
                        if ew >= 2 and not multiprocessing.current_process().daemon:
                            efp_by_sid = {s["id"]: (s, efp) for s, efp in need_ext}
                            ordered_ext = sorted(
                                (s for s, _ in need_ext),
                                key=lambda x: -(x.get("source_bytes") or 0))
                            with ProcessPoolExecutor(
                                    ew, mp_context=multiprocessing.get_context("spawn")) as pool:
                                futs = [pool.submit(G._ext_digest_worker, s) for s in ordered_ext]
                                for fut in futs:
                                    sid, _d, _rows, blm, gbytes = fut.result()
                                    pair = efp_by_sid.get(sid)
                                    if pair is not None:
                                        ext_results.append((pair[0], pair[1], blm, gbytes))
                            ran_ext_pool = True
                    except (ImportError, OSError, RuntimeError):
                        ran_ext_pool = False
                if not ran_ext_pool:
                    for s, efp in need_ext:
                        _sid, _d, _rows, blm, gbytes = G._ext_digest_worker(s)
                        ext_results.append((s, efp, blm, gbytes))
                for s, efp, blm, gbytes in ext_results:
                    if blm:
                        s["bloom"] = blm
                        s["bloom_scope"] = "all"
                    if gbytes is not None:
                        ng_entries.append((s["id"], efp, "all", gbytes))
            finally:
                if prev_env is None:
                    os.environ.pop("_TT_CACHE_GRAMS", None)
                else:
                    os.environ["_TT_CACHE_GRAMS"] = prev_env
        if ng_entries:
            _IC.update_ngrams(ng_entries, explicit=True)
    if priv_sids:
        _IC.drop_sids(priv_sids)


def _cache_forbid_dirs():
    """禁止把 SQLite 缓存写进项目源码目录或只读会话数据目录。"""
    dirs = [os.path.dirname(os.path.abspath(__file__))]
    try:
        dirs.append(str(G.data_dir()))
    except Exception:
        pass
    home = os.path.expanduser("~")
    for rel in (".codex", ".claude", ".gemini/antigravity", ".zcode"):
        p = os.path.join(home, rel)
        if os.path.isdir(p):
            dirs.append(p)
    return tuple(dirs)


def v_perf(q, can_manage=True):
    """更多性能选项与可选 SQLite 持久化索引缓存设置页（零脚本）。"""
    st = _IC.status()
    opts = _IC.options()
    mode = opts["mode"]
    def_path = _IC.default_cache_path()
    cur_path = opts["path"]
    sessions = STORE.sessions(light_ok=True)
    n_sess = len(sessions)

    # 轻量线性图标（与页眉设置菜单同一套 1.6px 笔触风格）
    ic_zap = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>'
    ic_db = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/><path d="M3 12c0 1.66 4 3 9 3s9-1.34 9-3"/></svg>'
    ic_shield = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>'
    ic_layers = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>'
    ic_disk = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg>'
    ic_wrench = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>'
    ic_term = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>'
    ic_scale = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>'
    ic_ok = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/></svg>'
    ic_err = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>'

    banner = ""
    err_code = qstr(q, "err")
    if err_code:
        banner = '<div class="perf-msg err">%s<span>%s</span></div>' % (
            ic_err, esc(_PERF_ERR_MSG.get(err_code, "设置保存失败，请检查路径和权限后重试。")))
    elif qstr(q, "saved") == "1":
        banner = ('<div class="perf-msg ok">%s<span>设置已应用到当前进程。'
                  '若已开启磁盘缓存并希望马上落盘，请点下方「立即同步当前全库到缓存」。</span></div>' % ic_ok)
    elif qstr(q, "synced") == "1":
        banner = ('<div class="perf-msg ok">%s<span>全库同步完成：已写入本地摘要 %d 条、关键词索引 %d 个、'
                  '行位置 %d 个，缓存文件 %.1f KB。</span></div>'
                  % (ic_ok, st.get("local_cached", 0), st.get("ngram_sessions", 0),
                     st.get("line_prefixes", 0), st.get("size_kb", 0.0)))
    elif qstr(q, "cleared") == "1":
        banner = ('<div class="perf-msg ok">%s<span>已关闭并删除磁盘缓存，恢复为纯内存零写盘模式，'
                  '原始会话记录不受影响。</span></div>' % ic_ok)

    if st["enabled"]:
        cache_state = "已开启 · %s" % _PERF_MODE_LABEL.get(mode, mode)
        cache_sub = ("只读复用，不写入磁盘" if mode == "readonly"
                     else "仅写入指定 SQLite 文件")
        cached_val = "%d / %d / %d" % (
            st.get("local_cached", 0), st.get("ngram_sessions", 0), st.get("line_prefixes", 0))
        cached_sub = "共 %d 个会话 · 摘要 / 倒排 / 行位置" % n_sess
        disk_cls = " is-accent"
    else:
        cache_state = "默认关闭"
        cache_sub = "纯内存运行 · 严格零写盘"
        cached_val = "%d 个会话" % n_sess
        cached_sub = "已启用 4 KB 预筛与增量更新"
        disk_cls = ""
    size_val = ("%.1f KB" % st.get("size_kb", 0.0)
                if st.get("file_exists") else "0 KB")
    size_sub = ("磁盘上存在缓存文件" if st.get("file_exists") else "未写入任何缓存文件")

    kpis = (
        '<div class="perf-kpis">'
        '<div class="perf-kpi%s"><div class="perf-kpi-top"><span class="kl">界面渲染加速</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '<div class="perf-kpi%s"><div class="perf-kpi-top"><span class="kl">磁盘索引缓存</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '<div class="perf-kpi"><div class="perf-kpi-top"><span class="kl">索引覆盖</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '<div class="perf-kpi"><div class="perf-kpi-top"><span class="kl">缓存占用</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '</div>'
        % (" is-ok" if PERF_OPT else "", ic_zap,
           "已开启" if PERF_OPT else "已关闭",
           "浏览器缓存样式 · 按需绘制" if PERF_OPT else "单文件内联 HTML · 适合离线保存",
           disk_cls, ic_db, esc(cache_state), esc(cache_sub),
           ic_layers, esc(cached_val), esc(cached_sub),
           ic_disk, esc(size_val), esc(size_sub))
    )

    dis = "" if can_manage else " disabled"
    ro_note = ("" if can_manage else
               '<div class="note">为保护本机文件系统，性能与缓存路径仅允许通过本机地址 <code>127.0.0.1</code> 或 <code>localhost</code> 修改。</div>')

    def _chk(val):
        return " checked" if val else ""

    form_sections = (
        '<form class="perf-form" method="post" action="/perf">'
        # 分区 1：不写盘的内存与界面优化
        '<section class="perf-sec perf-sec-mem">'
        '<div class="perf-sec-hd">'
        '<div class="perf-sec-title"><span class="perf-ic">%s</span>'
        '<div><h2>纯内存与界面优化</h2>'
        '<div class="perf-sec-sub">不向磁盘写任何文件，默认开启，进程退出即释放。</div></div></div>'
        '<span class="perf-pill ok">零写盘 · 默认开启</span>'
        '</div>'
        '<div class="perf-sec-bd">'
        '<label class="perf-toggle-row">'
        '<div class="perf-toggle-copy">'
        '<b>界面渲染加速</b>'
        '<small>与页眉「性能优化」联动：样式表由浏览器本地复用，长列表滚动时按需绘制。需要离线保存单页 HTML 时可在设置菜单单次导出或关闭此项。</small>'
        '</div>'
        '<span class="perf-sw"><input type="checkbox" name="perf_opt" value="1"%s%s><span class="perf-sw-track"><i></i></span></span>'
        '</label>'
        '<label class="perf-toggle-row">'
        '<div class="perf-toggle-copy">'
        '<b>静态 CSS gzip 压缩</b>'
        '<small>开启时浏览器收到的样式表缩小约 4.3×，局域网或远程访问更快，常驻仅多占约 20 KB 内存；修改后会跨重启保留，恢复默认且未开磁盘缓存时不写任何配置文件。</small>'
        '</div>'
        '<input type="hidden" name="gzip_static_present" value="1">'
        '<span class="perf-sw"><input type="checkbox" name="gzip_static" value="1"%s%s><span class="perf-sw-track"><i></i></span></span>'
        '</label>'
        '<div class="perf-builtin">'
        '<div class="perf-bi">%s<div><b>4 KB 关键词预筛</b>'
        '<span>跨会话搜索时先用位图排除无关历史，减少不必要的解压与读取。</span></div></div>'
        '<div class="perf-bi">%s<div><b>活跃会话增量更新</b>'
        '<span>有会话持续写入时，只重扫变动的那一两个文件，避免整库重新索引。</span></div></div>'
        '</div>'
        '</div></section>'

        # 分区 2：可选落盘的 SQLite 持久化缓存
        '<section class="perf-sec perf-sec-disk">'
        '<div class="perf-sec-hd">'
        '<div class="perf-sec-title"><span class="perf-ic">%s</span>'
        '<div><h2>可选磁盘索引缓存</h2>'
        '<div class="perf-sec-sub">历史超过 200 个会话或频繁重启、检索时按需开启；仅写单个 SQLite 缓存库，绝不改动源文件。</div></div></div>'
        '<span class="perf-pill %s">%s</span>'
        '</div>'
        '<div class="perf-sec-bd">'
        '<label class="perf-toggle-row" for="cache-enabled">'
        '<div class="perf-toggle-copy">'
        '<b>启用磁盘索引缓存 <span class="perf-tag %s">%s</span></b>'
        '<small>将扫描结果保存在下方指定的缓存文件中，重启后免全量解析。随时可关闭并删除，零数据损失。</small>'
        '</div>'
        '<span class="perf-sw"><input id="cache-enabled" type="checkbox" name="cache_enabled" value="1"%s%s><span class="perf-sw-track"><i></i></span></span>'
        '</label>'
        '<div class="perf-disk-sub">'

        '<div><div class="perf-step-hd"><span class="perf-step-n">1</span>'
        '<label class="perf-lab" for="cache-path">缓存存放位置</label></div>'
        '<input class="perf-input" id="cache-path" name="cache_path" type="text" value="%s" placeholder="%s"%s>'
        '<div class="perf-hint">填写目录会自动创建 <code>index.sqlite</code>，留空用默认位置 <code>%s</code>。'
        '系统会自动拦截源码目录和会话数据目录，防止误写。</div></div>'

        '<div><div class="perf-step-hd"><span class="perf-step-n">2</span>'
        '<div class="perf-lab">写入时机</div></div>'
        '<div class="perf-radios">'
        '<label class="perf-radio"><input type="radio" name="update_mode" value="auto"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>自动增量</b><span class="perf-tag on">推荐</span></div>'
        '<span>只把新变动的会话写入缓存，未变历史不重复写盘。</span></div></label>'
        '<label class="perf-radio"><input type="radio" name="update_mode" value="lazy"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>仅手动 / 显式刷新更新</b></div>'
        '<span>日常浏览只读不写，仅点刷新或「立即同步」时落盘，最省 SSD。</span></div></label>'
        '<label class="perf-radio"><input type="radio" name="update_mode" value="readonly"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>严格只读复用</b></div>'
        '<span>以只读模式打开已有缓存，运行期不写盘，需先生成缓存。</span></div></label>'
        '</div></div>'

        '<div><div class="perf-step-hd"><span class="perf-step-n">3</span>'
        '<div class="perf-lab">缓存内容</div></div>'
        '<div class="perf-subchks">'
        '<label class="perf-subchk"><input type="checkbox" name="save_index" value="1"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>会话摘要与统计</b></div>'
        '<span>保存会话标题、统计与排行明细，重启后跳过全量解析。</span>'
        '<span class="perf-meta">冷启动快 5–15× · ~3–12 MB</span></div></label>'
        '<label class="perf-subchk"><input type="checkbox" name="save_lines" value="1"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>行位置索引</b></div>'
        '<span>记录对话块在文件中的位置，重启后首次搜索免全盘预扫。</span>'
        '<span class="perf-meta">仅存偏移数字 · ~1–3 MB</span></div></label>'
        '<label class="perf-subchk"><input type="checkbox" name="save_ngrams" value="1"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>关键词快速索引</b></div>'
        '<span>用 2–3 字短词哈希定位候选会话，大幅提速跨会话搜索；<b>不存原文</b>。</span>'
        '<span class="perf-meta">检索快 5–20× · ~6–18 MB</span></div></label>'
        '</div></div>'

        '</div></div></section>'

        '<div class="perf-savebar">'
        '<div class="perf-acts">'
        '<button class="btn on" type="submit"%s>保存并应用</button>'
        '<a class="btn" href="/">返回会话索引</a>'
        '</div>'
        '<span class="perf-save-note">修改立即生效；非默认选项或磁盘缓存会记住到用户配置目录，绝不写项目目录</span>'
        '</div></form>'
        % (ic_zap, _chk(PERF_OPT), dis, _chk(GZIP_STATIC), dis, ic_shield, ic_shield,
           ic_db,
           "disk" if st["enabled"] else "off",
           "已开启 · 会写缓存文件" if st["enabled"] else "默认关闭 · 可选落盘",
           "on" if st["enabled"] else "off",
           "已开启" if st["enabled"] else "默认关闭",
           _chk(st["enabled"]), dis,
           esc_attr(cur_path), esc_attr(def_path), dis, esc(def_path),
           _chk(mode == "auto"), dis,
           _chk(mode == "lazy"), dis,
           _chk(mode == "readonly"), dis,
           _chk(opts["save_index"]), dis,
           _chk(opts["save_lines"]), dis,
           _chk(opts["save_ngrams"]), dis,
           dis)
    )

    sync_dis = "" if (can_manage and _IC.writes_enabled()) else " disabled"
    clear_dis = "" if (can_manage and (st["enabled"] or st.get("file_exists"))) else " disabled"
    cli_path = cur_path if cur_path != def_path else ""
    cli_hint = ("python3 trace_server.py --cache-db%s\n# 或通过环境变量：\nTRACE_INDEX_CACHE=%s python3 trace_server.py"
                % ((" " + cli_path) if cli_path else "",
                   cli_path if cli_path else "1"))
    maint_split = (
        '<div class="perf-split">'
        '<div class="perf-card">'
        '<div><div class="perf-card-hd">%s<h2>缓存维护</h2></div>'
        '<p class="perf-desc">开启磁盘缓存后，可立即把内存索引同步落盘；不再需要时一键删除即可恢复零写盘。</p></div>'
        '<div class="perf-acts">'
        '<form method="post" action="/perf/sync">'
        '<button class="btn" type="submit"%s>立即同步当前全库到缓存</button></form>'
        '<form method="post" action="/perf/clear">'
        '<button class="btn perf-btn-danger" type="submit"%s>关闭并删除缓存文件</button></form>'
        '</div></div>'
        '<div class="perf-card">'
        '<div><div class="perf-card-hd">%s<h2>下次启动自动沿用</h2></div>'
        '<p class="perf-desc">页面设置不写项目配置。若希望重启服务时默认启用磁盘缓存，加上以下参数启动：</p></div>'
        '<pre class="perf-cmd">%s</pre>'
        '</div></div>'
        % (ic_wrench, sync_dis, clear_dis, ic_term, esc(cli_hint))
    )

    tradeoff_card = (
        '<div class="perf-card">'
        '<div class="perf-card-hd">%s<h2>性能收益与写盘代价说明</h2></div>'
        '<p class="perf-desc">参考量级：约 300 个会话 / 500 MB 历史记录在常规 8 核设备上的实测表现。</p>'
        '<div class="perf-tbl-wrap"><table class="perf-tbl"><thead><tr>'
        '<th>项目</th><th>默认状态</th><th>主要收益</th><th>写盘与空间</th><th>数据边界</th>'
        '</tr></thead><tbody>'
        '<tr class="grp"><td colspan="5">零写盘优化 · 纯内存与浏览器</td></tr>'
        '<tr><td><b>界面渲染加速</b></td>'
        '<td><span class="perf-tag on">默认开启</span></td>'
        '<td>样式跨页复用，长列表首帧与滚动更流畅</td>'
        '<td><b>零写盘</b></td>'
        '<td>仅浏览器缓存；导出离线单页 HTML 时不受影响</td></tr>'
        '<tr><td><b>静态 CSS gzip 压缩</b></td>'
        '<td><span class="perf-tag on">默认开启</span></td>'
        '<td>CSS 传输体积缩小约 <b>4.3×</b>，77 KB 降至 20 KB，远程/局域网首屏更快</td>'
        '<td><b>零写盘</b> · 内存约 20 KB</td>'
        '<td>关闭后懒停用不再压缩；非默认状态跨重启保留</td></tr>'
        '<tr><td><b>4 KB 关键词预筛 + 增量更新</b></td>'
        '<td><span class="perf-tag on">始终开启</span></td>'
        '<td>无命中搜索快 <b>3–10×</b>；活跃会话写入只重扫变动文件</td>'
        '<td><b>零写盘</b> · 内存约 1–2 MB</td>'
        '<td>纯内存运行，进程退出即释放</td></tr>'
        '<tr class="grp"><td colspan="5">可选磁盘缓存 · 仅写单个 SQLite 文件</td></tr>'
        '<tr><td><b>会话摘要与统计</b> <code>save_index</code></td>'
        '<td><span class="perf-tag off">默认关闭</span></td>'
        '<td>重启冷启动快 <b>5–15×</b>，约 10 s 降至 0.5–1.5 s</td>'
        '<td>首次 <b>3–12 MB</b>；后续仅写变动会话</td>'
        '<td>不碰任何源文件，删掉即恢复零写盘</td></tr>'
        '<tr><td><b>行位置索引</b> <code>save_lines</code></td>'
        '<td><span class="perf-tag off">默认关闭</span></td>'
        '<td>重启后首次搜索免全盘预扫行偏移</td>'
        '<td>额外 <b>1–3 MB</b></td>'
        '<td>仅存字节偏移与块号数字，不含对话内容</td></tr>'
        '<tr><td><b>关键词快速索引</b> <code>save_ngrams</code></td>'
        '<td><span class="perf-tag off">默认关闭</span></td>'
        '<td>跨会话全文搜索快 <b>5–20×</b>，秒级降至百毫秒内</td>'
        '<td>首次多耗 <b>4–10 s</b>；额外 <b>6–18 MB</b></td>'
        '<td>仅存短词 32 位哈希，<b>不存原文</b>；隐私会话自动剔除</td></tr>'
        '</tbody></table></div>'
        '<div class="perf-tips">'
        '<div class="perf-tip"><b>想最省 SSD 擦写：</b>选「<b>仅手动 / 显式刷新更新</b>」，同步一次后日常浏览零写盘。</div>'
        '<div class="perf-tip"><b>只关心重启快、想省空间：</b>仅勾选「会话摘要与统计」，取消「关键词快速索引」，缓存可压在几 MB 内。</div>'
        '</div></div>'
        % ic_scale
    )

    body = banner + ro_note + kpis + form_sections + maint_split + tradeoff_card
    return page("更多性能选项", [("索引", "/"), ("更多性能选项", "")], body,
                sub="零写盘内存优化默认开启 · 磁盘缓存默认关闭，按需启用",
                need=("perf",))


def v_api_doc(q):
    api_rows = [(r["route"], r["doc"]) for r in ROUTE_SPEC if r["kind"] == "api"]
    body = ('<div class="note">所有接口只读、返回 JSON，统一信封 '
            '<code>{"ok":true,"data":...,"meta":{...}}</code>；出错为 '
            '<code>{"ok":false,"error":"..."}</code> 加对应 HTTP 状态码。'
            '分页参数统一 <code>offset/limit</code>，<code>meta</code> 里给 <code>total</code> '
            '和下一页的 <code>next</code>。跨域默认关闭，只监听本机。</div>')
    body += '<div class="note">隐私会话从所有接口及聚合结果中排除，直接读取返回 HTTP 404。</div>'
    body += '<h2>接口清单</h2>'
    for path, desc in api_rows:
        body += '<div class="apirow"><code>GET %s</code><span>%s</span></div>' % (
            esc(path), esc(desc))
    body += ('<div class="apirow"><code>POST /shutdown</code>'
             '<span>停止服务（<code>start.sh stop</code> 用；校验 Host/Origin/Sec-Fetch-Site，'
             '配置令牌时还需鉴权）</span></div>')
    body += ('<div class="apirow"><code>GET /download</code>'
             '<span>下载最新版资产到 <code>~/Downloads/token-trace-updates</code> 并校验 '
             'SHA256，只下载不安装；同样校验同源</span></div>')
    body += ('<h2>调用示例</h2><pre class="text">'
             'curl -s "http://127.0.0.1:8765/api/sessions" | python3 -m json.tool\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/calls?limit=5"\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/blocks/42?offset=0&amp;limit=1000"\n'
             'curl -s "http://127.0.0.1:8765/api/search?q=缓存冷启动"\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/blocks/42/find?q=缓存"\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/compact"</pre>')
    body += ('<h2>压缩感知的统计口径</h2><div class="note">'
             '每次调用的可见上下文是 <code>[vf, ctxN)</code>：<code>vf</code> 来自 '
             '<code>providerData.isCompacted</code> 标记，压缩前的旧块退役。'
             '块本身<b>不删除</b>，索引 / 分片 / URL 全部不变，仍可全文检索。'
             '「归档原文」= 全部块总字数，「可见峰值 / 末次可见」= 单次请求实际带上的量；'
             '<code>/api/s/&lt;sid&gt;/calls/&lt;seq&gt;</code> 返回 '
             '<code>vf</code> 与 <code>context.visible_from/visible_to</code>。'
             '真实 <code>pin/hit/credit</code> 始终取自 <code>rawUsage</code>，未做任何估算。</div>')
    body += '<h2>HTML 路由</h2>'
    for r in ROUTE_SPEC:
        if r["kind"] == "html":
            body += '<div class="apirow"><code>%s</code><span>%s</span></div>' % (
                esc(r["route"]), esc(r["doc"]))
    body += ('<div class="note">以上两张表、HTML 路由分发与 '
             '<code>scripts/selftest.py</code> 共用同一份 <code>ROUTE_SPEC</code> 声明；'
             '新增端点只需在声明里加一行。</div>')
    return page("API 文档", [("索引", "/"), ("API", "")], body,
                sub="只读 JSON 接口 · 供脚本与数据分析工具调用")


# ---------------------------------------------------------------- JSON API

def env(data, **meta):
    return {"ok": True, "data": data, "meta": meta}


def paged(data, total, offset, limit, base, q):
    m = {"total": total, "offset": offset, "limit": limit}
    if offset + limit < total:
        # 翻页链接自动剥离一次性 refresh 参数，防止脚本顺着 meta.next 每页重扫全库。
        rest = {k: v[0] for k, v in q.items() if k not in ("offset", "limit", "refresh") and v}
        rest.update({"offset": offset + limit, "limit": limit})
        m["next"] = base + "?" + urlencode(rest)
    return env(data, **m)


# ------------------------------------------------ 分析宽表（给外部程序取数用）
ANALYTICS_FIELDS = (
    "sid", "seq", "ts", "date", "model", "tool",
    "pin", "hit", "miss", "pout", "credit", "cost", "rate", "turn", "ws",
    "src", "is_sub", "root",
)
ANALYTICS_MAX_LIMIT = 500     # 与 API_MAX_LIMIT 对齐，避免一次序列化过大
ANALYTICS_EXPORT_MAX = 100000 # csv / jsonl 导出的最大行数上限

# /api/analytics/aggregate：分组维度与字段量纲
AGG_DIMS = ("day", "week", "hour", "model", "ws", "tool", "src", "is_sub")
AGG_MAX_LIMIT = 1000
AGG_DEFAULT_LIMIT = 200
AGG_UNITS = {
    "calls": "count",
    "pin": "tokens",
    "hit": "tokens",
    "miss": "tokens",
    "pout": "tokens",
    "credit": "points (WorkBuddy only)",
    "cost": "CNY (list-price estimate)",
    "unpriced": "count (calls whose model cannot be priced; cost=0)",
    "rate": "ratio 0-1 or null when pin=0",
    "avg_pin": "tokens per call or null when calls=0",
}
_AGG_CACHE = OrderedDict()
_AGG_CACHE_MAX = 24


def _parse_bound(raw, end=False):
    """from/to 边界：YYYY-MM-DD（服务器本地时区）或 Unix 秒 / 毫秒数字。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        try:
            t = time.mktime(time.strptime(raw, "%Y-%m-%d"))
        except (ValueError, OverflowError, OSError):
            raise ValueError("invalid date: " + raw)
        return (t + 86400) * 1000.0 - 1 if end else t * 1000.0
    try:
        n = float(raw)
    except ValueError:
        raise ValueError("invalid time bound: " + raw)
    if not (0 < n < 1e14):
        raise ValueError("time bound out of range: " + raw)
    return n if n > 1e11 else n * 1000.0


def _session_may_hit(s, lo, hi):
    """会话级粗筛：[first_ts, mtime] 是保守超集，只会少算不会漏算。

    first_ts 是会话首条记录时间、mtime 是文件最后修改时间；脏 / 越界时间戳
    一律返回 True，交给调用级用 ts 精筛，保证正确性优先于剪枝率。
    """
    if lo is None and hi is None:
        return True
    try:
        a = float(s.get("first_ts") or 0)
        b = float(s.get("mtime") or 0) * 1000.0
    except (TypeError, ValueError, OverflowError):
        return True
    if a <= 0 or b <= 0:
        return True
    if b < a:
        a, b = b, a
    return not ((hi is not None and a > hi) or (lo is not None and b < lo))


def _analytics_calls_env(q, max_limit=ANALYTICS_MAX_LIMIT, default_limit=200,
                         stream_rows=False):
    """跨会话扁平调用宽表的内部实现：返回 (信封, HTTP 状态码)。

    排序模式只收集轻量 (sort_key, tie, s, idx_or_call) 元组并配合 heapq.nsmallest/
    nlargest，仅对最终 [off:off+lim] 页构造 dict；stream_rows=True 且无排序时，
    先做零分配计数，再返回生成器直喂流式 CSV/JSONL 导出。
    """
    try:
        lo = _parse_bound(qstr(q, "from"))
        hi = _parse_bound(qstr(q, "to"), end=True)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, 400
    if lo is not None and hi is not None and lo > hi:
        return {"ok": False, "error": "from must not be later than to"}, 400

    raw = qstr(q, "fields").strip()
    if raw:
        cols = [x.strip() for x in raw.split(",") if x.strip()]
        bad = [x for x in cols if x not in ANALYTICS_FIELDS]
        if bad:
            return ({"ok": False,
                     "error": "unknown fields: %s (allowed: %s)"
                              % (",".join(bad), ",".join(ANALYTICS_FIELDS))}, 400)
    else:
        cols = list(ANALYTICS_FIELDS)

    raw_sort = qstr(q, "sort").strip()
    if raw_sort and raw_sort not in ANALYTICS_FIELDS:
        return ({"ok": False,
                 "error": "unknown sort: %s (allowed: %s)"
                          % (raw_sort, ",".join(ANALYTICS_FIELDS))}, 400)
    sort_col = raw_sort or None
    order = qstr(q, "order").strip().lower()
    if order not in ("", "asc", "desc"):
        return {"ok": False, "error": "invalid order: %s (allowed: asc, desc)" % order}, 400
    if order and sort_col is None:
        return {"ok": False, "error": "order requires sort"}, 400
    if not order:
        order = "desc"

    lim = min(max_limit, qint(q, "limit", default_limit, 1))
    off = qint(q, "offset", 0, 0)
    mf = G.canon_model(qstr(q, "model").strip())
    wf = qstr(q, "ws").strip().lower()
    tf = qstr(q, "tool").strip().lower()
    src_f = qstr(q, "src").strip()
    sid_f = qstr(q, "sid").strip()          # 精确匹配单个会话 id
    refresh = qstr(q, "refresh") == "1"

    sessions = STORE.sessions(refresh=refresh)
    scope = PUBLIC_VIEW.get()
    if sid_f and scope is not None and any(
            s["id"] == sid_f and scope["rules"].enabled(s) for s in STORE.sessions(all_sessions=True)):
        return {"ok": False, "error": "unknown session: " + sid_f}, 404

    no_row_filter = lo is None and hi is None and not mf and not tf
    mod_cache = {}
    canon_fn = G.canon_model
    disp_fn = display_model
    cols_set = set(cols)
    all_cols = len(cols) == len(ANALYTICS_FIELDS)

    def _mod_info(raw_m):
        v = mod_cache.get(raw_m)
        if v is None:
            dm = disp_fn(raw_m)
            v = (dm, canon_fn(dm))
            mod_cache[raw_m] = v
        return v

    def _pick_sessions():
        picked = []
        for s in sessions:
            if src_f and (s.get("src") or "workbuddy") != src_f:
                continue
            if sid_f and s["id"] != sid_f:
                continue
            if not _session_may_hit(s, lo, hi):
                continue
            ws = s.get("ws") or ""
            if wf and wf not in ws.lower():
                continue
            picked.append(s)
        return picked

    picked_sessions = _pick_sessions()
    day_fn = G.day_key

    def _build_from_rc(s, rc, i):
        pin = rc.pin[i]
        hit = rc.hit[i]
        ts = rc.ts[i]
        if all_cols:
            return {
                "sid": s["id"], "seq": rc.seq[i], "ts": ts,
                "date": day_fn(ts), "model": _mod_info(rc.model[i])[0],
                "tool": rc.tool[i], "pin": pin, "hit": hit, "miss": pin - hit,
                "pout": rc.pout[i], "credit": rc.credit[i],
                "cost": round(rc.cost[i] or 0.0, 4),
                "rate": (hit / pin) if pin else None,
                "turn": rc.turn[i], "ws": s.get("ws") or "",
                "src": s.get("src") or "workbuddy",
                "is_sub": bool(s.get("is_sub")), "root": s.get("root") or "",
            }
        full = {}
        if "sid" in cols_set:
            full["sid"] = s["id"]
        if "seq" in cols_set:
            full["seq"] = rc.seq[i]
        if "ts" in cols_set:
            full["ts"] = ts
        if "date" in cols_set:
            full["date"] = day_fn(ts)
        if "model" in cols_set:
            full["model"] = _mod_info(rc.model[i])[0]
        if "tool" in cols_set:
            full["tool"] = rc.tool[i]
        if "pin" in cols_set:
            full["pin"] = pin
        if "hit" in cols_set:
            full["hit"] = hit
        if "miss" in cols_set:
            full["miss"] = pin - hit
        if "pout" in cols_set:
            full["pout"] = rc.pout[i]
        if "credit" in cols_set:
            full["credit"] = rc.credit[i]
        if "cost" in cols_set:
            full["cost"] = round(rc.cost[i] or 0.0, 4)
        if "rate" in cols_set:
            full["rate"] = (hit / pin) if pin else None
        if "turn" in cols_set:
            full["turn"] = rc.turn[i]
        if "ws" in cols_set:
            full["ws"] = s.get("ws") or ""
        if "src" in cols_set:
            full["src"] = s.get("src") or "workbuddy"
        if "is_sub" in cols_set:
            full["is_sub"] = bool(s.get("is_sub"))
        if "root" in cols_set:
            full["root"] = s.get("root") or ""
        return {k: full[k] for k in cols}

    def _build_from_dict(s, c):
        ts = c.get("ts") or 0
        pin = c.get("pin") or 0
        hit = c.get("hit") or 0
        if all_cols:
            return {
                "sid": s["id"], "seq": c.get("seq"), "ts": ts,
                "date": fmt_ts(ts, "%Y-%m-%d", ""),
                "model": _mod_info(c.get("model"))[0],
                "tool": c.get("tool") or "", "pin": pin, "hit": hit, "miss": pin - hit,
                "pout": c.get("pout") or 0, "credit": c.get("credit") or 0,
                "cost": round(call_cost(c), 4),
                "rate": (hit / pin) if pin else None,
                "turn": c.get("turn", 0), "ws": s.get("ws") or "",
                "src": s.get("src") or "workbuddy",
                "is_sub": bool(s.get("is_sub")), "root": s.get("root") or "",
            }
        full = {}
        if "sid" in cols_set:
            full["sid"] = s["id"]
        if "seq" in cols_set:
            full["seq"] = c.get("seq")
        if "ts" in cols_set:
            full["ts"] = ts
        if "date" in cols_set:
            full["date"] = fmt_ts(ts, "%Y-%m-%d", "")
        if "model" in cols_set:
            full["model"] = _mod_info(c.get("model"))[0]
        if "tool" in cols_set:
            full["tool"] = c.get("tool") or ""
        if "pin" in cols_set:
            full["pin"] = pin
        if "hit" in cols_set:
            full["hit"] = hit
        if "miss" in cols_set:
            full["miss"] = pin - hit
        if "pout" in cols_set:
            full["pout"] = c.get("pout") or 0
        if "credit" in cols_set:
            full["credit"] = c.get("credit") or 0
        if "cost" in cols_set:
            full["cost"] = round(call_cost(c), 4)
        if "rate" in cols_set:
            full["rate"] = (hit / pin) if pin else None
        if "turn" in cols_set:
            full["turn"] = c.get("turn", 0)
        if "ws" in cols_set:
            full["ws"] = s.get("ws") or ""
        if "src" in cols_set:
            full["src"] = s.get("src") or "workbuddy"
        if "is_sub" in cols_set:
            full["is_sub"] = bool(s.get("is_sub"))
        if "root" in cols_set:
            full["root"] = s.get("root") or ""
        return {k: full[k] for k in cols}

    def _sort_val_rc(s, rc, i):
        if sort_col == "credit":
            return rc.credit[i]
        if sort_col == "cost":
            return round(rc.cost[i] or 0.0, 4)
        if sort_col == "pin":
            return rc.pin[i]
        if sort_col == "hit":
            return rc.hit[i]
        if sort_col == "miss":
            return rc.pin[i] - rc.hit[i]
        if sort_col == "pout":
            return rc.pout[i]
        if sort_col == "ts":
            return rc.ts[i]
        if sort_col == "rate":
            pin = rc.pin[i]
            return (rc.hit[i] / pin) if pin else None
        if sort_col == "seq":
            return rc.seq[i]
        if sort_col == "turn":
            return rc.turn[i]
        if sort_col == "model":
            return _mod_info(rc.model[i])[0]
        if sort_col == "tool":
            return rc.tool[i]
        if sort_col == "date":
            return G.day_key(rc.ts[i])
        if sort_col == "sid":
            return s["id"]
        if sort_col == "ws":
            return s.get("ws") or ""
        if sort_col == "src":
            return s.get("src") or "workbuddy"
        if sort_col == "is_sub":
            return bool(s.get("is_sub"))
        return s.get("root") or ""

    def _sort_val_dict(s, c):
        if sort_col == "credit":
            return c.get("credit") or 0
        if sort_col == "cost":
            return round(call_cost(c), 4)
        if sort_col == "pin":
            return c.get("pin") or 0
        if sort_col == "hit":
            return c.get("hit") or 0
        if sort_col == "miss":
            return (c.get("pin") or 0) - (c.get("hit") or 0)
        if sort_col == "pout":
            return c.get("pout") or 0
        if sort_col == "ts":
            return c.get("ts") or 0
        if sort_col == "rate":
            pin = c.get("pin") or 0
            return ((c.get("hit") or 0) / pin) if pin else None
        if sort_col == "seq":
            return c.get("seq")
        if sort_col == "turn":
            return c.get("turn", 0)
        if sort_col == "model":
            return _mod_info(c.get("model"))[0]
        if sort_col == "tool":
            return c.get("tool") or ""
        if sort_col == "date":
            return fmt_ts(c.get("ts") or 0, "%Y-%m-%d", "")
        if sort_col == "sid":
            return s["id"]
        if sort_col == "ws":
            return s.get("ws") or ""
        if sort_col == "src":
            return s.get("src") or "workbuddy"
        if sort_col == "is_sub":
            return bool(s.get("is_sub"))
        return s.get("root") or ""

    end_off = off + lim

    if stream_rows and sort_col is None:
        total = 0
        for s in picked_sessions:
            rc = s.get("rows_c")
            if isinstance(rc, G.CallRows):
                n_calls = len(rc)
                if no_row_filter:
                    total += n_calls
                    continue
                c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                for i in range(n_calls):
                    ts = c_ts[i]
                    if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                        continue
                    if mf and _mod_info(c_mod[i])[1] != mf:
                        continue
                    if tf and tf not in c_tool[i].lower():
                        continue
                    total += 1
            else:
                calls = rc if rc is not None else STORE.get(s["id"])["calls"]
                if no_row_filter:
                    total += len(calls)
                    continue
                for c in calls:
                    ts = c.get("ts") or 0
                    if lo is not None or hi is not None:
                        try:
                            tsf = float(ts)
                        except (TypeError, ValueError):
                            tsf = 0.0
                        if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                            continue
                    if mf and _mod_info(c.get("model"))[1] != mf:
                        continue
                    if tf and tf not in (c.get("tool") or "").lower():
                        continue
                    total += 1
        exported = max(0, min(total, end_off) - off)

        def _row_iter():
            seen = 0
            for s in picked_sessions:
                if seen >= end_off:
                    break
                rc = s.get("rows_c")
                if isinstance(rc, G.CallRows):
                    n_calls = len(rc)
                    if no_row_filter and (seen + n_calls <= off):
                        seen += n_calls
                        continue
                    if no_row_filter:
                        lo_i = max(0, off - seen)
                        hi_i = min(n_calls, end_off - seen)
                        for i in range(lo_i, hi_i):
                            yield _build_from_rc(s, rc, i)
                        seen += n_calls
                        continue
                    c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                    for i in range(n_calls):
                        ts = c_ts[i]
                        if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                            continue
                        if mf and _mod_info(c_mod[i])[1] != mf:
                            continue
                        if tf and tf not in c_tool[i].lower():
                            continue
                        if off <= seen < end_off:
                            yield _build_from_rc(s, rc, i)
                        seen += 1
                        if seen >= end_off:
                            break
                else:
                    calls = rc if rc is not None else STORE.get(s["id"])["calls"]
                    n_calls = len(calls)
                    if no_row_filter and (seen + n_calls <= off):
                        seen += n_calls
                        continue
                    for c in calls:
                        if not no_row_filter:
                            ts = c.get("ts") or 0
                            if lo is not None or hi is not None:
                                try:
                                    tsf = float(ts)
                                except (TypeError, ValueError):
                                    tsf = 0.0
                                if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                                    continue
                            if mf and _mod_info(c.get("model"))[1] != mf:
                                continue
                            if tf and tf not in (c.get("tool") or "").lower():
                                continue
                        if off <= seen < end_off:
                            yield _build_from_dict(s, c)
                        seen += 1
                        if seen >= end_off:
                            break

        latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
        resp = {
            "ok": True,
            "data": _row_iter(),
            "meta": {"total": total, "offset": off, "limit": lim, "row_count": exported,
                     "ts_unit": "unix_ms", "date_tz": "server local time",
                     "fields": cols, "sort": None, "order": None, "sort_nulls": None,
                     "model_key": "providerData.model（全库统一展示名）",
                     "indexed_at": round(STORE._index_at, 3),
                     "source_mtime_max": round(latest, 3),
                     "data_as_of": fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
                     "refreshed": refresh},
        }
        return resp, 200

    total = 0
    rows = []
    if sort_col is not None:
        desc = (order == "desc")
        vals = []
        null_refs = []
        for s in picked_sessions:
            rc = s.get("rows_c")
            if isinstance(rc, G.CallRows):
                n_calls = len(rc)
                c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                for i in range(n_calls):
                    if not no_row_filter:
                        ts = c_ts[i]
                        if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                            continue
                        if mf and _mod_info(c_mod[i])[1] != mf:
                            continue
                        if tf and tf not in c_tool[i].lower():
                            continue
                    sv = _sort_val_rc(s, rc, i)
                    if sv is None:
                        null_refs.append((True, s, rc, i))
                    else:
                        vals.append((sv, -total if desc else total, True, s, rc, i))
                    total += 1
            else:
                calls = rc if rc is not None else STORE.get(s["id"])["calls"]
                for c in calls:
                    if not no_row_filter:
                        ts = c.get("ts") or 0
                        if lo is not None or hi is not None:
                            try:
                                tsf = float(ts)
                            except (TypeError, ValueError):
                                tsf = 0.0
                            if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                                continue
                        if mf and _mod_info(c.get("model"))[1] != mf:
                            continue
                        if tf and tf not in (c.get("tool") or "").lower():
                            continue
                    sv = _sort_val_dict(s, c)
                    if sv is None:
                        null_refs.append((False, s, None, c))
                    else:
                        vals.append((sv, -total if desc else total, False, s, None, c))
                    total += 1
        need = end_off
        if need <= len(vals):
            picked_v = heapq.nlargest(need, vals) if desc else heapq.nsmallest(need, vals)
            page_refs = [(t[2], t[3], t[4], t[5]) for t in picked_v[off:end_off]]
        else:
            vals.sort(reverse=desc)
            combined = [(t[2], t[3], t[4], t[5]) for t in vals]
            combined.extend(null_refs)
            page_refs = combined[off:end_off]
        rows = [_build_from_rc(s, rc, obj) if is_rc else _build_from_dict(s, obj)
                for is_rc, s, rc, obj in page_refs]
    else:
        for s in picked_sessions:
            rc = s.get("rows_c")
            if isinstance(rc, G.CallRows):
                n_calls = len(rc)
                if no_row_filter and (total >= end_off or total + n_calls <= off):
                    total += n_calls
                    continue
                if no_row_filter:
                    lo_i = max(0, off - total)
                    hi_i = min(n_calls, end_off - total)
                    for i in range(lo_i, hi_i):
                        rows.append(_build_from_rc(s, rc, i))
                    total += n_calls
                    continue
                c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
                for i in range(n_calls):
                    ts = c_ts[i]
                    if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                        continue
                    if mf and _mod_info(c_mod[i])[1] != mf:
                        continue
                    if tf and tf not in c_tool[i].lower():
                        continue
                    if off <= total < end_off:
                        rows.append(_build_from_rc(s, rc, i))
                    total += 1
            else:
                calls = rc if rc is not None else STORE.get(s["id"])["calls"]
                n_calls = len(calls)
                if no_row_filter and (total >= end_off or total + n_calls <= off):
                    total += n_calls
                    continue
                for c in calls:
                    if not no_row_filter:
                        ts = c.get("ts") or 0
                        if lo is not None or hi is not None:
                            try:
                                tsf = float(ts)
                            except (TypeError, ValueError):
                                tsf = 0.0
                            if (lo is not None and tsf < lo) or (hi is not None and tsf > hi):
                                continue
                        if mf and _mod_info(c.get("model"))[1] != mf:
                            continue
                        if tf and tf not in (c.get("tool") or "").lower():
                            continue
                    if off <= total < end_off:
                        rows.append(_build_from_dict(s, c))
                    total += 1

    q_next = dict((k, v) for k, v in q.items() if k != "refresh")
    resp = paged(rows, total, off, lim, "/api/analytics/calls", q_next)
    latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
    resp["meta"].update({"ts_unit": "unix_ms", "date_tz": "server local time",
                         "fields": cols,
                         "sort": sort_col,
                         "order": order if sort_col else None,
                         "sort_nulls": "last" if sort_col else None,
                         "model_key": "providerData.model（全库统一展示名）",
                         "indexed_at": round(STORE._index_at, 3),
                         "source_mtime_max": round(latest, 3),
                         "data_as_of": fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
                         "row_count": len(rows),
                         "refreshed": refresh})
    return resp, 200


def analytics_calls(q):
    """跨会话扁平调用宽表，返回 (信封, HTTP 状态码)。

    只读内存索引；过滤下推到会话级，且只物化 [offset, offset+limit) 这一段，
    因此序列化开销随 limit 走而不是随全库调用数走。total 是过滤后的命中数。
    """
    return _analytics_calls_env(q)


def _export_cell(v):
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    return v


def _csv_chunks(rows, cols):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    yield ("\ufeff" + buf.getvalue()).encode("utf-8")
    buf.seek(0)
    buf.truncate(0)
    n = 0
    for r in rows:
        w.writerow([_export_cell(r.get(c)) for c in cols])
        n += 1
        if n >= 500:
            yield buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate(0)
            n = 0
    tail = buf.getvalue()
    if tail:
        yield tail.encode("utf-8")


def _jsonl_chunks(rows):
    buf = []
    for r in rows:
        buf.append(json.dumps(r, ensure_ascii=False, default=str,
                              separators=(",", ":")))
        if len(buf) >= 200:
            yield ("\n".join(buf) + "\n").encode("utf-8")
            buf = []
    if buf:
        yield ("\n".join(buf) + "\n").encode("utf-8")


def analytics_export(q, fmt):
    """宽表 csv / jsonl 流式导出，返回 (状态码, ctype, 分块迭代器或错误体, 响应头)。"""
    q2 = dict((k, v) for k, v in q.items() if k != "format")
    resp, st = _analytics_calls_env(q2, max_limit=ANALYTICS_EXPORT_MAX,
                                    default_limit=ANALYTICS_EXPORT_MAX,
                                    stream_rows=True)
    if st != 200:
        return json_bytes(resp, st)
    rows, meta = resp["data"], resp["meta"]
    cols = meta["fields"]
    total = meta["total"]
    exported = meta.get("row_count") if hasattr(rows, "__next__") else len(rows)
    truncated = (meta.get("offset") or 0) + exported < total
    ts = time.strftime("%Y%m%d-%H%M%S")
    headers = (
        ("Content-Disposition",
         'attachment; filename="token-trace-calls-%s.%s"' % (ts, fmt)),
        ("X-Total-Count", str(total)),
        ("X-Export-Count", str(exported)),
        ("X-Export-Truncated", "true" if truncated else "false"),
        ("X-Export-Max", str(ANALYTICS_EXPORT_MAX)),
    )
    if fmt == "csv":
        return 200, "text/csv; charset=utf-8", _csv_chunks(rows, cols), headers
    return (200, "application/x-ndjson; charset=utf-8",
            _jsonl_chunks(rows), headers)


def _agg_week_key(day):
    """YYYY-MM-DD -> 所在周周一日期（周一为一周起点）。"""
    if not day:
        return ""
    try:
        d = datetime.date.fromisoformat(day)
    except ValueError:
        return ""
    return (d - datetime.timedelta(days=d.weekday())).isoformat()


def _agg_hour_key(ts):
    """调用 ts -> 本地小时键 YYYY-MM-DD HH:00；无效值返回空串。"""
    if type(ts) is int and 100_000_000_000 < ts < 32_503_680_000_000:
        try:
            return time.strftime("%Y-%m-%d %H:00", time.localtime(ts / 1000.0))
        except (OverflowError, OSError, ValueError):
            return ""
    return fmt_ts(ts, "%Y-%m-%d %H:00", "")


def _agg_metrics_dict(g):
    calls, pin, hit, pout, cr, cost, unp = g
    return {
        "calls": calls, "pin": pin, "hit": hit, "miss": pin - hit,
        "pout": pout, "credit": round(cr, 6), "cost": round(cost, 6),
        "unpriced": unp,
        "rate": (hit / pin) if pin else None,
        "avg_pin": (pin / calls) if calls else None,
    }


def _agg_slice_env(cached, by_dims, off, lim, refresh):
    ksorted, groups, meta_base = cached
    total_groups = len(ksorted)
    rows = []
    for k in ksorted[off:off + lim]:
        row = dict(zip(by_dims, k))
        row.update(_agg_metrics_dict(groups[k]))
        rows.append(row)
    meta = dict(meta_base)
    meta["offset"] = off
    meta["limit"] = lim
    meta["has_more"] = off + len(rows) < total_groups
    meta["truncated"] = len(rows) < total_groups
    meta["refreshed"] = refresh
    return env(rows, **meta)


def analytics_aggregate(q):
    """服务端分组聚合，返回 (信封, HTTP 状态码)。

    把宽表 /api/analytics/calls 的聚合下推：一次遍历内存行并分组，避免客户端
    翻页拉全量再聚合。from/to 筛的是**调用 ts**（与宽表一致；不同于 /api/stats
    按会话 mtime 筛整段会话）。rows 按分组键字典序升序；limit 只截断 rows，
    meta.totals 始终是过滤后的全量合计，meta.total_groups / truncated 说明截断。
    """
    raw_from = qstr(q, "from").strip()
    raw_to = qstr(q, "to").strip()
    try:
        lo = _parse_bound(raw_from)
        hi = _parse_bound(raw_to, end=True)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, 400
    if lo is not None and hi is not None and lo > hi:
        return {"ok": False, "error": "from must not be later than to"}, 400

    by_raw = qstr(q, "by", "day,model")
    by_dims = []
    for tok in by_raw.split(","):
        d = tok.strip()
        if d not in AGG_DIMS or d in by_dims:
            return ({"ok": False,
                     "error": "invalid by: %s (allowed: %s)"
                              % (by_raw, ",".join(AGG_DIMS))}, 400)
        by_dims.append(d)
    if not by_dims:
        return {"ok": False, "error": "by must not be empty"}, 400

    def _flag(key, allow_none=False):
        raw = qstr(q, key).strip().lower()
        if raw in ("", "any"):
            return (None, "") if allow_none else (False, "")
        if raw in ("1", "true", "yes"):
            return True, ""
        if raw in ("0", "false", "no"):
            return False, ""
        return None, "invalid %s (expected 1/0/true/false)" % key

    is_sub_f, err = _flag("is_sub", allow_none=True)
    if err:
        return {"ok": False, "error": err}, 400
    billed_only, err = _flag("billed_only")
    if err:
        return {"ok": False, "error": err}, 400

    refresh = qstr(q, "refresh") == "1"
    mf = G.canon_model(qstr(q, "model").strip())
    wf = qstr(q, "ws").strip().lower()
    tf = qstr(q, "tool").strip().lower()
    src_f = qstr(q, "src").strip()
    sid_f = qstr(q, "sid").strip()
    lim = min(AGG_MAX_LIMIT, qint(q, "limit", AGG_DEFAULT_LIMIT, 1))
    off = qint(q, "offset", 0, 0)

    # 缓存键不含 (off, lim)：翻页直接复用同一份分组表并切片，避免重算全库。
    ckey = (tuple(by_dims), lo, hi, mf, wf, tf, src_f, sid_f,
            is_sub_f, billed_only)
    sessions = STORE.sessions(refresh=refresh)
    scope = PUBLIC_VIEW.get()
    if sid_f and scope is not None and any(
            s["id"] == sid_f and scope["rules"].enabled(s)
            for s in STORE.sessions(all_sessions=True)):
        return {"ok": False, "error": "unknown session: " + sid_f}, 404
    if not refresh:
        with _API_CACHE_LOCK:
            ent = _AGG_CACHE.get(ckey)
            if ent is not None and ent[0] is sessions and ent[1] == len(sessions):
                _AGG_CACHE.move_to_end(ckey)
                return _agg_slice_env(ent[2], by_dims, off, lim, False), 200

    by_set = set(by_dims)
    need_day = "day" in by_set
    need_week = "week" in by_set
    need_hour = "hour" in by_set
    need_model = "model" in by_set
    mod_cache = {}
    unpriced_cache = {}
    week_cache = {}
    hour_cache = {}
    canon_fn = G.canon_model
    disp_fn = display_model
    cost_fn = pricing.cost_cny

    def _hour_fast(ts):
        if type(ts) is int and 100_000_000_000 < ts < 32_503_680_000_000:
            bk = ts // 900_000
            hv = hour_cache.get(bk)
            if hv is None:
                hv = hour_cache[bk] = _agg_hour_key(ts)
            return hv
        return _agg_hour_key(ts)

    def _mod_info(raw_m):
        v = mod_cache.get(raw_m)
        if v is None:
            dm = disp_fn(raw_m)
            v = (dm, canon_fn(dm))
            mod_cache[raw_m] = v
        return v

    groups = {}
    # totals 各列：calls / pin / hit / pout / credit / cost / unpriced
    tot = [0, 0, 0, 0, 0.0, 0.0, 0]
    fallback_sessions = 0
    for s in sessions:
        s_src = s.get("src") or "workbuddy"
        if src_f and s_src != src_f:
            continue
        s_id = s["id"]
        if sid_f and s_id != sid_f:
            continue
        s_sub = bool(s.get("is_sub"))
        if is_sub_f is not None and s_sub != is_sub_f:
            continue
        s_ws = s.get("ws") or ""
        if wf and wf not in s_ws.lower():
            continue
        if not _session_may_hit(s, lo, hi):
            continue
        rc = s.get("rows_c")
        if isinstance(rc, G.CallRows):
            n_calls = len(rc)
            c_pin, c_hit, c_pout = rc.pin, rc.hit, rc.pout
            c_ts, c_mod, c_tool = rc.ts, rc.model, rc.tool
            c_cr, c_cost = rc.credit, rc.cost
            for i in range(n_calls):
                ts = c_ts[i]
                if (lo is not None and ts < lo) or (hi is not None and ts > hi):
                    continue
                raw_m = c_mod[i]
                if mf:
                    dm, cm = _mod_info(raw_m)
                    if cm != mf:
                        continue
                else:
                    dm = None
                tool = c_tool[i]
                if tf and tf not in tool.lower():
                    continue
                cr = c_cr[i]
                cost = c_cost[i]
                if billed_only and not (cr > 0 or cost > 0):
                    continue
                pin, hit, pout = c_pin[i], c_hit[i], c_pout[i]
                unp = unpriced_cache.get(raw_m)
                if unp is None:
                    unp = cost_fn(raw_m, 0, 0, 0) is None
                    unpriced_cache[raw_m] = unp
                if need_model and dm is None:
                    dm = _mod_info(raw_m)[0]
                dk = G.day_key(ts) if (need_day or need_week) else ""
                wk = ""
                if need_week:
                    wk = week_cache.get(dk)
                    if wk is None:
                        wk = week_cache[dk] = _agg_week_key(dk)
                hr = _hour_fast(ts) if need_hour else ""
                parts = []
                for d in by_dims:
                    if d == "day":
                        parts.append(dk)
                    elif d == "week":
                        parts.append(wk)
                    elif d == "hour":
                        parts.append(hr)
                    elif d == "model":
                        parts.append(dm)
                    elif d == "ws":
                        parts.append(s_ws)
                    elif d == "tool":
                        parts.append(tool)
                    elif d == "src":
                        parts.append(s_src)
                    else:
                        parts.append(s_sub)
                gk = tuple(parts)
                g = groups.get(gk)
                if g is None:
                    g = groups[gk] = [0, 0, 0, 0, 0.0, 0.0, 0]
                g[0] += 1
                g[1] += pin
                g[2] += hit
                g[3] += pout
                g[4] += cr
                g[5] += cost
                if unp:
                    g[6] += 1
                tot[0] += 1
                tot[1] += pin
                tot[2] += hit
                tot[3] += pout
                tot[4] += cr
                tot[5] += cost
                if unp:
                    tot[6] += 1
            continue
        if rc is not None:
            calls = rc
        else:
            calls = STORE.get(s_id)["calls"]
            fallback_sessions += 1
        for c in calls:
            ts = c.get("ts") or 0
            if lo is not None or hi is not None:
                try:
                    tsf = float(ts)
                except (TypeError, ValueError):
                    tsf = 0.0
                if ((lo is not None and tsf < lo)
                        or (hi is not None and tsf > hi)):
                    continue
            raw_m = c.get("model") or ""
            if mf:
                dm, cm = _mod_info(raw_m)
                if cm != mf:
                    continue
            else:
                dm = None
            tool = c.get("tool") or ""
            if tf and tf not in tool.lower():
                continue
            pin = int(c.get("pin") or 0)
            hit = int(c.get("hit") or 0)
            pout = int(c.get("pout") or 0)
            cr = float(c.get("credit") or 0)
            cost = cost_fn(raw_m, pin, hit, pout) or 0.0
            if billed_only and not (cr > 0 or cost > 0):
                continue
            unp = unpriced_cache.get(raw_m)
            if unp is None:
                unp = cost_fn(raw_m, 0, 0, 0) is None
                unpriced_cache[raw_m] = unp
            if need_model and dm is None:
                dm = _mod_info(raw_m)[0]
            dk = G.day_key(ts) if (need_day or need_week) else ""
            wk = ""
            if need_week:
                wk = week_cache.get(dk)
                if wk is None:
                    wk = week_cache[dk] = _agg_week_key(dk)
            hr = _hour_fast(ts) if need_hour else ""
            parts = []
            for d in by_dims:
                if d == "day":
                    parts.append(dk)
                elif d == "week":
                    parts.append(wk)
                elif d == "hour":
                    parts.append(hr)
                elif d == "model":
                    parts.append(dm)
                elif d == "ws":
                    parts.append(s_ws)
                elif d == "tool":
                    parts.append(tool)
                elif d == "src":
                    parts.append(s_src)
                else:
                    parts.append(s_sub)
            gk = tuple(parts)
            g = groups.get(gk)
            if g is None:
                g = groups[gk] = [0, 0, 0, 0, 0.0, 0.0, 0]
            g[0] += 1
            g[1] += pin
            g[2] += hit
            g[3] += pout
            g[4] += cr
            g[5] += cost
            if unp:
                g[6] += 1
            tot[0] += 1
            tot[1] += pin
            tot[2] += hit
            tot[3] += pout
            tot[4] += cr
            tot[5] += cost
            if unp:
                tot[6] += 1

    ksorted = sorted(groups)
    total_groups = len(ksorted)
    latest = max((x.get("mtime") or 0) for x in sessions) if sessions else 0
    meta_base = {
        "by": list(by_dims),
        "total_groups": total_groups,
        "totals": _agg_metrics_dict(tot),
        "units": AGG_UNITS,
        "fields": ["calls", "pin", "hit", "miss", "pout", "credit",
                   "cost", "unpriced", "rate", "avg_pin"],
        "scope": {
            "filters": {"src": src_f, "ws": wf, "model": mf, "tool": tf,
                        "sid": sid_f, "is_sub": is_sub_f,
                        "billed_only": billed_only,
                        "from": raw_from, "to": raw_to},
            "time_field": "call ts (server local date, inclusive)",
            "call_time_filtered": True,
            "session_time_filtered": False,
            "note": ("from/to filter individual calls by ts; /api/stats "
                     "from/to filter whole sessions by mtime instead"),
        },
        "ts_unit": "unix_ms",
        "date_tz": "server local time",
        "week_start": "monday",
        "hour_format": "YYYY-MM-DD HH:00 (server local time)",
        "model_key": "providerData.model（全库统一展示名）",
        "fallback_sessions": fallback_sessions,
        "degraded": fallback_sessions > 0,
        "indexed_at": round(STORE._index_at, 3),
        "source_mtime_max": round(latest, 3),
        "data_as_of": fmt_ts(latest * 1000, "%Y-%m-%d %H:%M:%S", ""),
    }
    cached = (ksorted, groups, meta_base)
    with _API_CACHE_LOCK:
        ent = _AGG_CACHE.get(ckey)
        if ent is not None and ent[0] is sessions and ent[1] == len(sessions):
            _AGG_CACHE.move_to_end(ckey)
            return _agg_slice_env(ent[2], by_dims, off, lim, refresh), 200
        _AGG_CACHE[ckey] = (sessions, len(sessions), cached)
        _AGG_CACHE.move_to_end(ckey)
        while len(_AGG_CACHE) > _AGG_CACHE_MAX:
            _AGG_CACHE.popitem(last=False)
    return _agg_slice_env(cached, by_dims, off, lim, refresh), 200


_ANALYTICS_COLUMN_SCHEMA = {
    "sid": ("str", "-", False, "会话 id（jsonl 文件名）"),
    "seq": ("int", "-", False, "会话内调用序号，从 1 起"),
    "ts": ("int", "unix_ms", False, "调用真实时间；异常/缺失为 0"),
    "date": ("str", "YYYY-MM-DD", False, "ts 在服务器本地时区的日期；异常为 \"\""),
    "model": ("str", "-", False, "全库统一展示名；未知模型为空串"),
    "tool": ("str", "-", False, "工具名；模型最终回答为「最终回答」"),
    "pin": ("int", "tokens", False, "输入 token"),
    "hit": ("int", "tokens", False, "缓存命中 token"),
    "miss": ("int", "tokens", False, "未命中 token = pin - hit"),
    "pout": ("int", "tokens", False, "输出 token"),
    "credit": ("float", "points (WorkBuddy only)", False, "本次调用积分（WorkBuddy 口径）"),
    "cost": ("float", "CNY (list-price estimate)", False, "全平台刊例价估算成本"),
    "rate": ("float", "ratio 0-1", True, "hit / pin；pin=0 时为 null"),
    "turn": ("int", "-", False, "所属轮次"),
    "ws": ("str", "-", False, "工作区路径"),
    "src": ("str", "-", False, "数据来源平台"),
    "is_sub": ("bool", "-", False, "是否子代理会话"),
    "root": ("str", "-", False, "父会话 rootRequestId；主会话为空串"),
}
_AGG_DIM_SCHEMA = {
    "day": ("str", "YYYY-MM-DD (server local date)"),
    "week": ("str", "YYYY-MM-DD (Monday of the week)"),
    "hour": ("str", "YYYY-MM-DD HH:00 (server local time)"),
    "model": ("str", "display model name"),
    "ws": ("str", "workspace path"),
    "tool": ("str", "tool name"),
    "src": ("str", "data source platform"),
    "is_sub": ("bool", "subagent flag"),
}
_AGG_METRIC_TYPES = {
    "calls": ("int", False),
    "pin": ("int", False),
    "hit": ("int", False),
    "miss": ("int", False),
    "pout": ("int", False),
    "credit": ("float", False),
    "cost": ("float", False),
    "unpriced": ("int", False),
    "rate": ("float", True),
    "avg_pin": ("float", True),
}
_RANK_BLOCK_SCHEMA = {
    "rank": ("int", "-", False, "筛选排序后的全局名次，从 1 起"),
    "sid": ("str", "-", False, "来源会话 id"),
    "title": ("str", "-", False, "来源会话标题"),
    "idx": ("int", "-", False, "块号（上下文块下标）"),
    "kind": ("str", "-", False, "块种类"),
    "label": ("str", "-", False, "块标签"),
    "ts": ("int", "unix_ms", False, "块写入时间"),
    "day": ("str", "YYYY-MM-DD", False, "块写入本地日期"),
    "est": ("int", "tokens (estimate)", False, "块原文估算 token"),
    "users": ("int", "count", False, "被后续调用携带次数"),
    "product": ("int", "tokens*count", False, "est * users"),
    "metric": ("int", "depends on sort", False, "当前排序键对应的数值"),
    "share": ("float", "ratio 0-1", False, "metric / meta.totals.max_metric"),
    "src": ("str", "-", False, "数据来源平台"),
}
_RANK_CALL_SCHEMA = {
    "rank": ("int", "-", False, "筛选排序后的全局名次，从 1 起"),
    "sid": ("str", "-", False, "来源会话 id"),
    "title": ("str", "-", False, "来源会话标题"),
    "seq": ("int", "-", False, "会话内调用序号"),
    "model": ("str", "-", False, "模型展示名"),
    "model_key": ("str", "-", False, "模型归一键（k= 筛选与分组使用）"),
    "tool": ("str", "-", False, "工具名"),
    "ts": ("int", "unix_ms", False, "调用时间"),
    "day": ("str", "YYYY-MM-DD", False, "调用本地日期"),
    "pin": ("int", "tokens", False, "输入 token"),
    "pout": ("int", "tokens", False, "输出 token"),
    "total": ("int", "tokens", False, "pin + pout"),
    "turn": ("int", "-", False, "所属轮次"),
    "metric": ("int", "tokens", False, "当前排序键对应的数值"),
    "share": ("float", "ratio 0-1", False, "metric / meta.totals.max_metric"),
    "src": ("str", "-", False, "数据来源平台"),
}


def _schema_columns(spec):
    return {
        k: {"type": t, "unit": u, "nullable": nb, "desc": d}
        for k, (t, u, nb, d) in spec.items()
    }


def schema_doc():
    """机器可读字段字典：列 / 维度 / 指标的类型、单位、可空与端点清单。"""
    return {
        "api_version": APP_VERSION,
        "ts_unit": "unix_ms",
        "date_tz": "server local time",
        "fields": {
            "analytics_calls": {
                "columns": _schema_columns(_ANALYTICS_COLUMN_SCHEMA),
                "sortable": list(ANALYTICS_FIELDS),
                "filterable": ["from", "to", "model", "ws", "tool", "sid",
                               "src", "refresh", "fields", "sort", "order",
                               "offset", "limit"],
            },
            "analytics_aggregate": {
                "dimensions": {
                    k: {"type": t, "format": f}
                    for k, (t, f) in _AGG_DIM_SCHEMA.items()
                },
                "metrics": {
                    k: {"type": _AGG_METRIC_TYPES[k][0], "unit": AGG_UNITS[k],
                        "nullable": _AGG_METRIC_TYPES[k][1]}
                    for k in AGG_UNITS
                },
                "filterable": ["by", "from", "to", "model", "ws", "tool",
                               "src", "sid", "is_sub", "billed_only",
                               "offset", "limit", "refresh"],
            },
            "rank": {
                "block": {"row": _schema_columns(_RANK_BLOCK_SCHEMA)},
                "call": {"row": _schema_columns(_RANK_CALL_SCHEMA)},
            },
            "stats": {"units": STATS_UNITS},
        },
        "endpoints": [
            {"route": r["route"], "doc": r["doc"]}
            for r in ROUTE_SPEC if r["kind"] == "api"
        ],
    }


def json_bytes(obj, status=200):
    return status, "application/json; charset=utf-8", json.dumps(
        obj, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8")


_API_SESSIONS_CACHE = OrderedDict()
_API_STATS_CACHE = OrderedDict()
_API_CACHE_LOCK = threading.Lock()
_API_SESSIONS_CACHE_MAX = 16
_API_SESSIONS_CACHE_BYTES = 8 * 1024 * 1024   # 总字节预算；超限按最旧条目逐出
_API_STATS_CACHE_MAX = 24

# /api/stats 的字段量纲字典：机器可读，避免调用方靠字段名猜单位。
# 嵌套字段用 dotted / [] 路径；costly_blocks[].cost 是 token·次估算，不是元。
STATS_UNITS = {
    "sessions": "count",
    "workspaces": "count",
    "calls": "count",
    "turns": "count",
    "blocks": "count",
    "compactions": "count",
    "unpriced": "count",
    "chars": "chars",
    "visible_peak_sum": "chars",
    "pin": "tokens",
    "hit": "tokens",
    "miss": "tokens",
    "pout": "tokens",
    "wb_miss": "tokens (WorkBuddy only)",
    "credit": "points (WorkBuddy only)",
    "rate": "ratio 0-1",
    "unit_miss": "points per 10k miss tokens (WorkBuddy only)",
    "cost": "CNY (list-price estimate)",
    "cost_fresh": "CNY (list-price estimate)",
    "cost_cache": "CNY (list-price estimate)",
    "cost_out": "CNY (list-price estimate)",
    "unit_cost_miss": "CNY per 10k miss tokens (list-price estimate)",
    "compose.*": "chars",
    "tools.*.calls": "count",
    "tools.*.pin": "tokens",
    "tools.*.hit": "tokens",
    "tools.*.pout": "tokens",
    "tools.*.fresh": "tokens",
    "tools.*.cost": "CNY (list-price estimate)",
    "cold[].ts": "unix_ms",
    "cold[].pin": "tokens",
    "cold[].hit": "tokens",
    "cold[].rate": "ratio 0-1",
    "cold[].credit": "points (WorkBuddy only)",
    "cold[].cost": "CNY (list-price estimate)",
    "top_calls[].pin": "tokens",
    "top_calls[].rate": "ratio 0-1",
    "top_calls[].credit": "points (WorkBuddy only)",
    "top_calls[].cost": "CNY (list-price estimate)",
    "top_blocks[].chars": "chars",
    "costly_blocks[].est": "tokens (estimated per call)",
    "costly_blocks[].users": "count (calls carrying the block)",
    "costly_blocks[].cost": "tokens*count estimate (NOT CNY)",
    "costly_blocks[].carry_tokens": "same as costly_blocks[].cost",
}


def _public_session_view(s, fields=None, compact=False):
    """公开会话字段视图：去掉内部行表/摘要，可按 fields 投影或 compact 去重字段。"""
    item = {k: v for k, v in s.items() if k not in _PUBLIC_SESSION_SKIP}
    if fields is not None:
        return {k: item[k] for k in fields if k in item}
    if compact:
        item.pop("days", None)
        item.pop("day_models", None)
    return item


def _diagnose_new_blocks(d, idx, prev_idx):
    """骤降点新增块估算：当前可见区间减去上次计费调用的可见区间，按块 e 取前 3。

    调用级 miss 是整次调用一个数，无法严格归因到单块；这里只给估算并标明口径。
    """
    import heapq
    ctx = d["ctx"]
    calls = d["calls"]
    n = len(ctx)
    c = calls[idx]
    lo = max(0, min(int(c.get("vf") or 0), n))
    hi = max(lo, min(int(c.get("ctxN") or 0), n))
    plo = phi = 0
    if prev_idx is not None:
        pc = calls[prev_idx]
        plo = max(0, min(int(pc.get("vf") or 0), n))
        phi = max(plo, min(int(pc.get("ctxN") or 0), n))

    def _candidates():
        for i in range(lo, hi):
            if prev_idx is not None and plo <= i < phi:
                continue
            b = ctx[i]
            est = b.get("e") or (b["n"] // 3)
            yield (est, -i, i, b)

    out = []
    for est, _neg, i, b in heapq.nlargest(3, _candidates(),
                                          key=lambda x: (x[0], x[1])):
        out.append({"idx": i, "kind": b["k"], "label": b["l"],
                    "chars": int(b["n"]), "est": int(est),
                    "est_basis": "e" if b.get("e") else "n//3"})
    return out


def _diagnose_drop(d):
    """detail=1：最近一次冷启动骤降（没有则最近一次计费调用）的新增块估算。"""
    calls = d["calls"]
    cold = d.get("cold") or []
    t = None
    is_cold = False
    if cold:
        t = cold[-1]
        is_cold = True
    else:
        for i in range(len(calls) - 1, -1, -1):
            if calls[i].get("pin"):
                t = i
                break
    if t is None:
        return None
    c = calls[t]
    p = None
    for i in range(t - 1, -1, -1):
        if calls[i].get("pin"):
            p = i
            break
    rate = (c["hit"] / c["pin"]) if c.get("pin") else None
    prev_rate = None
    if p is not None and calls[p].get("pin"):
        prev_rate = calls[p]["hit"] / calls[p]["pin"]
    return {
        "seq": int(c.get("seq") or (t + 1)),
        "is_cold": is_cold,
        "rate": rate,
        "prev_rate": prev_rate,
        "delta": (rate - prev_rate)
                 if (rate is not None and prev_rate is not None) else None,
        "new_blocks": _diagnose_new_blocks(d, t, p),
        "estimated": True,
        "method": "按当前可见区间相对上一次计费调用新增的块，以块 e（缺失用 n//3）"
                  "降序取前 3；调用级 miss 无法逐块严格归因",
    }


def session_diagnose(sid, detail=False):
    """GET /api/s/<sid>/diagnose：detail=0 纯内存（0 次 STORE.get），detail=1 才解析全文。"""
    try:
        s = STORE.by_id(sid)
    except (KeyError, ValueError):
        return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
    d = None
    store_get = 0
    if detail:
        try:
            d = STORE.get(sid)
            store_get += 1
        except (KeyError, ValueError):
            return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        s = d["s"]
        dig = G.session_summary(d["ctx"], d["calls"], d["meta"], d["turns"],
                                sid, s.get("ws") or "")
    else:
        dig = s.get("digest") or STORE.digest(sid)

    pin0 = int(s.get("pin") or 0)
    hit0 = int(s.get("hit") or 0)
    calls0 = int(s.get("calls") or 0)
    if dig is not None:
        pin = int(dig.get("pin") or 0)
        hit = int(dig.get("hit") or 0)
        dcalls = int(dig.get("calls") or 0)
        stats = {
            "calls": dcalls,
            "turns": int(dig.get("turns") or 0),
            "blocks": int(dig.get("blocks") or 0),
            "chars": int(dig.get("chars") or 0),
            "pin": pin, "hit": hit,
            "miss": int(dig.get("miss", pin - hit)),
            "pout": int(dig.get("pout") or 0),
            "credit": dig.get("credit") or 0.0,
            "cost": dig.get("cost") or 0.0,
            "rate": (hit / pin) if pin else 0.0,
            "avg_pin": (pin / dcalls) if dcalls else None,
            "unpriced": int(dig.get("unpriced") or 0),
            "visible_peak": int(dig.get("visible_peak") or 0),
            "compactions": int(dig.get("compactions") or 0),
            "cost_fresh": dig.get("cost_fresh") or 0.0,
            "cost_cache": dig.get("cost_cache") or 0.0,
            "cost_out": dig.get("cost_out") or 0.0,
        }
    else:
        stats = {
            "calls": calls0, "turns": int(s.get("turns") or 0),
            "blocks": None, "chars": None,
            "pin": pin0, "hit": hit0,
            "miss": int(s.get("miss", pin0 - hit0)),
            "pout": int(s.get("pout") or 0),
            "credit": s.get("credit") or 0.0,
            "cost": s.get("cost") or 0.0,
            "rate": (hit0 / pin0) if pin0 else 0.0,
            "avg_pin": (pin0 / calls0) if calls0 else None,
            "unpriced": None, "visible_peak": None, "compactions": None,
            "cost_fresh": None, "cost_cache": None, "cost_out": None,
        }

    rc = s.get("rows_c")
    has_rows = isinstance(rc, G.CallRows)
    found = []
    if has_rows:
        for i in range(len(rc.pin) - 1, -1, -1):
            if rc.pin[i]:
                found.append(i)
                if len(found) == 2:
                    break
    elif detail and d is not None:
        for i in range(len(d["calls"]) - 1, -1, -1):
            if d["calls"][i].get("pin"):
                found.append(i)
                if len(found) == 2:
                    break
    last_seq = prev_seq = None
    last_rate = prev_rate = None
    last_model = None
    if found:
        if has_rows:
            i = found[0]
            last_seq = int(rc.seq[i])
            last_rate = rc.hit[i] / rc.pin[i]
            last_model = display_model(rc.model[i]) if rc.model[i] else ""
            if len(found) > 1:
                j = found[1]
                prev_seq = int(rc.seq[j])
                prev_rate = rc.hit[j] / rc.pin[j]
        else:
            i = found[0]
            c = d["calls"][i]
            last_seq = int(c.get("seq") or (i + 1))
            last_rate = c["hit"] / c["pin"]
            last_model = display_model(c.get("model") or "")
            if len(found) > 1:
                j = found[1]
                pc = d["calls"][j]
                prev_seq = int(pc.get("seq") or (j + 1))
                prev_rate = pc["hit"] / pc["pin"]
    delta = (last_rate - prev_rate) if (last_rate is not None
                                       and prev_rate is not None) else None

    cold_all = dig.get("cold") if dig is not None else None
    payload = {
        "session": _public_session_view(s, compact=True),
        "stats": stats,
        "cache": {"last_seq": last_seq, "prev_seq": prev_seq,
                  "last_model": last_model,
                  "last_rate": last_rate, "prev_rate": prev_rate,
                  "delta": delta},
        "cold_calls": (None if cold_all is None else cold_all[-20:]),
        "cold_total": (None if cold_all is None else len(cold_all)),
        "top_calls": (dig.get("top_calls") if dig is not None else None),
        "top_blocks": (dig.get("top_blocks") if dig is not None else None),
        "costly_blocks": (dig.get("costly_blocks") if dig is not None else None),
        "data_quality": {"digest": dig is not None, "rows_c": has_rows,
                         "full": bool(detail), "store_get": store_get,
                         "degraded": bool(dig is None or not has_rows)},
    }
    if detail:
        payload["compaction_view"] = compact_rows(d)
        payload["drop"] = _diagnose_drop(d)
    return json_bytes(env(payload, detail=1 if detail else 0,
                          source="full" if detail else "digest+rows_c"))


def _parse_date_filter(q):
    """解析 from/to 的 YYYY-MM-DD；返回 (dfrom, dto, err)。"""
    raw_from = qstr(q, "from").strip()
    raw_to = qstr(q, "to").strip()
    dfrom = _norm_date(raw_from)
    dto = _norm_date(raw_to)
    if (raw_from and not dfrom) or (raw_to and not dto):
        return "", "", "invalid date (expected YYYY-MM-DD)"
    if dfrom and dto and dfrom > dto:
        return "", "", "from must not be later than to"
    return dfrom, dto, ""


def api_route(path, q):
    if path == "/api/health":
        # 探活严格非阻塞：既不等全量 deep，也不在冷启动首访时同步跑 4s 轻索引，
        # 避免打爆启动器（如 start.ps1 的 2s 超时）与健康检查探针。
        snap, deep_ready, cached_n, digest_n, cap, plan = STORE.health_snapshot()
        index_ready = snap is not None
        sessions = snap or []
        return json_bytes(env({
            "status": "ok", "pid": os.getpid(),
            "uptime_s": int(time.time() - START_TS),
            "rss_mb": rss_mb(),
            "index_ready": index_ready,
            "deep_ready": deep_ready,
            "sessions": len(sessions),
            "cached_sessions": cached_n,
            # 摘要覆盖：本地会话的摘要在索引扫描时就随条目带上了（s["digest"]），
            # 外部源由后台预热补进 STORE._digests，两边都算「已热」。
            "digest_sessions": digest_n,
            "cache_cap": cap,
            "cache_auto": STORE.auto,
            "cache_plan": plan,
            "write_files": bool(_IC.writes_enabled()),
            "write_files_basis": (
                "已启用可选索引缓存（模式 %s，仅写 %s，不碰源文件与项目目录）；sys.dont_write_bytecode=%s"
                % (_IC.options()["mode"], _IC.cache_path(), sys.dont_write_bytecode)
                if _IC.writes_enabled() else (
                    "已启用只读索引缓存（mode=ro 读 %s，运行期零写盘）；sys.dont_write_bytecode=%s"
                    % (_IC.cache_path(), sys.dont_write_bytecode)
                    if _IC.enabled() else
                    "只读查询不写盘，隐私开关单独保存配置；sys.dont_write_bytecode=%s"
                    % sys.dont_write_bytecode)),
            "index_cache": _IC.status(),
            "python": sys.version.split()[0],
            "version": APP_VERSION,
            "perf_opt": PERF_OPT,
            "update": {"state": UPDATE["state"], "latest": UPDATE["latest"],
                       "auto": UPDATE.get("auto", False) and not UPDATE_OFF,
                       "newer": update_newer(), "checked_at": int(UPDATE["at"])},
            "monitor": ("up" if monitor_url() else "down") if MONITOR_URL else "disabled",
            "monitor_url": MONITOR_URL,
        }))
    if path == "/api/sessions":
        sessions = STORE.sessions(light_ok=True)
        src = qstr(q, "src").strip()
        dfrom, dto, err = _parse_date_filter(q)
        if err:
            return json_bytes({"ok": False, "error": err}, 400)
        ws_f = qstr(q, "ws").strip()
        model_q = qstr(q, "model").strip()
        compact = qstr(q, "compact").strip() in ("1", "true", "yes")
        raw_fields = qstr(q, "fields").strip()
        fields = None
        if raw_fields:
            req_fields = [x.strip() for x in raw_fields.split(",") if x.strip()]
            bad = [x for x in req_fields if x not in _PUBLIC_SESSION_FIELDS]
            if bad:
                return json_bytes({"ok": False,
                                   "error": "unknown fields: %s (allowed: %s)"
                                            % (",".join(bad), ",".join(_PUBLIC_SESSION_FIELDS))},
                                  400)
            # id 始终保留，方便调用方做主键关联；其余按请求顺序投影。
            fields = ["id"] + [x for x in req_fields if x != "id"]
        off = qint(q, "offset", 0, 0)
        raw_lim = (q.get("limit") or [""])[0].strip()
        lim = 0
        if raw_lim != "":
            try:
                lim_val = int(raw_lim)
            except ValueError:
                lim_val = -1
            if lim_val < 0:
                # 负数/非数字不能静默夹成 0（0 的语义是「返回全部」），必须显式报错。
                return json_bytes({"ok": False,
                                   "error": "invalid limit (expected non-negative integer)"},
                                  400)
            lim = min(API_MAX_LIMIT, lim_val)
        ckey = (id(sessions), src, dfrom, dto, ws_f, model_q, bool(compact),
                tuple(fields) if fields is not None else None, off, lim)
        # 按 (索引对象身份 + 全部筛选/分页/投影参数) 缓存已序列化 JSON bytes。
        with _API_CACHE_LOCK:
            hit = _API_SESSIONS_CACHE.get(ckey)
            if hit is not None:
                _API_SESSIONS_CACHE.move_to_end(ckey)
        if (hit is not None and hit[0] is sessions and hit[1] == len(sessions)
                and hit[2] == ckey):
            return hit[3]
        shown = sessions
        if src:
            shown = [s for s in shown if (s.get("src") or "workbuddy") == src]
        if dfrom or dto:
            # 与 /search、/find 一致：from/to 按会话 mtime 的本地日期闭区间。
            shown = _filter_sessions_mtime(shown, dfrom, dto)
        if ws_f:
            shown = [s for s in shown if (s.get("ws") or "") == ws_f]
        if model_q:
            mc = G.canon_model(model_q)
            shown = [s for s in shown if G.canon_model(s.get("model") or "") == mc]
        total = len(shown)
        page_items = shown[off:off + lim] if lim else shown[off:]
        has_more = bool(lim) and (off + len(page_items) < total)
        # 剔除索引内挂的内部缓存字段（digest / rows_b / rows_c / uses），避免把几十 MB
        # 块/调用明细吐进 /api/sessions 响应里（保持几百 KB / 毫秒级契约）。
        rows_out = [_public_session_view(s, fields, compact) for s in page_items]
        res = json_bytes(env(rows_out, total=total, offset=off, limit=lim,
                             has_more=has_more,
                             compact=bool(compact and fields is None),
                             fields=fields))
        if len(res[2]) <= 4 * 1024 * 1024:
            nbytes = len(res[2])
            with _API_CACHE_LOCK:
                old = _API_SESSIONS_CACHE.pop(ckey, None)
                _API_SESSIONS_CACHE[ckey] = (sessions, len(sessions), ckey, res, nbytes)
                total_bytes = sum(v[4] for v in _API_SESSIONS_CACHE.values())
                while (_API_SESSIONS_CACHE
                       and (len(_API_SESSIONS_CACHE) > _API_SESSIONS_CACHE_MAX
                            or total_bytes > _API_SESSIONS_CACHE_BYTES)):
                    _k, _v = _API_SESSIONS_CACHE.popitem(last=False)
                    total_bytes -= _v[4]
        return res
    if path == "/api/stats":
        src = qstr(q, "src").strip()
        ws_f = qstr(q, "ws").strip()
        dfrom, dto, err = _parse_date_filter(q)
        if err:
            return json_bytes({"ok": False, "error": err}, 400)
        # 无筛选或仅 src 时沿用 HTML /stats 的 tag；带会话级筛选时用完整维度做键。
        tag = src if not (ws_f or dfrom or dto) else (src, ws_f, dfrom, dto)
        ss_all = STORE.sessions()
        ss = ss_all
        if src:
            ss = [s for s in ss if (s.get("src") or "workbuddy") == src]
        if ws_f:
            ss = [s for s in ss if (s.get("ws") or "") == ws_f]
        if dfrom or dto:
            ss = _filter_sessions_mtime(ss, dfrom, dto)
        st = global_stats(ss, tag=tag, base=ss_all)
        key = id(st)
        with _API_CACHE_LOCK:
            hit = _API_STATS_CACHE.get(key)
            if hit is not None and hit[0] is st:
                _API_STATS_CACHE.move_to_end(key)
                return hit[1]
        res = json_bytes(env(
            st,
            units=STATS_UNITS,
            scope={
                "session_filters": {"src": src, "ws": ws_f,
                                    "from": dfrom, "to": dto},
                "time_field": "session mtime (server local date, inclusive)",
                "call_time_filtered": False,
                "note": ("from/to filter sessions by mtime; every call in a "
                         "matched session is aggregated, not only calls "
                         "whose ts falls in the range"),
            }))
        with _API_CACHE_LOCK:
            hit = _API_STATS_CACHE.get(key)
            if hit is not None and hit[0] is st:
                _API_STATS_CACHE.move_to_end(key)
                return hit[1]
            _API_STATS_CACHE[key] = (st, res)
            _API_STATS_CACHE.move_to_end(key)
            while len(_API_STATS_CACHE) > _API_STATS_CACHE_MAX:
                _API_STATS_CACHE.popitem(last=False)
        return res
    if path == "/api/schema":
        return json_bytes(env(schema_doc()), 200)
    if path == "/api/rank":
        obj, st = analytics_rank(q)
        return json_bytes(obj, st)
    if path == "/api/analytics/aggregate":
        obj, st = analytics_aggregate(q)
        return json_bytes(obj, st)
    if path == "/api/analytics/calls":
        fmt = qstr(q, "format").strip().lower()
        if fmt in ("csv", "jsonl"):
            return analytics_export(q, fmt)
        if fmt not in ("", "json"):
            return json_bytes({"ok": False,
                               "error": "unknown format: %s (allowed: json,csv,jsonl)" % fmt}, 400)
        obj, st = analytics_calls(q)
        return json_bytes(obj, st)
    if path == "/api/search":
        sid = qstr(q, "sid") or None
        if sid:
            try:
                STORE.by_id(sid)
            except KeyError:
                return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        limit, per, dfrom, dto = _parse_search_opts(q, sid=sid)
        src = "" if sid else (qstr(q, "src") or "")
        st = {}
        with SEARCH_LOCK:
            hits, warn = search(qstr(q, "q"), sid=sid,
                                scope=qstr(q, "scope", "all"),
                                limit=limit, src=src or None, stats=st,
                                per_session=per, dfrom=dfrom, dto=dto)
        meta = {"total": len(hits), "note": warn, "limit": limit,
                "per_session": per, "scanned": st.get("scanned", 0)}
        if dfrom:
            meta["from"] = dfrom
        if dto:
            meta["to"] = dto
        return json_bytes(env(hits, **meta))

    if path == "/api/find":
        sid = qstr(q, "sid") or None
        if sid:
            try:
                STORE.by_id(sid)
            except KeyError:
                return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        src = "" if sid else (qstr(q, "src") or "")
        dfrom = "" if sid else _norm_date(qstr(q, "from", ""))
        dto = "" if sid else _norm_date(qstr(q, "to", ""))
        with SEARCH_LOCK:
            rows, warn, nsessions, ms = find_blocks(
                qstr(q, "q"), sid=sid, refresh=qstr(q, "refresh") == "1",
                src=src or None, dfrom=dfrom, dto=dto)
        off = qint(q, "offset")
        lim = min(API_MAX_LIMIT, qint(q, "limit", FIND_MAX_BLOCKS, 1))
        resp = paged(rows[off:off + lim], len(rows), off, lim, "/api/find", q)
        resp["meta"].update({"scan_ms": ms, "sessions": nsessions, "note": warn,
                             "total_hits": sum(r["count"] for r in rows)})
        if dfrom:
            resp["meta"]["from"] = dfrom
        if dto:
            resp["meta"]["to"] = dto
        return json_bytes(resp)

    if path == "/api/tools":
        sid = qstr(q, "sid") or None
        if sid:
            try:
                STORE.by_id(sid)
            except KeyError:
                return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)
        src = "" if sid else qstr(q, "src").strip()
        off = qint(q, "offset")
        lim = min(API_MAX_LIMIT, qint(q, "limit", 50, 1))
        tool = qstr(q, "tool").strip()
        if tool:
            rows, total = tool_calls(sid, tool, off, lim, src=src or None)
            return json_bytes(paged(rows, total, off, lim, "/api/tools", q))
        st = tool_stats_cached(sid=sid, refresh=qstr(q, "refresh") == "1", src=src or None)
        key = "progs" if qstr(q, "view", "tools") == "progs" else "tools"
        data = st[key]
        resp = paged(data[off:off + lim], len(data), off, lim, "/api/tools", q)
        resp["meta"].update({"sessions": st["sessions"],
                             "total_calls": st["total_calls"],
                             "total_credit": st["total_credit"],
                             "shell_runs": st["shell_runs"]})
        return json_bytes(resp)

    m = re.match(r"^/api/s/([0-9A-Za-z_-]+)(/.*)?$", path)
    if not m:
        return json_bytes({"ok": False, "error": "unknown endpoint: " + path}, 404)
    sid, rest = m.group(1), m.group(2) or ""
    if rest == "/diagnose":
        # 放在 STORE.get() 之前：detail=0 纯内存诊断，不能先触发整份全文解析。
        return session_diagnose(sid, qstr(q, "detail", "0").strip().lower()
                                in ("1", "true", "yes"))
    try:
        d = STORE.get(sid)
    except KeyError:
        return json_bytes({"ok": False, "error": "unknown session: " + sid}, 404)

    if rest == "/trend":
        g = qstr(q, "g", "call")
        if g not in ("call", "turn"):
            g = "call"
        rows, mx, mxd = trend_rows(d, g)
        off = qint(q, "offset")
        lim = min(API_MAX_LIMIT, qint(q, "limit", PAGE_CALLS, 1))
        resp = paged(rows[off:off + lim], len(rows), off, lim,
                     "/api/s/%s/trend" % sid, q)
        resp["meta"].update({"granularity": g, "max_chars": mx,
                             "max_delta": mxd, "cold": d["cold"]})
        return json_bytes(resp)

    if rest == "/compact":
        rows = compact_rows(d)
        return json_bytes(env(
            {"events": rows, "stats": {k: d["stats"][k] for k in
             ("chars", "visible_peak", "visible_last", "retired_chars",
              "compactions", "pin", "hit", "credit")},
             "consistent": sum(1 for r in rows if r.get("consistent"))},
            total=len(rows),
            note="可见字数是字符数、pin 是 token，只比方向不比幅度；旧块未删除，仅不计入后续调用"))

    if rest == "":
        return json_bytes(env({
            "session": {k: v for k, v in d["s"].items()
                        if k not in _PUBLIC_SESSION_SKIP},
            "source": d["s"]["path"], "stats": d["stats"],
            "turns": [turn_brief(d, t) for t in d["turns"]],
            "cold_calls": [d["calls"][i]["seq"] for i in d["cold"]],
        }))
    if rest == "/calls":
        off = qint(q, "offset")
        lim = min(API_MAX_LIMIT, qint(q, "limit", 50, 1))
        turn = qstr(q, "turn")
        cs = [(i, c) for i, c in enumerate(d["calls"]) if not turn or str(c["turn"]) == turn]
        return json_bytes(paged([call_brief(c) for _, c in cs[off:off + lim]],
                                len(cs), off, lim, "/api/s/%s/calls" % sid, q))
    mm = re.match(r"^/calls/(\d+)(/context)?$", rest)
    if mm:
        seq = int(mm.group(1))
        if seq < 1 or seq > len(d["calls"]):
            return json_bytes({"ok": False, "error": "call out of range"}, 404)
        c = d["calls"][seq - 1]
        o = call_outline(d, seq - 1)
        if mm.group(2):
            off = qint(q, "offset")
            lim = min(API_MAX_LIMIT, qint(q, "limit", 50, 1))
            state = qstr(q, "state", "all")
            if state not in ("all", "hit", "miss", "part"):
                state = "all"
            idxs = list(range(o["lo"], o["hi"])) if state == "all" else [
                j for j in range(o["lo"], o["hi"]) if call_state(d, seq - 1, j) == state]
            rows = []
            for j in idxs[off:off + lim]:
                b = d["ctx"][j]
                rows.append({"idx": j, "state": call_state(d, seq - 1, j),
                             "kind": b["k"], "label": b["l"], "chars": b["n"],
                             "cmd": b["c"], "text_url": "/api/s/%s/blocks/%d" % (sid, j)})
            return json_bytes(paged(rows, len(idxs), off, lim,
                                    "/api/s/%s/calls/%d/context" % (sid, seq), q))
        return json_bytes(env({
            "call": call_brief(c), "model": display_model(c["model"]),
            "tool": c["tool"],
            "context": {"blocks": o["n"], "chars": o["chars"], "cache_ratio": o["ratio"],
                        "visible_from": o["lo"], "visible_to": o["hi"],
                        "compacted": o["compacted"],
                        "cut_chars": o["cut"], "boundary_block": o["boundary"],
                        "hit_blocks": o["hit_blocks"], "miss_blocks": o["miss_blocks"],
                        "list_url": "/api/s/%s/calls/%d/context" % (sid, seq)},
            "outputs": [{"seg": k, "kind": x["kind"], "label": x["label"],
                         "chars": len(x["text"]),
                         "url": "/api/s/%s/outputs/%d?seg=%d" % (sid, seq, k)}
                        for k, x in enumerate(c["out"])],
            "prev_call": ("/api/s/%s/calls/%d" % (sid, seq - 1)) if seq > 1 else None,
            "next_call": ("/api/s/%s/calls/%d" % (sid, seq + 1)) if seq < len(d["calls"]) else None,
        }))
    mm = re.match(r"^/blocks/(\d+)/find$", rest)
    if mm:
        idx = int(mm.group(1))
        if idx < 0 or idx >= len(d["ctx"]):
            return json_bytes({"ok": False, "error": "block out of range"}, 404)
        term = qstr(q, "q").strip()
        # 与 /api/search、/api/find 保持一致：短词/超长词是 200 + note，不是错误
        if len(term) < 2 or len(term) > 200:
            return json_bytes(env([], total=0, term=term, idx=idx,
                                  note=("关键词至少 2 个字" if len(term) < 2 else "关键词过长")))
        text = d["ctx"][idx]["t"]
        pos, parts = block_hits(text, term)
        off = qint(q, "offset")
        lim = min(API_MAX_LIMIT, qint(q, "limit", 100, 1))
        hits = [{"pos": p, "part": p // PART_CHARS,
                 "html_url": "/s/%s/b/%d?%s" %
                             (sid, idx, urlencode({"part": p // PART_CHARS, "q": term}))}
                for p in pos[off:off + lim]]
        resp = paged(hits, len(pos), off, lim,
                     "/api/s/%s/blocks/%d/find" % (sid, idx), q)
        resp["meta"].update({"term": term, "idx": idx, "total_chars": len(text),
                             "parts": parts, "capped": len(pos) >= FIND_MAX_HITS})
        return json_bytes(resp)
    mm = re.match(r"^/blocks/(\d+)(/users)?$", rest)
    if mm:
        idx = int(mm.group(1))
        if idx < 0 or idx >= len(d["ctx"]):
            return json_bytes({"ok": False, "error": "block out of range"}, 404)
        b = d["ctx"][idx]
        if mm.group(2):
            off = qint(q, "offset")
            lim = min(API_MAX_LIMIT, qint(q, "limit", 50, 1))
            users = block_users(d, idx)
            return json_bytes(paged([call_brief(d["calls"][k]) for k in list(users)[off:off + lim]],
                                    len(users), off, lim,
                                    "/api/s/%s/blocks/%d/users" % (sid, idx), q))
        text = b["t"]
        full = qstr(q, "full") == "1"
        off = qint(q, "offset", 0, 0, MAX_CHARS)
        lim = (max(0, len(text) - off) if full
               else qint(q, "limit", PART_CHARS, 1, MAX_CHARS))
        return json_bytes(env({
            "idx": idx, "kind": b["k"], "label": b["l"], "cmd": b["c"],
            "total_chars": len(text), "offset": off, "limit": lim,
            "text": text[off:off + lim], "eof": off + lim >= len(text),
            "html_url": "/s/%s/b/%d" % (sid, idx),
        }))
    mm = re.match(r"^/outputs/(\d+)$", rest)
    if mm:
        seq = int(mm.group(1))
        if seq < 1 or seq > len(d["calls"]):
            return json_bytes({"ok": False, "error": "call out of range"}, 404)
        seg = qint(q, "seg")
        outs = d["calls"][seq - 1]["out"]
        if not outs:
            return json_bytes(env({"seq": seq, "segments": [], "text": ""}))
        seg = min(seg, len(outs) - 1)
        text = outs[seg]["text"]
        off = qint(q, "offset", 0, 0, MAX_CHARS)
        lim = (max(0, len(text) - off) if qstr(q, "full") == "1"
               else qint(q, "limit", PART_CHARS, 1, MAX_CHARS))
        return json_bytes(env({
            "seq": seq, "seg": seg, "kind": outs[seg]["kind"], "label": outs[seg]["label"],
            "segments": [{"seg": k, "kind": x["kind"], "label": x["label"],
                          "chars": len(x["text"])} for k, x in enumerate(outs)],
            "total_chars": len(text), "offset": off, "limit": lim,
            "text": text[off:off + lim], "eof": off + lim >= len(text),
        }))
    mm = re.match(r"^/turns/(\d+)$", rest)
    if mm:
        n = int(mm.group(1))
        return json_bytes(env({
            "turn": turn_brief(d, d["turns"][n - 1]) if 0 < n <= len(d["turns"]) else None,
            "calls": [call_brief(d["calls"][k]) for k in d["by_turn"].get(n, [])],
        }))
    return json_bytes({"ok": False, "error": "unknown endpoint: " + path}, 404)


# ---------------------------------------------------------------- 路由 / 服务

def H(pattern, view, route, doc, sample):
    """声明一个 HTML 路由：pattern/view 给分发，route/doc 给文档，sample 给自检。"""
    return dict(kind="html", pattern=pattern, view=view, route=route,
                doc=doc, sample=sample)


def A(route, doc, sample):
    """声明一个只读 JSON 端点。"""
    return dict(kind="api", route=route, doc=doc, sample=sample)


# 单一事实源：HTML 分发、/api 文档页、scripts/selftest.py 三者都读这里。
# 新增端点只需在此加一行；sample 里的 {sid} 由自检脚本替换成真实会话 id。
ROUTE_SPEC = [
    H(r"^/$", lambda q, m: v_index(q), "GET /", "会话索引，按工作区分组", "/"),
    H(r"^/stats$", lambda q, m: v_stats(q), "GET /stats", "跨会话全量聚合、最贵调用 / 最贵块与最大块", "/stats"),
    H(r"^/rank$", lambda q, m: v_rank(q),
      "GET /rank?what=&sort=&k=&from=&to=&p=",
      "逐块 / 逐调用排行：每行一个块或一次调用，可按种类 / 模型与时间筛选，按 token / 次数 / 乘积排序",
      "/rank?what=block&sort=product&k=tool_result"),
    H(r"^/api$", lambda q, m: v_api_doc(q), "GET /api", "API 文档", "/api"),
    H(r"^/perf$", lambda q, m: v_perf(q), "GET /perf", "更多性能选项与可选磁盘缓存设置", "/perf"),
    H(r"^/search$", lambda q, m: v_search(q), "GET /search?q=&scope=&limit=&per=&from=&to=",
      "全文搜索（跨会话；支持总数上限 / 单会话配额 / mtime 时间范围）", "/search?q=token"),
    H(r"^/find$", lambda q, m: v_find(q), "GET /find?q=&from=&to=&p=",
      "按块精确检索（跨会话；支持 mtime 时间范围）", "/find?q=token"),
    H(r"^/tools$", lambda q, m: v_tools(q), "GET /tools?tool=&view=&q=&p=", "工具与命令聚合（跨会话）", "/tools"),
    H(r"^/s/([0-9A-Za-z_-]+)/search$", lambda q, m: v_search(q, m.group(1)),
      "GET /s/<sid>/search?q=", "会话内全文搜索", "/s/{sid}/search?q=token"),
    H(r"^/s/([0-9A-Za-z_-]+)/find$", lambda q, m: v_find(q, m.group(1)),
      "GET /s/<sid>/find?q=&p=", "会话内按块精确检索", "/s/{sid}/find?q=token"),
    H(r"^/s/([0-9A-Za-z_-]+)/tools$", lambda q, m: v_tools(q, m.group(1)),
      "GET /s/<sid>/tools?tool=&view=", "会话内工具与命令聚合", "/s/{sid}/tools"),
    H(r"^/s/([0-9A-Za-z_-]+)/trend$", lambda q, m: v_trend(q, m.group(1)),
      "GET /s/<sid>/trend?g=&mode=&p=", "逐调用上下文趋势（累计组成 / 净变化）", "/s/{sid}/trend"),
    H(r"^/s/([0-9A-Za-z_-]+)/map$", lambda q, m: v_map(q, m.group(1)),
      "GET /s/<sid>/map?k=&n=", "上下文块地图（面积 ∝ 字数，点块跳全文）", "/s/{sid}/map"),
    H(r"^/s/([0-9A-Za-z_-]+)/compact$", lambda q, m: v_compact(q, m.group(1)),
      "GET /s/<sid>/compact", "压缩事件：真实账单与修正前后统计对照", "/s/{sid}/compact"),
    H(r"^/s/([0-9A-Za-z_-]+)/calls$", lambda q, m: v_session(dict(q, view=["calls"]), m.group(1)),
      "GET /s/<sid>/calls&p=", "会话按调用分页", "/s/{sid}/calls"),
    H(r"^/s/([0-9A-Za-z_-]+)/t/(\d+)$", lambda q, m: v_turn(q, m.group(1), int(m.group(2))),
      "GET /s/<sid>/t/<n>", "单轮的全部调用", "/s/{sid}/t/1"),
    H(r"^/s/([0-9A-Za-z_-]+)/c/(\d+)$", lambda q, m: v_call(q, m.group(1), int(m.group(2))),
      "GET /s/<sid>/c/<seq>?state=&p=", "单次调用的完整上下文块清单", "/s/{sid}/c/1"),
    H(r"^/s/([0-9A-Za-z_-]+)/b/(\d+)$", lambda q, m: v_block(q, m.group(1), int(m.group(2))),
      "GET /s/<sid>/b/<idx>?part=&q=", "块全文分片（raw=1 纯文本；q= 高亮并列出命中片）", "/s/{sid}/b/0"),
    H(r"^/s/([0-9A-Za-z_-]+)/o/(\d+)$", lambda q, m: v_output(q, m.group(1), int(m.group(2))),
      "GET /s/<sid>/o/<seq>?seg=&part=", "该次调用的输出全文分片", "/s/{sid}/o/1"),
    H(r"^/s/([0-9A-Za-z_-]+)$", lambda q, m: v_session(q, m.group(1)),
      "GET /s/<sid>?view=turns|calls&p=", "会话概览（按轮 / 按调用分页）", "/s/{sid}"),

    A("/api/health", "状态、pid、rss_mb、版本与自动检查开关、更新结果、会话数、缓存数、write_files、monitor", "/api/health"),
    A("/api/sessions?src=&from=&to=&ws=&model=&compact=&fields=&offset=&limit=",
      "会话摘要：src / 会话 mtime 日期区间 / ws / 主模型筛选；limit=0 返回全部（保持兼容），"
      "可按 fields 投影或 compact=1 去 days/day_models；data 仍为 list，分页信息在 meta",
      "/api/sessions"),
    A("/api/stats?src=&ws=&from=&to=",
      "跨会话全量聚合（src / ws / from / to 会话级筛选；meta.units 给字段量纲，"
      "meta.scope 注明 from/to 按会话 mtime 筛整段会话）",
      "/api/stats"),
    A("/api/analytics/calls?from=&to=&model=&ws=&tool=&sid=&fields=&sort=&order=&format=&refresh=&offset=&limit=",
      "跨会话扁平调用宽表：sid 精筛、is_sub/root 列、sort/order 排序（null 排最后）、"
      "format=csv|jsonl 流式导出（上限 %d 行）、refresh=1 强制重扫并在 meta 给出数据新鲜度（详见 docs/API.md）"
      % ANALYTICS_EXPORT_MAX,
      "/api/analytics/calls?limit=3"),
    A("/api/analytics/aggregate?by=&from=&to=&model=&ws=&tool=&src=&sid=&is_sub=&billed_only=&offset=&limit=&refresh=",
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
    A("/api/s/<sid>/diagnose?detail=0",
      "会话诊断：最近/前次计费调用命中率对比、冷启动骤降与摘要；detail=0 纯内存 0 次全文解析，"
      "detail=1 另给压缩校验表与骤降点新增块估算（estimated）",
      "/api/s/{sid}/diagnose"),
    A("/api/s/<sid>/calls?offset=&limit=&turn=", "调用列表（分页；不含正文）", "/api/s/{sid}/calls?limit=3"),
    A("/api/s/<sid>/calls/<seq>", "单次调用：usage、缓存边界、输出段索引", "/api/s/{sid}/calls/1"),
    A("/api/s/<sid>/calls/<seq>/context?offset=&limit=&state=", "上下文块清单（分页 / 按状态筛选）", "/api/s/{sid}/calls/1/context?limit=3"),
    A("/api/s/<sid>/blocks/<idx>?offset=&limit=&full=1", "块全文（Range 语义，full=1 一次取完）", "/api/s/{sid}/blocks/0?limit=100"),
    A("/api/s/<sid>/blocks/<idx>/users?offset=&limit=", "哪些调用带上了这个块", "/api/s/{sid}/blocks/0/users?limit=3"),
    A("/api/s/<sid>/outputs/<seq>?seg=&offset=&limit=", "输出全文（分段 + 分片）", "/api/s/{sid}/outputs/1?seg=0&limit=100"),
    A("/api/s/<sid>/turns/<n>", "某一轮的全部调用", "/api/s/{sid}/turns/1"),
    A("/api/search?q=&sid=&scope=&limit=&per=&from=&to=&src=",
      "全文搜索，返回片段与跳转链接（块结果带 part；默认 limit=80 / per=4，支持按会话 mtime 筛时间范围）",
      "/api/search?q=token&limit=3"),
    A("/api/find?q=&sid=&from=&to=&src=&offset=&limit=",
      "按块精确检索：命中块、命中数、命中分片（支持按会话 mtime 筛时间范围）",
      "/api/find?q=token&limit=3"),
    A("/api/s/<sid>/blocks/<idx>/find?q=&offset=&limit=", "单块内全部命中位置与所在分片", "/api/s/{sid}/blocks/0/find?q=token&limit=3"),
    A("/api/tools?sid=&view=&tool=&offset=&limit=", "工具聚合 / Shell 程序频次，带 tool 时下钻", "/api/tools?limit=3"),
    A("/api/s/<sid>/trend?g=&offset=&limit=", "逐调用上下文演化与相邻 delta", "/api/s/{sid}/trend?limit=3"),
    A("/api/s/<sid>/compact", "压缩事件：真实 pin/hit/credit 与修正前后可见字数对照", "/api/s/{sid}/compact"),
]

HTML_ROUTES = [(r["pattern"], r["view"]) for r in ROUTE_SPEC if r["kind"] == "html"]


class Handler(BaseHTTPRequestHandler):
    server_version = "TokenTrace/" + APP_VERSION
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, fmt, *args):
        if os.environ.get("TRACE_VERBOSE"):
            sys.stderr.write("  %s %s\n" % (self.address_string(), fmt % args))

    def log_request(self, code="-", size="-"):
        # 查询串可包含访问令牌和检索词；访问日志只记录路由。
        path = getattr(self, "path", "").partition("?")[0]
        self.log_message('"%s %s" %s %s', self.command, path, code, size)

    def _authorized(self):
        """--token 非空时校验 Bearer 头 / ?token= / Cookie。

        浏览器首次带 ?token= 访问会种下 Cookie，后续零 JS 的 <a href> 自动带上，
        不需要给每个链接拼令牌。
        """
        if not TOKEN:
            return True
        auth = self.headers.get("Authorization") or ""
        if hmac.compare_digest(auth, "Bearer " + TOKEN):
            return True
        q = parse_qs(urlsplit(self.path).query).get("token", [""])[0]
        if q and hmac.compare_digest(q, TOKEN):
            self._set_cookie = True
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "trace_token" and hmac.compare_digest(v, TOKEN):
                return True
        return False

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
        local = host_only in LOOPBACK
        if not local and not (TOKEN and self._authorized()):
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
        return (self.client_address[0] in LOOPBACK and host_only in LOOPBACK
                and not any(self.headers.get(header) for header in ("Forwarded", "X-Forwarded-For")))

    def _safe_referer(self):
        """只回跳本机同源页面；外站或别的端口的 Referer 一律丢弃。"""
        u = urlsplit(self.headers.get("Referer") or "")
        port = self.server.server_address[1]
        if u.scheme != "http" or (u.hostname or "") not in ("127.0.0.1", "localhost", "::1"):
            return ""
        if u.port not in (port, None):
            return ""
        return _safe_local_target(u.path, ("?" + u.query) if u.query else "")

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
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            for key, value in headers:
                self.send_header(key, value)
            if getattr(self, "_set_cookie", False):
                self.send_header("Set-Cookie",
                                 "trace_token=%s; Path=/; HttpOnly; SameSite=Strict" % TOKEN)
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
                self.send_header("Set-Cookie",
                                 "trace_token=%s; Path=/; HttpOnly; SameSite=Strict" % TOKEN)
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
                self.send_header("Set-Cookie",
                                 "trace_token=%s; Path=/; HttpOnly; SameSite=Strict" % TOKEN)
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
                          '</div></div>' + BOOT_OFF + '</html>')
            self._chunk(second)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        touch_activity()
        u = urlsplit(self.path)
        path, q = u.path, parse_qs(u.query, keep_blank_values=True)
        t0 = time.time()
        if not self._authorized():
            self._reply(401, "application/json; charset=utf-8",
                        b'{"ok":false,"error":"unauthorized"}')
            return
        if path == "/health":
            # 进程探活无需取会话锁，冷索引尚在扫描时也能打开浏览器。
            self._reply(200, "text/plain; charset=utf-8", b"ok",
                        ((SOURCE_HEADER, SOURCE_DIGEST),) if SOURCE_DIGEST else ())
            return
        if path == "/skill":
            raw_skill = _read_skill_bytes()
            if raw_skill is None:
                self._reply(404, "text/plain; charset=utf-8", b"SKILL.md not found")
                return
            self._reply(200, "text/markdown; charset=utf-8", raw_skill,
                        (("Content-Disposition", 'attachment; filename="SKILL.md"'),))
            return
        if path.startswith("/static/"):
            asset = _STATIC_CSS_FILES.get(path)
            if asset is None:
                self._reply(404, "text/plain; charset=utf-8", b"not found")
                return
            raw_css, raw_gz, etag = asset
            use_gz = (GZIP_STATIC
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
            clean_loc = _safe_local_target(path, clean_qs)
            self.send_response(303)
            self.send_header("Location", clean_loc)
            self.send_header("Set-Cookie",
                             "trace_token=%s; Path=/; HttpOnly; SameSite=Strict" % TOKEN)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rules = self._current_privacy(soft=(path in ("/", "/stats", "/rank", "/tools", "/search", "/find")
                                            or path.startswith("/s/")))
        if rules is None:
            return
        scoped_detail = path.startswith("/s/") and bool(rules.workspaces or rules.sessions)
        public_view = (scoped_detail or path.startswith("/api/")
                       or path in ("/search", "/find", "/tools", "/rank", "/stats"))
        scope = PUBLIC_VIEW.set({"rules": rules, "display": {}}) if public_view else None
        standalone = (not path.startswith("/api/")) and qstr(q, "standalone") == "1"
        inline_tok = INLINE_CSS.set(True) if standalone else None
        url_tok = None
        if not path.startswith("/api/") and path.startswith("/"):
            safe_q = [(k, v[0]) for k, v in q.items()
                      if k in _EXPORT_KEYS and v and v[0]]
            cur_u = path + (("?" + urlencode(safe_q)) if safe_q else "")
            url_tok = CURRENT_URL.set(cur_u)
        stream = None
        api_hdrs = ()
        try:
            try:
                if path in ("/update-toggle", "/perf-toggle", "/check") and not self._same_origin_ok():
                    # 这几个端点会改进程状态 / 触发外联，必须挡住跨站 GET：
                    # <img src="http://127.0.0.1:8765/update-toggle?on=1"> 就能让
                    # 任意网页静默修改进程偏好。
                    self._reply(403, "text/plain; charset=utf-8", b"forbidden")
                    return
                if path == "/perf-toggle":
                    # 标题栏性能优化开关：切换同源静态 CSS 强缓存 vs 单文件内联模式。
                    global PERF_OPT
                    PERF_OPT = (q.get("on") or [""])[0] == "1"
                    print("性能优化已%s" % ("开启" if PERF_OPT else "关闭"))
                    self.send_response(303)
                    self.send_header("Location", self._safe_referer() or "/")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/update-toggle":
                    # 标题栏开关：只切进程内 auto 标志，开启时顺手查一次。
                    # 回跳只认本机同源 Referer；启动参数关掉时这里也不重新打开。
                    on = (q.get("on") or [""])[0] == "1"
                    if not UPDATE_OFF:
                        with UPDATE_LOCK:
                            UPDATE["auto"] = on
                            if not on:
                                UPDATE.update(state="off", latest="", url="",
                                              at=0.0, error="")
                        if on:
                            threading.Thread(target=check_update, daemon=True).start()
                        print("自动检查更新已%s" % ("开启" if on else "关闭"))
                    self.send_response(303)
                    self.send_header("Location", self._safe_referer() or "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/check":
                    # 手动检查更新：查完不渲染独立结果页，303 回来源页带 #upd-result，
                    # 由页面里的结果浮窗按 UPDATE 状态显示四种结果。Referer 只接受
                    # 本机同源，外站一律回首页，不给开放跳转留口子。
                    if not UPDATE_OFF:
                        UPDATE.pop("download", None)      # 新一轮检查，旧下载结果作废
                        check_update(force=True)
                    back = self._safe_referer() or "/"
                    back += ("&" if "?" in back else "?") + "_upd=1"
                    self.send_response(303)
                    self.send_header("Location", back + "#upd-result")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/download":
                    # 可选 L2：下载最新版资产并校验 SHA256，只写下载目录，不安装。
                    # 同源校验与 /shutdown 共用，避免任意网页触发联网写盘。
                    if not self._same_origin_ok():
                        self._reply(403, "application/json; charset=utf-8",
                                    b'{"ok":false,"error":"forbidden"}')
                        return
                    UPDATE.pop("download", None)
                    ok, info = download_update()
                    UPDATE["download"] = {"ok": ok, "path": info if ok else "",
                                          "info": info, "at": time.time()}
                    back = self._safe_referer() or "/"
                    back += ("&" if "?" in back else "?") + "_upd=1"
                    self.send_response(303)
                    self.send_header("Location", back + "#upd-result")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if getattr(self, "_head_only", False) and not qstr(q, "sid") and path in (
                        "/stats", "/api/stats", "/search", "/api/search",
                        "/find", "/api/find", "/tools", "/api/tools"):
                    # HEAD 用于探活/链路检查，不触发全库遍历；其余路径仍走真实 GET 保持状态码语义
                    status, ctype, payload = 200, (
                        "application/json; charset=utf-8" if path.startswith("/api/")
                        else "text/html; charset=utf-8"), b""
                elif path.startswith("/api/"):
                    _ares = api_route(path, q)
                    if len(_ares) == 4:
                        status, ctype, payload, api_hdrs = _ares
                    else:
                        status, ctype, payload = _ares
                        api_hdrs = ()
                else:
                    found = None
                    for pat, fn in HTML_ROUTES:
                        m = re.match(pat, path)
                        if m:
                            found = (fn, m)
                            break
                    if not found:
                        raise KeyError("no route: " + path)

                    def _boot_stream(title, crumbs, hint, render_fn, need=None):
                        first = boot_page_head(title, crumbs, hint, need=need, immediate=True)
                        fb = first.encode("utf-8")

                        def _follow():
                            out_doc = render_fn()
                            if isinstance(out_doc, tuple):
                                out_doc = out_doc[2].decode("utf-8", "replace")
                            return page_from_header(out_doc, len(fb))

                        return None, (fb, _follow)

                    def _detail(fn, m):
                        """详情页能流式就流式：先发页眉 + 骨架，解析完再补正文。

                        返回 (整页结果, None) 或 (None, (第一段, 取第二段的函数))。
                        隐私预览页（v_private_summary）不解析文件、也不走这里。
                        """
                        sid = m.group(1) if m.groups() else ""
                        if not (sid and not getattr(self, "_head_only", False)
                                and not standalone and path.startswith("/s/")):
                            return fn(q, m), None
                        first = stream_head(sid, path)
                        if first is None:
                            return fn(q, m), None
                        # head 是 str，中文一字三字节：必须取字节数才是真实首段长度
                        return None, (first, lambda: gated_tail(fn, q, m,
                                                                len(first.encode("utf-8"))))

                    def _search_stream_hint(p_path, qp):
                        """跨会话 /search 与 /find：冷索引或缓存未命中时立即先发加载动画，翻页/命中缓存走同步直出。"""
                        is_find = (p_path == "/find" or qstr(qp, "mode", "text") == "blocks")
                        title = "块检索" if is_find else "全文搜索"
                        if STORE._index is None:
                            return title, "正在建立会话索引，完成后自动开始检索"
                        term = qstr(qp, "q").strip()
                        if len(term) < 2 or len(term) > 200:
                            return None
                        limit, per, dfrom, dto = _parse_search_opts(qp)
                        if dfrom and dto and dfrom > dto:
                            return None
                        src = qstr(qp, "src")
                        now = time.time()
                        # 与 search() / find_blocks() 对齐当前视角索引（开启隐私规则时为 _public_index）
                        base = (STORE._public_index
                                if (PUBLIC_VIEW.get() is not None
                                    and STORE._public_base is STORE._index
                                    and STORE._public_index is not None)
                                else STORE._index)
                        got_lock = SEARCH_LOCK.acquire(blocking=False)
                        try:
                            if is_find:
                                if got_lock and qstr(qp, "refresh") != "1":
                                    fk = (term, "", src)
                                    k = fk if (not dfrom and not dto) else (term, "", src, dfrom, dto)
                                    ent = FIND_CACHE.get(k) or (FIND_CACHE.get(fk) if k != fk else None)
                                    if (ent is not None and now - ent["ts"] < FIND_CACHE_TTL
                                            and (ent.get("base") is base
                                                 or ent.get("fp") == _index_fingerprint(base))):
                                        return None
                                rng = (" · %s 至 %s" % (dfrom or "起", dto or "今")) if (dfrom or dto) else ""
                                return title, ('正在按块检索 <b class="k">%s</b><br>'
                                               '扫描上下文块并定位分片%s，完成后自动呈现' %
                                               (esc(term[:28]), esc(rng)))
                            scope_v = qstr(qp, "scope", "all")
                            if scope_v not in ("all", "blocks", "outputs", "turns"):
                                return None
                            if got_lock:
                                k = _search_cache_key(term, scope_v, "", src, limit, per, dfrom, dto)
                                hit = SEARCH_CACHE.get(k)
                                if (hit is not None and now - hit[1] < FIND_CACHE_TTL
                                        and (hit[0] is base
                                             or (len(hit) > 5 and hit[5] == _index_fingerprint(base)))):
                                    return None
                            rng = (" · %s 至 %s" % (dfrom or "起", dto or "今")) if (dfrom or dto) else ""
                            return title, ('正在搜索 <b class="k">%s</b><br>'
                                           '按最近活跃顺序扫描会话%s，完成后自动呈现' %
                                           (esc(term[:28]), esc(rng)))
                        finally:
                            if got_lock:
                                SEARCH_LOCK.release()

                    def _deep_stream_hint(p_path, qp):
                        """统计/排行/工具页：未就绪、刷新或大库冷排序未命中时先发骨架。"""
                        _titles = {"/stats": "全局统计", "/rank": "筛选与排序", "/tools": "工具与命令"}
                        _needs = {"/stats": ("viz", "hm"), "/rank": (), "/tools": ()}
                        t_name = _titles[p_path]
                        if not STORE.is_deep_ready() or want_refresh:
                            return (t_name, _needs[p_path],
                                    "正在准备全库统计与明细索引<br>首次启动后台建库中，完成后自动呈现")
                        idx = STORE._index
                        n_ss = len(idx) if idx is not None else 0
                        if p_path == "/rank" and n_ss >= 50:
                            what = qstr(qp, "what", "block")
                            if what not in RANK_WHAT:
                                what = "block"
                            sorts = RANK_SORT[what]
                            sk = qstr(qp, "sort", sorts[0])
                            if sk not in sorts:
                                sk = sorts[0]
                            ord_ = "asc" if qstr(qp, "order", "") == "asc" else "desc"
                            rc = _RANK_CACHE.get((what, n_ss))
                            rs = _RANK_SORTED.get((what, sk, ord_))
                            if rc is None or rc[0] is not idx or rs is None or rs[0] is not rc[1]:
                                return (t_name, (),
                                        "正在构建全库排行索引<br>首次排序后将常驻缓存，翻页与筛选即时响应")
                        elif p_path == "/stats" and n_ss >= 80:
                            src = qstr(qp, "src")
                            gh = _GS_CACHE.get(src)
                            if (gh is None or gh[0] is not idx) and any(not s.get("digest") for s in idx):
                                return (t_name, ("viz", "hm"),
                                        "正在汇总全库统计数据<br>完成后自动呈现")
                        elif p_path == "/tools" and n_ss >= 100:
                            src = qstr(qp, "src")
                            th = TOOL_CACHE.get("|" + src)
                            if th is None or th[1] is not idx or time.time() - th[0] >= TOOL_CACHE_TTL:
                                return (t_name, (),
                                        "正在聚合全库工具与命令数据<br>完成后自动呈现")
                        return None

                    head_only = getattr(self, "_head_only", False)
                    no_stream = head_only or standalone
                    want_refresh = qstr(q, "refresh") == "1"
                    if path == "/":
                        # 首页：仅冷启动（尚无内存索引）或显式刷新时先发加载动画；
                        # 已有索引时即便超过 60s TTL 也走 stale-while-revalidate 毫秒直出并后台增量刷新，
                        # 避免切平台 / 排序 / 翻页时偶发整屏重载骨架打断视图过渡。
                        if not no_stream and (STORE._index is None or want_refresh):
                            out, stream = _boot_stream(
                                "会话索引", [("索引", "")],
                                "正在建立会话索引<br>首次启动或刷新需扫描本地记录，完成后自动呈现",
                                lambda: v_index(q, can_manage=self._privacy_manager()),
                                need=("index", "viz"))
                        else:
                            out = v_index(q, can_manage=self._privacy_manager())
                    elif path == "/perf":
                        out = v_perf(q, can_manage=self._privacy_manager())
                    elif not no_stream and path in ("/stats", "/rank", "/tools"):
                        dh = _deep_stream_hint(path, q)
                        if dh is not None:
                            FIRST_HOME.set()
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
                        summary = STORE.by_id(found[1].group(1), all_sessions=True)
                        if rules.enabled(summary):
                            out = v_private_summary(summary)
                            if path != "/s/" + summary["id"]:
                                out = 404, "text/html; charset=utf-8", out.encode("utf-8")
                        else:
                            out, stream = _detail(found[0], found[1])
                    elif (not no_stream and path.startswith("/s/")
                          and not STORE.is_index_ready()
                          and found[1].groups()
                          and SID_RE.fullmatch(found[1].group(1))
                          and (STORE._index is None
                               or STORE.peek_by_id(found[1].group(1)) is not None)):
                        # 60s 索引 TTL 过期或冷启动直达详情页：先推骨架，避免同步重扫干等。
                        out, stream = _boot_stream(
                            "会话详情", [("索引", "/"), ("加载中", "")],
                            "正在刷新会话索引并加载详情<br>完成后自动呈现",
                            lambda fn=found[0], m=found[1]: fn(q, m),
                            need=_detail_stream_need(path))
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
                                                  out.encode("utf-8"))
            except KeyError as e:
                stream = None
                status = 404
                ctype = "text/html; charset=utf-8"
                payload = page("404", [("索引", "/"), ("未找到", "")],
                               '<div class="warn">%s</div><a class="btn" href="/">回索引</a>' %
                               esc(str(e))).encode("utf-8")
            except Exception:
                traceback.print_exc()
                stream = None
                status = 500
                ctype = "text/html; charset=utf-8"
                payload = page("500", [("索引", "/"), ("错误", "")],
                               '<div class="warn">服务端出错，详见终端日志。</div>').encode("utf-8")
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
                    status, ctype, payload = json_bytes({"ok": False, "error": "privacy settings changed, retry"}, 409)
                else:
                    status, ctype, payload = 409, "text/plain; charset=utf-8", "隐私设置已更新，请刷新页面。".encode("utf-8")
            # 必须在 PUBLIC_VIEW 作用域内执行 _reply_stream：follow() 惰性渲染视图时会读 PUBLIC_VIEW，
            # 先前在 finally 里提前 reset 会让流式页面绕过隐私过滤。
            if stream is not None:
                self._reply_stream(status, ctype, stream[0], stream[1])
            else:
                extra_hdrs = (
                    (("Content-Disposition", 'attachment; filename="token-trace.html"'),)
                    if (standalone and qstr(q, "download") == "1"
                        and status == 200 and ctype.startswith("text/html"))
                    else api_hdrs)
                if not isinstance(payload, (bytes, bytearray)):
                    self._reply_iter(status, ctype, payload, headers=extra_hdrs)
                else:
                    self._reply(status, ctype, payload, headers=extra_hdrs)
        finally:
            if url_tok is not None:
                CURRENT_URL.reset(url_tok)
            if inline_tok is not None:
                INLINE_CSS.reset(inline_tok)
            if scope is not None:
                PUBLIC_VIEW.reset(scope)
        if path == "/" and status == 200 and self.command == "GET":
            ready = getattr(self.server, "first_index_sent", None)
            if ready is not None:
                ready.set()
        if (status == 200 and self.command == "GET" and not path.startswith("/api/")):
            FIRST_HOME.set()
        if os.environ.get("TRACE_VERBOSE"):
            sys.stderr.write("  %3d %6s %5d ms  %s\n" %
                             (status,
                              "stream" if stream is not None else
                              "%.1f KB" % (len(payload) / 1024.0),
                              (time.time() - t0) * 1000, path))

    def _current_privacy(self, soft=False):
        try:
            return STORE.current_privacy(soft=soft)
        except (OSError, ValueError):
            self._reply(*json_bytes({"ok": False, "error": "无法读取隐私设置，请检查本机配置。"}, 503))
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
            self._reply(*json_bytes({"ok": False, "error": "forbidden"}, 403))
            return
        filters = index_query(parse_qs(query))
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
            flag = qstr(fields, "enabled")
            expected = {target, "enabled"}
            if flag == "0" and "password" in fields:
                expected.add("password")
            if (set(fields) != expected or flag not in ("0", "1") or not qstr(fields, target)
                    or any(len(values) != 1 for values in fields.values())):
                raise ValueError("invalid privacy form")
            key = qstr(fields, target)
            STORE.set_privacy(target, key, flag == "1", qstr(fields, "password"))
        except (PasswordRequired, PasswordUnavailable) as exc:
            page_html = privacy_password_page(target, key, filters, str(exc), isinstance(exc, PasswordRequired))
            self._reply(403, "text/html; charset=utf-8", page_html.encode("utf-8"))
            return
        except ValueError:
            self._reply(*json_bytes({"ok": False, "error": "invalid privacy form"}, 400))
            return
        except KeyError:
            self._reply(*json_bytes({"ok": False, "error": "unknown session or workspace"}, 404))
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
        global PERF_OPT, GZIP_STATIC
        self.close_connection = True
        if not self._privacy_manager() or not self._same_origin_ok():
            self._drain_body()
            self._reply(*json_bytes({"ok": False, "error": "forbidden"}, 403))
            return
        if action in ("sync", "clear"):
            self._drain_body()
            if action == "clear":
                _IC.delete_files()
                if GZIP_STATIC:
                    _IC.clear_pref()
                else:
                    _IC.save_pref(enabled=False, gzip_static=False)
                SEARCH_CACHE.clear()
                FIND_CACHE.clear()
                print("已关闭持久化索引缓存并清理磁盘缓存文件")
                self._perf_redirect("cleared=1")
                return
            if not _IC.enabled():
                self._perf_redirect("err=cache_off")
                return
            if not _IC.writes_enabled():
                self._perf_redirect("err=readonly_sync")
                return
            _sync_disk_cache_now()
            SEARCH_CACHE.clear()
            FIND_CACHE.clear()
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
                               strict_parsing=True, errors="strict", max_num_fields=16)
                      if body else {})
        except (ValueError, UnicodeDecodeError):
            self._perf_redirect("err=bad_form")
            return
        PERF_OPT = qstr(fields, "perf_opt") == "1"
        if "gzip_static_present" in fields or "gzip_static" in fields:
            GZIP_STATIC = qstr(fields, "gzip_static") == "1"
        cache_on = qstr(fields, "cache_enabled") == "1"
        mode = qstr(fields, "update_mode", "auto")
        if mode not in _IC.UPDATE_MODES:
            self._perf_redirect("err=bad_form")
            return
        save_index = qstr(fields, "save_index") == "1"
        save_lines = qstr(fields, "save_lines") == "1"
        save_ngrams = qstr(fields, "save_ngrams") == "1"
        raw_path = qstr(fields, "cache_path").strip()
        forbid = _cache_forbid_dirs()
        if cache_on:
            try:
                target = _IC.normalize_cache_path(raw_path, forbid_dirs=forbid)
            except ValueError as exc:
                code = "forbid_dir" if "不能位于" in str(exc) else "bad_path"
                self._perf_redirect("err=" + code)
                return
            if mode == "readonly" and not os.path.isfile(target):
                self._perf_redirect("err=readonly_missing")
                return
            ok = _IC.configure(target, mode=mode, save_index=save_index,
                               save_lines=save_lines, save_ngrams=save_ngrams,
                               forbid_dirs=forbid)
            if not ok:
                self._perf_redirect("err=open_fail")
                return
            _IC.save_pref(_IC.cache_path(), mode=mode, save_index=save_index,
                          save_lines=save_lines, save_ngrams=save_ngrams,
                          enabled=True, gzip_static=GZIP_STATIC)
            print("已更新持久化索引缓存: %s（mode=%s，gzip=%s，已保存跨重启偏好）"
                  % (_IC.cache_path(), mode, "on" if GZIP_STATIC else "off"))
        else:
            _IC.configure("", mode=mode, save_index=save_index,
                          save_lines=save_lines, save_ngrams=save_ngrams)
            if GZIP_STATIC:
                _IC.clear_pref()
            else:
                _IC.save_pref(enabled=False, gzip_static=False)
            print("持久化索引缓存已关闭（纯内存零写盘，gzip=%s）"
                  % ("on" if GZIP_STATIC else "off"))
        SEARCH_CACHE.clear()
        FIND_CACHE.clear()
        self._perf_redirect("saved=1")

    def do_POST(self):
        """一键停止、隐私管理与性能设置：均校验同源，避免跨站修改状态。"""
        touch_activity()
        url = urlsplit(self.path)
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


def main():
    # pythonw.exe（无控制台）下 sys.stdout/stderr 为 None，print() 会崩；
    # Windows 控制台默认 GBK，中文输出会乱码。两者都在这里兜住。
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass
    ap = argparse.ArgumentParser(description="token-trace 完整模式服务（零脚本、按需渲染）")
    ap.add_argument("--host", default="127.0.0.1", help="默认只监听本机")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--cache", type=int, default=CACHE_SESSIONS,
                    help="内存中保留几个已解析会话；0（默认）按会话数与设备内存自适应。"
                         "设为小于会话数的值会让 /stats 每次重新解析")
    ap.add_argument("--cache-mb", type=float,
                    default=float(os.environ.get("TRACE_CACHE_MB") or 0),
                    help="会话全文缓存的内存预算上限（MB）；0（默认）按设备可用内存自动探测，"
                         "也可用 TRACE_CACHE_MB 设置")
    ap.add_argument("--warm", action="store_true",
                    help="启动时预解析会话（可选；自动容量下只预热预算内的最近会话）")
    ap.add_argument("--token", default=os.environ.get("TRACE_TOKEN") or "",
                    help="访问令牌；绑定非本机地址时必填，也可由 TRACE_TOKEN 提供")
    ap.add_argument("--set-privacy-password", action="store_true",
                    help="在当前终端设置或更改隐私密码，完成后退出")
    ap.add_argument("--no-update-check", action="store_true",
                    help="不联网查 GitHub 最新版本（也可用 TRACE_NO_UPDATE_CHECK=1）；"
                         "默认不查（新安装关闭，页眉开关只对本次进程生效）")
    ap.add_argument("--idle-timeout", type=int,
                    default=_env_int("TRACE_IDLE_TIMEOUT", IDLE_SECONDS),
                    help="多少秒无页面访问后自动停止，释放内存；默认 %d（10 小时），"
                         "0 表示不自动停止；也可用 TRACE_IDLE_TIMEOUT 设置" % IDLE_SECONDS)
    ap.add_argument("--cache-db", nargs="?", const="auto", default="",
                    help="可选：启用本机 SQLite 持久化索引缓存与 n-gram 倒排表（默认关闭，严格零写盘）；"
                         "不带路径时写系统缓存目录，也可由 TRACE_INDEX_CACHE=1 或自定义路径启用")
    ap.add_argument("--listen-fd", type=int, default=-1, help=argparse.SUPPRESS)
    a = ap.parse_args()
    listen_fd = a.listen_fd if a.listen_fd >= 0 else None
    def _close_unused_listen_fd():
        nonlocal listen_fd
        if listen_fd is not None:
            try:
                os.close(listen_fd)
            except OSError:
                pass
            listen_fd = None
    if a.set_privacy_password:
        _close_unused_listen_fd()
        try:
            configure_password(privacy_path())
        except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
            ap.exit(1, "密码配置已取消。请在可隐藏输入的本机终端操作。\n")
        except (OSError, ValueError) as exc:
            ap.exit(1, "隐私密码未更新：%s\n" % exc)
        print("隐私密码已保存，下次关闭隐私时生效。")
        return
    if a.host not in ("127.0.0.1", "localhost", "::1") and not a.token:
        _close_unused_listen_fd()
        ap.error("绑定非本机地址（--host %s）时必须用 --token 设置访问令牌，"
                 "否则会话原文会暴露在网络上" % a.host)
    global STORE, TOKEN, UPDATE_OFF, GZIP_STATIC
    try:
        STORE = Store(a.cache, settings_path=privacy_path(), cache_mb=a.cache_mb)
    except (OSError, ValueError) as exc:
        _close_unused_listen_fd()
        ap.error("无法加载隐私设置：%s" % exc)
    TOKEN = a.token
    saved_pref = _IC.load_pref()
    env_no_gz = _env_no_gzip()
    if env_no_gz is not None:
        GZIP_STATIC = not env_no_gz
    elif saved_pref is not None:
        GZIP_STATIC = bool(saved_pref.get("gzip_static", True))
    cache_target = a.cache_db or _IC.resolve_env_path()
    cache_pref = (saved_pref if (not cache_target and saved_pref and saved_pref.get("enabled"))
                  else None)
    if cache_target or cache_pref:
        cfg_path = cache_target or cache_pref["path"]
        cfg_mode = "auto" if cache_target else cache_pref["mode"]
        cfg_idx = True if cache_target else cache_pref["save_index"]
        cfg_ln = True if cache_target else cache_pref["save_lines"]
        cfg_ng = True if cache_target else cache_pref["save_ngrams"]
        try:
            forbid = _cache_forbid_dirs()
            norm_path = _IC.normalize_cache_path(cfg_path, forbid_dirs=forbid)
            if cfg_mode == "readonly" and not os.path.isfile(norm_path):
                ok_ic = False
                print("持久化索引缓存（只读模式）文件不存在：%s，自动退回纯内存零写盘模式" % norm_path,
                      file=sys.stderr)
            else:
                ok_ic = _IC.configure(norm_path, mode=cfg_mode, save_index=cfg_idx,
                                      save_lines=cfg_ln, save_ngrams=cfg_ng,
                                      forbid_dirs=forbid)
        except ValueError as exc:
            ok_ic = False
            print("持久化索引缓存路径被拒绝：%s，自动退回纯内存零写盘模式" % exc, file=sys.stderr)
        if ok_ic:
            src_lab = "已从偏好恢复" if cache_pref else "已启用"
            print("%s持久化索引缓存: %s（mode=%s）" % (src_lab, _IC.cache_path(), cfg_mode))
        else:
            print("持久化索引缓存初始化失败，自动退回纯内存零写盘模式", file=sys.stderr)
    else:
        os.environ.pop("_TT_CACHE_GRAMS", None)
    if a.no_update_check:
        UPDATE_OFF = True
    if UPDATE_OFF:
        UPDATE["state"] = "off"
    else:
        # 后台线程，daemon：查不到 5 秒后自己放弃，不拖慢启动、不阻塞任何请求
        threading.Thread(target=_update_boot, daemon=True).start()
    def load_index(light_first=True):
        """建索引并返回会话列表。

        light_first=True（后台预热线程）：先发轻索引把首页顶出去，等 deep 线程
        补完全量再取一次——不能直接 sessions()，那会在后台把全量索引先建完，
        首页请求再进来就只是等锁，两段式白做（实测评比里就退回了 9.7 s）。
        light_first=False（--warm）：它是「建完再服务」，直接一次扫全量。
        """
        if light_first:
            STORE.sessions(light_ok=True)
            STORE.wait_deep()
        sessions = STORE.sessions()
        print("索引 %d 个会话 / %d 个工作区" % (len(sessions), len(set(s["ws"] for s in sessions))))
        return sessions

    def warm_targets(sessions):
        return warm_pick(sessions, STORE.cap, STORE.auto,
                         include_ext=not os.environ.get("TRACE_WARM_LOCAL"))

    def warm_label(sessions, targets):
        ext_all = sum(1 for s in sessions if is_ext_summary(s))
        ext_in = sum(1 for s in targets if is_ext_summary(s) and not s.get("digest"))
        pool = len(sessions) - ext_all
        # 摘要随索引扫描一次做完（本地 scan_file + 外部源 worker），不再预热；
        # 只有缺摘要的（旧索引 / 池子起不来）才计入待跑数。
        local_in = sum(1 for s in targets
                       if not is_ext_summary(s) and not s.get("digest"))
        if not local_in:
            label = "本地 %d 个会话的摘要已随索引完成" % pool
        elif local_in < pool:
            label = "预热 %d/%d 个本地会话（缓存预算 %d）" % (local_in, pool, STORE.cap)
        else:
            label = "预热 %d 个本地会话" % local_in
        if ext_in:
            label += "、%d 个外部源" % ext_in
        elif ext_all:
            label += "，外部 %d 个同上" % ext_all
        return label

    def warm_lines():
        """预建「行 → 块号」前缀（检索的行级路径要用）。

        这段前缀只与文件内容有关、与关键词无关，但要整份扫一遍（本机 536 MB
        约 1.8 s）。算好缓存在进程里，第一次检索就只剩字节扫；低内存时它只有
        1.2 MB，不和 LRU 抢空间。放在会话预热**之后**串行做：两者同时跑会在
        GIL 上互相拖慢，把启动后的第一次检索从 3 s 拖成 13 s（实测过）。
        """
        try:
            for s in STORE.sessions():
                path = s.get("path") or ""
                if not path or "://" in path or STORE.privacy.enabled(s):
                    continue
                _line_prefix_cached(path)
        except Exception:
            pass

    def do_warm(sessions, targets):
        """预热：本地在主进程串行，外部源交进程池，两者重叠跑。

        默认**只产摘要**（派生完立刻压成约 1 KB 的 /stats 摘要，ctx / calls 当场
        丢弃）：全库统计从此不必把每个会话的全文塞进 LRU，常驻从近 400 MB 降到
        /stats 摘要的几 MB，详情页则按需解析（有流式骨架兜着）。
        `TRACE_WARM_FULL=1` 回退到「把派生对象整个塞进 LRU」的旧行为。

        外部源 64 个会话串行要 6.9 s，放到 3 个 spawn worker 后 3.2 s，且被主进程
        的本地预热完全盖住。worker 里连派生带摘要一起做完，主进程只剩存摘要。
        Windows 单文件 bat 从内存注册模块，spawn 子进程 import 不到主模块，所以
        只在 posix 且非 daemon 进程时走并行；起不来就退回串行，结果一致。
        """
        full = bool(os.environ.get("TRACE_WARM_FULL"))
        ext = [s for s in targets if is_ext_summary(s)]
        local = [s for s in targets if not is_ext_summary(s)]
        if not full:
            # 摘要已经随索引扫描算好（本地 scan_file、外部源 _ext_digest_worker），
            # 再解析一遍纯属重复劳动；只剩真正缺摘要的（旧索引 / 池子起不来）才要跑。
            local = [s for s in local if not s.get("digest")]
            ext = [s for s in ext if not s.get("digest")]
        pool = None
        pending = []
        if ext and G._can_spawn_pool() and not os.environ.get("TRACE_NO_WARM_PARALLEL"):
            try:
                import multiprocessing
                from concurrent.futures import ProcessPoolExecutor
                workers = min(6, len(ext), G._cpu_workers())
                if workers >= 2 and not multiprocessing.current_process().daemon:
                    pool = ProcessPoolExecutor(
                        workers, mp_context=multiprocessing.get_context("spawn"))
                    # 大的先发：外部源里单个 rollout 最大几十 MB，排在最后会拖尾巴
                    order = sorted(ext, key=lambda x: -(x.get("source_bytes") or 0))
                    pending = [pool.submit(_ext_warm_worker, (s.get("path") or "", s))
                               for s in order]
            except (ImportError, OSError, RuntimeError):
                pool = None
                pending = []
        failed = []

        def warm_one(s):
            """单个会话预热失败不能拖垮整个服务：--warm 是可选加速，
            一个坏会话（文件被删、格式漂移）只该让它自己没预热，别的照常。
            MemoryError 不吞：内存真不够时继续跑只会让后面的会话逐个失败。"""
            if STORE.privacy.enabled(s):
                return
            try:
                if full:
                    STORE.get(s["id"])
                else:
                    # 摘要模式：解析完压成约 1 KB 摘要就丢掉 ctx，不进 LRU
                    STORE.digest_of(s["id"])
            except MemoryError:
                raise
            except Exception as e:
                failed.append((s.get("id") or "", type(e).__name__, str(e)[:80]))
                if os.environ.get("TRACE_VERBOSE"):
                    sys.stderr.write("  warm skip %s: %s: %s\n"
                                     % (str(s.get("id"))[:12], type(e).__name__, e))

        try:
            for s in local:
                warm_one(s)
            for fut in pending:
                try:
                    path, sid, payload = fut.result()
                except Exception as e:
                    failed.append(("worker", type(e).__name__, str(e)[:80]))
                    continue
                if payload is None or not sid:
                    continue
                if full:
                    STORE.put_derived(sid, payload)
                else:
                    # 子进程只带回摘要；全 ctx 在 worker 结束时随进程回收
                    STORE.put_digest_raw(sid, payload)
        finally:
            if pool is not None:
                pool.shutdown(wait=True)
        if pool is None:
            for s in ext:
                warm_one(s)
        return failed

    if MONITOR_URL:
        threading.Thread(target=_probe_monitor, args=(MONITOR_URL,),
                         name="monitor-boot", daemon=True).start()
    if a.warm:
        t0 = time.time()
        sessions = load_index(light_first=False)
        targets = warm_targets(sessions)
        try:
            failed = do_warm(sessions, targets)
        except MemoryError:
            # 预热是可选加速：内存不够时宁可少热几个，也别让服务起不来。
            # warm_lines 同样会扫全库，一并跳过；页面按需解析仍可正常用。
            print("预热因内存不足提前停止，服务按需解析继续启动")
            failed = None
        if failed is not None:
            msg = "%s完成 %.2fs" % (warm_label(sessions, targets), time.time() - t0)
            if failed:
                who, kind, why = failed[0]
                msg += "，跳过 %d 个（首个 %s: %s: %s）" % (len(failed), who[:12], kind, why)
            print(msg)
            trim_heap()
            warm_lines()
    url = "http://%s:%d/" % (a.host, a.port)
    print("服务已启动: %s" % url)
    if TOKEN:
        print("  已启用访问令牌：浏览器用 %s?token=*** 打开，或带 Authorization: Bearer ***" % url)
    print("  纯 HTML 导航，无 JavaScript；每次请求只返回一屏。Ctrl+C 停止。")
    if listen_fd is not None:
        # 接管桌面启动器预绑定的监听套接字：内核队列已在浏览器弹出瞬间受理 TCP 握手，
        # 立刻清除 inheritable 防止后续进程池 worker 继承端口。
        class _AdoptedServer(ThreadingHTTPServer):
            def __init__(self, server_address, RequestHandlerClass, fd):
                super().__init__(server_address, RequestHandlerClass, bind_and_activate=False)
                self.socket = socket.socket(fileno=fd)
                self.socket.set_inheritable(False)
                self.server_address = self.socket.getsockname()[:2]
                self.server_name = socket.getfqdn(self.server_address[0])
                self.server_port = self.server_address[1]
        srv = _AdoptedServer((a.host, a.port), Handler, listen_fd)
        listen_fd = None
    else:
        srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    srv.first_index_sent = threading.Event()
    if a.idle_timeout > 0:
        desc = ("%d 小时" % (a.idle_timeout // 3600)
                if a.idle_timeout % 3600 == 0 else "%d 秒" % a.idle_timeout)
        print("  空闲 %s 无访问将自动停止（--idle-timeout 可调，0 关闭）" % desc)

        def _idle_watch():
            limit = a.idle_timeout
            step = min(60.0, max(5.0, limit / 10.0))
            while True:
                time.sleep(step)
                if idle_seconds() >= limit:
                    print("空闲 %d 秒无访问，自动停止服务" % limit, file=sys.stderr)
                    threading.Thread(target=srv.shutdown, daemon=True).start()
                    return

        threading.Thread(target=_idle_watch, daemon=True, name="idle-watch").start()
    if not a.warm and not os.environ.get("TRACE_NO_WARM_BG"):
        # 后台预热全部会话：不阻塞监听，首页先走；/stats、/rank 这类全量页
        # 几秒后即热。与请求并发解析同一会话时由 Store._loading 事件去重，
        # 不会重复解析，也不会预解析隐私会话。
        # TRACE_NO_WARM_BG=1 可完全关掉它（调流式/冷态性能时用，否则后台预热
        # 会把 GIL 占满，单页解析能被拖慢 3~4 倍）。
        def _warm_bg():
            t0 = time.time()
            try:
                sessions = load_index()
                targets = warm_targets(sessions)
                # 桌面首屏优先，纯后台启动也会在短暂宽限后开始预热详情。
                srv.first_index_sent.wait(timeout=1.0)
                do_warm(sessions, targets)
                print("后台%s完成 %.2fs" % (warm_label(sessions, targets),
                                         time.time() - t0), file=sys.stderr)
                trim_heap()
                warm_lines()
            except Exception:
                pass
        threading.Thread(target=_warm_bg, daemon=True,
                         name="warm-sessions").start()
    try:
        srv.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        _IC.close()
    print("已停止")


if __name__ == "__main__":
    main()
