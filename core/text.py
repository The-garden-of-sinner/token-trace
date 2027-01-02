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


def date_bounds_ms(start, end):
    """将本地闭区间日期 (start, end) 转为 Unix 毫秒半开边界 (lo_ms, hi_ms)。

    任一端点为空则对应边界为 None；极端年份越界无法转换时返回 None，由调用方回退 day_key。
    """
    lo = hi = None
    try:
        if start:
            lo = int(local_midnight(start) * 1000)
        if end:
            hi = int(local_midnight(end, following=True) * 1000)
    except (ValueError, OverflowError, OSError):
        return None
    return lo, hi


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


def _match_b64_end(raw, pos):
    """零回溯扫描 base64 主体（兼容 JSON 转义斜杠 \\/），避免 alternation 爆栈。"""
    n = len(raw)
    match = _B64_RUN_RX.match
    while pos < n:
        m = match(raw, pos)
        if m is not None:
            pos = m.end()
        if pos + 1 < n and raw[pos] == 92 and raw[pos + 1] == 47:  # '\/'
            pos += 2
        else:
            break
    return pos
_B64_FMT_CHARS = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.+-")
_KEY_WS = b" \t\r\n"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_SOF = frozenset((0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF))


def _decode_img_dims(fmt, b64_b):
    """从图片 base64 头部字节解析 (w, h)；不支持或无效时返回 None。"""
    cap = 65536 if fmt in ("jpeg", "jpg") else 64
    if len(b64_b) < 16:
        return None
    head_b64 = b64_b[:cap]
    if b"\\/" in head_b64:
        head_b64 = head_b64.replace(b"\\/", b"/")
    if b"\\" in head_b64:
        return None
    # 按 4 字节对齐截断，防止 base64 解码报 padding 错误
    head_b64 = head_b64[:len(head_b64) & ~3]
    if not head_b64:
        return None
    try:
        head = base64.b64decode(head_b64)
    except Exception:
        return None
    w = h = 0
    if fmt == "png" and len(head) >= 24 and head[:8] == _PNG_MAGIC:
        w = int.from_bytes(head[16:20], "big")
        h = int.from_bytes(head[20:24], "big")
    elif fmt == "gif" and len(head) >= 10 and head[:6] in (b"GIF87a", b"GIF89a"):
        w = int.from_bytes(head[6:8], "little")
        h = int.from_bytes(head[8:10], "little")
    elif fmt == "webp" and len(head) >= 25 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        chunk = head[12:16]
        if chunk == b"VP8X" and len(head) >= 30:
            w = int.from_bytes(head[24:27], "little") + 1
            h = int.from_bytes(head[27:30], "little") + 1
        elif chunk == b"VP8L" and head[20] == 0x2F:
            bits = int.from_bytes(head[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
        elif chunk == b"VP8 " and len(head) >= 30 and head[23:26] == b"\x9d\x01\x2a":
            w = int.from_bytes(head[26:28], "little") & 0x3FFF
            h = int.from_bytes(head[28:30], "little") & 0x3FFF
    elif fmt in ("jpeg", "jpg") and len(head) >= 4 and head[:2] == b"\xff\xd8":
        i, ln = 2, len(head)
        while i + 1 < ln:
            if head[i] != 0xFF:
                i += 1
                continue
            while i < ln and head[i] == 0xFF:
                i += 1
            if i >= ln:
                break
            marker = head[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > ln:
                break
            seg_len = int.from_bytes(head[i:i + 2], "big")
            if seg_len < 2 or i + seg_len > ln:
                break
            if marker in _JPEG_SOF and seg_len >= 7:
                h = int.from_bytes(head[i + 3:i + 5], "big")
                w = int.from_bytes(head[i + 5:i + 7], "big")
                break
            i += seg_len
    if 0 < w <= 100000 and 0 < h <= 100000:
        return w, h
    return None


def _img_meta_bytes(fmt_b, b64_b):
    """从图片格式与 base64 字节片段算一行短元信息（纯 ASCII，如 b'png 1024x800 145KB'）。"""
    fmt = (fmt_b or b"image").decode("ascii", "replace").lower()
    esc_slashes = b64_b.count(b"\\/") if b"\\" in b64_b else 0
    n = len(b64_b) - esc_slashes
    pad = (1 if b64_b.endswith(b"=") else 0)
    if len(b64_b) >= 2 and b64_b[-2:-1] == b"=":
        pad += 1
    size_b = max(0, n * 3 // 4 - pad)
    kb = (size_b + 1023) // 1024
    size_s = ("%dKB" % kb) if kb >= 1 else ("%dB" % size_b)
    dims = _decode_img_dims(fmt, b64_b)
    dim_s = (" %dx%d" % dims) if dims is not None else ""
    return (fmt + dim_s + " " + size_s).encode("ascii")


def _skip_json_str(buf, quote_pos, limit):
    """从开引号 quote_pos 跳过 JSON 字符串，返回闭引号后一个索引；失败返回 -1。"""
    p = quote_pos + 1
    while p < limit:
        q = buf.find(b'"', p, limit)
        if q < 0:
            return -1
        # 若引号前没有奇数个反斜杠，即为未转义闭引号
        bs = q - 1
        while bs >= p and buf[bs] == 92:
            bs -= 1
        if ((q - 1 - bs) & 1) == 0:
            return q + 1
        p = q + 1
    return -1


def _strip_anthropic_img_sources(raw):
    """线性扫描清空 Anthropic 图片 base64 source.data，兼容任意键序与附加字段。"""
    n = len(raw)
    spans = []
    pos = raw.find(b'"media_type"')
    while pos >= 0:
        # 回退到当前 {...} 对象的左花括号（只在 4 KB 内回找，防跨超大前文误配）
        floor = max(0, pos - 4096)
        depth = 0
        brace = -1
        i = pos - 1
        while i >= floor:
            c = raw[i]
            if c == 125:  # '}'
                depth += 1
            elif c == 123:  # '{'
                if depth == 0:
                    brace = i
                    break
                depth -= 1
            i -= 1
        if brace < 0:
            pos = raw.find(b'"media_type"', pos + 12)
            continue
        p = brace + 1
        has_b64_type = False
        has_img_mt = False
        data_span = None
        ok = True
        keys = 0
        while p < n and keys < 32:
            while p < n and raw[p] in _KEY_WS:
                p += 1
            if p >= n:
                ok = False
                break
            if raw[p] == 125:  # '}'
                break
            if raw[p] != 34:  # '"'
                ok = False
                break
            kend = _skip_json_str(raw, p, n)
            if kend < 0:
                ok = False
                break
            key = raw[p:kend]
            p = kend
            while p < n and raw[p] in _KEY_WS:
                p += 1
            if p >= n or raw[p] != 58:  # ':'
                ok = False
                break
            p += 1
            while p < n and raw[p] in _KEY_WS:
                p += 1
            if p >= n:
                ok = False
                break
            c = raw[p]
            if c == 34:  # string value
                vend = _skip_json_str(raw, p, n)
                if vend < 0:
                    ok = False
                    break
                if key == b'"type"' and raw[p:vend] == b'"base64"':
                    has_b64_type = True
                elif key == b'"media_type"' and raw[p:min(vend, p + 7)] == b'"image/':
                    has_img_mt = True
                elif key == b'"data"' and (vend - p - 2) >= 32:
                    data_span = (p + 1, vend - 1)
                p = vend
            elif c in (123, 91):  # nested '{' or '['
                opener = c
                closer = 125 if c == 123 else 93
                nd = 1
                p += 1
                while p < n and nd > 0:
                    ch = raw[p]
                    if ch == 34:
                        p = _skip_json_str(raw, p, n)
                        if p < 0:
                            ok = False
                            break
                        continue
                    if ch == opener:
                        nd += 1
                    elif ch == closer:
                        nd -= 1
                    p += 1
                if not ok or nd != 0:
                    ok = False
                    break
            else:
                # number / bool / null
                while p < n and raw[p] not in b",}\t\r\n ":
                    p += 1
            while p < n and raw[p] in _KEY_WS:
                p += 1
            keys += 1
            if p < n and raw[p] == 44:  # ','
                p += 1
            elif p < n and raw[p] == 125:  # '}'
                break
            else:
                ok = False
                break
        if ok and p < n and raw[p] == 125 and has_b64_type and has_img_mt and data_span is not None:
            spans.append(data_span)
            pos = raw.find(b'"media_type"', p + 1)
        else:
            pos = raw.find(b'"media_type"', pos + 12)
    if not spans:
        return raw
    parts = []
    last = 0
    for s, e in spans:
        if s >= last:
            parts.append(raw[last:s])
            last = e
    parts.append(raw[last:])
    return b"".join(parts)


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
            fmt_end = raw.find(b";base64,", pos + 11, pos + 64)
            if fmt_end > 0:
                raw_fmt = raw[pos + 11:fmt_end]
                fmt = raw_fmt.split(b";", 1)[0]
                params_ok = (len(raw_fmt) == len(fmt)) or all(
                    33 <= c <= 126 and c not in (34, 92) for c in raw_fmt[len(fmt):]
                )
                if params_ok and 1 <= len(fmt) <= 24 and all(c in _B64_FMT_CHARS for c in fmt):
                    b64_start = fmt_end + 8  # len(";base64,")
                    b64_end = _match_b64_end(raw, b64_start)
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
        out = _strip_anthropic_img_sources(out)
    return out
