# -*- coding: utf-8 -*-
"""可选的本机 SQLite 持久化索引缓存 + 精确 n-gram 倒排表（默认关闭）。

仅在显式启用 `--cache-db`、设置 `TRACE_INDEX_CACHE=1` 或在 `/perf` 性能设置页
手动开启时生效：
- 默认写入系统缓存目录（Linux/macOS: `$XDG_CACHE_HOME/token-trace/index.sqlite`
  或 `~/.cache/token-trace/index.sqlite`；Windows: `%LOCALAPPDATA%\\token-trace\\index.sqlite`），
  绝不写项目目录，绝不修改任何会话源文件，删除缓存文件零损失；
- 支持三种更新模式：
  - `auto`     自动增量（默认）：每次深扫/刷新增量落盘变更会话；
  - `lazy`     仅显式刷新 / 手动同步更新：常规浏览只读不写，仅 refresh=1 或手动同步落盘；
  - `readonly` 严格只读复用：只读已有缓存文件，运行期零写入；
- 支持三项独立粒度开关：`save_index`（索引摘要）、`save_lines`（行前缀）、
  `save_ngrams`（n-gram WITHOUT ROWID 倒排表，不落盘任何原文文本）。
"""

from array import array
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import sys
import threading
import zlib

from core.bloom import query_grams_u32
from core.privacy import _write_json, settings_lock

# v8: posting-BLOB 改用小端大整数位图（-93% 体积），载荷改用 TTB1 原始二进制尾段去 base64。
# v9: 工具返回与消息中的内嵌图片 base64 在解析前剥离为短元信息占位，n/e 与 bloom/grams 只计文本与元信息。
# v10: Codex 摘要 pin/calls 只合并主线程分片（排除 Guardian/thread_spawn 子线程）、Guardian 回放标 injected，
#      reasoning 可见 summary 进入调用 out 输出段；compose 与趋势 comp 中压缩摘要改计 injected（块 k 仍为 user）。
# v11: Codex bloom/grams 改为 scope="blocks"（lean 构建不含 reasoning 可见摘要，避免倒排在 scope=all 漏检）；
#      记录 encrypted_content 条数/字节数与 reasoning_output_tokens 元数据（密文不入库）。
# v12: 补齐外部源落盘路径的 scope 口径，Codex 倒排 sid_map 一律写 blocks；升级 schema 强制重写旧库。
# v13: Codex Guardian / thread_spawn 子线程独立输出为 is_sub=1、root=父线程 ID 的子会话摘要（首页默认折叠）；
#      Guardian 默认跳过 deep/Bloom/跨会话检索并保留 _light_cost 供 /stats 复用。
# v14: gram_postings 改用自适应稀疏(0x01 u32 列表)/位图(0x00 LE 位图)编码，update_ngrams 分批落盘释放中间缓冲。
SCHEMA_VER = "14"
_BIN_MAGIC = b"TTB1"
_CACHE_APP = "token-trace"
_MAX_DECOMPRESS_BYTES = 128 * 1024 * 1024
_ALLOWED_ARRAY_CODES = frozenset(("I", "i", "q", "d"))
_TYPE_TAG = "__tt__"
_KNOWN_TABLES = frozenset((
    "meta", "local_sessions", "ext_bundle", "ext_codex_files", "ext_codex_digests",
    "line_prefixes", "sid_map", "sid_grams", "gram_postings",
))
UPDATE_MODES = ("auto", "lazy", "readonly")
_LOCK = threading.RLock()
_STATE = {
    "enabled": False,
    "path": "",
    "con": None,
    "mode": "auto",
    "save_index": True,
    "save_lines": True,
    "save_ngrams": True,
    "last_error": "",
}
_PRIVACY_FN = None
_PRIV_STRIP_KEYS = ("rows_b", "rows_c", "uses", "digest", "bloom", "bloom_scope", "_grams")


def set_privacy_fn(fn):
    """注册隐私判定回调（summary -> bool），落盘缓存时自动脱敏隐私会话。"""
    global _PRIVACY_FN
    _PRIVACY_FN = fn


def is_private(summary):
    fn = _PRIVACY_FN
    if fn is None or not isinstance(summary, dict):
        return False
    try:
        return bool(fn(summary))
    except Exception:
        return False


def scrub_summary(summary):
    """生成隐私会话的脱敏统计摘要：保留 token/积分/金额等全局汇总数字，
    剥离标题、工具/命令明细、摘要明细与检索辅助字段，并打 _priv_stub 标记。"""
    clean = {k: v for k, v in summary.items() if k not in _PRIV_STRIP_KEYS}
    clean["ai"] = ""
    clean["agent_calls"] = []
    clean["agent_reqs"] = []
    clean["_priv_stub"] = True
    return clean


def pref_path():
    """用户手动开启磁盘缓存时保存跨重启偏好的位置；默认不存在、零写盘。"""
    configured = os.environ.get("TRACE_PERF_FILE")
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "TokenTrace" / "perf-cache.json"
    config_home = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config_home) / "token-trace" / "perf-cache.json"


def load_pref():
    """只读加载已保存的性能偏好（磁盘缓存 + gzip 开关）；未配置或损坏时返回 None。"""
    p = pref_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    gzip_static = bool(data["gzip_static"]) if isinstance(data.get("gzip_static"), bool) else True
    skip_subagents = (bool(data["skip_subagents"])
                      if isinstance(data.get("skip_subagents"), bool) else False)
    enabled = bool(data.get("enabled"))
    if enabled:
        raw_path = data.get("path")
        mode = data.get("mode", "auto")
        if not isinstance(raw_path, str) or not raw_path.strip() or mode not in UPDATE_MODES:
            enabled = False
            raw_path = ""
            mode = "auto"
        else:
            raw_path = raw_path.strip()
    else:
        raw_path = ""
        mode = "auto"
    if not enabled and gzip_static and not skip_subagents:
        return None
    return {
        "enabled": enabled,
        "path": raw_path,
        "mode": mode,
        "save_index": bool(data.get("save_index", True)),
        "save_lines": bool(data.get("save_lines", True)),
        "save_ngrams": bool(data.get("save_ngrams", True)),
        "gzip_static": gzip_static,
        "skip_subagents": skip_subagents,
    }


def save_pref(path="", mode="auto", save_index=True, save_lines=True, save_ngrams=True,
              enabled=True, gzip_static=True, skip_subagents=False):
    """仅在用户开启磁盘缓存或修改非默认偏好时原子写入；全恢复默认时删文件保持零写盘。"""
    enabled = bool(enabled)
    gzip_static = bool(gzip_static)
    skip_subagents = bool(skip_subagents)
    if not enabled and gzip_static and not skip_subagents:
        clear_pref()
        return
    if mode not in UPDATE_MODES:
        mode = "auto"
    target = pref_path()
    data = {
        "enabled": enabled,
        "gzip_static": gzip_static,
        "skip_subagents": skip_subagents,
    }
    if enabled:
        data.update({
            "path": str(path),
            "mode": mode,
            "save_index": bool(save_index),
            "save_lines": bool(save_lines),
            "save_ngrams": bool(save_ngrams),
        })
    with settings_lock(target):
        _write_json(target, data)


def clear_pref():
    """关闭或删除磁盘缓存时移除偏好文件，恢复纯净零写盘态。"""
    target = pref_path()
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    try:
        lock = Path(str(target) + ".lock")
        if lock.exists():
            lock.unlink()
    except OSError:
        pass


def default_cache_path():
    """默认系统缓存目录路径（与源码目录与源文件完全隔离）。"""
    if os.name == "nt":
        base = (os.environ.get("LOCALAPPDATA")
                or os.path.join(os.path.expanduser("~"), "AppData", "Local"))
        return os.path.join(base, "token-trace", "index.sqlite")
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "token-trace", "index.sqlite")


def resolve_env_path():
    """解析环境变量 TRACE_INDEX_CACHE：空/0/false 关闭，1/true 用默认路径，其余视为自定义路径。"""
    raw = (os.environ.get("TRACE_INDEX_CACHE") or "").strip()
    if not raw or raw.lower() in ("0", "false", "off", "no"):
        return ""
    if raw.lower() in ("1", "true", "on", "yes", "auto"):
        return default_cache_path()
    return os.path.expanduser(raw)


def normalize_cache_path(raw, forbid_dirs=()):
    """规范化用户输入的缓存目录或文件路径，并阻止写入项目源码或只读数据目录。"""
    raw = (raw or "").strip()
    if not raw or raw == "auto":
        target = default_cache_path()
    else:
        if "\x00" in raw:
            raise ValueError("缓存路径包含非法空字节")
        exp = os.path.expanduser(raw)
        if exp.endswith((os.sep, "/")) or (os.altsep and exp.endswith(os.altsep)):
            target = os.path.join(exp, "index.sqlite")
        elif os.path.isdir(exp):
            target = os.path.join(exp, "index.sqlite")
        else:
            ext = os.path.splitext(exp)[1].lower()
            if ext not in (".sqlite", ".sqlite3", ".db"):
                target = os.path.join(exp, "index.sqlite")
            else:
                target = exp
    target = os.path.abspath(target)
    real_target = os.path.realpath(target)
    for bad in forbid_dirs or ():
        if not bad:
            continue
        real_bad = os.path.realpath(os.path.abspath(str(bad)))
        try:
            if os.path.commonpath([real_target, real_bad]) == real_bad:
                raise ValueError("缓存路径不能位于项目源码或只读数据目录内：%s" % real_bad)
        except ValueError as exc:
            if "不能位于" in str(exc):
                raise
    return target


def enabled():
    return _STATE["enabled"]


def writes_enabled():
    return bool(_STATE["enabled"] and _STATE["mode"] != "readonly")


def can_write(explicit=False):
    if not _STATE["enabled"]:
        return False
    mode = _STATE["mode"]
    if mode == "readonly":
        return False
    if mode == "lazy":
        return bool(explicit)
    return True


def cache_path():
    return _STATE["path"]


def last_error():
    return _STATE.get("last_error", "")


def is_owned_cache(path):
    """严格只读校验已有文件是否属于本程序缓存库，绝不改写、建表或删文件。

    目标不存在或为 0 字节返回 True；非空文件必须具备 SQLite 头、只含本程序已知表、
    且 meta 表含 schema_ver（若含 app 标记则必须为 token-trace）。
    """
    if not path or not os.path.exists(path):
        return True
    if not os.path.isfile(path):
        return False
    try:
        if os.path.getsize(path) == 0:
            return True
        with open(path, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return False
    except OSError:
        return False
    con = None
    try:
        con = sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=ro",
            uri=True, timeout=2.0, check_same_thread=False)
        tables = {
            r[0] for r in con.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if not tables or "meta" not in tables or not tables.issubset(_KNOWN_TABLES):
            return False
        meta_rows = dict(con.execute(
            "SELECT k, v FROM meta WHERE k IN ('schema_ver', 'app')"
        ).fetchall())
        if not meta_rows.get("schema_ver"):
            return False
        app = meta_rows.get("app")
        if app is not None and app != _CACHE_APP:
            return False
        return True
    except sqlite3.Error:
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def options():
    with _LOCK:
        return {
            "enabled": _STATE["enabled"],
            "path": _STATE["path"] or default_cache_path(),
            "mode": _STATE["mode"],
            "save_index": _STATE["save_index"],
            "save_lines": _STATE["save_lines"],
            "save_ngrams": _STATE["save_ngrams"],
        }


def _sync_gram_env():
    if _STATE["enabled"] and _STATE["save_ngrams"] and _STATE["mode"] != "readonly":
        os.environ["_TT_CACHE_GRAMS"] = "1"
    else:
        os.environ.pop("_TT_CACHE_GRAMS", None)


def close():
    with _LOCK:
        con = _STATE["con"]
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
        _STATE["enabled"] = False
        _STATE["con"] = None
        _FP_REPR_CACHE.clear()
        _SID_MAP_CACHE["rows"] = None
        _sync_gram_env()


def _init_schema(con):
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    row = con.execute("SELECT v FROM meta WHERE k='schema_ver'").fetchone()
    if row is not None and row[0] != SCHEMA_VER:
        for tbl in ("local_sessions", "ext_bundle", "ext_codex_files", "ext_codex_digests",
                    "line_prefixes", "gram_postings", "sid_grams", "sid_map"):
            con.execute("DROP TABLE IF EXISTS " + tbl)
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('app', ?)", (_CACHE_APP,))
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('schema_ver', ?)", (SCHEMA_VER,))
    con.execute(
        "CREATE TABLE IF NOT EXISTS local_sessions ("
        "path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, "
        "size INTEGER NOT NULL, payload BLOB NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS ext_bundle ("
        "key TEXT PRIMARY KEY, sig TEXT NOT NULL, "
        "no_rows INTEGER NOT NULL, payload BLOB NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS ext_codex_files ("
        "path TEXT PRIMARY KEY, sid TEXT NOT NULL, mtime_ns INTEGER NOT NULL, "
        "size INTEGER NOT NULL, payload BLOB NOT NULL)")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_ext_codex_files_sid ON ext_codex_files(sid)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS ext_codex_digests ("
        "sid TEXT PRIMARY KEY, win_file TEXT NOT NULL, mtime_ns INTEGER NOT NULL, "
        "size INTEGER NOT NULL, no_rows INTEGER NOT NULL, payload BLOB NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS line_prefixes ("
        "path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, "
        "size INTEGER NOT NULL, payload BLOB NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS sid_map ("
        "sid_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "sid TEXT UNIQUE NOT NULL, fp TEXT NOT NULL, scope TEXT NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS sid_grams ("
        "sid_id INTEGER PRIMARY KEY, grams BLOB NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS gram_postings ("
        "gram INTEGER PRIMARY KEY, sids BLOB NOT NULL)")
    con.commit()


def configure(path="", mode="auto", save_index=True, save_lines=True, save_ngrams=True,
              forbid_dirs=()):
    """启用或更新持久化缓存参数；path 为空则关闭并保持偏好。

    校验或打开新库失败时保留原有可用连接，避免无效配置把正在运行的缓存冲掉。
    """
    if mode not in UPDATE_MODES:
        mode = "auto"
    if not path:
        with _LOCK:
            old_con = _STATE["con"]
            _STATE.update(
                enabled=False,
                con=None,
                mode=mode,
                save_index=bool(save_index),
                save_lines=bool(save_lines),
                save_ngrams=bool(save_ngrams),
                last_error="",
            )
            _sync_gram_env()
            if old_con is not None:
                try:
                    old_con.close()
                except Exception:
                    pass
        return False
    target = normalize_cache_path(path, forbid_dirs=forbid_dirs)
    with _LOCK:
        _STATE["last_error"] = ""
        con = None
        try:
            if os.path.exists(target) and not is_owned_cache(target):
                _STATE["last_error"] = "foreign_db"
                return False
            if mode == "readonly":
                if not os.path.isfile(target):
                    _STATE["last_error"] = "readonly_missing"
                    return False
                con = sqlite3.connect(Path(target).resolve().as_uri() + "?mode=ro",
                                      uri=True, timeout=5.0, check_same_thread=False)
                # 校验库结构版本，不匹配则安全回退（只读模式绝不改盘）
                row = con.execute("SELECT v FROM meta WHERE k='schema_ver'").fetchone()
                if row is None or row[0] != SCHEMA_VER:
                    con.close()
                    con = None
                    _STATE["last_error"] = "open_fail"
                    return False
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                con = sqlite3.connect(target, timeout=5.0, check_same_thread=False)
                _init_schema(con)
            old_con = _STATE["con"]
            _STATE.update(
                enabled=True,
                path=target,
                con=con,
                mode=mode,
                save_index=bool(save_index),
                save_lines=bool(save_lines),
                save_ngrams=bool(save_ngrams),
                last_error="",
            )
            _FP_REPR_CACHE.clear()
            _SID_MAP_CACHE["rows"] = None
            _sync_gram_env()
            if old_con is not None and old_con is not con:
                try:
                    old_con.close()
                except Exception:
                    pass
            return True
        except Exception:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
            _STATE["last_error"] = "open_fail"
            return False


def delete_files(path=""):
    """关闭缓存并删除磁盘缓存文件（.sqlite / -wal / -shm），恢复零写盘状态。

    安全护栏：目标文件非空且无法确认为本程序缓存库时拒绝删除，避免误删其它数据库。
    """
    target = path or _STATE["path"] or default_cache_path()
    close()
    if os.path.exists(target) and not is_owned_cache(target):
        return 0
    removed = 0
    for suf in ("", "-wal", "-shm"):
        p = target + suf
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed += 1
        except OSError:
            pass
    return removed


def has_warm_data():
    """缓存库里是否已有持久化会话数据（决定冷启动是否跳过 light 直接深扫命中缓存）。"""
    if not _STATE["enabled"] or not _STATE["save_index"]:
        return False
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return False
        try:
            row = con.execute("SELECT 1 FROM local_sessions LIMIT 1").fetchone()
            if row is not None:
                return True
            row = con.execute("SELECT 1 FROM ext_bundle LIMIT 1").fetchone()
            if row is not None:
                return True
            row = con.execute("SELECT 1 FROM ext_codex_files LIMIT 1").fetchone()
            return row is not None
        except sqlite3.Error:
            return False


def status():
    with _LOCK:
        st = {
            "enabled": _STATE["enabled"],
            "mode": _STATE["mode"],
            "save_index": _STATE["save_index"],
            "save_lines": _STATE["save_lines"],
            "save_ngrams": _STATE["save_ngrams"],
            "path": _STATE["path"] or default_cache_path(),
        }
        if not _STATE["enabled"] or _STATE["con"] is None:
            p = st["path"]
            st["file_exists"] = os.path.isfile(p)
            st["size_kb"] = round(os.path.getsize(p) / 1024.0, 1) if st["file_exists"] else 0.0
            return st
        con = _STATE["con"]
        try:
            n_loc = con.execute("SELECT COUNT(*) FROM local_sessions").fetchone()[0]
            n_lp = con.execute("SELECT COUNT(*) FROM line_prefixes").fetchone()[0]
            n_ng = con.execute("SELECT COUNT(*) FROM sid_map").fetchone()[0]
            total_b = 0
            for suf in ("", "-wal", "-shm"):
                p = _STATE["path"] + suf
                if os.path.isfile(p):
                    total_b += os.path.getsize(p)
            st.update(schema=SCHEMA_VER, local_cached=n_loc, line_prefixes=n_lp,
                      ngram_sessions=n_ng, file_exists=True,
                      size_kb=round(total_b / 1024.0, 1))
            return st
        except (sqlite3.Error, OSError):
            return st


def _decompress_bounded(blob):
    decomp = zlib.decompressobj()
    raw = decomp.decompress(blob, _MAX_DECOMPRESS_BYTES + 1)
    if len(raw) > _MAX_DECOMPRESS_BYTES or decomp.unconsumed_tail:
        raise ValueError("cache payload exceeds size limit")
    raw += decomp.flush()
    if len(raw) > _MAX_DECOMPRESS_BYTES:
        raise ValueError("cache payload exceeds size limit")
    return raw


def _encode_val(obj, tail, off_box):
    t = type(obj)
    if obj is None or t is bool or t is int or t is float or t is str:
        return obj
    if t is dict:
        if _TYPE_TAG in obj:
            return {_TYPE_TAG: "d", "v": {k: _encode_val(v, tail, off_box) for k, v in obj.items()}}
        out = {}
        for k, v in obj.items():
            if type(k) is not str:
                raise TypeError("unsupported dict key type: %s" % type(k).__name__)
            out[k] = _encode_val(v, tail, off_box)
        return out
    if t is list:
        return [_encode_val(x, tail, off_box) for x in obj]
    if t is tuple:
        return {_TYPE_TAG: "t", "v": [_encode_val(x, tail, off_box) for x in obj]}
    if t is bytes or t is bytearray:
        raw = obj if t is bytes else bytes(obj)
        off = off_box[0]
        ln = len(raw)
        tail.append(raw)
        off_box[0] = off + ln
        return {_TYPE_TAG: "b", "o": off, "n": ln}
    if t is array:
        if obj.typecode not in _ALLOWED_ARRAY_CODES:
            raise TypeError("unsupported array typecode: %s" % obj.typecode)
        raw = obj.tobytes()
        off = off_box[0]
        ln = len(raw)
        tail.append(raw)
        off_box[0] = off + ln
        return {_TYPE_TAG: "a", "tc": obj.typecode, "o": off, "n": ln}
    tname = t.__name__
    if tname in ("BlockRows", "CallRows"):
        import gen_trace as _G
        if tname == "BlockRows" and isinstance(obj, _G.BlockRows):
            return {_TYPE_TAG: "br", "v": [
                list(obj.k), list(obj.l), list(obj.c), list(obj.p),
                _encode_val(obj.n, tail, off_box),
                _encode_val(obj.e, tail, off_box),
                _encode_val(obj.ts, tail, off_box),
            ]}
        if tname == "CallRows" and isinstance(obj, _G.CallRows):
            return {_TYPE_TAG: "cr", "v": [
                _encode_val(obj.seq, tail, off_box), _encode_val(obj.pin, tail, off_box),
                _encode_val(obj.hit, tail, off_box), _encode_val(obj.pout, tail, off_box),
                _encode_val(obj.ts, tail, off_box),
                list(obj.model), list(obj.tool),
                _encode_val(obj.credit, tail, off_box), _encode_val(obj.turn, tail, off_box),
                _encode_val(obj.cost, tail, off_box),
            ]}
    raise TypeError("unsupported cache value type: %s" % tname)


def _tail_slice(tail_mv, tail_len, obj):
    o = obj.get("o")
    n = obj.get("n")
    if type(o) is not int or type(n) is not int or o < 0 or n < 0 or o + n > tail_len:
        raise ValueError("invalid binary tail slice")
    return tail_mv[o:o + n]


def _decode_val(obj, tail_mv, tail_len):
    t = type(obj)
    if obj is None or t is bool or t is int or t is float or t is str:
        return obj
    if t is list:
        return [_decode_val(x, tail_mv, tail_len) for x in obj]
    if t is not dict:
        raise ValueError("unexpected json type: %s" % t.__name__)
    if _TYPE_TAG not in obj:
        return {k: _decode_val(v, tail_mv, tail_len) for k, v in obj.items()}
    tag = obj[_TYPE_TAG]
    if tag == "b":
        return bytes(_tail_slice(tail_mv, tail_len, obj))
    if tag == "a":
        tc = obj["tc"]
        if tc not in _ALLOWED_ARRAY_CODES:
            raise ValueError("invalid array payload")
        seg = _tail_slice(tail_mv, tail_len, obj)
        arr = array(tc)
        if len(seg) % arr.itemsize:
            raise ValueError("misaligned array payload")
        arr.frombytes(seg)
        return arr
    if tag == "d":
        inner = obj["v"]
        if type(inner) is not dict:
            raise ValueError("invalid escaped dict")
        return {k: _decode_val(v, tail_mv, tail_len) for k, v in inner.items()}
    if tag == "t":
        inner = obj["v"]
        if type(inner) is not list:
            raise ValueError("invalid tuple payload")
        return tuple(_decode_val(x, tail_mv, tail_len) for x in inner)
    if tag == "br":
        vals = obj["v"]
        if type(vals) is not list or len(vals) != 7:
            raise ValueError("invalid BlockRows payload")
        import gen_trace as _G
        intern = sys.intern
        k, l, c, p, n, e, ts = vals
        return _G.BlockRows(
            tuple(intern(x) for x in k),
            tuple(intern(x) for x in l),
            tuple(c),
            tuple(intern(x) if x else "" for x in p),
            _decode_val(n, tail_mv, tail_len),
            _decode_val(e, tail_mv, tail_len),
            _decode_val(ts, tail_mv, tail_len),
        )
    if tag == "cr":
        vals = obj["v"]
        if type(vals) is not list or len(vals) != 10:
            raise ValueError("invalid CallRows payload")
        import gen_trace as _G
        intern = sys.intern
        seq, pin, hit, pout, ts, model, tool, credit, turn, cost = vals
        return _G.CallRows(
            _decode_val(seq, tail_mv, tail_len), _decode_val(pin, tail_mv, tail_len),
            _decode_val(hit, tail_mv, tail_len), _decode_val(pout, tail_mv, tail_len),
            _decode_val(ts, tail_mv, tail_len),
            tuple(intern(x) if x else "" for x in model),
            tuple(intern(x) if x else "" for x in tool),
            _decode_val(credit, tail_mv, tail_len), _decode_val(turn, tail_mv, tail_len),
            _decode_val(cost, tail_mv, tail_len),
        )
    raise ValueError("unknown cache tag: %r" % (tag,))


def _pack(obj):
    tail = []
    off_box = [0]
    meta = json.dumps(_encode_val(obj, tail, off_box), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    parts = [_BIN_MAGIC, struct.pack("<I", len(meta)), meta]
    parts.extend(tail)
    return zlib.compress(b"".join(parts), level=1)


def _unpack(blob):
    raw = _decompress_bounded(blob)
    if len(raw) < 8 or raw[:4] != _BIN_MAGIC:
        raise ValueError("invalid cache payload header")
    jlen = struct.unpack("<I", raw[4:8])[0]
    if 8 + jlen > len(raw):
        raise ValueError("truncated cache payload metadata")
    meta = json.loads(raw[8:8 + jlen].decode("utf-8"))
    tail_mv = memoryview(raw)[8 + jlen:]
    return _decode_val(meta, tail_mv, len(tail_mv))


def _pack_line_prefix(starts, cum):
    sb = starts.tobytes()
    cb = cum.tobytes()
    return zlib.compress(struct.pack("<I", len(sb)) + sb + cb, level=1)


def _unpack_line_prefix(blob):
    raw = _decompress_bounded(blob)
    if len(raw) < 4:
        raise ValueError("truncated line prefix")
    slen = struct.unpack("<I", raw[:4])[0]
    if 4 + slen > len(raw):
        raise ValueError("invalid line prefix length")
    sb = raw[4:4 + slen]
    cb = raw[4 + slen:]
    starts, cum = array("q"), array("i")
    if len(sb) % starts.itemsize or len(cb) % cum.itemsize:
        raise ValueError("misaligned line prefix")
    starts.frombytes(sb)
    cum.frombytes(cb)
    return starts, cum


def _sig_hash(sig_obj):
    return hashlib.sha256(b"source-revision-v1:" + repr(sig_obj).encode("utf-8")).hexdigest()


def cached_local_sigs():
    """返回缓存库中已落盘的本地会话签名 {path: (mtime_ns, size)}。"""
    if not _STATE["enabled"] or not _STATE["save_index"]:
        return {}
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return {}
        try:
            return {p: (mt, sz) for p, mt, sz in
                    con.execute("SELECT path, mtime_ns, size FROM local_sessions")}
        except sqlite3.Error:
            return {}


def synced_ngram_fps():
    """返回倒排表中已同步的会话指纹 {sid: (fp_str, scope)}。"""
    if not _STATE["enabled"] or not _STATE["save_ngrams"]:
        return {}
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return {}
        try:
            return {sid: (fp, sc) for sid, fp, sc in
                    con.execute("SELECT sid, fp, scope FROM sid_map")}
        except sqlite3.Error:
            return {}


def load_local_many(wanted, workspaces=None):
    """批量加载命中 (mtime_ns, size) 的本地会话摘要，返回 {path: summary}。"""
    if not _STATE["enabled"] or not _STATE["save_index"] or not wanted:
        return {}
    out = {}
    redacted = []
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return {}
        try:
            keys = list(wanted.keys())
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                qmarks = ",".join("?" * len(chunk))
                rows = con.execute(
                    "SELECT path, mtime_ns, size, payload FROM local_sessions "
                    "WHERE path IN (" + qmarks + ")", chunk)
                for p, mt, sz, blob in rows:
                    sig = wanted.get(p)
                    if sig is not None and sig[0] == mt and sig[1] == sz:
                        try:
                            summ = _unpack(blob)
                        except Exception:
                            continue
                        if not isinstance(summ, dict):
                            continue
                        if workspaces is not None:
                            # 旧版摘要可能缺失 ws，且 workbuddy.db 的 cwd 可独立于 JSONL 变化。
                            summ["ws"] = workspaces[p]
                        private = is_private(summ)
                        if summ.get("_priv_stub") and not private:
                            # 已解除隐私：丢弃磁盘脱敏存根，交由调用方重扫恢复完整元数据
                            continue
                        if private and not summ.get("_priv_stub"):
                            summ = scrub_summary(summ)
                            redacted.append((p, sig, summ))
                        out[p] = summ
            if redacted:
                # 仅自动更新模式修复旧缓存，lazy / readonly 沿用原写入策略。
                save_local_many(redacted)
        except sqlite3.Error:
            return {}
    return out


def save_local_many(items, alive_paths=None, explicit=False):
    """批量写入新扫出的本地会话摘要，并清理已删除文件。"""
    if not _STATE["save_index"] or not can_write(explicit=explicit):
        return
    if not items and alive_paths is None:
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            if items:
                rows = []
                priv_paths = []
                for p, sig, summary in items:
                    if is_private(summary) or summary.get("_priv_stub"):
                        clean = scrub_summary(summary)
                        priv_paths.append((p,))
                    else:
                        clean = {k: v for k, v in summary.items() if k != "_grams"}
                    rows.append((p, int(sig[0]), int(sig[1]), _pack(clean)))
                con.executemany(
                    "INSERT OR REPLACE INTO local_sessions (path, mtime_ns, size, payload) "
                    "VALUES (?, ?, ?, ?)", rows)
                if priv_paths:
                    con.executemany("DELETE FROM line_prefixes WHERE path=?", priv_paths)
            if alive_paths is not None:
                existing = [r[0] for r in con.execute("SELECT path FROM local_sessions")]
                dead = [(p,) for p in existing if p not in alive_paths]
                if dead:
                    con.executemany("DELETE FROM local_sessions WHERE path=?", dead)
                    con.executemany("DELETE FROM line_prefixes WHERE path=?", dead)
            con.commit()
        except (sqlite3.Error, ValueError, TypeError):
            try:
                con.rollback()
            except Exception:
                pass


def _codex_row_private(raw_sid, cwd):
    sid = raw_sid if str(raw_sid).startswith("codex-") else ("codex-" + str(raw_sid))
    return is_private({"id": sid, "ws": cwd or "", "src": "codex"})


def load_codex_files_many(wanted):
    """按路径批量加载命中 (mtime_ns, size) 的 Codex 轻量解析结果，返回 {path: r_slim}。"""
    if not _STATE["enabled"] or not _STATE["save_index"] or not wanted:
        return {}
    out = {}
    priv_paths = []
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return {}
        try:
            keys = list(wanted.keys())
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                qmarks = ",".join("?" * len(chunk))
                rows = con.execute(
                    "SELECT path, mtime_ns, size, payload FROM ext_codex_files "
                    "WHERE path IN (" + qmarks + ")", chunk)
                for p, mt, sz, blob in rows:
                    sig = wanted.get(p)
                    if sig is None or sig[0] != mt or sig[1] != sz:
                        continue
                    try:
                        r = _unpack(blob)
                    except Exception:
                        continue
                    if not isinstance(r, dict) or "sid" not in r or "calls" not in r:
                        continue
                    if _codex_row_private(r.get("sid") or "", r.get("cwd") or ""):
                        priv_paths.append((p,))
                        continue
                    out[p] = r
            if priv_paths and can_write(explicit=False):
                con.executemany("DELETE FROM ext_codex_files WHERE path=?", priv_paths)
                con.commit()
        except sqlite3.Error:
            return {}
    return out


def save_codex_files_many(items, alive_paths=None, explicit=False):
    """批量写入变更的 Codex rollout 轻量解析结果，并按需清理已删除路径。"""
    if not _STATE["save_index"] or not can_write(explicit=explicit):
        return
    if not items and alive_paths is None:
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            if items:
                upserts = []
                priv_paths = []
                for p, sig, r in items:
                    raw_sid = r.get("sid") or ""
                    if _codex_row_private(raw_sid, r.get("cwd") or ""):
                        priv_paths.append((p,))
                        continue
                    upserts.append((p, raw_sid, int(sig[0]), int(sig[1]), _pack(r)))
                if upserts:
                    con.executemany(
                        "INSERT OR REPLACE INTO ext_codex_files (path, sid, mtime_ns, size, payload) "
                        "VALUES (?, ?, ?, ?, ?)", upserts)
                if priv_paths:
                    con.executemany("DELETE FROM ext_codex_files WHERE path=?", priv_paths)
            if alive_paths is not None:
                existing = [row[0] for row in con.execute("SELECT path FROM ext_codex_files")]
                dead = [(p,) for p in existing if p not in alive_paths]
                if dead:
                    con.executemany("DELETE FROM ext_codex_files WHERE path=?", dead)
            con.commit()
        except (sqlite3.Error, ValueError, TypeError):
            try:
                con.rollback()
            except Exception:
                pass


def load_codex_digests_many(wanted, no_rows=False):
    """按 sid 批量加载命中 (win_file, mtime_ns, size, no_rows) 的 Codex 摘要与列式行。"""
    if not _STATE["enabled"] or not _STATE["save_index"] or not wanted:
        return {}
    nr = 1 if no_rows else 0
    out = {}
    priv_sids = []
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return {}
        try:
            sids = list(wanted.keys())
            for i in range(0, len(sids), 500):
                chunk = sids[i:i + 500]
                qmarks = ",".join("?" * len(chunk))
                rows = con.execute(
                    "SELECT sid, win_file, mtime_ns, size, no_rows, payload "
                    "FROM ext_codex_digests WHERE sid IN (" + qmarks + ")", chunk)
                for sid, wf, mt, sz, row_nr, blob in rows:
                    spec = wanted.get(sid)
                    if spec is None or row_nr != nr:
                        continue
                    exp_wf, exp_sig, s_obj = spec
                    if wf != exp_wf or (mt, sz) != exp_sig:
                        continue
                    if is_private(s_obj):
                        priv_sids.append((sid,))
                        continue
                    try:
                        val = _unpack(blob)
                    except Exception:
                        continue
                    if not isinstance(val, tuple) or len(val) != 3:
                        continue
                    out[sid] = val
            if priv_sids and can_write(explicit=False):
                con.executemany("DELETE FROM ext_codex_digests WHERE sid=?", priv_sids)
                con.commit()
        except sqlite3.Error:
            return {}
    return out


def save_codex_digests_many(items, alive_sids=None, no_rows=False, explicit=False):
    """批量写入变更的 Codex 会话摘要/列式行/Bloom，并按需清理已消失会话。"""
    if not _STATE["save_index"] or not can_write(explicit=explicit):
        return
    if not items and alive_sids is None:
        return
    nr = 1 if no_rows else 0
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            if items:
                upserts = []
                priv_sids = []
                for sid, wf, sig, s_obj, d, rows, blm in items:
                    if is_private(s_obj) or s_obj.get("_priv_stub"):
                        priv_sids.append((sid,))
                        continue
                    upserts.append((sid, wf, int(sig[0]), int(sig[1]), nr, _pack((d, rows, blm))))
                if upserts:
                    con.executemany(
                        "INSERT OR REPLACE INTO ext_codex_digests "
                        "(sid, win_file, mtime_ns, size, no_rows, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?)", upserts)
                if priv_sids:
                    con.executemany("DELETE FROM ext_codex_digests WHERE sid=?", priv_sids)
            if alive_sids is not None:
                existing = [row[0] for row in con.execute("SELECT sid FROM ext_codex_digests")]
                dead = [(sid,) for sid in existing if sid not in alive_sids]
                if dead:
                    con.executemany("DELETE FROM ext_codex_digests WHERE sid=?", dead)
            con.commit()
        except (sqlite3.Error, ValueError, TypeError):
            try:
                con.rollback()
            except Exception:
                pass


def drop_codex_sids(sids):
    """删除指定 Codex 会话的持久化文件摘要与会话摘要（隐私屏蔽或移除时调用）。"""
    if not _STATE["enabled"] or _STATE["mode"] == "readonly" or not sids:
        return
    raw_sids = [s[6:] if s.startswith("codex-") else s for s in sids]
    pref_sids = [s if s.startswith("codex-") else ("codex-" + s) for s in sids]
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            con.executemany("DELETE FROM ext_codex_files WHERE sid=?", [(s,) for s in raw_sids])
            con.executemany("DELETE FROM ext_codex_digests WHERE sid=?", [(s,) for s in pref_sids])
            con.commit()
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def load_ext_bundle(ext_sig, no_rows):
    if not _STATE["enabled"] or not _STATE["save_index"] or ext_sig is None:
        return None
    sh = _sig_hash(ext_sig)
    nr = 1 if no_rows else 0
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return None
        try:
            row = con.execute(
                "SELECT sig, no_rows, payload FROM ext_bundle WHERE key='ext'").fetchone()
            if row is not None and row[0] == sh and row[1] == nr:
                data = _unpack(row[2])
                if not isinstance(data, list):
                    return None
                if any(isinstance(s, dict) and s.get("_priv_stub") and not is_private(s) for s in data):
                    # 至少一个外部隐私存根已解除隐私：退回重扫恢复完整元数据
                    return None
                changed = False
                for i, s in enumerate(data):
                    if isinstance(s, dict) and not s.get("_priv_stub") and is_private(s):
                        data[i] = scrub_summary(s)
                        changed = True
                if changed:
                    save_ext_bundle(ext_sig, no_rows, data)
                return data
        except Exception:
            return None
    return None


def save_ext_bundle(ext_sig, no_rows, ext_list, explicit=False):
    if (not _STATE["save_index"] or not can_write(explicit=explicit)
            or ext_sig is None or ext_list is None):
        return
    sh = _sig_hash(ext_sig)
    nr = 1 if no_rows else 0
    clean = [scrub_summary(s) if (is_private(s) or s.get("_priv_stub"))
             else {k: v for k, v in s.items() if k != "_grams"}
             for s in ext_list]
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            con.execute(
                "INSERT OR REPLACE INTO ext_bundle (key, sig, no_rows, payload) "
                "VALUES ('ext', ?, ?, ?)", (sh, nr, _pack(clean)))
            con.commit()
        except (sqlite3.Error, ValueError, TypeError):
            try:
                con.rollback()
            except Exception:
                pass


def get_line_prefix(path, mtime_ns, size):
    if not _STATE["enabled"] or not _STATE["save_lines"]:
        return None
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return None
        try:
            row = con.execute(
                "SELECT mtime_ns, size, payload FROM line_prefixes WHERE path=?",
                (path,)).fetchone()
            if row is None or row[0] != mtime_ns or row[1] != size:
                return None
            return _unpack_line_prefix(row[2])
        except Exception:
            return None


def put_line_prefix(path, mtime_ns, size, starts, cum, explicit=False):
    if not _STATE["save_lines"] or not can_write(explicit=explicit):
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            blob = _pack_line_prefix(starts, cum)
            con.execute(
                "INSERT OR REPLACE INTO line_prefixes (path, mtime_ns, size, payload) "
                "VALUES (?, ?, ?, ?)", (path, int(mtime_ns), int(size), blob))
            con.commit()
        except (sqlite3.Error, ValueError, TypeError):
            try:
                con.rollback()
            except Exception:
                pass


def _fp_str(fp):
    return repr(fp)


_FP_REPR_CACHE = {}   # sid -> (want_fp_tuple, repr_str)，规避 Codex 多分片 _rev 反复 repr()
_FP_REPR_MAX = 8192
_SID_MAP_CACHE = {"rows": None}  # 缓存 sid_map 全表，写入或切换库时置 None


def _unpack_u32(blob):
    arr = array("I")
    if blob:
        arr.frombytes(blob)
    return arr


def _append_i32(mapping, gram, sid_id):
    arr = mapping.get(gram)
    if arr is None:
        arr = array("I")
        mapping[gram] = arr
    arr.append(sid_id)


def _ids_to_mask(ids):
    m = 0
    for sid_id in ids:
        m |= 1 << sid_id
    return m


def _mask_to_bytes(mask):
    return mask.to_bytes((mask.bit_length() + 7) // 8, "little")


def _encode_posting_ids(ids):
    u_ids = sorted(set(ids))
    if not u_ids:
        return b""
    bmap_len = (u_ids[-1] // 8) + 1
    if len(u_ids) * 4 < bmap_len:
        arr = array("I", u_ids)
        if sys.byteorder != "little":
            arr.byteswap()
        return b"\x01" + arr.tobytes()
    return b"\x00" + _mask_to_bytes(_ids_to_mask(u_ids))


def _encode_posting_mask(mask):
    if not mask:
        return b""
    bmap_len = (mask.bit_length() + 7) // 8
    sparse_cap = (bmap_len - 1) // 4
    if sparse_cap >= 1:
        ids = []
        m = mask
        while m and len(ids) <= sparse_cap:
            lsb = m & -m
            ids.append(lsb.bit_length() - 1)
            m ^= lsb
        if not m:
            arr = array("I", ids)
            if sys.byteorder != "little":
                arr.byteswap()
            return b"\x01" + arr.tobytes()
    return b"\x00" + mask.to_bytes(bmap_len, "little")


def _decode_posting_mask(blob):
    if not blob:
        return 0
    tag = blob[0]
    body = blob[1:]
    if tag == 1:
        if not body or (len(body) & 3):
            return 0
        arr = array("I")
        arr.frombytes(body)
        if sys.byteorder != "little":
            arr.byteswap()
        return _ids_to_mask(arr)
    if tag == 0:
        return int.from_bytes(body, "little") if body else 0
    return 0


def _apply_posting_deltas(cur, to_add, to_remove):
    """按 gram 批量更新自适应稀疏/位图 posting-BLOB，流式刷盘压低大库建库峰值 RSS。"""
    touched = set(to_add) | set(to_remove)
    if not touched:
        return
    # 若表为空且无删除，跳过 SELECT 直接批量写入（首次全库同步快路径）
    existing = {}
    has_rows = cur.execute("SELECT 1 FROM gram_postings LIMIT 1").fetchone() is not None
    if has_rows:
        t_list = list(touched)
        for i in range(0, len(t_list), 500):
            chunk = t_list[i:i + 500]
            qmarks = ",".join("?" * len(chunk))
            for g, blob in cur.execute(
                    "SELECT gram, sids FROM gram_postings WHERE gram IN (" + qmarks + ")",
                    chunk):
                existing[g] = blob
    upserts = []
    deletes = []
    flush_at = 4096
    while touched:
        g = touched.pop()
        old_blob = existing.pop(g, None)
        adds = to_add.pop(g, None)
        rems = to_remove.pop(g, None)
        if old_blob is None and not rems and adds:
            enc = _encode_posting_ids(adds)
            if enc:
                upserts.append((g, enc))
        else:
            mask = _decode_posting_mask(old_blob) if old_blob else 0
            if rems:
                mask &= ~_ids_to_mask(rems)
            if adds:
                mask |= _ids_to_mask(adds)
            if mask:
                upserts.append((g, _encode_posting_mask(mask)))
            elif old_blob is not None:
                deletes.append((g,))
        if len(upserts) >= flush_at:
            cur.executemany(
                "INSERT OR REPLACE INTO gram_postings (gram, sids) VALUES (?, ?)", upserts)
            upserts.clear()
        if len(deletes) >= flush_at:
            cur.executemany("DELETE FROM gram_postings WHERE gram=?", deletes)
            deletes.clear()
    if upserts:
        cur.executemany(
            "INSERT OR REPLACE INTO gram_postings (gram, sids) VALUES (?, ?)", upserts)
    if deletes:
        cur.executemany("DELETE FROM gram_postings WHERE gram=?", deletes)


def update_ngrams(entries, explicit=False):
    """批量写入 [(sid, fp, scope, grams_u32_bytes)] 到倒排 posting-BLOB 表（增量覆盖，不存原文）。"""
    if not _STATE["save_ngrams"] or not can_write(explicit=explicit) or not entries:
        return
    # 同一批内按 sid 去重，保留最后一条，避免重复解压/更新
    dedup = {}
    for sid, fp, scope, grams in entries:
        dedup[sid] = (fp, scope, grams)
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            cur = con.cursor()
            sids = list(dedup.keys())
            sid_info = {}
            for i in range(0, len(sids), 500):
                chunk = sids[i:i + 500]
                qmarks = ",".join("?" * len(chunk))
                for sid_id, sid, fp, sc in cur.execute(
                        "SELECT sid_id, sid, fp, scope FROM sid_map "
                        "WHERE sid IN (" + qmarks + ")", chunk):
                    sid_info[sid] = (sid_id, fp, sc)

            changed_existing = []
            changed_new = []
            for sid, (fp, scope, grams) in dedup.items():
                fps = _fp_str(fp)
                row = sid_info.get(sid)
                if row is not None and row[1] == fps and row[2] == scope:
                    continue
                if row is not None:
                    changed_existing.append((row[0], sid, fps, scope, grams))
                else:
                    changed_new.append((sid, fps, scope, grams))

            if not changed_existing and not changed_new:
                return

            old_grams = {}
            if changed_existing:
                eids = [r[0] for r in changed_existing]
                for i in range(0, len(eids), 500):
                    chunk = eids[i:i + 500]
                    qmarks = ",".join("?" * len(chunk))
                    for sid_id, blob in cur.execute(
                            "SELECT sid_id, grams FROM sid_grams "
                            "WHERE sid_id IN (" + qmarks + ")", chunk):
                        old_grams[sid_id] = blob

            to_add = {}
            to_remove = {}
            map_updates = []
            map_inserts = []
            gram_upserts = []

            for sid_id, sid, fps, scope, grams in changed_existing:
                if isinstance(grams, (bytes, bytearray, memoryview)):
                    gbytes = bytes(grams)
                    new_arr = _unpack_u32(gbytes)
                else:
                    new_arr = array("I", sorted(set(grams or ())))
                    gbytes = new_arr.tobytes()
                zbytes = zlib.compress(gbytes, level=1) if gbytes else b""
                old_blob = old_grams.pop(sid_id, None)
                old_set = (set(_unpack_u32(zlib.decompress(old_blob)))
                           if old_blob else set())
                new_set = set(new_arr)
                for g in old_set - new_set:
                    s = to_remove.get(g)
                    if s is None:
                        to_remove[g] = {sid_id}
                    else:
                        s.add(sid_id)
                for g in new_set - old_set:
                    _append_i32(to_add, g, sid_id)
                map_updates.append((fps, scope, sid_id))
                gram_upserts.append((sid_id, zbytes))
                if len(gram_upserts) >= 128:
                    cur.executemany(
                        "INSERT OR REPLACE INTO sid_grams (sid_id, grams) VALUES (?, ?)",
                        gram_upserts)
                    gram_upserts.clear()

            if changed_new:
                max_row = cur.execute("SELECT COALESCE(MAX(sid_id), 0) FROM sid_map").fetchone()
                next_id = (max_row[0] if max_row else 0) + 1
                for sid, fps, scope, grams in changed_new:
                    sid_id = next_id
                    next_id += 1
                    if isinstance(grams, (bytes, bytearray, memoryview)):
                        gbytes = bytes(grams)
                        new_arr = _unpack_u32(gbytes)
                    else:
                        new_arr = array("I", sorted(set(grams or ())))
                        gbytes = new_arr.tobytes()
                    zbytes = zlib.compress(gbytes, level=1) if gbytes else b""
                    map_inserts.append((sid_id, sid, fps, scope))
                    gram_upserts.append((sid_id, zbytes))
                    for g in new_arr:
                        _append_i32(to_add, g, sid_id)
                    if len(gram_upserts) >= 128:
                        cur.executemany(
                            "INSERT OR REPLACE INTO sid_grams (sid_id, grams) VALUES (?, ?)",
                            gram_upserts)
                        gram_upserts.clear()

            if map_updates:
                cur.executemany(
                    "UPDATE sid_map SET fp=?, scope=? WHERE sid_id=?", map_updates)
            if map_inserts:
                cur.executemany(
                    "INSERT INTO sid_map (sid_id, sid, fp, scope) VALUES (?, ?, ?, ?)",
                    map_inserts)
            if gram_upserts:
                cur.executemany(
                    "INSERT OR REPLACE INTO sid_grams (sid_id, grams) VALUES (?, ?)",
                    gram_upserts)
            _apply_posting_deltas(cur, to_add, to_remove)
            con.commit()
            _SID_MAP_CACHE["rows"] = None
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def drop_line_prefixes(paths):
    """删除指定本地文件的行前缀缓存（隐私屏蔽时调用；readonly 模式不写盘）。"""
    if not _STATE["enabled"] or _STATE["mode"] == "readonly" or not paths:
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            con.executemany("DELETE FROM line_prefixes WHERE path=?", [(p,) for p in paths])
            con.commit()
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def drop_sids(sids):
    """删除指定会话的倒排记录（隐私屏蔽或会话移除时调用；readonly 模式不写盘）。"""
    if not _STATE["enabled"] or _STATE["mode"] == "readonly" or not sids:
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            cur = con.cursor()
            to_remove = {}
            drop_ids = []
            for sid in sids:
                row = cur.execute("SELECT sid_id FROM sid_map WHERE sid=?", (sid,)).fetchone()
                if row is None:
                    continue
                sid_id = row[0]
                drop_ids.append(sid_id)
                grow = cur.execute(
                    "SELECT grams FROM sid_grams WHERE sid_id=?", (sid_id,)).fetchone()
                if grow is not None and grow[0]:
                    for g in _unpack_u32(zlib.decompress(grow[0])):
                        s = to_remove.get(g)
                        if s is None:
                            to_remove[g] = {sid_id}
                        else:
                            s.add(sid_id)
            if to_remove:
                _apply_posting_deltas(cur, {}, to_remove)
            if drop_ids:
                cur.executemany("DELETE FROM sid_grams WHERE sid_id=?", [(i,) for i in drop_ids])
                cur.executemany("DELETE FROM sid_map WHERE sid_id=?", [(i,) for i in drop_ids])
            con.commit()
            _SID_MAP_CACHE["rows"] = None
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def candidate_sids(term, fp_map, require_all_scope=False):
    """用倒排 posting-BLOB 表筛选可能命中 term 的会话集合。

    返回 (matched_sids, synced_sids) 或 None（无法筛选时）。
    调用方语义：只跳过 `sid in synced_sids and sid not in matched_sids` 的会话；
    尚未同步或指纹变动的会话一律保留，确保零假阴性。
    """
    if not _STATE["enabled"] or not _STATE["save_ngrams"]:
        return None
    grams = query_grams_u32(term)
    if not grams:
        return None
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return None
        try:
            sm_rows = _SID_MAP_CACHE["rows"]
            if sm_rows is None:
                sm_rows = con.execute(
                    "SELECT sid_id, sid, fp, scope FROM sid_map").fetchall()
                _SID_MAP_CACHE["rows"] = sm_rows
            synced = {}
            synced_mask = 0
            for sid_id, sid, fp, sc in sm_rows:
                want_fp = fp_map.get(sid)
                if want_fp is None:
                    continue
                if require_all_scope and sc != "all":
                    continue
                if type(want_fp) is tuple:
                    cached_fp = _FP_REPR_CACHE.get(sid)
                    if cached_fp is not None and cached_fp[0] == want_fp:
                        want_fps = cached_fp[1]
                    else:
                        want_fps = _fp_str(want_fp)
                        if len(_FP_REPR_CACHE) >= _FP_REPR_MAX:
                            _FP_REPR_CACHE.clear()
                        _FP_REPR_CACHE[sid] = (want_fp, want_fps)
                else:
                    want_fps = _fp_str(want_fp)
                if want_fps == fp:
                    synced[sid_id] = sid
                    synced_mask |= 1 << sid_id
            if not synced:
                return None
            u_grams = list(dict.fromkeys(grams))
            blobs = []
            for i in range(0, len(u_grams), 500):
                chunk = u_grams[i:i + 500]
                qmarks = ",".join("?" * len(chunk))
                rows = con.execute(
                    "SELECT gram, sids FROM gram_postings "
                    "WHERE gram IN (" + qmarks + ")", chunk).fetchall()
                blobs.extend(rows)
            if len(blobs) < len(u_grams):
                return set(), set(synced.values())
            for _, blob in blobs:
                if not blob:
                    return set(), set(synced.values())
            blobs.sort(key=lambda r: len(r[1]))
            mask = synced_mask
            for _, blob in blobs:
                mask &= _decode_posting_mask(blob)
                if not mask:
                    return set(), set(synced.values())
            matched = set()
            while mask:
                lsb = mask & -mask
                matched.add(synced[lsb.bit_length() - 1])
                mask ^= lsb
            return matched, set(synced.values())
        except sqlite3.Error:
            return None
