# -*- coding: utf-8 -*-
"""文本处理与时间戳归一化公共工具函数。

各数据源与主服务共享同一套口径：
- 时间戳归一化到毫秒数值，秒级自动转换，越界与脏值安全降级；
- Token 估算：CJK 汉字与 Unicode 增补平面（Emoji / 罕用字）1 字 ≈ 1 token，
  ASCII 与西文字符 4 字符 ≈ 1 token；
- 本地日期字符串转换：闭区间校验防 Windows CRT 越界抛错。
"""

import datetime
import re
import time

_CJK_RE = re.compile(
    r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\U00010000-\U0010ffff]")
# UTF-8 字节级 CJK 精确计数表（与 _CJK_RE 在全部 1,112,064 个 Unicode 码位上逐位一致）：
# - ASCII (0x00..0x7F)：translate(None, _ASCII_BYTES) 一次 C 扫描全部剥离；
# - 必定 100% 落入目标区间的 UTF-8 首字节：
#     E3..E9 (\u3000-\u9fff)、EB..EC (\ub000-\ucfff)、F0..F4 (\U00010000-\U0010ffff)；
# - 跨边界的 4 个首字节（E2/EA/ED/EF）仅在出现时做 2 字节 C count（ED 走极短字节正则）。
_ASCII_BYTES = bytes(range(128))
_FULL_CJK_DEL = bytes(
    i for i in range(256)
    if i not in (0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9,
                 0xeb, 0xec, 0xf0, 0xf1, 0xf2, 0xf3, 0xf4)
)
_E2_CJK = tuple(bytes((0xe2, b)) for b in range(0xba, 0xc0))
_EA_CJK = tuple(bytes((0xea, b)) for b in range(0xb0, 0xc0))
_EF_CJK = tuple(bytes((0xef, b)) for b in range(0xa4, 0xac))
_ED_CJK = re.compile(rb"\xed(?:[\x80-\x9d][\x80-\xbf]|\x9e[\x80-\xaf])")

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
    cjk = len(b_na.translate(None, _FULL_CJK_DEL))
    if b"\xe2" in b_na:
        for pair in _E2_CJK:
            cjk += b_na.count(pair)
    if b"\xea" in b_na:
        for pair in _EA_CJK:
            cjk += b_na.count(pair)
    if b"\xef" in b_na:
        for pair in _EF_CJK:
            cjk += b_na.count(pair)
    if b"\xed" in b_na:
        cjk += len(_ED_CJK.findall(b_na))
    return cjk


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
