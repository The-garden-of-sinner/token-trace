# -*- coding: utf-8 -*-
"""可选的本机 SQLite 持久化索引缓存 + 精确 n-gram 倒排表（默认关闭）。

仅在显式启用 `--cache-db` 或设置 `TRACE_INDEX_CACHE=1`（或指定路径）时生效：
- 默认写入系统缓存目录（Linux/macOS: `$XDG_CACHE_HOME/token-trace/index.sqlite`
  或 `~/.cache/token-trace/index.sqlite`；Windows: `%LOCALAPPDATA%\\token-trace\\index.sqlite`），
  绝不写项目目录，绝不修改任何会话源文件，删除缓存文件零损失；
- 缓存内容：
  1. `local_sessions`: 按 `(path, mtime_ns, size)` 持久化本地 WorkBuddy 会话的
     `summary + digest + BlockRows + CallRows + uses + bloom`，冷重启跳过未变文件；
  2. `ext_bundle`: 按外部源签名 `ext_sig` 持久化外部源摘要/明细包；
  3. `line_prefixes`: 按 `(path, mtime_ns, size)` 持久化行前缀，重启后 `/search`
     与 `/find` 立即命中 `LINE_CACHE`；
  4. `gram_postings` (`WITHOUT ROWID` 倒排表): 存 ASCII 3-gram + CJK 2-gram 到
     `sid_id` 的映射（兼容 SQLite 3.31+，且**不落盘任何原文文本**），为 `/search`
     与 `/find` 提供毫秒级精确候选会话集合（零假阴性）。
"""

from array import array
import hashlib
import os
import pickle
import sqlite3
import threading
import zlib

from core.bloom import query_grams

SCHEMA_VER = "1"
_LOCK = threading.RLock()
_STATE = {"enabled": False, "path": "", "con": None}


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


def enabled():
    return _STATE["enabled"]


def cache_path():
    return _STATE["path"]


def close():
    with _LOCK:
        con = _STATE["con"]
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
        _STATE.update(enabled=False, path="", con=None)


def _init_schema(con):
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    row = con.execute("SELECT v FROM meta WHERE k='schema_ver'").fetchone()
    if row is not None and row[0] != SCHEMA_VER:
        for tbl in ("local_sessions", "ext_bundle", "line_prefixes",
                    "gram_postings", "sid_map"):
            con.execute("DROP TABLE IF EXISTS " + tbl)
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
        "CREATE TABLE IF NOT EXISTS line_prefixes ("
        "path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, "
        "size INTEGER NOT NULL, payload BLOB NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS sid_map ("
        "sid_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "sid TEXT UNIQUE NOT NULL, fp TEXT NOT NULL, scope TEXT NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS gram_postings ("
        "gram BLOB NOT NULL, sid_id INTEGER NOT NULL, "
        "PRIMARY KEY (gram, sid_id)) WITHOUT ROWID")
    con.commit()


def configure(path=""):
    """启用或关闭持久化缓存；打开失败时安全降级为关闭，绝不阻断服务启动。"""
    close()
    if not path:
        return False
    if path == "auto":
        path = default_cache_path()
    path = os.path.abspath(os.path.expanduser(path))
    with _LOCK:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            con = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
            try:
                _init_schema(con)
            except sqlite3.DatabaseError:
                con.close()
                for suf in ("", "-wal", "-shm"):
                    try:
                        os.remove(path + suf)
                    except OSError:
                        pass
                con = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
                _init_schema(con)
            _STATE.update(enabled=True, path=path, con=con)
            return True
        except Exception:
            _STATE.update(enabled=False, path="", con=None)
            return False


def has_warm_data():
    """缓存库里是否已有持久化会话数据（决定冷启动是否跳过 light 直接深扫命中缓存）。"""
    if not _STATE["enabled"]:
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
            return row is not None
        except sqlite3.Error:
            return False


def status():
    if not _STATE["enabled"]:
        return {"enabled": False}
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return {"enabled": False}
        try:
            n_loc = con.execute("SELECT COUNT(*) FROM local_sessions").fetchone()[0]
            n_lp = con.execute("SELECT COUNT(*) FROM line_prefixes").fetchone()[0]
            n_ng = con.execute("SELECT COUNT(*) FROM sid_map").fetchone()[0]
            size_kb = round(os.path.getsize(_STATE["path"]) / 1024.0, 1) if os.path.isfile(_STATE["path"]) else 0.0
            return {"enabled": True, "path": _STATE["path"], "schema": SCHEMA_VER,
                    "local_cached": n_loc, "line_prefixes": n_lp,
                    "ngram_sessions": n_ng, "size_kb": size_kb}
        except (sqlite3.Error, OSError):
            return {"enabled": True, "path": _STATE["path"]}


def _pack(obj):
    return zlib.compress(pickle.dumps(obj, protocol=4), level=1)


def _unpack(blob):
    return pickle.loads(zlib.decompress(blob))


def _sig_hash(sig_obj):
    return hashlib.sha256(repr(sig_obj).encode("utf-8")).hexdigest()


def load_local_many(wanted):
    """批量加载命中 (mtime_ns, size) 的本地会话摘要，返回 {path: summary}。"""
    if not _STATE["enabled"] or not wanted:
        return {}
    out = {}
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return {}
        try:
            # 一次查全表元数据比对，避免大 IN 列表超 SQLite 变量上限
            rows = con.execute("SELECT path, mtime_ns, size, payload FROM local_sessions")
            for p, mt, sz, blob in rows:
                sig = wanted.get(p)
                if sig is not None and sig[0] == mt and sig[1] == sz:
                    try:
                        out[p] = _unpack(blob)
                    except Exception:
                        continue
        except sqlite3.Error:
            return {}
    return out


def save_local_many(items, alive_paths=None):
    """批量写入新扫出的本地会话摘要，并清理已删除文件。"""
    if not _STATE["enabled"]:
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
                for p, sig, summary in items:
                    # 不把临时 _grams 集合序列化进会话摘要
                    clean = {k: v for k, v in summary.items() if k != "_grams"}
                    rows.append((p, int(sig[0]), int(sig[1]), _pack(clean)))
                con.executemany(
                    "INSERT OR REPLACE INTO local_sessions (path, mtime_ns, size, payload) "
                    "VALUES (?, ?, ?, ?)", rows)
            if alive_paths is not None:
                existing = [r[0] for r in con.execute("SELECT path FROM local_sessions")]
                dead = [(p,) for p in existing if p not in alive_paths]
                if dead:
                    con.executemany("DELETE FROM local_sessions WHERE path=?", dead)
                    con.executemany("DELETE FROM line_prefixes WHERE path=?", dead)
            con.commit()
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def load_ext_bundle(ext_sig, no_rows):
    if not _STATE["enabled"] or ext_sig is None:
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
                return _unpack(row[2])
        except Exception:
            return None
    return None


def save_ext_bundle(ext_sig, no_rows, ext_list):
    if not _STATE["enabled"] or ext_sig is None or ext_list is None:
        return
    sh = _sig_hash(ext_sig)
    nr = 1 if no_rows else 0
    clean = [{k: v for k, v in s.items() if k != "_grams"} for s in ext_list]
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            con.execute(
                "INSERT OR REPLACE INTO ext_bundle (key, sig, no_rows, payload) "
                "VALUES ('ext', ?, ?, ?)", (sh, nr, _pack(clean)))
            con.commit()
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def get_line_prefix(path, mtime_ns, size):
    if not _STATE["enabled"]:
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
            sb, cb = _unpack(row[2])
            starts, cum = array("q"), array("i")
            starts.frombytes(sb)
            cum.frombytes(cb)
            return starts, cum
        except Exception:
            return None


def put_line_prefix(path, mtime_ns, size, starts, cum):
    if not _STATE["enabled"]:
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            blob = _pack((starts.tobytes(), cum.tobytes()))
            con.execute(
                "INSERT OR REPLACE INTO line_prefixes (path, mtime_ns, size, payload) "
                "VALUES (?, ?, ?, ?)", (path, int(mtime_ns), int(size), blob))
            con.commit()
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def _fp_str(fp):
    return repr(fp)


def update_ngrams(entries):
    """批量写入 [(sid, fp, scope, grams)] 到倒排表（增量覆盖变化会话，不存原文）。"""
    if not _STATE["enabled"] or not entries:
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            cur = con.cursor()
            for sid, fp, scope, grams in entries:
                fps = _fp_str(fp)
                row = cur.execute(
                    "SELECT sid_id, fp, scope FROM sid_map WHERE sid=?", (sid,)).fetchone()
                if row is not None and row[1] == fps and row[2] == scope:
                    continue
                if row is not None:
                    sid_id = row[0]
                    cur.execute("DELETE FROM gram_postings WHERE sid_id=?", (sid_id,))
                    cur.execute("UPDATE sid_map SET fp=?, scope=? WHERE sid_id=?",
                                (fps, scope, sid_id))
                else:
                    cur.execute("INSERT INTO sid_map (sid, fp, scope) VALUES (?, ?, ?)",
                                (sid, fps, scope))
                    sid_id = cur.lastrowid
                if grams:
                    cur.executemany(
                        "INSERT OR IGNORE INTO gram_postings (gram, sid_id) VALUES (?, ?)",
                        ((g, sid_id) for g in grams))
            con.commit()
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def drop_sids(sids):
    """删除指定会话的倒排记录（隐私屏蔽或会话移除时调用）。"""
    if not _STATE["enabled"] or not sids:
        return
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return
        try:
            cur = con.cursor()
            for sid in sids:
                row = cur.execute("SELECT sid_id FROM sid_map WHERE sid=?", (sid,)).fetchone()
                if row is not None:
                    cur.execute("DELETE FROM gram_postings WHERE sid_id=?", (row[0],))
                    cur.execute("DELETE FROM sid_map WHERE sid_id=?", (row[0],))
            con.commit()
        except sqlite3.Error:
            try:
                con.rollback()
            except Exception:
                pass


def candidate_sids(term, fp_map, require_all_scope=False):
    """用倒排表筛选可能命中 term 的会话集合。

    返回 (matched_sids, synced_sids) 或 None（无法筛选时）。
    调用方语义：只跳过 `sid in synced_sids and sid not in matched_sids` 的会话；
    尚未同步或指纹变动的会话一律保留，确保零假阴性。
    """
    if not _STATE["enabled"]:
        return None
    grams = query_grams(term)
    if not grams:
        return None
    with _LOCK:
        con = _STATE["con"]
        if con is None:
            return None
        try:
            synced = {}
            for sid_id, sid, fp, sc in con.execute(
                    "SELECT sid_id, sid, fp, scope FROM sid_map"):
                want_fp = fp_map.get(sid)
                if want_fp is None:
                    continue
                if require_all_scope and sc != "all":
                    continue
                if _fp_str(want_fp) == fp:
                    synced[sid_id] = sid
            if not synced:
                return None
            # 逐个 gram 取交集：遇到空集立即提前返回
            cur_ids = None
            for g in grams:
                ids = {r[0] for r in con.execute(
                    "SELECT sid_id FROM gram_postings WHERE gram=?", (g,))}
                cur_ids = ids if cur_ids is None else (cur_ids & ids)
                if not cur_ids:
                    return set(), set(synced.values())
            matched = {synced[i] for i in cur_ids if i in synced}
            return matched, set(synced.values())
        except sqlite3.Error:
            return None
