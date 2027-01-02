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
import functools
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
import zlib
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
from core.desktop import SOURCE_HEADER, source_digest, version_key as _ver_key
from core.text import local_midnight
from core import bloom as bloom_mod
from core import index_cache as _IC
from core import memory as mem

# Linux 桌面用启动时的源码快照识别旧进程。Windows 单文件版的模块在内存中。
SOURCE_DIGEST = getattr(sys, "_tt_bundle_id", "") or (
    source_digest() if os.name == "posix" and os.path.isfile(__file__) else "")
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
_PUBLIC_SESSION_SKIP = frozenset(("path", "_raw_ws", "_day_usage", "_light_cost", "digest", "rows_b", "rows_c", "uses",
                                    "file", "_rev", "_parts", "bloom", "bloom_scope"))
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
    ("opencode", "OpenCode", "OC", "var(--p5)"),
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
    # OpenCode：极简双层几何方框标识
    '<symbol id="tt-p-opencode" viewBox="0 0 16 16" fill="currentColor">'
    '<path fill-rule="evenodd" clip-rule="evenodd" d="M2.2 2.2h11.6v11.6H2.2V2.2zm2.2 2.2v7.2h7.2V4.4H4.4z"/>'
    '<rect x="6.2" y="6.2" width="3.6" height="3.6" opacity=".72"/>'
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


def _env_skip_subagents():
    raw = (os.environ.get("TRACE_SKIP_SUBAGENTS") or "").strip().lower()
    if not raw:
        return None
    if raw in ("0", "false", "off", "no"):
        return False
    return True


# 静态 CSS 预压缩 gzip 开关（默认开启）：全部模块压缩后约 20 KB 内存，传输缩小约 4.3×。
# 可在 /perf 页切换并跨重启记忆；关闭后按需停用且不再生成预压缩缓冲。
GZIP_STATIC = (_env_no_gzip() is not True)
G.set_skip_subagents(_env_skip_subagents() is True)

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
                msg = ("已下载到 <code>%s</code>。双击新版 TokenTrace.bat 即可更新本机程序、"
                       "桌面快捷方式和 tt 命令。" % path)
            else:
                msg = ("已下载并校验 <code>%s</code>。安装：<br>"
                       "<code>sudo dpkg -i %s</code>" % (path, path))
        else:
            title = "下载未完成"
            msg = ("%s<br>可直接打开 Release 手动下载；访问不了 GitHub 时，"
                   "可用 <code>TRACE_MIRROR=https://ghfast.top</code> 启动后重试。"
                   % esc(dl.get("info") or "网络或校验失败"))
            acts = ('<a class="btn" href="#">关闭</a>'
                    '<form class="act-form" method="post" action="/download">'
                    '<button class="btn" type="submit">重试下载</button></form>')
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
                '<form class="act-form" method="post" action="/check">'
                '<button class="btn on" type="submit">重新检查</button></form>')
    elif update_newer():
        eyebrow = "更新检查"
        title = "有可用更新 v%s" % esc(UPDATE.get("latest"))
        via = ("（经镜像 %s 获取）" % esc(UPDATE.get("via")) if UPDATE.get("via") else "")
        msg = ("当前运行版本 v%s，前往发布页查看更新说明与安装包%s。"
               % (esc(APP_VERSION), via))
        acts = ('<a class="btn" href="#">知道了</a>'
                '<form class="act-form" method="post" action="/download">'
                '<button class="btn" type="submit">下载到本地</button></form>'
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
    "state", "part", "seg", "cx", "n", "model", "raw", "public", "time_by",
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
            '<form class="act-form" method="post" action="/update-toggle">'
            '<input type="hidden" name="on" value="0">'
            '<button class="cfg-item sw on" type="submit" role="switch" aria-checked="true" '
            'title="点击关闭自动检查更新">'
            '%s<span class="cfg-meta"><span class="sw-t">自动检查更新</span>'
            '<span class="cfg-sub">启动时比对版本 · 不上传本地数据</span></span>'
            '<span class="sw-tg" aria-hidden="true"><i></i></span></button></form>' % ic_auto)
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
        '<form class="act-form" method="post" action="/update-toggle">'
        '<input type="hidden" name="on" value="1">'
        '<button class="btn on" type="submit">确定开启</button></form>'
        '</div></div></div>')

    ic_on = _IC.enabled()
    perf_next = "0" if PERF_OPT else "1"
    perf_row = (
        '<div class="cfg-item perf-ctl">%s'
        '<span class="cfg-meta">'
        '<span class="perf-main">'
        '<form class="act-form" method="post" action="/perf-toggle">'
        '<input type="hidden" name="on" value="%s">'
        '<button class="sw-link" type="submit">性能优化</button></form>'
        '<span class="tip-wrap" tabindex="0" aria-label="性能优化说明">'
        '<span class="tip-ic" aria-hidden="true">i</span>'
        '<span class="tip-pop" id="perf-tip" role="tooltip">'
        '默认开启，使用同源静态 CSS 强缓存与 <code>content-visibility</code> 离屏延迟渲染技术以进一步优化性能开销，'
        '推荐低配电脑开启；如需保存静态 HTML，可直接使用下方「导出当前页离线 HTML」，或关闭此选项后刷新保存。'
        '如需配置可选的本机磁盘索引缓存，可点下方「更多性能选项」。'
        '</span></span></span>'
        '<span class="cfg-sub">静态 CSS 强缓存 · 离屏延迟渲染</span>'
        '</span>'
        '<form class="act-form" method="post" action="/perf-toggle">'
        '<input type="hidden" name="on" value="%s">'
        '<button class="sw%s" type="submit" role="switch" aria-checked="%s" aria-label="性能优化" '
        'aria-describedby="perf-tip">'
        '<span class="sw-tg" aria-hidden="true"><i></i></span></button></form></div>'
        % (ic_zap,
           perf_next,
           perf_next,
           " on" if PERF_OPT else "",
           "true" if PERF_OPT else "false")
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
        ver_btn = ('<form class="act-form" method="post" action="/check">'
                   '<button class="upd-ver" type="submit" '
                   'title="主动比对版本：检查后在本页弹出结果浮窗">检查更新</button></form>')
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
        '<a class="cfg-link cfg-row" href="/demo" title="只使用虚构记录，可逐条查看证据">'
        '<span class="cfg-name">交接练习</span><span class="cfg-tail">虚构记录 →</span></a>'
       '<a class="cfg-link cfg-row" href="%s" '
       'title="将当前页面打包为单文件离线 HTML 下载，不改动全局性能设置">'
       '%s<span class="cfg-name">导出当前页离线 HTML</span></a>'
        '<a class="cfg-link cfg-row" href="/skill" '
        'title="下载 Agent 接入技能 SKILL.md（离线可用，放入对应平台的 skills 目录即可）">'
        '%s<span class="cfg-name">导出 Agent 技能</span>'
        '<span class="cfg-tail">SKILL.md ↓</span></a>'
       '<a class="cfg-link cfg-row" href="/?refresh=1" '
       'title="清空外部源解析与全文缓存并全量重扫，耗时较长，适用于数据异常或释放内存">'
       '%s<span class="cfg-meta"><span class="perf-main">'
       '<span class="cfg-name">重新扫描本地会话</span>'
       '<span class="tip-wrap" tabindex="0" aria-label="重新扫描说明">'
       '<span class="tip-ic" aria-hidden="true">i</span>'
       '<span class="tip-pop" role="tooltip">清空缓存后全量重建，耗时较长，适用于数据异常或释放内存；'
       '工具栏「刷新」仅增量核对。</span></span></span>'
       '<span class="cfg-sub">清空缓存全量重建</span></span>'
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
    pool = [s for s in sessions if not G.skip_codex_deep(s)] if include_ext else [
        s for s in sessions if not is_ext_summary(s)]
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


def _est_derived_bytes(d):
    """估算单个已解析派生会话的内存占用（保守按 2 B/字符 + 元数据常数）。"""
    ctx = d.get("ctx") or ()
    calls = d.get("calls") or ()
    txt = 0
    for b in ctx:
        t = b.get("t")
        if t:
            txt += len(t)
    for c in calls:
        for o in c.get("out") or ():
            ot = o.get("text")
            if ot:
                txt += len(ot)
    return 65536 + len(ctx) * 256 + len(calls) * 384 + txt * 2


TAIL_RESUME_MAX = 8
_TAIL_HASH_CHUNK = 4 * 1024 * 1024


def _tail_buf_sha256(buf, nbytes):
    h = hashlib.sha256()
    mv = memoryview(buf)
    pos = 0
    while pos < nbytes:
        end = pos + _TAIL_HASH_CHUNK
        if end > nbytes:
            end = nbytes
        h.update(mv[pos:end])
        pos = end
    return h


def _tail_prefix_hasher(fh, nbytes):
    fh.seek(0)
    h = hashlib.sha256()
    rem = nbytes
    while rem > 0:
        chunk = fh.read(_TAIL_HASH_CHUNK if rem > _TAIL_HASH_CHUNK else rem)
        if not chunk:
            return None
        h.update(chunk)
        rem -= len(chunk)
    return h


def _link_tools_step(ctx, start_idx, pending, ids, pre_partial=None):
    """增量版 core.events.link_tools：仅修改 start_idx 之后的新块，旧块走写时复制。"""
    from core.events import command, is_shell
    for i in range(start_idx, len(ctx)):
        b = ctx[i]
        kind = b["k"]
        if kind == "user":
            pending.clear()
            continue
        if kind not in ("tool_call", "tool_result"):
            continue
        cid, tool = b.pop("cid", None), b.get("tool", "")
        if kind == "tool_call":
            pending[i] = tool
            if cid:
                ids[cid] = i
            if is_shell(tool) and not b.get("c"):
                b["c"] = command(b["t"])
            continue
        pre_req = b.get("request_idx")
        if pre_req is not None:
            if cid:
                ids.pop(cid, None)
            pending.pop(pre_req, None)
            if 0 <= pre_req < len(ctx) and ctx[pre_req].get("c") and not b.get("c"):
                b["c"] = ctx[pre_req]["c"]
            continue
        if b.get("link_basis") == "id" and not cid:
            continue
        start = ids.pop(cid, None) if cid else None
        basis = "id"
        if start is None and not cid:
            possible = [k for k, name in pending.items() if not tool or tool == name]
            if len(possible) == 1:
                start = possible[0]
                basis = "order"
        if start is None:
            continue
        pending.pop(start, None)
        request = ctx[start]
        if start < start_idx:
            if pre_partial is not None and start not in pre_partial:
                pre_partial[start] = request
            request = dict(request)
            ctx[start] = request
        request["result_idx"] = i
        b["request_idx"] = start
        b["link_basis"] = basis
        b["tool"] = request.get("tool") or tool
        if not tool and b["tool"]:
            b["l"] = "工具返回 · " + b["tool"]
        if request.get("c"):
            b["c"] = request["c"]


def _codex_filter_reasoning(codex_mod, raw_b, hb, enc_stats):
    """与 sources.codex._filter_reasoning_raw 等价的字节级加密思考统计与空摘要快跳。"""
    sp = hb.find(b'"summary":[]')
    if sp > 0 and hb[sp - 1] in (44, 123):
        empty_sum = True
        search_from = sp + 12
    else:
        empty_sum = codex_mod._is_empty_reasoning_summary(hb)
        search_from = 0
        if not empty_sum:
            bounds = codex_mod._reasoning_summary_bounds(raw_b)
            if bounds is not None:
                search_from = bounds[1]
    ep = raw_b.find(b'"encrypted_content":"', search_from)
    if ep > 0 and raw_b[ep - 1] in (44, 123):
        vs = ep + 21
        ve = raw_b.find(b'"', vs)
        if ve >= vs and raw_b.find(b"\\", vs, ve) < 0:
            enc_span = (vs, ve)
        else:
            enc_span = codex_mod._json_str_value_span(raw_b, b'"encrypted_content"', start=search_from)
    else:
        enc_span = codex_mod._json_str_value_span(raw_b, b'"encrypted_content"', start=search_from)
    if enc_span is not None and enc_span[1] > enc_span[0]:
        enc_stats[0] += 1
        enc_stats[1] += enc_span[1] - enc_span[0]
    if empty_sum:
        return None
    if enc_span is not None and enc_span[1] > enc_span[0]:
        return raw_b[:enc_span[0]] + raw_b[enc_span[1]:]
    return raw_b


def _codex_title_candidate(codex_mod, txt):
    t = txt.strip()
    if not t or codex_mod._CODEX_TAG_RE.match(t) or t.startswith(codex_mod._INJ_HEAD):
        return False
    return True


def _codex_turn_step(ctx, calls, start_call_idx, end_call_idx, user_blocks, turn_tmap, turns_assigned):
    """增量版 sources.bridge._turn_objects：只处理 [start_call_idx, end_call_idx) 的新增 calls。"""
    for ci in range(start_call_idx, end_call_idx):
        c = calls[ci]
        tid = c.get("turn")
        if tid in (None, ""):
            tid = 1
        t_pos = turn_tmap.get(tid)
        if t_pos is None:
            q = ""
            before = bisect.bisect_left(user_blocks, c.get("ctxN") or 0)
            pos = user_blocks[before - 1] if before else None
            if pos is not None:
                q = " ".join(ctx[pos]["t"].split())[:120]
            t = {"i": len(turns_assigned) + 1, "q": q, "n": 0, "inj": 0, "idx": pos,
                 "ts": ctx[pos].get("ts") if pos is not None else c.get("ts"),
                 "kind": "user", "disp": q}
            t_pos = len(turns_assigned)
            turn_tmap[tid] = t_pos
            turns_assigned.append(t)
        c["turn"] = turns_assigned[t_pos]["i"]
        turns_assigned[t_pos]["n"] += 1


def _codex_turns_finish(ctx, user_blocks, turns_assigned):
    out = [dict(t) for t in turns_assigned]
    seen = {t["idx"] for t in out}
    for idx in user_blocks:
        if idx not in seen:
            q = " ".join(ctx[idx]["t"].split())[:120]
            out.append({"i": len(out) + 1, "idx": idx, "ts": ctx[idx].get("ts"),
                        "q": q, "n": 0, "inj": 0, "kind": "user", "disp": q})
    return out


def _codex_tail_build(sid, path, old_d=None, ck=None):
    """纯 .jsonl Codex 会话尾部增量解析（keep_ctx=True, lean=False, tokens=True）。

    仅当 (dev, ino) 一致、st_size > offset 且 [0, offset) 全量 SHA-256 校验通过时复用
    old_d 的已提交前缀；任何不匹配或非常规情况返回 None，由调用方安全回退冷解析。
    """
    import mmap as _mmap
    from core import events as _ev, text as _txt
    from sources import codex as _cx

    if not (path and path.endswith(".jsonl")):
        return None
    resuming = (old_d is not None and ck is not None and ck.get("kind") == "codex"
                and ck.get("path") == path)
    if resuming and ck.get("sid") != sid:
        resuming = False
    try:
        fh = open(path, "rb")
    except OSError:
        return None
    mm = None
    hasher = None
    try:
        try:
            fst = os.fstat(fh.fileno())
            if not fst.st_size:
                return None
            dev_ino = (fst.st_dev, fst.st_ino)
            if resuming:
                base_off = ck["offset"]
                if dev_ino != ck["dev_ino"] or fst.st_size <= base_off:
                    return None
                hasher = _tail_prefix_hasher(fh, base_off)
                if hasher is None or hasher.hexdigest() != ck["prefix_sha256"]:
                    return None
                fh.seek(base_off)
                buf = fh.read()
                buf_size = len(buf)
            else:
                base_off = 0
                buf_size = fst.st_size
                try:
                    mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
                    buf = mm
                except (OSError, ValueError):
                    fh.seek(0)
                    buf = fh.read()
                    buf_size = len(buf)
        except OSError:
            return None

        if resuming:
            old_ctx = old_d["ctx"]
            old_calls = old_d["calls"]
            ctx_base = ck["ctx_len"]
            calls_base = ck["calls_len"]
            ctx = list(old_ctx[:ctx_base])
            pre_restore = ck.get("pre_partial_ctx")
            if pre_restore:
                for idx, orig in pre_restore.items():
                    if idx < ctx_base:
                        ctx[idx] = orig
            calls = list(old_calls[:calls_base]) if ck["has_fresh"] else []
            meta = dict(ck["meta"])
            model = ck["model"]
            nblocks = ck["nblocks"]
            has_fresh = bool(ck["has_fresh"])
            pending = list(ck["pending"])
            response = list(ck["response"])
            reason_out = list(ck["reason_out"])
            markers = [dict(m) for m in ck["markers"]]
            enc_stats = list(ck["enc_stats"])
            reset_pending = bool(ck["reset_pending"])
            bad = ck["bad"]
            events = list(ck["events"])
            messages = dict(ck["messages"])
            legacy_raw = None if has_fresh else [dict(c) for c in ck["legacy_raw"]]
            user_blocks = list(ck["user_blocks"])
            title_text = ck["title_text"]
            link_pending = dict(ck["link_pending"])
            link_ids = dict(ck["link_ids"])
            turn_tmap = dict(ck["turn_tmap"])
            turns_assigned = [dict(t) for t in ck["turns_assigned"]]
            cow_limit = ctx_base
        else:
            ctx_base = 0
            calls_base = 0
            ctx = []
            calls = []
            meta = {}
            model = ""
            nblocks = 0
            has_fresh = False
            pending = []
            response = []
            reason_out = []
            markers = []
            enc_stats = [0, 0, 0, 0]
            reset_pending = False
            bad = 0
            events = []
            messages = {}
            legacy_raw = []
            user_blocks = []
            title_text = None
            link_pending = {}
            link_ids = {}
            turn_tmap = {}
            turns_assigned = []
            cow_limit = 0

        jdec = _cx._JDEC
        ms_fn = _txt._ms
        est_fn = _txt.est_tokens
        strip_img = _txt.strip_image_payloads
        rec_types = _cx._record_types
        used_top = _cx._USED_TOP_TYPES
        resp_blk = _cx._RESPONSE_BLOCK_TYPES
        turn_bytes = _cx._TURN_BYTES
        turn_types = _cx._TURN_TYPES
        block_kind = _cx._BLOCK_KIND
        fast_ts_rx = _cx._FAST_TS_RX
        is_inj_user = _cx._is_injected_user
        text_fn = _cx._text
        reason_sum_fn = _cx._reasoning_summary_text
        sub_kind_fn = _cx._sub_thread_kind
        turn_event_fn = _cx._turn_event
        tool_label_fn = _cx._tool_label
        is_shell_fn = _ev.is_shell
        cmd_fn = _ev.command
        exit_code_fn = _ev.exit_code
        snap = None
        commit_rel = buf_size
        in_partial = False
        pre_partial_ctx = {}

        def _capture_snap(rel_off):
            nonlocal snap, commit_rel
            commit_rel = rel_off
            snap = {
                "meta": dict(meta),
                "model": model,
                "nblocks": nblocks,
                "has_fresh": has_fresh,
                "pending": list(pending),
                "response": list(response),
                "reason_out": list(reason_out),
                "markers": [dict(m) for m in markers],
                "enc_stats": list(enc_stats),
                "reset_pending": reset_pending,
                "bad": bad,
                "events": list(events),
                "messages": dict(messages),
                "ctx_len": len(ctx),
                "calls_len": len(calls) if has_fresh else 0,
                "legacy_raw": None if has_fresh else [dict(c) for c in legacy_raw],
                "user_blocks": list(user_blocks),
                "title_text": title_text,
                "link_pending": dict(link_pending),
                "link_ids": dict(link_ids),
                "turn_tmap": dict(turn_tmap),
                "turns_assigned": [dict(t) for t in turns_assigned],
            }

        def _handle_compacted_head(hb):
            nonlocal reset_pending
            p_pl = hb.find(b'"payload"')
            if p_pl <= 0:
                return False
            m_ts = fast_ts_rx.search(hb, 0, p_pl)
            if not m_ts or hb.count(b"{", 0, m_ts.start()) != 1:
                return False
            raw_ts = m_ts.group(1)
            if raw_ts is not None:
                try:
                    ts_val = ms_fn(raw_ts.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    return False
            else:
                num_b = m_ts.group(2)
                ts_val = ms_fn(float(num_b) if b"." in num_b else int(num_b))
            markers.append({"at": nblocks, "ts": ts_val,
                            "kind": "compacted", "marker_only": True})
            pending.clear()
            response.clear()
            reason_out.clear()
            reset_pending = True
            return True

        def _flush_links(up_to_partial):
            nonlocal cow_limit
            if up_to_partial:
                _link_tools_step(ctx, cow_limit, link_pending, link_ids, pre_partial_ctx)
            else:
                _link_tools_step(ctx, cow_limit, link_pending, link_ids, None)
                cow_limit = len(ctx)

        pos = 0
        while pos < buf_size:
            nl = buf.find(b"\n", pos)
            if nl < 0:
                _flush_links(False)
                _capture_snap(pos)
                in_partial = True
                end = buf_size
            else:
                end = nl
            if end == pos or (buf[pos] in (13, 32, 9) and not buf[pos:end].strip()):
                pos = end + 1
                continue
            is_reasoning = False
            e = end
            while e > pos and buf[e - 1] in (13, 32, 9):
                e -= 1
            if e > pos and buf[e - 1] == 125:
                is_long = end - pos > 512
                hb = buf[pos:pos + 512] if is_long else buf[pos:end]
                top_t, pt, _after = rec_types(hb)
                if top_t is not None:
                    if top_t not in used_top:
                        pos = end + 1
                        continue
                    if top_t == b"compacted":
                        if _handle_compacted_head(hb):
                            pos = end + 1
                            continue
                    elif top_t == b"event_msg":
                        if pt is not None and pt not in turn_bytes:
                            if has_fresh or pt != b"token_count":
                                pos = end + 1
                                continue
                    elif top_t == b"response_item" and pt is not None:
                        if pt not in resp_blk:
                            if pt == b"reasoning":
                                is_reasoning = True
                            elif pt != b"compaction":
                                pos = end + 1
                                continue
            raw_b = buf[pos:end]
            if is_reasoning:
                raw_b = _codex_filter_reasoning(_cx, raw_b, hb, enc_stats)
                if raw_b is None:
                    pos = end + 1
                    continue
            raw_b = strip_img(raw_b)
            try:
                d = jdec(raw_b.decode("utf-8"))
            except UnicodeDecodeError:
                try:
                    d = jdec(raw_b.decode("utf-8", "replace"))
                except (ValueError, RecursionError):
                    d = None
            except (ValueError, RecursionError):
                d = None
                if raw_b.startswith(b"\xef\xbb\xbf"):
                    try:
                        d = jdec(raw_b[3:].decode("utf-8", "replace"))
                    except (ValueError, RecursionError):
                        pass
            if not isinstance(d, dict):
                bad += 1
                pos = end + 1
                continue
            pos = end + 1

            t = d.get("type")
            pl = d.get("payload") or {}
            pt = pl.get("type") if isinstance(pl, dict) else None
            if t == "event_msg" and isinstance(pt, str) and pt in turn_types:
                events.append(turn_event_fn(pl, d.get("timestamp"), nblocks))
                continue
            if t == "session_meta":
                if meta:
                    continue
                source = pl.get("source")
                sub = source.get("subagent") if isinstance(source, dict) else None
                spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
                parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
                root_sid = pl.get("session_id") or pl.get("id") or ""
                tid = pl.get("id") if isinstance(pl.get("id"), str) else ""
                sub_kind = sub_kind_fn(pl)
                p_raw = pl.get("parent_thread_id") if isinstance(pl.get("parent_thread_id"), str) else ""
                parent_root = (parent if isinstance(parent, str) and parent else (p_raw or root_sid)) if sub_kind else ""
                meta = {"sid": root_sid, "cwd": pl.get("cwd") or "",
                        "parent": parent if isinstance(parent, str) else "",
                        "tid": tid,
                        "is_sub_thread": bool(sub_kind),
                        "sub_kind": sub_kind,
                        "parent_root": parent_root,
                        "cli": pl.get("cli_version") or "",
                        "provider": pl.get("model_provider") or "",
                        "ts": ms_fn(d.get("timestamp"))}
                if pl.get("id") and pl["id"] != meta["sid"]:
                    meta["_turn_other_thread"] = True
                continue
            if t == "compacted":
                markers.append({"at": nblocks, "ts": ms_fn(d.get("timestamp")),
                                "kind": "compacted", "marker_only": True})
                pending.clear()
                response.clear()
                reason_out.clear()
                reset_pending = True
                continue
            if t == "turn_context":
                model = pl.get("model") or model
                continue
            if t == "token_usage_record":
                if not has_fresh:
                    has_fresh = True
                    legacy_raw = None
                    calls = []
                    turn_tmap.clear()
                    turns_assigned.clear()
                    calls_base = 0
                u = pl.get("usage") or {}
                rt = u.get("reasoning_output_tokens")
                if isinstance(rt, int) and not isinstance(rt, bool) and rt > 0:
                    enc_stats[3] += rt
                seq = len(calls) + 1
                call = {"pin": u.get("input_tokens") or 0,
                        "hit": u.get("cached_input_tokens") or 0,
                        "pout": u.get("output_tokens") or 0,
                        "ts": ms_fn(d.get("timestamp")), "model": model, "ctxN": nblocks,
                        "turn": pl.get("turn_id") or pl.get("root_turn_id") or "",
                        "tool": tool_label_fn(pending),
                        "seq": seq, "vf": 0, "credit": 0, "src": "codex"}
                out_list = []
                if reason_out:
                    out_list.extend({"kind": "reasoning", "label": "思考摘要", "text": r_txt}
                                    for r_txt in reason_out)
                    reason_out.clear()
                if response:
                    call["ctxN"] = response[0]
                    for idx in response:
                        b = ctx[idx]
                        if idx < cow_limit:
                            if in_partial and idx not in pre_partial_ctx:
                                pre_partial_ctx[idx] = b
                            b = dict(b)
                            ctx[idx] = b
                        b["seq"] = seq
                        if b["k"] == "assistant":
                            out_list.append({"kind": "assistant", "label": "助手回复",
                                             "text": b["t"], "idx": idx})
                    response = []
                call["out"] = out_list
                if reset_pending and call["pin"]:
                    call["reset_before"] = True
                    reset_pending = False
                pending = []
                calls.append(call)
                continue
            if t == "response_item":
                if pt == "reasoning":
                    s_txt = reason_sum_fn(pl)
                    if s_txt:
                        enc_stats[2] += 1
                        reason_out.append(s_txt)
                    continue
                if pt == "compaction":
                    markers.append({"at": nblocks, "ts": ms_fn(d.get("timestamp")),
                                    "kind": "compaction", "marker_only": True})
                    continue
                k = block_kind.get(pt)
                if pt == "message":
                    role = pl.get("role") or "assistant"
                    k = {"user": "user", "assistant": "assistant"}.get(role, "injected")
                if k:
                    nblocks += 1
                if pt in ("function_call", "custom_tool_call"):
                    pending.append(pl.get("name") or "?")
                if k:
                    txt = text_fn(pl) if pt in ("message", "agent_message") else (
                        pl.get("arguments") or pl.get("input") or "")
                    if pt in ("function_call_output", "custom_tool_call_output"):
                        txt = pl.get("output") or ""
                    if not isinstance(txt, str):
                        txt = json.dumps(txt, ensure_ascii=False)
                    if k == "user" and is_inj_user(txt):
                        k = "injected"
                    if k == "assistant" and pl.get("role") == "assistant":
                        phase = pl.get("phase")
                        tid = pl.get("turn_id")
                        messages[len(ctx)] = (
                            phase if phase in ("final_answer", "commentary", None) else "other",
                            tid if isinstance(tid, str) else "")
                    if k in ("assistant", "tool_call"):
                        response.append(len(ctx))
                    elif k == "user":
                        response.clear()
                        pending.clear()
                    if k == "user":
                        user_blocks.append(len(ctx))
                        if title_text is None and _codex_title_candidate(_cx, txt):
                            title_text = txt
                    kind_label = {"user": "用户输入",
                                  "assistant": "助手回复",
                                  "tool_call": "工具参数 · %s" % (pl.get("name") or ""),
                                  "tool_result": "工具返回 · %s" % (pl.get("name") or ""),
                                  "injected": "系统提示"}[k]
                    blk = {"k": k, "l": kind_label, "n": len(txt), "t": txt,
                           "c": "", "ts": ms_fn(d.get("timestamp")),
                           "e": est_fn(txt), "src": "codex"}
                    if k in ("tool_call", "tool_result"):
                        tool = pl.get("name") or ""
                        blk.update(tool=tool, cid=pl.get("call_id"),
                                   exit_code=exit_code_fn(pl) if k == "tool_result" else None)
                        if k == "tool_call" and is_shell_fn(tool):
                            blk["c"] = cmd_fn(txt)
                    ctx.append(blk)
                continue
            if t == "event_msg" and pt == "token_count":
                if not has_fresh:
                    info = pl.get("info") or {}
                    tot = info.get("total_token_usage") or {}
                    last = info.get("last_token_usage") or {}
                    if tot or last:
                        legacy_raw.append({"_legacy": (tot, last), "ts": ms_fn(d.get("timestamp")),
                                           "model": model, "ctxN": nblocks, "turn": "", "tool": ""})

        if snap is None:
            _flush_links(False)
            _capture_snap(buf_size)
        else:
            _flush_links(True)

        # 验证 file_hint 身份与 sources.codex.build 完全一致，避免多分片误绑
        r_sid = meta.get("sid") or os.path.basename(path).replace("rollout-", "").split(".")[0]
        is_sub = bool(meta.get("is_sub_thread") or meta.get("parent"))
        if not ((is_sub and meta.get("tid") == sid) or (not is_sub and r_sid == sid)):
            return None

        if has_fresh:
            out_calls = calls
            if snap["has_fresh"]:
                snap_calls_len = snap["calls_len"]
                turn_start = calls_base if (resuming and ck["has_fresh"]) else 0
                _codex_turn_step(ctx, out_calls, turn_start, snap_calls_len,
                                 snap["user_blocks"], turn_tmap, turns_assigned)
                snap["turn_tmap"] = dict(turn_tmap)
                snap["turns_assigned"] = [dict(t) for t in turns_assigned]
                if snap_calls_len < len(out_calls):
                    part_tmap = dict(turn_tmap)
                    part_assigned = [dict(t) for t in turns_assigned]
                    _codex_turn_step(ctx, out_calls, snap_calls_len, len(out_calls),
                                     user_blocks, part_tmap, part_assigned)
                    turns = _codex_turns_finish(ctx, user_blocks, part_assigned)
                else:
                    turns = _codex_turns_finish(ctx, user_blocks, turns_assigned)
            else:
                part_tmap, part_assigned = {}, []
                _codex_turn_step(ctx, out_calls, 0, len(out_calls),
                                 user_blocks, part_tmap, part_assigned)
                turns = _codex_turns_finish(ctx, user_blocks, part_assigned)
        else:
            out_calls = _cx._normalize_calls(legacy_raw or [])
            for c in out_calls:
                c.setdefault("out", [])
                c.setdefault("vf", 0)
                c.setdefault("credit", 0)
                c.setdefault("src", "codex")
            part_tmap, part_assigned = {}, []
            _codex_turn_step(ctx, out_calls, 0, len(out_calls),
                             user_blocks, part_tmap, part_assigned)
            turns = _codex_turns_finish(ctx, user_blocks, part_assigned)

        cwd = meta.get("cwd") or ""
        title = _cx._title([{"k": "user", "t": title_text}], cwd) if title_text is not None else _cx._title([], cwd)
        out_meta = {"aiTitle": title, "_compactions": markers, "_skipped_lines": bad}
        if events:
            out_meta["_turn_events"] = events
        if messages:
            out_meta["_turn_messages"] = messages
        if meta.get("_turn_other_thread"):
            out_meta["_turn_other_thread"] = True
        if enc_stats[0]:
            out_meta["_enc_reasoning_count"] = enc_stats[0]
            out_meta["_enc_reasoning_bytes"] = enc_stats[1]
        if enc_stats[2]:
            out_meta["_reasoning_summary_count"] = enc_stats[2]
        if enc_stats[3]:
            out_meta["_reasoning_tokens"] = enc_stats[3]

        new_off = base_off + commit_rel
        new_ck = None
        if new_off > 0:
            if hasher is None:
                hasher = _tail_buf_sha256(buf, commit_rel)
            elif commit_rel > 0:
                hasher.update(memoryview(buf)[:commit_rel])
            # 若存在 partial 行且它推进了 turn_tmap/turns_assigned，snap 里仍是 commit_rel 之前的干净状态！
            snap.update(kind="codex", sid=sid, path=path, dev_ino=dev_ino,
                        offset=new_off, prefix_sha256=hasher.hexdigest(),
                        pre_partial_ctx=pre_partial_ctx)
            new_ck = snap
        return ctx, out_calls, out_meta, turns, new_ck, resuming
    finally:
        if mm is not None:
            mm.close()
        fh.close()


def _wb_tail_build(sid, path, old_d=None, ck=None):
    """纯 .jsonl WorkBuddy 会话尾部增量解析（full=True, tokens=True, lean=False, keep_outputs=True）。"""
    import mmap as _mmap
    from core import events as _ev

    if not (path and path.endswith(".jsonl")):
        return None
    resuming = (old_d is not None and ck is not None and ck.get("kind") == "workbuddy"
                and ck.get("path") == path)
    if resuming and ck.get("sid") != sid:
        resuming = False
    try:
        fh = open(path, "rb")
    except OSError:
        return None
    mm = None
    hasher = None
    try:
        try:
            fst = os.fstat(fh.fileno())
            if not fst.st_size:
                return None
            dev_ino = (fst.st_dev, fst.st_ino)
            if resuming:
                base_off = ck["offset"]
                if dev_ino != ck["dev_ino"] or fst.st_size <= base_off:
                    return None
                hasher = _tail_prefix_hasher(fh, base_off)
                if hasher is None or hasher.hexdigest() != ck["prefix_sha256"]:
                    return None
                fh.seek(base_off)
                buf = fh.read()
                buf_size = len(buf)
            else:
                base_off = 0
                buf_size = fst.st_size
                try:
                    mm = _mmap.mmap(fh.fileno(), 0, access=_mmap.ACCESS_READ)
                    buf = mm
                except (OSError, ValueError):
                    fh.seek(0)
                    buf = fh.read()
                    buf_size = len(buf)
        except OSError:
            return None

        if resuming:
            ctx_base = ck["ctx_len"]
            calls_base = ck["calls_len"]
            turns_base = ck["turns_len"]
            ctx = list(old_d["ctx"][:ctx_base])
            pre_restore = ck.get("pre_partial_ctx")
            if pre_restore:
                for idx, orig in pre_restore.items():
                    if idx < ctx_base:
                        ctx[idx] = orig
            calls = list(old_d["calls"][:calls_base])
            turns = [dict(t) for t in old_d["turns"][:turns_base]]
            for t in turns:
                t.pop("first_idx", None)
                t.pop("last_idx", None)
                t.pop("last_ts", None)
            meta = dict(ck["meta"])
            skipped = ck["skipped"]
            cur_ln = ck["cur_ln"]
            out_buf = list(ck["out_buf"])
            call_cmd = dict(ck["call_cmd"])
            cur_idx = ck["cur_idx"]
            cur = turns[cur_idx] if cur_idx is not None else None
            if cur is not None and ck.get("cur_n") is not None:
                cur["n"] = ck["cur_n"]
            vf = ck["vf"]
            compactions = [dict(m) for m in ck["compactions"]]
            wb_turns = [dict(e) for e in ck["wb_turns"]]
            wb_starts = dict(ck["wb_starts"])
            wb_replies = dict(ck["wb_replies"])
            wb_closed = set(ck["wb_closed"])
            wb_reply_meta = dict(ck["wb_reply_meta"])
            wb_has_terminal = bool(ck["wb_has_terminal"])
            link_pending = dict(ck["link_pending"])
            link_ids = dict(ck["link_ids"])
            cow_limit = ctx_base
        else:
            ctx = []
            calls = []
            turns = []
            meta = {}
            skipped = 0
            cur_ln = 0
            out_buf = []
            call_cmd = {}
            cur_idx = None
            cur = None
            vf = 0
            compactions = []
            wb_turns = []
            wb_starts = {}
            wb_replies = {}
            wb_closed = set()
            wb_reply_meta = {}
            wb_has_terminal = False
            link_pending = {}
            link_ids = {}
            cow_limit = 0

        jdec = G._JDEC
        ms_fn = G._ms
        est_fn = G.est_tokens
        text_of = G.text_of
        seg_user = G.seg_user
        user_kind = G.user_kind
        user_disp = G.user_disp
        brief_fn = G.brief
        wb_stop = G._WB_STOP
        is_shell_fn = _ev.is_shell
        cmd_fn = _ev.command
        exit_code_fn = _ev.exit_code
        is_tool_err = _ev.is_tool_error
        tool_err_code = _ev.tool_error_code
        wb_tid_rx = re.compile(r"[a-zA-Z0-9_.:-]{1,160}")
        snap = None
        commit_rel = buf_size
        in_partial = False
        pre_partial_ctx = {}

        def _usage_of(d):
            prov = d.get("providerData") or {}
            ru = prov.get("rawUsage") or {}
            u = (d.get("message") or {}).get("usage") or {}
            return prov, ru, u

        def _val(*pairs):
            for src, k in pairs:
                v = src.get(k)
                if v is not None:
                    return v
            return 0

        def _push(d, kind, label, text, cmd=""):
            ctx.append({"k": kind, "l": label, "n": len(text), "t": text,
                        "c": cmd if cmd else "", "p": "",
                        "ts": ms_fn(d.get("timestamp")), "ln": cur_ln,
                        "e": est_fn(text),
                        "turn": cur["i"] if cur else 0})
            if kind in ("tool_call", "tool_result"):
                ctx[-1].update(tool=d.get("name") or "", cid=d.get("callId"))
                if kind == "tool_result":
                    ctx[-1]["exit_code"] = exit_code_fn(d)
                    if d.get("status") == "incomplete":
                        ctx[-1]["tool_status"] = "incomplete"
                    elif is_tool_err(d):
                        ctx[-1]["tool_status"] = "error"
                    tec = tool_err_code(d)
                    if tec:
                        ctx[-1]["tool_error_code"] = tec
            if kind == "user" and cur:
                ctx[-1]["origin"] = cur["kind"]

        def _flush_links(up_to_partial):
            nonlocal cow_limit
            if up_to_partial:
                _link_tools_step(ctx, cow_limit, link_pending, link_ids, pre_partial_ctx)
            else:
                _link_tools_step(ctx, cow_limit, link_pending, link_ids, None)
                cow_limit = len(ctx)

        def _capture_snap(rel_off):
            nonlocal snap, commit_rel
            commit_rel = rel_off
            snap = {
                "meta": dict(meta),
                "skipped": skipped,
                "cur_ln": cur_ln,
                "out_buf": list(out_buf),
                "call_cmd": dict(call_cmd),
                "cur_idx": cur_idx,
                "cur_n": cur["n"] if cur is not None else None,
                "vf": vf,
                "compactions": [dict(m) for m in compactions],
                "wb_turns": [dict(e) for e in wb_turns],
                "wb_starts": dict(wb_starts),
                "wb_replies": dict(wb_replies),
                "wb_closed": set(wb_closed),
                "wb_reply_meta": dict(wb_reply_meta),
                "wb_has_terminal": wb_has_terminal,
                "link_pending": dict(link_pending),
                "link_ids": dict(link_ids),
                "ctx_len": len(ctx),
                "calls_len": len(calls),
                "turns_len": len(turns),
            }

        pos = 0
        while pos < buf_size:
            nl = buf.find(b"\n", pos)
            if nl < 0:
                _flush_links(False)
                _capture_snap(pos)
                in_partial = True
                end = buf_size
            else:
                end = nl
            cur_ln += 1
            raw = buf[pos:end]
            pos = end + 1
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            if line.startswith("\ufeff"):
                line = line[1:]
            try:
                d = jdec(line)
            except (ValueError, UnicodeError):
                d = None
            if not isinstance(d, dict):
                skipped += 1
                continue
            t = d.get("type")
            if t == "session-meta" and not meta:
                meta = d
            elif t == "function_call":
                prov, ru, u = _usage_of(d)
                rec = {
                    "seq": len(calls) + 1,
                    "ts": ms_fn(d.get("timestamp")),
                    "model": prov.get("requestModelName") or prov.get("model") or "?",
                    "tool": d.get("name") or "",
                    "pin": _val((ru, "prompt_tokens"), (u, "input_tokens")),
                    "pout": _val((ru, "completion_tokens"), (u, "output_tokens")),
                    "hit": _val((ru, "prompt_cache_hit_tokens"), (u, "cache_read_input_tokens")),
                    "ctxN": len(ctx),
                    "vf": vf,
                    "out": out_buf[:],
                    "credit": _val((ru, "credit")),
                    "turn": cur["i"] if cur else 0,
                }
                calls.append(rec)
                if cur is not None:
                    cur["n"] += 1
                out_buf = []
                args = d.get("arguments")
                if isinstance(args, str) and args.strip():
                    cid = d.get("callId")
                    has_uesc = "\\u" in args
                    if cid or has_uesc:
                        try:
                            parsed = jdec(args)
                        except Exception:
                            parsed = None
                        if cid:
                            if is_shell_fn(d.get("name")) and isinstance(parsed, dict):
                                call_cmd[cid] = cmd_fn(parsed)
                            else:
                                call_cmd[cid] = (brief_fn(parsed) if parsed is not None
                                                 else args.strip().replace("\n", " "))
                        if has_uesc and parsed is not None:
                            try:
                                args = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
                            except Exception:
                                pass
                    _push(d, "tool_call", "调用 %s 的参数" % d.get("name", ""), args)
                    ctx[-1]["seq"] = rec["seq"]
            elif t == "reasoning":
                out_buf.append({"kind": "reasoning", "label": "思考", "text": text_of(d)})
            elif t == "function_call_result":
                cmd = call_cmd.get(d.get("callId") or "", "")
                _push(d, "tool_result", ("工具结果 · %s" % (d.get("name") or "")).strip(), text_of(d), cmd)
            elif t == "message" and d.get("role") == "user":
                raw_t = text_of(d)
                plain, inj = seg_user(raw_t)
                prov = d.get("providerData") or {}
                if prov.get("isCompacted"):
                    vf = len(ctx)
                    compactions.append({
                        "at": vf,
                        "chars": len(plain) + sum(len(x) for x in inj),
                        "kind": prov.get("compactType") or "?",
                        "is_summary": bool(prov.get("isSummary")),
                        "ts": ms_fn(d.get("timestamp")),
                        "before_seq": len(calls),
                    })
                kind = user_kind(raw_t, prov, plain, inj)
                tid = prov.get("conversationRequestId") if kind == "user" else None
                if isinstance(tid, str) and tid not in wb_starts and wb_tid_rx.fullmatch(tid):
                    ev_obj = dict(kind="start", turn_id=tid, basis="acp_request",
                                  at=len(ctx), ts=ms_fn(d.get("timestamp")))
                    wb_starts[tid] = len(wb_turns)
                    wb_turns.append(ev_obj)
                cur = {"i": len(turns) + 1,
                       "q": re.sub(r"</?user_query>", "", plain or "（只有系统注入）").replace("\n", " ").strip()[:120],
                       "idx": len(ctx) if plain else None, "ts": ms_fn(d.get("timestamp")),
                       "n": 0, "inj": sum(len(x) for x in inj),
                       "kind": kind, "disp": user_disp(kind, raw_t, plain)}
                cur_idx = len(turns)
                turns.append(cur)
                if plain:
                    _push(d, "user", "压缩摘要" if prov.get("isCompacted") else "你的输入", plain)
                for x in inj:
                    _push(d, "injected", "系统注入", x)
            elif t == "message" and d.get("role") == "assistant":
                prov, ru, u = _usage_of(d)
                txt = text_of(d)
                calls.append({
                    "seq": len(calls) + 1,
                    "ts": ms_fn(d.get("timestamp")),
                    "model": prov.get("requestModelName") or prov.get("model") or "?",
                    "tool": "最终回答",
                    "pin": _val((ru, "prompt_tokens"), (u, "input_tokens")),
                    "pout": _val((ru, "completion_tokens"), (u, "output_tokens")),
                    "hit": _val((ru, "prompt_cache_hit_tokens"), (u, "cache_read_input_tokens")),
                    "ctxN": len(ctx),
                    "vf": vf,
                    "out": out_buf + [{"kind": "assistant", "label": "回答", "text": txt}],
                    "credit": _val((ru, "credit")),
                    "turn": cur["i"] if cur else 0,
                })
                if cur is not None:
                    cur["n"] += 1
                out_buf = []
                _push(d, "assistant", "助手的回答", txt)
                reply_tid = prov.get("conversationRequestId")
                if isinstance(reply_tid, str) and reply_tid in wb_starts:
                    wb_replies[reply_tid] = len(ctx) - 1
                    wb_reply_meta[reply_tid] = (
                        len(ctx) - 1, ms_fn(d.get("timestamp")),
                        d.get("status") == "completed" and bool((d.get("message") or {}).get("usage")))
                ctx[-1]["seq"] = len(calls)
                calls[-1]["out"][-1]["idx"] = len(ctx) - 1
            elif t == "acp-terminal-state":
                wb_has_terminal = True
                tid = d.get("requestId") or d.get("rootRequestId")
                if tid in wb_starts and tid not in wb_closed:
                    wb_closed.add(tid)
                    stop = d.get("stopReason")
                    ev_obj = dict(kind=wb_stop.get(stop, "unknown"), turn_id=tid,
                                  basis="acp_" + str(stop or "unknown"), at=len(ctx),
                                  ts=ms_fn(d.get("timestamp")))
                    reply = wb_replies.get(tid)
                    if reply is not None:
                        ev_obj["reply_idx"] = reply
                    wb_turns.append(ev_obj)

        if snap is None:
            _flush_links(False)
            _capture_snap(buf_size)
        else:
            _flush_links(True)

        out_meta = dict(meta)
        if skipped:
            out_meta["_skipped_lines"] = skipped
        if compactions:
            out_meta["_compactions"] = compactions
        if wb_turns and wb_has_terminal:
            out_meta["_turn_events"] = wb_turns
        elif wb_turns:
            inferred = []
            starts = sorted(wb_turns, key=lambda e: e["at"])
            for s_pos, start in enumerate(starts):
                tid = start["turn_id"]
                info = wb_reply_meta.get(tid)
                if not info:
                    continue
                idx, reply_ts, ok = info
                if not ok or not (start["at"] <= idx < len(ctx)) or ctx[idx]["k"] != "assistant":
                    continue
                stop = starts[s_pos + 1]["at"] if s_pos + 1 < len(starts) else len(ctx)
                if any(b["k"] in ("tool_call", "tool_result") for b in ctx[idx + 1:stop]):
                    continue
                inferred.append(start)
                inferred.append(dict(kind="completed", turn_id=tid, basis="inferred_final_reply",
                                     at=idx + 1, ts=reply_ts, reply_idx=idx))
            if inferred:
                out_meta["_turn_events"] = inferred

        new_off = base_off + commit_rel
        new_ck = None
        if new_off > 0:
            if hasher is None:
                hasher = _tail_buf_sha256(buf, commit_rel)
            elif commit_rel > 0:
                hasher.update(memoryview(buf)[:commit_rel])
            snap.update(kind="workbuddy", sid=sid, path=path, dev_ino=dev_ino,
                        offset=new_off, prefix_sha256=hasher.hexdigest(),
                        pre_partial_ctx=pre_partial_ctx)
            new_ck = snap
        return ctx, calls, out_meta, turns, new_ck, resuming
    finally:
        if mm is not None:
            mm.close()
        fh.close()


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
        self._cache_est = {}
        self._cache_bytes = 0
        self._tail_ckpt = OrderedDict()
        self.budget_bytes = None
        # 跨会话查询只复用计数、分类和块号，避免把全文装进详情缓存。
        self._metrics = OrderedDict()
        self._metrics_bytes = 0
        self._wait_parts = OrderedDict()   # 仅缓存按签名验证的事件编号与指纹
        self._wait_catalog = None  # 最近核对过的 Codex 文件集合，不替代单会话签名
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

    def _drop_privacy_from_cache_locked(self):
        if _IC.enabled() and _IC.writes_enabled() and (self.privacy.workspaces or self.privacy.sessions):
            _priv_sids = [sid for sid, s in self._by_id.items() if self.privacy.enabled(s)]
            if _priv_sids:
                _IC.drop_sids(_priv_sids)
                _priv_paths = [self._by_id[sid]["path"] for sid in _priv_sids
                               if self._by_id[sid].get("path") and "://" not in self._by_id[sid]["path"]]
                if _priv_paths:
                    _IC.drop_line_prefixes(_priv_paths)

    def _use_privacy(self, rules, stamp):
        self.privacy = rules
        self._wait_parts.clear()
        self._metrics.clear()
        self._metrics_bytes = 0
        self._tail_ckpt.clear()
        self._privacy_stamp = stamp
        is_global = (self is globals().get("STORE"))
        if is_global:
            _IC.set_privacy_fn(rules.enabled)
        dropped = False
        for sid in list(self._cache):
            if rules.enabled(self._cache[sid]["s"]):
                self._cache_drop_locked(sid)
                dropped = True
        for sid in list(self._digests):
            s = self._by_id.get(sid)
            if s is not None and rules.enabled(s):
                del self._digests[sid]
        if dropped:
            # 刚把隐私会话的全文抖掉，顺手把空闲堆还回去。
            trim_heap()
        self._public_base = None
        _drop_derived_caches()
        if is_global:
            # 解除隐私时若内存索引里持有磁盘脱敏存根，剔除存根并立即触发重扫以恢复标题/明细
            need_rescan = False
            for p, hit in list(G._SCAN_FILES.items()):
                if hit[1].get("_priv_stub") and not rules.enabled(hit[1]):
                    G._SCAN_FILES.pop(p, None)
                    need_rescan = True
            ext_out = G._EXT_DEEP_CACHE.get("out")
            if ext_out and any(s.get("_priv_stub") and not rules.enabled(s) for s in ext_out):
                G._EXT_DEEP_CACHE.update(sig=None, no_rows=None, out=None)
                need_rescan = True
            if need_rescan:
                self._index_at = 0
        if is_global and _IC.enabled() and _IC.writes_enabled() and self._by_id:
            hidden = [sid for sid, s in self._by_id.items() if rules.enabled(s)]
            if hidden:
                _IC.drop_sids(hidden)
                hidden_loc = []
                hidden_cx = []
                has_hidden_ext = False
                hidden_paths = []
                for sid in hidden:
                    s = self._by_id.get(sid)
                    if not s:
                        continue
                    p = s.get("path") or ""
                    if "://" in p:
                        has_hidden_ext = True
                        if s.get("src") == "codex":
                            hidden_cx.append(sid)
                    elif p:
                        hidden_paths.append(p)
                        hit = G._SCAN_FILES.get(p)
                        if hit is not None:
                            hidden_loc.append((p, hit[0], hit[1]))
                if hidden_cx:
                    _IC.drop_codex_sids(hidden_cx)
                if hidden_paths:
                    _IC.drop_line_prefixes(hidden_paths)
                if hidden_loc:
                    _IC.save_local_many(hidden_loc, explicit=True)
                if has_hidden_ext:
                    non_cx_sig = G._EXT_DEEP_CACHE.get("non_cx_sig")
                    ext_out = G._EXT_DEEP_CACHE.get("out")
                    ext_nr = bool(G._EXT_DEEP_CACHE.get("no_rows"))
                    if non_cx_sig and ext_out is not None:
                        non_cx = [s for s in ext_out if s.get("src") != "codex"]
                        if non_cx:
                            _IC.save_ext_bundle(non_cx_sig, ext_nr, non_cx, explicit=True)

    @staticmethod
    def _metrics_stamp(s, options):
        return s["_rev"], s["path"], s.get("file"), s.get("ws"), options

    def has_metrics(self, s, kind, options):
        """规划并行任务时不解压。真正读取时仍在锁内重新核对版本与可见性。"""
        with self.lock:
            hit = self._metrics.get((s["id"], kind))
            return bool(hit and s.get("_rev") and hit[0] == self._metrics_stamp(s, options)
                        and not self.privacy.enabled(s))

    def session_metrics(self, s, kind, options, compute):
        """每会话每种分析只缓存最近一组参数。结果按值返回，不保留可变引用。"""
        if not s.get("_rev"):
            return compute()
        key = (s["id"], kind)
        stamp = self._metrics_stamp(s, options)
        with self.lock:
            hit = self._metrics.get(key)
            if hit and hit[0] == stamp and not self.privacy.enabled(s):
                self._metrics.move_to_end(key)
                payload = hit[1]
            else:
                payload = None
        if payload is not None:
            return json.loads(zlib.decompress(payload))
        result = compute()
        if result is None:
            return None
        payload = json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if len(payload) > 4 * 1024 * 1024:
            return result
        # 同一分析里大量重复的是字段名。压缩后，小会话不必让全量扫描挤出缓存。
        payload = zlib.compress(payload, 1)
        if len(payload) > 1024 * 1024:
            return result
        with self.lock:
            # 只要有一个隐藏会话，公开索引就会重新生成所有摘要。允许当前公开
            # 视图中的对象入缓存，仍拒绝已换代的对象和刚刚失去权限的会话。
            public = self._public_base is self._index and self._public_by_id.get(s["id"]) is s
            if self.privacy.enabled(s) or (not public and self._by_id.get(s["id"]) is not s):
                return result
            old = self._metrics.pop(key, None)
            self._metrics[key] = stamp, payload
            self._metrics_bytes += len(payload) - (len(old[1]) if old else 0)
            while self._metrics_bytes > 4 * 1024 * 1024 or len(self._metrics) > 512:
                _, (_, dropped) = self._metrics.popitem(last=False)
                self._metrics_bytes -= len(dropped)
        return result

    def is_cached(self, sid):
        """只查内存里有没有现成的派生对象，绝不触发解析。

        流式响应靠它决定「先发骨架」还是「直接给整页」：命中缓存的会话本来就是
        毫秒级，套一层分块只会白多一次 flush。这里不复核文件指纹——真过期了
        get() 自己会重解析，最坏结果是多发一次骨架。
        """
        with self.lock:
            return sid in self._cache

    def _cache_drop_locked(self, sid):
        self._tail_ckpt.pop(sid, None)
        hit = self._cache.pop(sid, None)
        self._cache_bytes -= self._cache_est.pop(sid, 0)
        if self._cache_bytes < 0:
            self._cache_bytes = 0
        return hit is not None

    def _cache_evict_locked(self):
        dropped = False
        while len(self._cache) > self.cap or (
                self.budget_bytes is not None and self._cache_bytes > self.budget_bytes
                and len(self._cache) > 1):
            old_sid, _ = self._cache.popitem(last=False)
            self._tail_ckpt.pop(old_sid, None)
            self._cache_bytes -= self._cache_est.pop(old_sid, 0)
            dropped = True
        if self._cache_bytes < 0:
            self._cache_bytes = 0
        return dropped

    def _cache_set_locked(self, sid, d):
        est = _est_derived_bytes(d)
        self._cache_bytes -= self._cache_est.get(sid, 0)
        self._cache_est[sid] = est
        self._cache_bytes += est
        self._cache[sid] = d
        self._cache.move_to_end(sid)
        return self._cache_evict_locked()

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
            if d["s"].get("_rev") != s.get("_rev"):
                return False
            self._tail_ckpt.pop(sid, None)
            d["s"] = s
            self._cache_set_locked(sid, d)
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
            if (dig.get("_rev") != s.get("_rev") or dig["_mtime"] != s.get("mtime")
                    or dig["_calls"] != s.get("raw_calls", s.get("calls"))):
                self._digests.pop(sid, None)
                return None
            return dig

    def put_digest(self, d):
        """把派生结果压成摘要存下（预热与 /stats 兜底共用）。

        与 put_derived 同一道门：索引里没有、或被隐私规则屏蔽就丢弃。
        """
        dig = self._digest(d)
        dig["_rev"] = d["s"].get("_rev")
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
            if s is None or self.privacy.enabled(s) or dig.get("_rev") != s.get("_rev"):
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
        ctx, calls, meta, turns = G.build(s["path"], full=True, file_hint=s.get("file"))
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
        if not force and self.budget_bytes is not None and cap < self.cap and cap > self.cap * 0.75:
            return                      # 小幅回落不动，避免缓存洗牌
        self.cap = cap
        self.budget_bytes = int(budget * 1048576) if budget is not None else None
        # 缩容后立刻淘汰，不等下一次 get 才发现超容
        dropped = self._cache_evict_locked()
        if dropped:
            trim_heap()
        self.plan = {"cap": self.cap, "want": want, "budget_mb": budget,
                     "cache_est_mb": round(self._cache_bytes / 1048576.0, 2),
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

    def fresh(self, sid=None, *, light_ok=False, check_catalog=False):
        """绕过 TTL 核对变动，不清空未变会话。多分片/共享库需枚举增量签名。"""
        s = self.peek_by_id(sid) if sid else None
        if s and s.get("_rev") and not check_catalog:
            src = s.get("src")
            try:
                if src in ("workbuddy", "dsh"):
                    st = os.stat(s["path"] if src == "workbuddy" else s["file"])
                    sig = (st.st_mtime_ns, st.st_size)
                    if sig == (s["_rev"] if src == "workbuddy" else s["_rev"][2]):
                        return
                elif src == "antigravity":
                    from sources.antigravity import session_signature
                    if session_signature(s["file"]) == s["_rev"][2]:
                        return
                elif src == "codex":
                    rev = s["_rev"]
                    if len(rev) >= 3 and rev[0] == "codex":
                        own = rev[3] if len(rev) >= 4 and rev[3] else ((s.get("file"), rev[2]),)
                        if own and all(p and expected for p, expected in own):
                            for p, expected in own:
                                st = os.stat(p)
                                if (st.st_mtime_ns, st.st_size) != expected:
                                    break
                            else:
                                return
                            if light_ok and self._try_refresh_codex_own(sid):
                                return
            except OSError:
                pass
        self.sessions(recheck=True, light_ok=light_ok)

    def _try_refresh_codex_own(self, sid):
        """对单一 Codex 会话的已知分片做增量刷新，避免退回全库 3,000+ 文件枚举重扫。"""
        with self._scan_lock:
            with self.lock:
                index = self._index
                if index is None:
                    return False
                s = self._by_id.get(sid)
                if not s or s.get("src") != "codex" or s.get("is_sub"):
                    return False
                rev = s.get("_rev") or ()
                if len(rev) < 3 or rev[0] != "codex":
                    return False
                own = rev[3] if len(rev) >= 4 and rev[3] else ((s.get("file"), rev[2]),)
                if not own or not all(p and expected for p, expected in own):
                    return False
            updates = G.refresh_codex_own(s, own)
            if updates is None:
                return False
            if not updates:
                return True
            with self.lock:
                if self._index is not index:
                    return False
                if not set(updates).issubset(self._by_id):
                    return False
                seen_ids = set()
                new_stats = []
                for item in index.stats:
                    uid = item.get("id")
                    if uid in updates:
                        new_stats.append(updates[uid])
                        seen_ids.add(uid)
                    else:
                        new_stats.append(item)
                if seen_ids != set(updates):
                    return False
                new_file_sig = dict(index.file_sig)
                for uid, summ in updates.items():
                    new_file_sig[uid] = summ["_rev"]
                    self._digests.pop(uid, None)
                new_index = G.SessionIndex(new_stats, index.meta, index.meta_ok, new_file_sig)
                self._replace_index_locked(new_index)
                self._drop_privacy_from_cache_locked()
            return True

    def _replace_index_locked(self, index):
        """轻索引重查、全量替换和后台刷新使用相同的会话淘汰规则。"""
        if index is self._index:
            return
        self._index = index
        self._by_id = {s["id"]: s for s in index}
        for key, (stamp, payload) in list(self._metrics.items()):
            if self._by_id.get(key[0], {}).get("_rev") != stamp[0]:
                self._metrics_bytes -= len(payload)
                del self._metrics[key]
        for sid in self._cache.keys() - self._by_id.keys():
            self._cache_drop_locked(sid)
        for sid in self._digests.keys() - self._by_id.keys():
            del self._digests[sid]
        self._public_base = None
        # 释放持有旧 rows_b / rows_c 的概览与 API 缓存。
        _drop_derived_caches()

    def sessions(self, refresh=False, *, all_sessions=False, light_ok=False, stale_ok=False,
                 recheck=False):
        if not refresh and not light_ok and not self._deep:
            # 只有轻索引：等后台全量补完（/stats、/rank、/tools 需要明细）。
            # 立即唤醒 deep 线程（避免直接访问 /stats 时干等 5s FIRST_HOME 超时）。
            # **必须在锁外等**：全量在另一条线程里结束时还要拿这把锁才能 swap，
            # 持锁等就是自己锁死自己（by_id / get 等已持有 self.lock 的路径一律走 light_ok=True）。
            FIRST_HOME.set()
            self._deep_ev.wait(timeout=DEEP_WAIT_SEC)
        need_scan = False
        need_bg_refresh = False
        with self.lock:
            expired = self._index is not None and time.time() - self._index_at > 60
            if refresh or recheck or self._index is None:
                need_scan = True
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
                    still_need = refresh or recheck or self._index is None or time.time() - self._index_at > 60
                    need_light = ((self._index is None or (recheck and not self._deep))
                                  and not refresh and light_ok
                                  and not LIGHT_OFF and not _IC.has_warm_data())
                if still_need:
                    if need_light:
                        # 首页和交接只需轻索引。等待全量期间的 fresh 也要看到新追加，
                        # 在同一代内换入新快照，已排队的 deep 线程继续负责补齐明细。
                        index = G.scan_all(light=True)
                        with self.lock:
                            first = self._index is None
                            self._replace_index_locked(index)
                            self._index_at = time.time()
                            if first:
                                self._deep = False
                                self._deep_ev.clear()
                                self._gen += 1
                                self._start_deep(self._gen)
                            if self.auto:
                                self._replan_cap()
                    else:
                        index = G.scan_all(force=refresh)
                        with self.lock:
                            self._replace_index_locked(index)
                            self._index_at = time.time()
                            self._deep = True
                            self._gen += 1
                            self._deep_ev.set()
                            if refresh:
                                # 显式刷新同时丢弃会话全文缓存：宽表 / 调用明细走 STORE.get()
                                # 首次解析的快照，源 jsonl 追加新行后不会自动更新。
                                self._cache.clear()
                                self._cache_est.clear()
                                self._cache_bytes = 0
                                self._tail_ckpt.clear()
                                self._metrics.clear()
                                self._metrics_bytes = 0
                            if self.auto:
                                self._replan_cap()
                            self._drop_privacy_from_cache_locked()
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
                    if G.is_shutting_down():
                        return
                    with self.lock:
                        # 若扫描期间已有显式刷新完成了全量更新，不再用旧快照覆盖
                        if self._gen == expected_gen:
                            self._replace_index_locked(idx)
                            self._index_at = time.time()
                            self._deep = True
                            self._drop_privacy_from_cache_locked()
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
                    _rmb = mem.rss_mb()
                    sys.stderr.write("  全量索引就绪：%d 个会话，RSS %s\n"
                                     % (len(idx), ("%.1f MB" % _rmb) if _rmb is not None else "未知"))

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
                        if G.is_shutting_down():
                            return
                        with self.lock:
                            if self._gen != expected_gen:
                                return
                            self._replace_index_locked(idx)
                            self._index_at = time.time()
                            self._deep = True
                            self._gen += 1
                            self._deep_ev.set()
                            if self.auto:
                                self._replan_cap()
                            self._drop_privacy_from_cache_locked()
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
                if enabled == (G.events.raw_workspace(summary) in workspaces):
                    sessions.pop(key, None)
                else:
                    sessions[key] = enabled
            else:
                if not any(G.events.raw_workspace(s) == key for s in ss_all):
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
        scope = PUBLIC_VIEW.get()
        if all_sessions or scope is None:
            return self._by_id.get(sid)
        if self._public_base is self._index:
            return self._public_by_id.get(sid)
        s = self._by_id.get(sid)
        if s is None or scope["rules"].enabled(s):
            return None
        return s

    def by_id(self, sid, *, all_sessions=False):
        if not SID_RE.fullmatch(sid or ""):
            raise KeyError("bad session id")
        # 锁外确保索引就绪（仅需轻索引），保持 _scan_lock -> self.lock 严格锁序。
        self.sessions(all_sessions=all_sessions, light_ok=True)
        with self.lock:
            _, by_id_map = self._public_view_locked(all_sessions=all_sessions)
            return by_id_map[sid]

    def _build_with_tail(self, s, old_d=None, ck=None, allow_ckpt=True):
        """优先尝试纯 .jsonl 活跃会话尾部增量解析；其余或校验失败时安全回退 G.build。"""
        if allow_ckpt:
            src = s.get("src")
            if src == "codex":
                target = s.get("file") or ""
                if target.endswith(".jsonl"):
                    res = _codex_tail_build(s["id"], target, old_d, ck)
                    if res is None and ck is not None:
                        res = _codex_tail_build(s["id"], target, None, None)
                    if res is not None:
                        return res
            elif src == "workbuddy":
                target = s.get("path") or ""
                if target.endswith(".jsonl") and not target.startswith(
                        ("codex://", "zcode://", "dsh://", "antigravity://", "opencode://")):
                    res = _wb_tail_build(s["id"], target, old_d, ck)
                    if res is None and ck is not None:
                        res = _wb_tail_build(s["id"], target, None, None)
                    if res is not None:
                        return res
        ctx, calls, meta, turns = G.build(s["path"], full=True, file_hint=s.get("file"))
        return ctx, calls, meta, turns, None, False

    def get(self, sid):
        s = self.by_id(sid)
        cand_old = None
        cand_ck = None
        with self.lock:
            index = self._index
            allow_ckpt = not self.privacy.enabled(s)
            if sid in self._cache:
                d = self._cache[sid]
                if (d["s"].get("_rev") != s.get("_rev") or d["s"]["path"] != s["path"]
                        or d.get("_mtime") != s.get("mtime")
                        or d.get("_calls") != s.get("raw_calls", s.get("calls"))):
                    if allow_ckpt and d["s"]["path"] == s["path"]:
                        cand_ck = self._tail_ckpt.get(sid)
                        if cand_ck is not None:
                            cand_old = d
                    self._cache_drop_locked(sid)
                else:
                    self._cache.move_to_end(sid)
                    if sid in self._tail_ckpt:
                        self._tail_ckpt.move_to_end(sid)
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
            ctx, calls, meta, turns, new_ck, resumed = self._build_with_tail(
                s, cand_old, cand_ck, allow_ckpt=allow_ckpt)
            d = self._derive(s, ctx, calls, meta, turns)
            d["_mtime"] = s.get("mtime")
            d["_calls"] = s.get("raw_calls", s.get("calls"))
            d["parse_ms"] = int((time.time() - t0) * 1000)
            if resumed:
                d["_tail_resumed"] = True
            with self.lock:
                if index is self._index and not self.privacy.enabled(s):
                    self._cache_set_locked(sid, d)
                    if new_ck is not None and sid in self._cache:
                        self._tail_ckpt[sid] = new_ck
                        self._tail_ckpt.move_to_end(sid)
                        while len(self._tail_ckpt) > TAIL_RESUME_MAX:
                            self._tail_ckpt.popitem(last=False)
                    else:
                        self._tail_ckpt.pop(sid, None)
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

        # 不用 ctxN 反推消息归属。外部源可能有多次 usage 共用同一提问。
        turn_blocks = {}
        for idx, b in enumerate(ctx):
            seq = b.get("seq")
            turn = b.get("turn")
            if not turn and seq and seq <= len(calls):
                turn = calls[seq-1].get("turn")
            if turn:
                turn_blocks.setdefault(turn, []).append(idx)
        for t in turns:
            ids = turn_blocks.get(t["i"], [])
            if t.get("idx") is not None:
                ids = [t["idx"]] + ids
            if ids:
                t["first_idx"], t["last_idx"] = min(ids), max(ids)
                t["last_ts"] = ctx[t["last_idx"]].get("ts")

        # 缓存冷启动：上一次 >80% 命中、这一次 <50%。
        # 压缩点的命中率骤降是「历史被替换」，不是缓存失效，单独归到 compactions。
        cold = []
        prev = None
        prev_vf = None
        for i, c in enumerate(calls):
            if not c["pin"]:
                continue
            r = c["hit"] / c["pin"]
            is_compact = c.get("reset_before") or (prev_vf is not None and c["vf"] != prev_vf)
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
            sz[G.compose_cat(b)] += b["n"]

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
                "enc_reasoning_count": meta.get("_enc_reasoning_count", 0),
                "enc_reasoning_bytes": meta.get("_enc_reasoning_bytes", 0),
                "reasoning_summary_count": meta.get("_reasoning_summary_count", 0),
                "reasoning_tokens": meta.get("_reasoning_tokens", 0),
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
SEARCH_LOCK = threading.RLock()  # 只保护检索 LRU，磁盘扫描与 worker 不持锁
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


def call_state_bounds(d, seq):
    """第 seq 次调用的可见区间与缓存状态切分点 (lo, hit_end, miss_start, hi)，O(log B)。

    与逐块调用 call_state(d, seq, i) 逐项等价（含浮点舍入边界与 0 字块）：
    - pin == 0 时可见块全为 "none"，返回 (lo, lo, lo, n, False)
    - pin > 0 时：
      [lo, hit_end)          -> "hit"
      [hit_end, miss_start)  -> "part"（至多 1 块）
      [miss_start, hi)       -> "miss"
    """
    c = d["calls"][seq]
    n = min(c["ctxN"], len(d["ctx"]))
    lo = min(c.get("vf", 0), n)
    if not c["pin"] or n <= lo:
        return lo, lo, lo, n, False
    pref = d["pref"]
    base = pref[lo]
    cut_chars = (pref[n] - base) * c["hit"] / c["pin"]
    k = bisect.bisect_right(pref, base + cut_chars, lo + 1, n + 1) - 1
    while k < n and pref[k + 1] - base <= cut_chars:
        k += 1
    while k > lo and pref[k] - base > cut_chars:
        k -= 1
    hit_end = k
    miss_start = hit_end + 1 if (hit_end < n and pref[hit_end] - base < cut_chars) else hit_end
    return lo, hit_end, miss_start, n, True


def call_state_range(d, seq, state):
    """按状态 O(log B) 返回第 seq 次调用的匹配块号 range，免全量遍历与列表分配。"""
    lo, hit_end, miss_start, hi, has_pin = call_state_bounds(d, seq)
    if state == "all":
        return range(lo, hi)
    if not has_pin:
        return range(lo, lo)
    if state == "hit":
        return range(lo, hit_end)
    if state == "part":
        return range(hit_end, miss_start)
    if state == "miss":
        return range(miss_start, hi)
    return range(lo, lo)


def call_outline(d, seq):
    """单次调用的上下文概要（不取正文），O(log B)。n 是可见块数，lo/hi 是绝对块号区间。"""
    c = d["calls"][seq]
    n = min(c["ctxN"], len(d["ctx"]))
    lo = min(c.get("vf", 0), n)
    pref = d["pref"]
    total = pref[n] - pref[lo]
    base = {"n": n - lo, "lo": lo, "hi": n, "compacted": bool(lo)}
    if not c["pin"]:
        return dict(base, chars=total, ratio=None, cut=None,
                    boundary=None, hit_blocks=0, miss_blocks=0)
    ratio = c["hit"] / c["pin"]
    cut_chars = total * ratio
    b = bisect.bisect_left(pref, pref[lo] + cut_chars, lo, n + 1)
    boundary = max(lo, min(n - 1, b - 1)) if n > lo else None
    _, hit_end, _, _, _ = call_state_bounds(d, seq)
    hit_blocks = hit_end - lo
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


_MODEL_MAP = {"ref": (None, {})}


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
    cur_k, cur_v = _MODEL_MAP["ref"]
    if cur_k != key:
        cur_v = session_model_map(ss)
        _MODEL_MAP["ref"] = (key, cur_v)
    return cur_v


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
    gen, _ = _MODEL_MAP["ref"]
    if ent is not None and ent[0] is gen:
        return ent[1]
    m = model_display_map()
    gen, _ = _MODEL_MAP["ref"]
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
    out = {"seq": c["seq"], "ts": c["ts"], "model": display_model(c["model"]),
           "tool": c["tool"],
           "pin": c["pin"], "hit": c["hit"], "miss": c["pin"] - c["hit"],
           "pout": c["pout"], "credit": c.get("credit") or 0, "turn": c.get("turn", 0),
           "rate": r, "ctxN": c["ctxN"], "vf": c.get("vf", 0),
           "outputs": len(c["out"])}
    if c.get("tools"):
        out["tools"] = c["tools"]
    return out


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
            "first_idx": t.get("first_idx"), "last_idx": t.get("last_idx"),
            "first_seq": cs[0]["seq"] if cs else None, "last_seq": cs[-1]["seq"] if cs else None,
            "first_ts": t.get("ts") or (cs[0]["ts"] if cs else None),
            "last_ts": max(t.get("last_ts") or 0, cs[-1]["ts"] if cs else 0) or None,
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
    with CALC_LOCK:
        for c in (_GS_CACHE, _RANK_CACHE, _RANK_SORTED, _RANK_FILT, _RANK_PAGE_CACHE,
                  TOOL_CACHE, _OVERVIEW_CACHE, _HEATMAP_CACHE,
                  _SUBAGENT_REL_CACHE):
            c.clear()
        _MODEL_MAP["ref"] = (None, {})
        _DISP_CACHE["val"].clear()
    api_lock = globals().get("_API_CACHE_LOCK")
    if api_lock is not None:
        with api_lock:
            for c in (_API_SESSIONS_CACHE, _API_STATS_CACHE, _AGG_CACHE):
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
        if dig is None and G.skip_codex_deep(s):
            # Guardian 默认跳过 deep 摘要解析：账单与刊例成本沿用 light 摘要，避免 /stats 同步重解上百个审查文件。
            out["calls"] += s.get("calls") or 0
            out["turns"] += s.get("turns") or 0
            out["pin"] += s.get("pin") or 0
            out["hit"] += s.get("hit") or 0
            out["pout"] += s.get("pout") or 0
            out["credit"] += s.get("credit") or 0
            lc = s.get("_light_cost")
            if lc is not None:
                out["cost_fresh"] += lc[0]
                out["cost_cache"] += lc[1]
                out["cost_out"] += lc[2]
                out["cost"] += lc[0] + lc[1] + lc[2]
                out["unpriced"] += lc[3]
            else:
                out["unpriced"] += s.get("calls") or 0
            continue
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
                if scope == "all" and o.get("idx") is not None:
                    continue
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
    if scope == "turns":
        for hit in G.turn_hits(ctx, turns, q, sid, ws):
            hits.append(hit)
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
        ctx, calls, meta, turns = G.build(path, full=True, file_hint=s.get("file"))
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
        dig["_rev"] = s.get("_rev")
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


def _search_parallel(targets, q, scope, limit, cap=0, ext_spec=None):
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
                         q, scope, limit, PART_CHARS, stop, cap, ext_spec))
        workers = min(8, len(jobs), G._cpu_workers())
        avail = mem.available_mb()
        if avail is not None and avail < 1500:
            workers = min(workers, 2)      # 内存紧张时少开几个，避免和缓存抢页
        if workers < 2 or multiprocessing.current_process().daemon:
            return None
        merged = []
        pool = ProcessPoolExecutor(workers, mp_context=G._mp_ctx())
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
    if not term or any(ch in term for ch in "<>&\\") or any(ord(ch) < 32 for ch in term):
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
    # 某些序列化器会把 / 转成 \/（内层再套一层则成 \\/）；同步纳入候选避免误漏路径检索。
    if "/" in term:
        extra = []
        for f in forms:
            s1 = f.replace(b"/", b"\\/")
            s2 = f.replace(b"/", b"\\\\/")
            if s1 not in forms and s1 not in extra:
                extra.append(s1)
            if s2 not in forms and s2 not in extra:
                extra.append(s2)
        forms.extend(extra)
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
    with LINE_CACHE_LOCK:
        ent = LINE_CACHE.get(path)
        if ent is not None and ent[0] == st.st_mtime_ns and ent[1] == st.st_size:
            LINE_CACHE.move_to_end(path)
        else:
            ent = None
    if ent is not None:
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
        if path.startswith("codex://"):
            from sources import codex as _codex
            return None if _codex._file_may_match(fhint, needles, fold) else []
        return None if _file_may_contain(fhint, needles, fold) else []
    files = _ext_files(path)
    if files is None:
        return None
    if any(_file_may_contain(f, needles, fold) for f in files):
        return None
    return []


_EARLY_LINE_CHUNK = 1 << 20   # 行级早停分块大小：1 MB 足以让高频词在巨型会话开头即截断


def _line_search_blocks_early(s, term, needles, fold, max_rows=0, hit_cap=FIND_MAX_HITS,
                              reverse=False, accept=None, snippet_chars=None):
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
                with LINE_CACHE_LOCK:
                    ent = LINE_CACHE.get(path)
                if ent is not None and ent[0] == st.st_mtime_ns and ent[1] == size:
                    cached_pre = (ent[2], ent[3])
                if reverse and cached_pre is None:
                    # 倒扫不能靠从头累加块数。只有命中文件才按需建立行前缀。
                    cached_pre = _line_prefix_cached(path)
                    if cached_pre is None:
                        return "fallback", None
                rows = []
                any_byte_hit = False
                may_have_other = False
                pref_pos = 0
                pref_total = 0
                qenc = urlencode({"q": term})
                sid, ws = s["id"], s["ws"]
                chunk_pos, chunk_end = 0, size
                while (chunk_end > 0 if reverse else chunk_pos < size):
                    if reverse:
                        chunk_pos = mm.rfind(b"\n", 0, max(0, chunk_end - _EARLY_LINE_CHUNK)) + 1
                    elif chunk_pos + _EARLY_LINE_CHUNK >= size:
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
                        cands = []
                        for a, b in sorted(spans, reverse=reverse):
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
                            if typ == "message" and role not in ("user", "assistant"):
                                continue
                            cands.append((a, b, role, d))
                        if cands:
                            # 分块内批量送入一次 G.build，免去逐行重建闭包与 link_tools。
                            build_rows = [(ci + 1, item[3]) for ci, item in enumerate(cands)]
                            ctx_all, _c_all, _m_all, turns_all = G.build(
                                path, full=True, tokens=False, rows=build_rows)
                            by_ln = {}
                            for blk in ctx_all:
                                ln_no = blk.get("ln") or 0
                                if ln_no:
                                    by_ln.setdefault(ln_no, []).append(blk)
                            if not may_have_other and any(item[2] == "user" for item in cands):
                                for tl in turns_all:
                                    if _hit_positions(tl["q"], term, 1)[0]:
                                        may_have_other = True
                                        break
                            for ci, (a, b, role, _d) in enumerate(cands):
                                ctx_line = by_ln.get(ci + 1)
                                if not ctx_line:
                                    continue
                                matched = []
                                for k, blk in enumerate(ctx_line):
                                    if accept and not accept(blk):
                                        continue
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
                                for k, blk, pos, capped in (reversed(matched) if reverse else matched):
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
                                    if accept:
                                        rows[-1]["ts"] = blk["ts"]
                                        if snippet_chars:
                                            rows[-1]["snippet"] = G.events.snippet(blk["t"], pos[0], len(term), snippet_chars)
                                    if max_rows and len(rows) >= max_rows:
                                        return "full", rows
                    if reverse:
                        chunk_end = chunk_pos
                    else:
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
            lo = local_midnight(dfrom)
        except (ValueError, OverflowError, OSError):
            lo = None
    if dto:
        try:
            hi = local_midnight(dto, following=True)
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


def _search_cache_key(q, scope, sid, src, limit, cap, dfrom="", dto="", include_guardian=False):
    """保持默认参数 5 元组键（向后兼容），定制配额、时间范围或含 Guardian 时扩展键。"""
    if not sid and cap == SEARCH_PER_SESSION and not dfrom and not dto and not include_guardian:
        return (q, scope, "", src or "", limit)
    if not include_guardian:
        return (q, scope, sid or "", src or "", limit, cap, dfrom or "", dto or "")
    return (q, scope, sid or "", src or "", limit, cap, dfrom or "", dto or "", True)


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
           per_session=None, dfrom="", dto="", include_guardian=False):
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
    key = _search_cache_key(q, scope, sid, src, limit, cap, dfrom, dto, include_guardian)
    now = time.time()
    base = STORE.sessions(light_ok=True)
    _idx_fp = [None]

    def _get_fp():
        if _idx_fp[0] is None:
            _idx_fp[0] = _index_fingerprint(base)
        return _idx_fp[0]

    with SEARCH_LOCK:
        hit = SEARCH_CACHE.get(key)
        if hit is not None:
            if hit[0] is base or (len(hit) > 5 and hit[5] == _get_fp()):
                if hit[0] is not base:
                    SEARCH_CACHE[key] = (base, now, hit[2], hit[3], hit[4], hit[5])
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
    if not sid and not include_guardian:
        targets = [s for s in targets if not G.skip_codex_deep(s)]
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
    ic_blocks_cand = None
    if not sid and _IC.enabled() and not os.environ.get("TRACE_NO_PREFILTER"):
        ic_cand = _IC.candidate_sids(
            q, _get_fp(), require_all_scope=(scope in ("all", "outputs")))
        if scope == "all" and any(s.get("src") == "codex" for s in targets):
            ic_blocks_cand = _IC.candidate_sids(q, _get_fp(), require_all_scope=False)

    def _blocks_may_hit(s):
        if ic_blocks_cand is not None:
            matched_b, synced_b = ic_blocks_cand
            if s["id"] in synced_b and s["id"] not in matched_b:
                return False
        if bchecks and s.get("bloom") and s.get("bloom_scope") in ("blocks", "all"):
            return bloom_mod.may_contain(s["bloom"], bchecks)
        return True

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
        if sc in ("blocks", "turns") or (s.get("bloom_scope") == "all" and s.get("src") != "codex"):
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
                # Codex 的 lean Bloom / 倒排仅覆盖 blocks 作用域：scope=all 判定块无命中时
                # 跳过 search_blocks_early，仅核查 reasoning 可见摘要（零假阴性）。
                if scope == "all" and path.startswith("codex://") and not _blocks_may_hit(s):
                    st_e, rows_e = "empty", []
                else:
                    st_e, rows_e = _ext_early(s, want)
                # Codex 助手回答文本在块里（c["out"] 带 idx 的段 scope="all" 会跳过），但 reasoning 可见摘要
                # 是无 idx 的 out 段；search_blocks_early 的 "empty" 仅指无块命中，不能据此否定 reasoning 摘要。
                # 已收满配额（full/complete）时无需再扫摘要；否则若 summary 字节预筛可能命中，回退完整 G.build。
                codex_summary_candidate = False
                if (path.startswith("codex://") and scope == "all" and ext_spec is not None
                        and s.get("file") and st_e in ("empty", "done", "fallback")):
                    from sources import codex as _cx_scan
                    codex_summary_candidate = _cx_scan.reasoning_summaries_may_match(
                        s.get("file"), ext_spec[0], ext_spec[1])
                if st_e == "empty" and not codex_summary_candidate:
                    return False
                if not codex_summary_candidate and (
                        st_e in ("full", "complete") or (st_e == "done" and path.startswith("codex://"))):
                    return _append_ext_rows(s, rows_e)
                if (will_codex_early and st_e == "fallback" and not codex_summary_candidate
                        and _block_rows_ext(s, q, ext_spec[0], ext_spec[1], rx) == []):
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
                flat = _search_parallel(
                    rest, q, scope, limit - len(hits), cap,
                    ext_spec=(None if no_linescan else ext_spec)) if rest \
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
        with SEARCH_LOCK:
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


def _find_targets(base, sid, src, include_guardian=False):
    if sid:
        return [STORE.by_id(sid)]
    if src:
        out = [s for s in base if (s.get("src") or "workbuddy") == src]
    else:
        out = base
    if not include_guardian:
        out = [s for s in out if not G.skip_codex_deep(s)]
    return out


def _index_fingerprint(index):
    """检索 / 聚合与解析时采用同一源版本。旧条目回退到摘要字段。"""
    return {s["id"]: s.get("_rev") or (
        "ext", s.get("mtime") or 0, s.get("turns") or 0, s.get("calls") or 0,
        s.get("pin") or 0, s.get("pout") or 0) for s in index}


@functools.lru_cache(maxsize=64)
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
    no_pref = bool(os.environ.get("TRACE_NO_PREFILTER"))
    no_linescan = bool(os.environ.get("TRACE_NO_LINESCAN") or no_pref)
    no_extscan = bool(os.environ.get("TRACE_NO_EXTSCAN") or no_pref)
    spec = None if (no_linescan and no_extscan) else _prefilter_needles(term)
    needles, fold = spec if spec is not None else (None, False)
    bchecks = () if no_pref else bloom_mod.query_checks(term)
    qenc = urlencode({"q": term})
    t0 = time.time()
    for k in changed:
        by_sid.pop(k, None)
        s = smap.get(k)
        if s is None:                   # 不在本次范围（被 sid/src 过滤掉）
            continue
        if (s["id"] not in STORE._cache and bchecks and s.get("bloom")
                and not bloom_mod.may_contain(s["bloom"], bchecks)):
            continue
        rows = None
        if s["id"] not in STORE._cache and spec is not None:
            path_s = s.get("path") or ""
            fhint_s = s.get("file") or ""
            if not no_linescan:
                if path_s.startswith("codex://") and fhint_s:
                    from sources import codex as _codex
                    rows = _codex.find_blocks_fast(
                        fhint_s, term, needles, fold, FIND_MAX_HITS, FIND_MAX_PARTS,
                        PART_CHARS, qenc, s["id"], s["ws"], _hit_positions)
                else:
                    rows = _block_rows_line(s, term, needles, fold, rx)
            if rows is None and not no_extscan:
                rows = _block_rows_ext(s, term, needles, fold, rx)
        if rows is None:
            rows = _block_rows_for(s, rx, term)
        if rows:
            by_sid[k] = rows
    entry.update(by_sid=by_sid, fp=new, ts=time.time(), base=base)
    res = _find_result(entry, targets, int((time.time() - t0) * 1000))
    entry["cached_result"] = (res[0], res[1], res[2], 0)
    return res


def find_blocks(term, sid=None, refresh=False, src=None, dfrom="", dto="", checked=False,
                include_guardian=False):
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
    full_key = (term, sid or "", src or "") if not include_guardian else (term, sid or "", src or "", True)
    key = full_key if (not dfrom and not dto) else (
        (term, sid or "", src or "", dfrom, dto) if not include_guardian
        else (term, sid or "", src or "", dfrom, dto, True))
    now = time.time()
    if refresh and not checked:
        STORE.fresh(sid, light_ok=True)
    base = STORE.sessions(light_ok=True)
    _idx_fp = [None]
    def _get_fp():
        if _idx_fp[0] is None:
            _idx_fp[0] = _index_fingerprint(base)
        return _idx_fp[0]
    targets = _find_targets(base, sid, src, include_guardian=include_guardian)
    if not sid and (dfrom or dto):
        targets = _filter_sessions_mtime(targets, dfrom, dto, sorted_desc=False)
    if not refresh:
        # _reuse_find 可能增量读取文件，修改副本，避免改动其他线程持有的旧条目。
        with SEARCH_LOCK:
            cached = FIND_CACHE.get(key)
            full_entry = FIND_CACHE.get(full_key) if key != full_key else None
        if cached is not None:
            entry = cached.copy()
            reused = _reuse_find(entry, base, term, targets)
            if reused is not None:
                with SEARCH_LOCK:
                    if FIND_CACHE.get(key) is cached:
                        FIND_CACHE[key] = entry
                        FIND_CACHE.move_to_end(key)
                return reused
        if full_entry is not None:
            if full_entry["fp"] == _get_fp():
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
            # 16 KiB 会话级 3-gram/2-gram Bloom 确定不含该词：直接跳过，零 I/O（覆盖 SQLite / .zst）
            continue
        else:
            uncached_targets.append(s)
    for s in cached_targets:
        rows = _block_rows_for(s, rx, term)
        if rows:
            by_sid[s["id"]] = rows
    ran_parallel = False
    if not sid and len(uncached_targets) >= 2 and not os.environ.get("TRACE_NO_FIND_PARALLEL"):
        def _est_sz(s):
            sz = s.get("source_bytes") or 0
            fp = s.get("file") or ""
            if not sz and fp:
                try:
                    sz = os.path.getsize(fp)
                except OSError:
                    sz = 0
            if fp.endswith((".zst", ".zstd")):
                sz *= 6
            return sz or (s.get("calls") or 0) * 4096
        est_map = {id(s): _est_sz(s) for s in uncached_targets}
        total_est = sum(est_map.values())
        all_codex = all((s.get("path") or "").startswith("codex://") for s in uncached_targets)
        has_codex = any((s.get("path") or "").startswith("codex://") for s in uncached_targets)
        fast_mp = sys.platform.startswith("linux") and not os.environ.get("TRACE_FORCE_SPAWN")
        min_par = (16 if (has_codex and fast_mp)
                   else (384 if all_codex else (24 if fast_mp else 64))) * 1024 * 1024
        if ((has_codex and fast_mp) or len(uncached_targets) >= 8) and G._can_spawn_pool() and total_est >= min_par:
            try:
                import multiprocessing
                from concurrent.futures import ProcessPoolExecutor
                workers = min(8, len(uncached_targets), G._cpu_workers())
                avail = mem.live_available_mb()
                if avail is not None and avail < 1500:
                    workers = min(workers, 2)
                if workers >= 2 and not multiprocessing.current_process().daemon:
                    qenc = urlencode({"q": term})
                    def _job_item(s):
                        p = s.get("path") or ""
                        pre_pack = None
                        if p and "://" not in p:
                            with LINE_CACHE_LOCK:
                                ent = LINE_CACHE.get(p)
                            if ent is not None:
                                pre_pack = (ent[0], ent[1], ent[2].tobytes(), ent[3].tobytes())
                        return (s["id"], s["ws"], p, s.get("file"), pre_pack)
                    ordered = sorted(uncached_targets, key=lambda s: -est_map[id(s)])
                    big = [s for s in ordered if est_map[id(s)] >= 512 * 1024]
                    small = [s for s in ordered if est_map[id(s)] < 512 * 1024]
                    jobs = []
                    for s in big:
                        jobs.append(([_job_item(s)],
                                     term, needles, fold, FIND_MAX_HITS, FIND_MAX_PARTS,
                                     PART_CHARS, qenc, no_linescan, no_extscan))
                    for i in range(0, len(small), 4):
                        chunk = [_job_item(s) for s in small[i:i + 4]]
                        jobs.append((chunk, term, needles, fold, FIND_MAX_HITS, FIND_MAX_PARTS,
                                     PART_CHARS, qenc, no_linescan, no_extscan))
                    with ProcessPoolExecutor(workers, mp_context=G._mp_ctx()) as pool:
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
                path_s = s.get("path") or ""
                fhint_s = s.get("file") or ""
                rows = None
                if not no_linescan:
                    if path_s.startswith("codex://") and fhint_s:
                        from sources import codex as _codex
                        rows = _codex.find_blocks_fast(
                            fhint_s, term, needles, fold, FIND_MAX_HITS, FIND_MAX_PARTS,
                            PART_CHARS, urlencode({"q": term}), s["id"], s["ws"], _hit_positions)
                    else:
                        rows = _block_rows_line(s, term, needles, fold, rx)
                if rows is None:
                    rows = _block_rows_ext(s, term, needles, fold, rx)
                if rows is None:
                    rows = _block_rows_for(s, rx, term)
                if rows:
                    by_sid[s["id"]] = rows
    entry = {"ts": now, "fp": _index_fingerprint(base), "by_sid": by_sid, "base": base}
    res = _find_result(entry, targets, int((time.time() - t0) * 1000))
    entry["cached_result"] = (res[0], res[1], res[2], 0)
    with SEARCH_LOCK:
        FIND_CACHE[key] = entry
        FIND_CACHE.move_to_end(key)
        while len(FIND_CACHE) > FIND_CACHE_MAX:
            FIND_CACHE.popitem(last=False)
    return res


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
        ck = G.compose_cat(b)
        if ck in acc:
            acc[ck][i + 1] += b["n"]
    cold = set(d["cold"])
    compact_seqs = set()
    for i, c in enumerate(calls):
        if c.get("reset_before") or (i and c.get("vf", 0) != calls[i - 1].get("vf", 0)):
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
            "cold": i in cold,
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
        if cp.get("marker_only"):
            out.append({"n": k, "kind": cp["kind"], "ts": cp["ts"],
                        "marker_only": True, "after_idx": at - 1, "consistent": None})
            continue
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
        r["superseded"] = (not r.get("marker_only") and i + 1 < len(out) and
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
        skip_deep = (not sid) and G.skip_codex_deep(s)
        if rc is not None and (rb is not None or skip_deep):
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
                    t["cost"] += cost_fn(c["model"], pin, hit, pout, c["ts"]) or 0.0
                    t["pin"] += pin
                    t["hit"] += hit
                    t["pout"] += pout
                    t["sids"].add(s_id)
                    ts = c["ts"]
                    if ts > t["last_ts"]:
                        t["last_ts"] = ts
                    total_calls += 1
                    total_credit += cr
            if rb is None:
                continue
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
        if skip_deep:
            continue
        d = STORE.get(s["id"])
        for c in d["calls"]:
            _tool_acc_row(tools, s, c)
            total_calls += 1
            total_credit += c.get("credit") or 0
        for b in d["ctx"]:
            if b["k"] != "tool_result" or not b["c"]:
                continue
            if not G.events.is_shell(b["l"]):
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
        if ent is not None:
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
        if rc is None and not sid and G.skip_codex_deep(s):
            continue
        calls = rc if rc is not None else STORE.get(s["id"])["calls"]
        s_id, s_ws = s["id"], s["ws"]
        for i, c in enumerate(calls):
            if (c.get("tool") or "最终回答") != tool:
                continue
            cr = c.get("credit") or 0
            cost = pricing.cost_cny(c.get("model"), c["pin"],
                                    c["hit"], c.get("pout"), c.get("ts") or 0) or 0.0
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

from server.theme import (
    BOOT_CSS, CSS, CSS_FOLD, CSS_HM, CSS_INDEX, CSS_MAP, CSS_NAV, CSS_PERF, CSS_TREND,
    CSS_VIZ, _CSS_MIN, _NO_CV_CSS, _NO_MOTION_CSS, _squeeze_css,
)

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


# 流式响应的分段标记：page() 在页眉与正文之间留一个注释，Handler 才能把
# 「先画页眉 + 骨架，再补正文」拆成两段发。放在模板里而不是在 Handler 里找
# 字符串，是为了以后调模板时拆分点不会悄悄漂走。
PAGE_SPLIT = "<!--ttbody-->"


# 全屏冷启动（#ttboot.now）走三段衔接：进度条平滑冲顶 → 骨架卡片轻抬淡出 → 页眉与正文上浮显现；
# 动画采用 backwards，结束后释放合成层，不影响下拉菜单与弹窗层叠。
BOOT_OFF = (
    '<style>'
    '#ttboot{animation:ttboot-out .14s var(--ease,cubic-bezier(.22,.68,.24,1)) forwards;pointer-events:none}'
    '#ttboot .bar i,#ttboot .dot{animation:none}'
    '#ttboot.now{animation:ttboot-out .24s var(--ease,cubic-bezier(.22,.68,.24,1)) .1s forwards;pointer-events:none}'
    '#ttboot.now .bar i{animation:ttboot-done .18s var(--ease,cubic-bezier(.22,.68,.24,1)) forwards}'
    '#ttboot.now .dot{animation:none;opacity:1;transform:scale(1)}'
    '#ttboot.now .bx{animation:ttboot-bx-out .22s var(--ease-in,cubic-bezier(.4,0,.2,1)) .08s forwards}'
    '#ttboot.now~header{animation:ttboot-hd-in .42s var(--ease-in,cubic-bezier(.4,0,.2,1)) .12s backwards}'
    '#ttboot.now~.wrap{animation:ttboot-pg-in .5s var(--ease-in,cubic-bezier(.4,0,.2,1)) .14s backwards}'
    '#ttboot.now~.wrap .hero .kpi b.kpi-value{animation:tt-kpi-in .52s var(--ease-in,cubic-bezier(.4,0,.2,1)) .22s backwards}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(2) b.kpi-value{animation-delay:.25s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(3) b.kpi-value{animation-delay:.28s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(4) b.kpi-value{animation-delay:.31s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(5) b.kpi-value{animation-delay:.34s}'
    '#ttboot.now~.wrap .hero .kpi>div:nth-child(n+6) b.kpi-value{animation-delay:.37s}'
    '#ttboot.now~.wrap .ovgrid .donut-arcs{animation:tt-ring-sweep .62s .24s var(--ease-in,cubic-bezier(.4,0,.2,1)) backwards}'
    '#ttboot.now~.wrap .ovgrid .cal-m{animation:tt-kpi-in .5s var(--ease-in,cubic-bezier(.4,0,.2,1)) .24s backwards}'
    '#ttboot.now~.wrap .ovgrid .cal-m:nth-child(2){animation-delay:.29s}'
    '#ttboot.now~.wrap .ovgrid .cal-m:nth-child(3){animation-delay:.34s}'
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



_COMPOSED_CSS_CACHE = {}
_STATIC_CSS_URLS = {}
_STATIC_CSS_FILES = {}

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
         timebar="", with_motion=True, leftbar="", hdr_cls=""):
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
          leftbar + timebar)
    sprite = PLAT_DEFS_SVG if ('tt-p-' in topbar or 'tt-p-' in body) else ''
    hcls = (' ' + hdr_cls) if hdr_cls else ''
    doc = (head + sprite + '<header><div class="wrap%s">' % hcls + top + hd +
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
    if DEFER_KB.get():
        return doc
    # 页脚口径与 96 KB 硬闸对齐：算整页响应字节（含内联 CSS 与 header），
    # 不是只算 body。@@KB@@ 为 6 字节纯 ASCII，替换后的 kb 也是纯 ASCII，
    # 只需对 doc 做一次 UTF-8 编码即可用整数运算迭代到精确字节数。
    return doc.replace("@@KB@@", _calc_kb(len(doc.encode("utf-8")) - 6), 1)


DEFER_KB = ContextVar("_tt_defer_kb", default=False)


def _calc_kb(base_bytes):
    kb = "0.0"
    for _ in range(6):
        nxt = "%.1f" % ((base_bytes + len(kb)) / 1024.0)
        if nxt == kb:
            break
        kb = nxt
    return kb


def encode_page_kb(doc):
    """单次 UTF-8 编码并在 bytes 上原地替换 @@KB@@ 占位符。"""
    raw = doc.encode("utf-8")
    if b"@@KB@@" not in raw:
        return raw
    return raw.replace(b"@@KB@@", _calc_kb(len(raw) - 6).encode("ascii"), 1)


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
    # BOOT_OFF 置于 <header> 之前：先覆盖动画延迟/时长再解析正文，避免环图在骨架撤场前抢跑。
    rest = css_part + BOOT_OFF + doc[i:]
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
        if isinstance(doc, (bytes, bytearray)):
            doc = doc.decode("utf-8", "replace")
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
    _skip = ("p", "p1", "refresh", "fresh", "_upd", "_desktop", "_privacy_changed",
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
            by_req.setdefault((m.get("src", "workbuddy"), rid), m)
    timed = [m for m in mains if m.get("src", "workbuddy") == "workbuddy" and m.get("agent_calls")]
    timed_ts = None
    timed_meta = None
    rel, unmatched = OrderedDict(), []
    for sub in subs:
        src = sub.get("src", "workbuddy")
        best = by_req.get((src, sub.get("root") or ""))
        if best is not None and best["id"] == sub["id"]:
            best = None
        if best is None and timed and src == "workbuddy" and not sub.get("root"):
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


_SESSION_COST_CACHE = OrderedDict()


def _session_costs_cached(ss_all):
    """按全量公开索引对象缓存 session_cost（键为 id(s)，切片副本自动回退重算）。"""
    key = id(ss_all)
    with CALC_LOCK:
        hit = _SESSION_COST_CACHE.get(key)
        if hit is not None and hit[0] is ss_all and hit[2] == len(ss_all):
            _SESSION_COST_CACHE.move_to_end(key)
            return hit[1]
    fn = G.session_cost
    costs = {id(s): fn(s) for s in ss_all}
    with CALC_LOCK:
        cur = _SESSION_COST_CACHE.get(key)
        if cur is not None and cur[0] is ss_all and cur[2] == len(ss_all):
            _SESSION_COST_CACHE.move_to_end(key)
            return cur[1]
        _SESSION_COST_CACHE[key] = (ss_all, costs, len(ss_all))
        _SESSION_COST_CACHE.move_to_end(key)
        while len(_SESSION_COST_CACHE) > 8:
            _SESSION_COST_CACHE.popitem(last=False)
    return costs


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
            tip = [k, "%s token" % nfmt(v)]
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
                        tip.append("　%s %s" % (esc(cut(lbl, 26)), nfmt(pv)))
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


def _index_overview_cached(ss_all, ss, focus="", dfrom="", dto="", ws="", by_mtime=False):
    """用原始索引身份和完整筛选条件缓存画像，始终绘制已筛选的 ss。

    索引刷新 / 后台全量 swap / 隐私规则变更都会产生新的 ss_all 对象，
    不会出现陈旧内容；命中时省去 3 个月 126 格日历 strftime 与 SVG 拼接。
    LRU 上限 16，超出逐出最旧条目而不是整表清空。
    """
    today = time.strftime("%Y-%m-%d")
    key = (id(ss_all), focus, ws, dfrom, dto, by_mtime, today)
    with CALC_LOCK:
        hit = _OVERVIEW_CACHE.get(key)
        if hit is not None and hit[0] is ss_all:
            _OVERVIEW_CACHE.move_to_end(key)
            return hit[1]
    html_out = index_overview(ss, focus=focus, dfrom=dfrom, dto=dto)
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
                            c.get("pout"), c.get("ts")) or 0.0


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
            if G.skip_codex_deep(s):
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
            if G.skip_codex_deep(s):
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
_RANK_PAGE_CACHE = OrderedDict()
_RANK_TOPK_LIMIT = 2000


def _rank_topk_scan(ss, what, sort, order, kinds, dfrom, dto, exclude_compact, src, off, lim):
    """列式单趟 Top-K 排行扫描：不构造全库 tuple 与 _BlockRef/_CallRef，只为当前页拼装对象。"""
    need = off + lim
    asc = (order == "asc")
    day = G.day_key
    canon = G.canon_model
    _BR = G.BlockRows
    _CR = G.CallRows
    _BRef = G._BlockRef
    _CRef = G._CallRef
    has_date = bool(dfrom or dto)
    has_kinds = bool(kinds)
    sid_order = sorted(range(len(ss)), key=lambda idx_: ss[idx_]["id"])
    sid_rank = [0] * len(ss)
    for r_pos, si_ in enumerate(sid_order):
        sid_rank[si_] = r_pos
    pos_heap = []
    zero_heap = []
    heappush = heapq.heappush
    heappushpop = heapq.heappushpop
    pos_full = False
    zero_full = False
    pos_h0 = None
    zero_h0 = None
    total = zero_rows = 0
    a = b_sum = c_sum = mx = 0
    pos_count = 0
    canon_cache = {}
    day_bkt_cache = {}

    def _offer_block(m_val, sec_val, neg_sr, r_i, si, i, is_dict):
        nonlocal pos_full, zero_full, pos_h0, zero_h0, zero_rows, pos_count
        if asc and m_val <= 0:
            zero_rows += 1
            if need <= 0 or pos_count >= need:
                return
            k0, k1 = -m_val, sec_val
            if not zero_full:
                heappush(zero_heap, (k0, k1, neg_sr, -r_i, si, i, is_dict))
                if len(zero_heap) == need:
                    zero_full = True
                    zero_h0 = zero_heap[0][0]
            elif k0 > zero_h0:
                heappushpop(zero_heap, (k0, k1, neg_sr, -r_i, si, i, is_dict))
                zero_h0 = zero_heap[0][0]
            elif k0 == zero_h0:
                cand = (k0, k1, neg_sr, -r_i, si, i, is_dict)
                if cand > zero_heap[0]:
                    heappushpop(zero_heap, cand)
                    zero_h0 = zero_heap[0][0]
            return
        if asc:
            pos_count += 1
            if pos_count == need and zero_heap:
                zero_heap.clear()
                zero_full = False
        if need <= 0:
            return
        k0, k1 = (-m_val, sec_val) if asc else (m_val, sec_val)
        if not pos_full:
            heappush(pos_heap, (k0, k1, neg_sr, -r_i, si, i, is_dict))
            if len(pos_heap) == need:
                pos_full = True
                pos_h0 = pos_heap[0][0]
        elif k0 > pos_h0:
            heappushpop(pos_heap, (k0, k1, neg_sr, -r_i, si, i, is_dict))
            pos_h0 = pos_heap[0][0]
        elif k0 == pos_h0:
            cand = (k0, k1, neg_sr, -r_i, si, i, is_dict)
            if cand > pos_heap[0]:
                heappushpop(pos_heap, cand)
                pos_h0 = pos_heap[0][0]

    def _offer_call(m_val, neg_sr, seq_v, si, i, is_dict):
        nonlocal pos_full, zero_full, pos_h0, zero_h0, zero_rows, pos_count
        if asc and m_val <= 0:
            zero_rows += 1
            if need <= 0 or pos_count >= need:
                return
            k0 = -m_val
            if not zero_full:
                heappush(zero_heap, (k0, neg_sr, -seq_v, si, i, is_dict))
                if len(zero_heap) == need:
                    zero_full = True
                    zero_h0 = zero_heap[0][0]
            elif k0 > zero_h0:
                heappushpop(zero_heap, (k0, neg_sr, -seq_v, si, i, is_dict))
                zero_h0 = zero_heap[0][0]
            elif k0 == zero_h0:
                cand = (k0, neg_sr, -seq_v, si, i, is_dict)
                if cand > zero_heap[0]:
                    heappushpop(zero_heap, cand)
                    zero_h0 = zero_heap[0][0]
            return
        if asc:
            pos_count += 1
            if pos_count == need and zero_heap:
                zero_heap.clear()
                zero_full = False
        if need <= 0:
            return
        k0 = -m_val if asc else m_val
        if not pos_full:
            heappush(pos_heap, (k0, neg_sr, -seq_v, si, i, is_dict))
            if len(pos_heap) == need:
                pos_full = True
                pos_h0 = pos_heap[0][0]
        elif k0 > pos_h0:
            heappushpop(pos_heap, (k0, neg_sr, -seq_v, si, i, is_dict))
            pos_h0 = pos_heap[0][0]
        elif k0 == pos_h0:
            cand = (k0, neg_sr, -seq_v, si, i, is_dict)
            if cand > pos_heap[0]:
                heappushpop(pos_heap, cand)
                pos_h0 = pos_heap[0][0]

    fallback_cache = {}
    if what == "block":
        sort_code = 1 if sort == "count" else (2 if sort == "product" else 0)
        for si, s in enumerate(ss):
            if src and (s.get("src") or "workbuddy") != src:
                continue
            neg_sr = -sid_rank[si]
            rb, uses = s.get("rows_b"), s.get("uses")
            if rb is not None and uses is not None and len(uses) == len(rb):
                if isinstance(rb, _BR):
                    b_e, b_n, b_ts, b_k, b_l = rb.e, rb.n, rb.ts, rb.k, rb.l
                    prev_bkt, prev_day = -1, ""
                    for i in range(len(b_n)):
                        if has_kinds and b_k[i] not in kinds:
                            continue
                        if exclude_compact:
                            lbl = b_l[i]
                            if lbl and lbl[0] == "压" and lbl.startswith("压缩摘要"):
                                continue
                        if has_date:
                            ts = b_ts[i]
                            if 100_000_000_000 < ts < 32_503_680_000_000:
                                bkt = ts // 900_000
                                if bkt != prev_bkt:
                                    prev_bkt = bkt
                                    prev_day = day_bkt_cache.get(bkt)
                                    if prev_day is None:
                                        prev_day = day_bkt_cache[bkt] = day(ts)
                                dk = prev_day
                            else:
                                dk = day(ts) if ts else ""
                            if not dk or (dfrom and dk < dfrom) or (dto and dk > dto):
                                continue
                        e = b_e[i] or (b_n[i] // 3)
                        u = uses[i]
                        p = e * u
                        total += 1
                        a += e
                        b_sum += p
                        c_sum += u
                        if sort_code == 1:
                            m_val, sec_val = u, e
                        elif sort_code == 2:
                            m_val, sec_val = p, e
                        else:
                            m_val, sec_val = e, u
                        if m_val > mx:
                            mx = m_val
                        _offer_block(m_val, sec_val, neg_sr, i, si, i, False)
                    continue
                b_list = rb
            elif G.skip_codex_deep(s):
                continue
            else:
                d = STORE.get(s["id"])
                uses = block_use_counts(d)
                b_list = d["ctx"]
                fallback_cache[si] = (b_list, uses)
            for i, blk in enumerate(b_list):
                if has_kinds and blk["k"] not in kinds:
                    continue
                if exclude_compact:
                    lbl = str(blk.get("l") or "")
                    if lbl and lbl[0] == "压" and lbl.startswith("压缩摘要"):
                        continue
                if has_date:
                    dk = day(blk.get("ts"))
                    if not dk or (dfrom and dk < dfrom) or (dto and dk > dto):
                        continue
                e = blk.get("e") or (blk["n"] // 3)
                u = uses[i]
                p = e * u
                total += 1
                a += e
                b_sum += p
                c_sum += u
                if sort_code == 1:
                    m_val, sec_val = u, e
                elif sort_code == 2:
                    m_val, sec_val = p, e
                else:
                    m_val, sec_val = e, u
                if m_val > mx:
                    mx = m_val
                _offer_block(m_val, sec_val, neg_sr, i, si, i, True)
        pos_heap.sort(reverse=True)
        chosen = pos_heap
        if asc and len(chosen) < need and zero_heap:
            zero_heap.sort(reverse=True)
            chosen = chosen + zero_heap[:need - len(chosen)]
        shown = []
        for item in chosen[off:off + lim]:
            si, i, is_dict = item[4], item[5], item[6]
            s = ss[si]
            s_id = s["id"]
            title = s["title"] or s_id
            src_v = s.get("src") or "workbuddy"
            if is_dict:
                fb = fallback_cache.get(si)
                if fb is not None:
                    b_list, uses = fb
                else:
                    b_list, uses = s["rows_b"], s["uses"]
                blk = b_list[i]
                e = blk.get("e") or (blk["n"] // 3)
                shown.append((s_id, title, i, blk, e, uses[i], day(blk.get("ts")), src_v))
            else:
                rb, uses = s["rows_b"], s["uses"]
                e = rb.e[i] or (rb.n[i] // 3)
                shown.append((s_id, title, i, _BRef(rb, i), e, uses[i], day(rb.ts[i]), src_v))
    else:
        sort_code = 1 if sort == "in" else (2 if sort == "out" else 0)
        for si, s in enumerate(ss):
            if src and (s.get("src") or "workbuddy") != src:
                continue
            neg_sr = -sid_rank[si]
            rc = s.get("rows_c")
            if rc is not None:
                if isinstance(rc, _CR):
                    c_ts, c_mod, c_pin, c_pout, c_seq = rc.ts, rc.model, rc.pin, rc.pout, rc.seq
                    prev_bkt, prev_day = -1, ""
                    for i in range(len(c_ts)):
                        if has_kinds:
                            raw_m = c_mod[i]
                            cm = canon_cache.get(raw_m)
                            if cm is None:
                                cm = canon_cache[raw_m] = canon(raw_m)
                            if cm not in kinds:
                                continue
                        if has_date:
                            ts = c_ts[i]
                            if 100_000_000_000 < ts < 32_503_680_000_000:
                                bkt = ts // 900_000
                                if bkt != prev_bkt:
                                    prev_bkt = bkt
                                    prev_day = day_bkt_cache.get(bkt)
                                    if prev_day is None:
                                        prev_day = day_bkt_cache[bkt] = day(ts)
                                dk = prev_day
                            else:
                                dk = day(ts) if ts else ""
                            if not dk or (dfrom and dk < dfrom) or (dto and dk > dto):
                                continue
                        pin, pout = c_pin[i], c_pout[i]
                        tot = pin + pout
                        total += 1
                        a += tot
                        b_sum += pin
                        c_sum += pout
                        m_val = pin if sort_code == 1 else (pout if sort_code == 2 else tot)
                        if m_val > mx:
                            mx = m_val
                        _offer_call(m_val, neg_sr, c_seq[i], si, i, False)
                    continue
                c_list = rc
            elif G.skip_codex_deep(s):
                continue
            else:
                c_list = STORE.get(s["id"])["calls"]
                fallback_cache[si] = c_list
            for i, co in enumerate(c_list):
                if has_kinds:
                    raw_m = co.get("model")
                    cm = canon_cache.get(raw_m)
                    if cm is None:
                        cm = canon_cache[raw_m] = canon(raw_m)
                    if cm not in kinds:
                        continue
                if has_date:
                    dk = day(co.get("ts"))
                    if not dk or (dfrom and dk < dfrom) or (dto and dk > dto):
                        continue
                pin, pout = co["pin"], co["pout"]
                tot = pin + pout
                total += 1
                a += tot
                b_sum += pin
                c_sum += pout
                m_val = pin if sort_code == 1 else (pout if sort_code == 2 else tot)
                if m_val > mx:
                    mx = m_val
                _offer_call(m_val, neg_sr, co.get("seq") or 0, si, i, True)
        pos_heap.sort(reverse=True)
        chosen = pos_heap
        if asc and len(chosen) < need and zero_heap:
            zero_heap.sort(reverse=True)
            chosen = chosen + zero_heap[:need - len(chosen)]
        shown = []
        for item in chosen[off:off + lim]:
            si, i, is_dict = item[3], item[4], item[5]
            s = ss[si]
            s_id = s["id"]
            title = s["title"] or s_id
            src_v = s.get("src") or "workbuddy"
            if is_dict:
                co = fallback_cache[si][i] if si in fallback_cache else s["rows_c"][i]
                raw_m = co.get("model")
                cm = canon_cache.get(raw_m)
                if cm is None:
                    cm = canon_cache[raw_m] = canon(raw_m)
                shown.append((s_id, title, co, day(co.get("ts")), cm, src_v))
            else:
                rc = s["rows_c"]
                raw_m = rc.model[i]
                cm = canon_cache.get(raw_m)
                if cm is None:
                    cm = canon_cache[raw_m] = canon(raw_m)
                shown.append((s_id, title, _CRef(rc, i), day(rc.ts[i]), cm, src_v))
    agg = {"a": a, "b": b_sum, "c": c_sum, "mx": mx or 1}
    return shown, total, zero_rows, agg


def rank_page(what, sort, order, kind, dfrom, dto, exclude_compact, src, off, lim):
    """分页排行快路径：常规页走列式单趟 Top-K，深度翻页或已预热全排时复用 rank_view。"""
    ss = STORE.sessions()
    if off + lim > _RANK_TOPK_LIMIT:
        rows, zero_rows, agg = rank_view(what, sort, order, kind, dfrom, dto,
                                         exclude_compact, src)
        return rows[off:off + lim], len(rows), zero_rows, agg
    with CALC_LOCK:
        rc = _RANK_CACHE.get((what, len(ss)))
        rs = _RANK_SORTED.get((what, sort, order))
        has_warm_full = (rc is not None and rc[0] is ss and rs is not None and rs[0] is rc[1])
    if has_warm_full:
        rows, zero_rows, agg = rank_view(what, sort, order, kind, dfrom, dto,
                                         exclude_compact, src)
        return rows[off:off + lim], len(rows), zero_rows, agg
    pkey = (what, sort, order, kind, dfrom, dto, exclude_compact, src, off, lim)
    with CALC_LOCK:
        hit = _RANK_PAGE_CACHE.get(pkey)
        if hit is not None and hit[0] is ss:
            _RANK_PAGE_CACHE.move_to_end(pkey)
            return hit[2]
    fp = _index_fingerprint(ss) if hit is not None else None
    if hit is not None and hit[1] == fp:
        with CALC_LOCK:
            cur = _RANK_PAGE_CACHE.get(pkey)
            if cur is not None and cur[1] == fp:
                _RANK_PAGE_CACHE[pkey] = (ss, fp, cur[2])
                _RANK_PAGE_CACHE.move_to_end(pkey)
                return cur[2]
    kinds = set(x for x in kind.split(",") if x) if isinstance(kind, str) else set(kind or ())
    res = _rank_topk_scan(ss, what, sort, order, kinds, dfrom, dto, exclude_compact, src, off, lim)
    if fp is None:
        fp = _index_fingerprint(ss)
    with CALC_LOCK:
        _RANK_PAGE_CACHE[pkey] = (ss, fp, res)
        _RANK_PAGE_CACHE.move_to_end(pkey)
        while len(_RANK_PAGE_CACHE) > 32:
            _RANK_PAGE_CACHE.popitem(last=False)
    return res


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



def warm_local_blooms(sessions, keep_grams=False):
    """在 deep 之后为本地 .jsonl 会话后台构建 16 KiB Bloom（零 json.loads，不拖慢 deep 与 /stats）。

    返回 [(sid, fsig, 'all', grams_u32_bytes)]（仅 keep_grams=True 时非空）。
    """
    todo = []
    by_path = {}
    for s in sessions:
        p = s.get("path") or ""
        if not p or "://" in p or STORE.privacy.enabled(s):
            continue
        if not keep_grams and s.get("bloom") and s.get("bloom_scope") == "all":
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
                        workers, mp_context=G._mp_ctx()) as pool:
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
        non_cx_sig = G._EXT_DEEP_CACHE.get("non_cx_sig")
        ext_out = G._EXT_DEEP_CACHE.get("out")
        ext_nr = bool(G._EXT_DEEP_CACHE.get("no_rows"))
        if non_cx_sig and ext_out is not None:
            non_cx = [s for s in ext_out if s.get("src") != "codex"]
            if non_cx and _IC.load_ext_bundle(non_cx_sig, ext_nr) is None:
                _IC.save_ext_bundle(non_cx_sig, ext_nr, non_cx, explicit=True)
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
            efp = s.get("_rev")
            if not efp:
                continue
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
                                    ew, mp_context=G._mp_ctx()) as pool:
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
                    sc = "blocks" if s.get("src") == "codex" else "all"
                    if blm:
                        s["bloom"] = blm
                        s["bloom_scope"] = sc
                    if gbytes is not None:
                        ng_entries.append((s["id"], efp, sc, gbytes))
            finally:
                if prev_env is None:
                    os.environ.pop("_TT_CACHE_GRAMS", None)
                else:
                    os.environ["_TT_CACHE_GRAMS"] = prev_env
        if ng_entries:
            _IC.update_ngrams(ng_entries, explicit=True)
    if priv_sids:
        priv_set = set(priv_sids)
        _IC.drop_sids(priv_sids)
        _priv_paths = [s["path"] for s in sessions
                       if s["id"] in priv_set and s.get("path") and "://" not in s["path"]]
        if _priv_paths:
            _IC.drop_line_prefixes(_priv_paths)


def _cache_forbid_dirs():
    """禁止把 SQLite 缓存写进项目源码目录或只读会话数据目录。"""
    dirs = [os.path.dirname(os.path.abspath(__file__))]
    try:
        dirs.append(str(G.data_dir()))
    except Exception:
        pass
    home = os.path.expanduser("~")
    for rel in (".codex", ".claude", ".gemini/antigravity", ".zcode", ".dsh", ".local/share/opencode", ".opencode"):
        p = os.path.join(home, rel)
        if os.path.isdir(p):
            dirs.append(p)
    return tuple(dirs)



# ---------------------------------------------------------------- 内部模块装配
# 视图、JSON 分析接口与 HTTP 路由已拆分至 server/ 子包，
# 这里统一晚绑定宿主模块并原名重导出，保持对外入口与单测 monkeypatch 兼容。
from server import views as _views  # noqa: E402
from server import analytics as _analytics  # noqa: E402
from server import routing as _routing  # noqa: E402

_views.bind(sys.modules[__name__])
_analytics.bind(sys.modules[__name__])

from server.views import (
    INDEX_FILTERS, _PERF_ERR_MSG, _PERF_MODE_LABEL, _date_pick_widget,
    _search_time_controls, human_size, index_query, privacy_password_page,
    privacy_stats, privacy_toggle, v_api_doc, v_block, v_call, v_compact, v_find,
    v_index, v_map, v_output, v_perf, v_private_summary, v_rank, v_search, v_session,
    v_stats, v_tools, v_trend, v_turn,
)

from server.analytics import (
    AGG_DEFAULT_LIMIT, AGG_DIMS, AGG_MAX_LIMIT, AGG_UNITS, ANALYTICS_EXPORT_MAX,
    ANALYTICS_FIELDS, ANALYTICS_MAX_LIMIT, RANK_DEFAULT_LIMIT, RANK_MAX_LIMIT,
    RANK_UNITS, STATS_UNITS, _AGG_CACHE, _AGG_CACHE_MAX, _AGG_DIM_SCHEMA,
    _AGG_METRIC_TYPES, _ANALYTICS_COLUMN_SCHEMA, _API_CACHE_LOCK, _API_SESSIONS_CACHE,
    _API_SESSIONS_CACHE_BYTES, _API_SESSIONS_CACHE_MAX, _API_STATS_CACHE,
    _API_STATS_CACHE_MAX, _RANK_BLOCK_SCHEMA, _RANK_CALL_SCHEMA, _agg_hour_key,
    _agg_metrics_dict, _agg_slice_env, _agg_week_key, _analytics_calls_env,
    _csv_chunks, _diagnose_drop, _diagnose_new_blocks, _export_cell, _jsonl_chunks,
    _parse_bound, _parse_date_filter, _public_session_view, _rank_norm_date,
    _schema_columns, _session_may_hit, analytics_aggregate, analytics_calls,
    analytics_export, analytics_rank, api_route, env, json_bytes, paged, schema_doc,
    session_diagnose,
)

ROUTE_SPEC, HTML_ROUTES = _routing.bind(sys.modules[__name__])
from server.routing import A, H, Handler  # noqa: E402


def main():
    G.clear_shutdown()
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
        _IC.set_privacy_fn(STORE.privacy.enabled)
    except (OSError, ValueError) as exc:
        _close_unused_listen_fd()
        ap.error("无法加载隐私设置：%s" % exc)
    if "\r" in a.token or "\n" in a.token:
        _close_unused_listen_fd()
        ap.error("--token 不能包含换行符")
    TOKEN = a.token
    saved_pref = _IC.load_pref()
    env_no_gz = _env_no_gzip()
    if env_no_gz is not None:
        GZIP_STATIC = not env_no_gz
    elif saved_pref is not None:
        GZIP_STATIC = bool(saved_pref.get("gzip_static", True))
    env_skip_sub = _env_skip_subagents()
    if env_skip_sub is not None:
        G.set_skip_subagents(env_skip_sub)
    elif saved_pref is not None:
        G.set_skip_subagents(bool(saved_pref.get("skip_subagents", False)))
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

    def warm_lines(background=False):
        """预建「行 → 块号」前缀（检索的行级路径要用）。

        这段前缀只与文件内容有关、与关键词无关，但要整份扫一遍（本机 536 MB
        约 1.8 s）。算好缓存在进程里，第一次检索就只剩字节扫；低内存时它只有
        1.2 MB，不和 LRU 抢空间。放在会话预热**之后**串行做：两者同时跑会在
        GIL 上互相拖慢，把启动后的第一次检索从 3 s 拖成 13 s（实测过）。
        """
        try:
            for s in STORE.sessions():
                path = s.get("path") or ""
                if not path or "://" in path:
                    continue
                # 交接和目录查询常紧跟启动。行前缀可以按需建立，后台每个文件
                # 开始前给刚到达的交互请求让出一小段 CPU，不影响显式 --warm。
                if background:
                    idle = idle_seconds()
                    if 0 <= idle < .3:
                        time.sleep(.3 - idle)
                    _routing.yield_to_queries()
                if not STORE.privacy.enabled(s):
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
                        workers, mp_context=G._mp_ctx())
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
    host_url = ("[%s]" % a.host) if ":" in a.host else a.host
    url = "http://%s:%d/" % (host_url, a.port)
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
        if ":" in a.host:
            class _IPv6Server(ThreadingHTTPServer):
                address_family = socket.AF_INET6
            srv = _IPv6Server((a.host, a.port), Handler)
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
                warm_lines(background=True)
            except Exception:
                pass
        threading.Thread(target=_warm_bg, daemon=True,
                         name="warm-sessions").start()
    try:
        srv.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        G.request_shutdown()
        srv.server_close()
        _IC.close()
    print("已停止")


if __name__ == "__main__":
    main()
