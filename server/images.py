"""按需读取 Codex 主分片块内嵌图片：不进入索引与解析缓存，只读原始 rollout 行。"""
from collections import OrderedDict
import os
import threading

_OFFSET_CACHE = OrderedDict()
_OFFSET_CACHE_MAX = 256
_OFFSET_LOCK = threading.Lock()
NOTE_CODEX_ONLY = "block images are only supported for codex sessions"


def _stamp(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _offset_lookup(path, stamp, idx):
    if stamp is None:
        return None
    key = (path, stamp, idx)
    with _OFFSET_LOCK:
        if key in _OFFSET_CACHE:
            _OFFSET_CACHE.move_to_end(key)
            return _OFFSET_CACHE[key]
    return None


def _offset_remember(path, stamp, idx, offset):
    if stamp is None or offset is None:
        return
    key = (path, stamp, idx)
    with _OFFSET_LOCK:
        _OFFSET_CACHE[key] = offset
        _OFFSET_CACHE.move_to_end(key)
        while len(_OFFSET_CACHE) > _OFFSET_CACHE_MAX:
            _OFFSET_CACHE.popitem(last=False)


def _error(exc, raw):
    from .analytics import json_bytes
    reason = getattr(exc, "reason", "")
    status = {"mismatch": 409, "range": 404, "url": 400,
              "oversized": 413, "unsupported": 422}.get(reason, 400)
    msg = str(exc) or "image unavailable"
    if reason == "range" and not str(exc):
        msg = "image index out of range" if raw else "block out of range"
    return json_bytes({"ok": False, "error": msg}, status)


def block_images(host, sid, d, idx, q):
    """处理 /api/s/<sid>/blocks/<idx>/images：默认返回元信息，raw=1&i=n 返回第 n 张位图。"""
    from .analytics import env, json_bytes
    from sources import codex

    raw = host.qstr(q, "raw") == "1"
    ctx = d.get("ctx") or []
    if idx < 0 or idx >= len(ctx):
        return json_bytes({"ok": False, "error": "block out of range: %d" % idx}, 404)
    b = ctx[idx]
    s = d.get("s") or {}
    if s.get("src") != "codex":
        if raw:
            return json_bytes({"ok": False, "error": NOTE_CODEX_ONLY}, 400)
        return json_bytes(env(
            {"idx": idx, "kind": b.get("k"), "label": b.get("l"), "ts": b.get("ts"),
             "count": 0, "truncated": False, "images": []},
            sid=sid, idx=idx, total=0, ts_unit="unix_ms", note=NOTE_CODEX_ONLY))
    path = s.get("file") or s.get("path") or ""
    if not path or "://" in path or not os.path.isfile(path):
        return json_bytes({"ok": False, "error": "source rollout file unavailable"}, 404)
    # 服务端可能按配对结果改写工具块 label（如补上 exec），因此只核对块类型与时间戳。
    expect = {"expect_ts": b.get("ts"), "expect_kind": b.get("k")}
    stamp = _stamp(path)
    hint = _offset_lookup(path, stamp, idx)
    try:
        if raw:
            i_raw = host.qstr(q, "i").strip()
            if not (i_raw.isascii() and i_raw.isdigit()):
                return json_bytes({"ok": False, "error": "i must be a non-negative integer with raw=1"}, 400)
            n = int(i_raw)
            data, mime, sha, fmt = codex.read_block_image_data(path, idx, n, offset_hint=hint, **expect)
        else:
            res = codex.read_block_images(path, idx, offset_hint=hint, **expect)
    except codex.BlockImageError as exc:
        return _error(exc, raw)
    except OSError as exc:
        return json_bytes({"ok": False, "error": "source rollout unreadable: %s" % exc.strerror}, 404)
    if raw:
        headers = (
            ("X-Image-Sha256", sha),
            ("Content-Disposition", 'inline; filename="%s-b%d-i%d.%s"' % (sid, idx, n, fmt)),
        )
        return 200, mime, data, headers
    _offset_remember(path, _stamp(path), idx, res["offset"])
    payload = {
        "idx": idx,
        "kind": b.get("k") or res["kind"],
        "label": b.get("l") or res["label"],
        "ts": b.get("ts") if b.get("ts") is not None else res["ts"],
        "count": res["count"], "truncated": res["truncated"], "images": [],
    }
    for img in res["images"]:
        row = dict(img)
        if row.get("kind") == "base64" and row.get("downloadable"):
            row["url"] = "/api/s/%s/blocks/%d/images?raw=1&i=%d" % (sid, idx, row["i"])
        payload["images"].append(row)
    return json_bytes(env(payload, sid=sid, idx=idx, total=res["count"],
                          ts_unit="unix_ms", part="main"))
