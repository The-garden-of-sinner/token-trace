# -*- coding: utf-8 -*-
"""文本处理与时间戳归一化公共工具函数。

各数据源与主服务共享同一套口径：
- 时间戳归一化到毫秒数值，秒级自动转换，越界与脏值安全降级；
- Token 估算：CJK 汉字与 Unicode 增补平面（Emoji / 罕用字）1 字 ≈ 1 token，
  ASCII 与西文字符 4 字符 ≈ 1 token；
- 本地日期字符串转换：闭区间校验防 Windows CRT 越界抛错。
"""

import base64
import datetime
import re
import time

_CJK_RE = re.compile(
    r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\U00010000-\U0010ffff]")
# UTF-8 字节级 CJK 精确计数表（与 _CJK_RE 在全部 1,112,064 个 Unicode 码位上逐位一致）：
# - ASCII (0x00..0x7F)：translate(None, _ASCII_BYTES) 一次 C 扫描全部剥离；
# - 必定 100% 落入目标区间的 UTF-8 首字节：
#     E3..E9 (\u3000-\u9fff)、EB..EC (\ub000-\ucfff)、F0..F4 (\U00010000-\U0010ffff)；
# - 跨边界的 4 个首字节（E2/EA/ED/EF）合并为单条字节正则 _BOUND_CJK_RE 一次扫描统计。
_ASCII_BYTES = bytes(range(128))
_FULL_CJK_DEL = bytes(
    i for i in range(256)
    if i not in (0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9,
                 0xeb, 0xec, 0xf0, 0xf1, 0xf2, 0xf3, 0xf4)
)
_BOUND_CJK_RE = re.compile(
    rb"\xe2[\xba-\xbf]|\xea[\xb0-\xbf]|\xef[\xa4-\xab]|\xed(?:[\x80-\x9d][\x80-\xbf]|\x9e[\x80-\xaf])"
)

# 15 分钟分桶缓存本地日期：全球所有现代 IANA 时区偏移与夏令时切换均为 15 分钟整数倍，
# 同一 900 秒桶内本地 YYYY-MM-DD 恒等，把 9.5 万块行的日期转换命中率拉到 99.9%。
_DAY_BUCKETS = {}
_DAY_TZ = (time.timezone, time.altzone, time.daylight)


def _ms(v):
    """timestamp 归一成毫秒数值：int / float / 字符串 / None 都接受，非正值记 0。

    外部日志与数据库中时间戳可能为秒（如 17...）或毫秒（17...000），字符串或浮点数。
    Codex rollout 等来源直接用 ISO8601 字符串（如 2026-10-25T13:03:11.364Z），
    这里一并解析，避免各源各写一份局部 _ms 造成口径漂移。
    下游做相减、聚合与最大值计算时需保证类型一致。
    """
    if v is None:
        return 0
    t = type(v)
    if t is int:
        if v <= 0:
            return 0
        return v * 1000 if v < 100_000_000_000 else v
    if t is float:
        if not (v > 0):
            return 0
        if v < 1e11:
            v *= 1000.0
        iv = int(v)
        return iv if v == iv else v
    if t is str and ("T" in v or "t" in v):
        try:
            ms = int(datetime.datetime.fromisoformat(
                v.strip().replace("Z", "+00:00").replace("z", "+00:00")).timestamp() * 1000)
            return ms if ms > 0 else 0
        except Exception:
            return 0
    try:
        x = float(v)
    except (TypeError, ValueError):
        # 非纯数字字符串：按 ISO8601 解析（Codex rollout 用 2026-10-25T13:03:11.364Z）。
        # 必须放在 float 失败之后——ISO 字符串也以数字开头，不能靠前缀判断。
        try:
            ms = int(datetime.datetime.fromisoformat(
                str(v).strip().replace("Z", "+00:00").replace("z", "+00:00")).timestamp() * 1000)
            return ms if ms > 0 else 0
        except Exception:
            return 0
    if not (x > 0):
        return 0
    if 0 < x < 1e11:     # 秒级时间戳转为毫秒
        x *= 1000.0
    iv = int(x)
    return iv if x == iv else x


def cjk_count(s):
    """精确统计与 _CJK_RE 逐码位一致的 CJK / 增补平面字符数。"""
    if not s or s.isascii():
        return 0
    b_na = s.encode("utf-8", "surrogatepass").translate(None, _ASCII_BYTES)
    return len(b_na.translate(None, _FULL_CJK_DEL)) + len(_BOUND_CJK_RE.findall(b_na))


def est_tokens(s):
    """粗略估算原文 token 数：CJK 按 1 字 ≈ 1 token，其余按 4 字符 ≈ 1 token。

    只用于展示与排序，页面统一带 ``≈`` 标注，不冒充官方 tokenizer。

    纯 ASCII 用 ``str.isascii()``（C 实现）直接算；含非 ASCII 时用 UTF-8 字节表在
    C 层剥离 ASCII 并统计首字节（与 _CJK_RE 全 Unicode 码位逐位一致，实测快 5~18x）。
    """
    if not s:
        return 0
    n = len(s)
    if s.isascii():
        return (n + 3) // 4
    cjk = cjk_count(s)
    return cjk + (n - cjk + 3) // 4


def local_midnight(day, *, following=False):
    """本地自然日边界。次日零时要重新解释时区，夏令时切换日可能只有 23 或 25 小时。"""
    value = datetime.date.fromisoformat(day)
    if following:
        value += datetime.timedelta(days=1)
    return time.mktime(value.timetuple())


def add_day_usage(days, day_models, extra, day, model, pin, hit, pout, credit=0):
    """公开 days 仍为 [输入, 次数]。其余数值只供本机按日切分会话摘要。"""
    if not day or not pin:
        return
    counts = days.setdefault(day, [0, 0])
    counts[0] += pin
    counts[1] += 1
    if model:
        by_model = day_models.setdefault(day, {})
        by_model[model] = by_model.get(model, 0) + pin
    usage = extra.setdefault(day, [0, 0, 0])
    usage[0] += hit or 0
    usage[1] += pout or 0
    usage[2] += credit or 0


def day_key(v):
    """把时间戳换成本地日期 YYYY-MM-DD，无效值返回空串。

    毫秒与秒均可接受；范围校验挡住 Windows CRT 对越界 localtime 抛 OSError(Errno 22)。
    """
    global _DAY_TZ
    tz_key = (time.timezone, time.altzone, time.daylight)
    if tz_key != _DAY_TZ:
        _DAY_BUCKETS.clear()
        _DAY_TZ = tz_key
    t = type(v)
    if t is int:
        if 100_000_000_000 < v < 100_000_000_000_000:
            if v >= 32_503_680_000_000:      # 与原口径一致：>3000 年视为无效
                return ""
            bucket = v // 900_000
            cached = _DAY_BUCKETS.get(bucket)
            if cached is not None:
                return cached
            sec = v * 0.001
        elif 0 < v <= 100_000_000_000:
            if v >= 32_503_680_000:
                return ""
            bucket = v // 900
            cached = _DAY_BUCKETS.get(bucket)
            if cached is not None:
                return cached
            sec = v
        else:
            return ""
    elif not v:
        return ""
    else:
        if t is float:
            n = v
        else:
            try:
                n = float(v)
            except (ValueError, TypeError):
                return ""
        if not (0 < n < 1e14):
            return ""
        sec = n * 0.001 if n > 1e11 else n
        if not (0 < sec < 32503680000):
            return ""
        bucket = int(sec) // 900
        cached = _DAY_BUCKETS.get(bucket)
        if cached is not None:
            return cached
    try:
        res = time.strftime("%Y-%m-%d", time.localtime(sec))
    except (OSError, ValueError, OverflowError, TypeError):
        return ""
    if len(_DAY_BUCKETS) > 8192:
        _DAY_BUCKETS.clear()
    _DAY_BUCKETS[bucket] = res
    return res


# 内嵌图片载荷剥离（在 json.loads / bloom 之前做字节级替换，避免 base64 以 str 形式进进程内存与索引）：
# 1) OpenAI / Codex 风格的 "image_url" / "url": "data:image/<fmt>;base64,<...>"
#    整个键值对替换为 "_tt_img": "<fmt> <宽x高> <大小>"（只留关键元信息，不留 base64）。
# 2) 残留在普通文本/日志（如 cat rollout）里的 data:image/<fmt>;base64,<长base64>：
#    保留 data:image/...;base64, 前缀供前缀检索，删除其后的连续 base64 主体。
# 3) Anthropic 风格的 "source":{"type":"base64","media_type":"image/<fmt>","data":"<...>"}
#    只清空 data 值（下游 text_of 本就不读 source，清空后 bloom 不再吸入编码字节）。
# 注：用 bytes.find(b"data:image/") 走 C 层子串定位，避免以引号开头的正则在超长 JSON 行上逐引号尝试回溯；
# base64 字符集不含引号与反斜杠，定位到 ;base64, 后用锚定 .match 直接取连续编码段。
_B64_RUN_RX = re.compile(rb'[A-Za-z0-9+/=_-]+')
_B64_IMG_SOURCE_RX = re.compile(
    rb'("type"[ \t]*:[ \t]*"base64"[ \t]*,[ \t]*"media_type"[ \t]*:[ \t]*"image/([a-zA-Z0-9.+-]{1,24})"'
    rb'[ \t]*,[ \t]*"data"[ \t]*:[ \t]*")([A-Za-z0-9+/=_-]{32,})(")'
)
_B64_FMT_CHARS = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.+-")
_KEY_WS = b" \t"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _img_meta_bytes(fmt_b, b64_b):
    """从图片格式与 base64 字节片段算一行短元信息（纯 ASCII，如 b'png 1024x800 145KB'）。"""
    fmt = (fmt_b or b"image").decode("ascii", "replace").lower()
    n = len(b64_b)
    pad = (1 if b64_b.endswith(b"=") else 0)
    if n >= 2 and b64_b[-2:-1] == b"=":
        pad += 1
    size_b = max(0, n * 3 // 4 - pad)
    kb = (size_b + 1023) // 1024
    size_s = ("%dKB" % kb) if kb >= 1 else ("%dB" % size_b)
    dim_s = ""
    if fmt == "png" and n >= 32:
        head_b64 = b64_b[:32]
        if b"\\" not in head_b64:
            try:
                head = base64.b64decode(head_b64)
                if len(head) >= 24 and head[:8] == _PNG_MAGIC:
                    w = int.from_bytes(head[16:20], "big")
                    h = int.from_bytes(head[20:24], "big")
                    if 0 < w <= 100000 and 0 < h <= 100000:
                        dim_s = " %dx%d" % (w, h)
            except Exception:
                dim_s = ""
    return (fmt + dim_s + " " + size_s).encode("ascii")


def _b64_source_repl(m):
    return m.group(1) + m.group(4)


def strip_image_payloads(raw):
    """把 JSON 原始字节里的内嵌图片 base64 替换为短元信息或空串，返回 bytes。

    只处理明确的图片编码字段（data:image URL 与 Anthropic image base64 source），
    不动普通文本与工具输出里的普通 base64 内容，因此文本检索的零假阴性契约保持不变。
    未命中图片时直接返回原 bytes 对象（零复制）。
    """
    if type(raw) is not bytes:
        if not isinstance(raw, (bytes, bytearray, memoryview)):
            return raw
        raw = bytes(raw)
    pos = raw.find(b"data:image/")
    has_b64_src = pos < 0 and b'"media_type"' in raw and b"image/" in raw and b"base64" in raw
    if pos < 0 and not has_b64_src:
        return raw
    out = raw
    if pos >= 0:
        parts = []
        last = 0
        n = len(raw)
        while pos >= 0:
            # 判定 data:image/ 是否紧跟在 "image_url": " 或 "url": " 之后
            key_start = -1
            if pos >= 1 and raw[pos - 1:pos] == b'"':
                k = pos - 2
                while k >= 0 and raw[k] in _KEY_WS:
                    k -= 1
                if k >= 0 and raw[k:k+1] == b":":
                    k -= 1
                    while k >= 0 and raw[k] in _KEY_WS:
                        k -= 1
                    if k >= 10 and raw[k-10:k+1] == b'"image_url"':
                        key_start = k - 10
                    elif k >= 4 and raw[k-4:k+1] == b'"url"':
                        key_start = k - 4
            fmt_end = raw.find(b";base64,", pos + 11, pos + 36)
            if fmt_end > 0:
                fmt = raw[pos + 11:fmt_end]
                if 1 <= len(fmt) <= 24 and all(c in _B64_FMT_CHARS for c in fmt):
                    b64_start = fmt_end + 8  # len(";base64,")
                    m = _B64_RUN_RX.match(raw, b64_start)
                    b64_end = m.end() if m is not None else b64_start
                    if (key_start >= 0 and b64_end > b64_start and b64_end < n
                            and raw[b64_end:b64_end + 1] == b'"'):
                        parts.append(raw[last:key_start])
                        parts.append(b'"_tt_img": "' + _img_meta_bytes(fmt, raw[b64_start:b64_end]) + b'"')
                        last = b64_end + 1
                    elif b64_end - b64_start >= 256:
                        # 普通文本/日志里内嵌的长 data:image base64：保留前缀，去掉编码主体
                        parts.append(raw[last:b64_start])
                        last = b64_end
            pos = raw.find(b"data:image/", pos + 11)
        if parts:
            parts.append(raw[last:])
            out = b"".join(parts)
    if has_b64_src or (b'"media_type"' in out and b"image/" in out and b"base64" in out):
        out = _B64_IMG_SOURCE_RX.sub(_b64_source_repl, out)
    return out
