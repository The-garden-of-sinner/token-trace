"""无第三方依赖的只读客户端。仅在端口拒绝连接时才启动本机服务。"""
import argparse
from datetime import date, datetime, timedelta
import json
import os
import re
import sys
import time

if not __package__:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import desktop


def ready(port, token, *, no_start=False):
    import subprocess

    if desktop.probe(port, token) is not None:
        return False
    if no_start:
        raise RuntimeError("端口 %d 未运行 Token 轨迹服务（已指定 --no-start，未自动启动）" % port)
    bundled = hasattr(sys, "_tt_bundle_files")
    if os.name == "posix" and not bundled:
        desktop.ensure_service(port, token, reuse_running=True)
        return True
    script = sys.argv[0] if bundled else os.path.join(desktop.ROOT, "server", "__main__.py")
    if bundled and hasattr(sys, "_tt_bat"):
        from core.windows_app import server_script
        script = server_script()
    command = [sys.executable, "-B"] + (["-I"] if bundled else [])
    proc = subprocess.Popen(command + [script, "--port", str(port)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if desktop.probe(port, token, allow_reset=True) is not None:
            return True
        if proc.poll() is not None:
            break
        time.sleep(.05)
    raise RuntimeError("本机服务未就绪，请检查 TRACE_PORT 和 TRACE_TOKEN")


def _check_stale_source(port, server_digest):
    if not server_digest or os.name != "posix" or hasattr(sys, "_tt_bundle_files"):
        return
    try:
        local_digest = desktop.source_digest()
    except (OSError, ValueError):
        return
    if local_digest and local_digest != server_digest:
        print("提示：端口 %d 上的服务源码指纹与当前工作区不一致，部分新参数可能未生效（如需更新请重启服务）。" % port,
              file=sys.stderr)


def _read_scan(response, show):
    """状态行后一次读取完整结果，避免对大页 JSON 逐字节 readline。"""
    tty = sys.stderr.isatty()
    start, last = time.monotonic(), 0
    displayed = False
    try:
        while True:
            line = response.readline(256)
            if not line.endswith(b"\n"):
                raise RuntimeError("扫描连接中断，未收到完整结果")
            frame = json.loads(line)
            if "status" in frame:
                return frame["status"], json.loads(response.read())
            done, total = frame["progress"]
            now = time.monotonic()
            if show is False or (show is None and (not tty or now-start < .5)):
                continue
            if total is not None and done and done < total and now-last < (.2 if tty else 1):
                continue
            label = "正在准备会话索引" if total is None else "已处理 %d/%d 个会话" % (done, total)
            message = "%s · %.1f 秒 · Ctrl+C 取消" % (label, now-start)
            print(("\r" + message.ljust(48)) if tty else message,
                  end="" if tty else "\n", file=sys.stderr, flush=True)
            displayed, last = True, now
    finally:
        if tty and displayed:
            print(file=sys.stderr)


class _LoopbackResponse:
    """本机 loopback 的最小 HTTP/1.1 响应读取器（支持 Content-Length 与 chunked）。

    命令行每次启动都为 http.client 及其 email/ssl 依赖付约 40 ms 的导入成本；
    本机查询只需要一条短连接，直接走 socket 解析状态行/响应头并按需读取正文，
    readline()/read() 接口同样支持扫描进度（NDJSON 分块流）。
    """

    def __init__(self, sock, status, headers, initial):
        self._sock = sock
        self.status = status
        self.headers = headers
        self._buf = bytearray()
        self._raw = bytearray()
        encoding = headers.get("transfer-encoding", "").lower()
        if "chunked" in encoding:
            self._mode = "chunked"
            self._raw += initial
            self._state = 0
            self._chunk_left = 0
            self._done = False
        elif "content-length" in headers:
            try:
                length = int(headers["content-length"])
            except ValueError:
                raise RuntimeError("服务返回了异常的 Content-Length")
            if length < 0:
                raise RuntimeError("服务返回了异常的 Content-Length")
            self._mode = "length"
            self._left = length
            self._buf += initial[:length]
            self._left -= len(self._buf)
            self._done = self._left <= 0
        else:
            self._mode = "eof"
            self._buf += initial
            self._done = False

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)

    def close(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()

    def _decode_chunked(self):
        while not self._done:
            if self._state == 0:
                idx = self._raw.find(b"\r\n")
                if idx < 0:
                    if len(self._raw) > 8192:
                        raise RuntimeError("服务返回了异常的响应分块")
                    return
                line = bytes(self._raw[:idx])
                del self._raw[:idx + 2]
                try:
                    size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    raise RuntimeError("服务返回了异常的响应分块")
                if size < 0:
                    raise RuntimeError("服务返回了异常的响应分块")
                if not size:
                    self._state = 3
                else:
                    self._chunk_left = size
                    self._state = 1
            elif self._state == 1:
                if not self._raw:
                    return
                take = min(len(self._raw), self._chunk_left)
                self._buf += self._raw[:take]
                del self._raw[:take]
                self._chunk_left -= take
                if not self._chunk_left:
                    self._state = 2
            elif self._state == 2:
                if len(self._raw) < 2:
                    return
                if self._raw[:2] != b"\r\n":
                    raise RuntimeError("服务返回了异常的响应分块")
                del self._raw[:2]
                self._state = 0
            else:
                if self._raw[:2] == b"\r\n":
                    del self._raw[:2]
                    self._done = True
                    return
                idx = self._raw.find(b"\r\n")
                if idx < 0:
                    if len(self._raw) > 8192:
                        raise RuntimeError("服务返回了异常的响应分块")
                    return
                del self._raw[:idx + 2]

    def _read_more(self):
        sock = self._sock
        if sock is None:
            return False
        if self._mode == "chunked":
            if self._done:
                return False
            before = len(self._buf)
            self._decode_chunked()
            if len(self._buf) > before or self._done:
                return len(self._buf) > before
            while not self._done:
                data = sock.recv(65536)
                if not data:
                    raise ConnectionResetError("服务响应被截断")
                self._raw += data
                self._decode_chunked()
                if len(self._buf) > before or self._done:
                    return len(self._buf) > before
            return False
        if self._mode == "length":
            if self._left <= 0:
                self._done = True
                return False
            data = sock.recv(min(65536, self._left))
            if not data:
                raise ConnectionResetError("服务响应被截断")
            self._left -= len(data)
            self._buf += data
            if self._left == 0:
                self._done = True
            return True
        if self._done:
            return False
        data = sock.recv(65536)
        if not data:
            self._done = True
            return False
        self._buf += data
        return True

    def readline(self, limit=0):
        while True:
            idx = self._buf.find(b"\n")
            if idx >= 0:
                end = idx + 1
                if limit > 0 and end > limit:
                    end = limit
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            if limit > 0 and len(self._buf) >= limit:
                out = bytes(self._buf[:limit])
                del self._buf[:limit]
                return out
            if self._done:
                out = bytes(self._buf)
                self._buf.clear()
                return out
            self._read_more()

    def read(self):
        while not self._done:
            self._read_more()
        out = bytes(self._buf)
        self._buf.clear()
        return out


def _loopback_response(port, url, headers, timeout):
    import socket

    head = ["GET %s HTTP/1.1" % url, "Host: 127.0.0.1:%d" % port, "Connection: close"]
    for key, value in headers.items():
        if not key or "\r" in key or "\n" in key or "\r" in value or "\n" in value:
            raise ValueError("请求头包含非法换行")
        head.append("%s: %s" % (key, value))
    request = ("\r\n".join(head) + "\r\n\r\n").encode("latin-1")
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        sock.sendall(request)
        raw = bytearray()
        marker = -1
        while marker < 0:
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionResetError("服务在返回响应头前关闭了连接")
            raw += chunk
            marker = raw.find(b"\r\n\r\n")
            if marker < 0 and len(raw) > 65536:
                raise RuntimeError("服务返回了异常的 HTTP 响应头")
        head_bytes = bytes(raw[:marker])
        initial = bytearray(raw[marker + 4:])
        lines = head_bytes.split(b"\r\n")
        parts = lines[0].decode("latin-1").split(None, 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
            raise RuntimeError("服务返回了异常的 HTTP 状态行")
        status = int(parts[1])
        response_headers = {}
        for line in lines[1:]:
            name, sep, value = line.decode("latin-1").partition(":")
            if sep:
                response_headers[name.strip().lower()] = value.strip()
        return _LoopbackResponse(sock, status, response_headers, initial)
    except BaseException:
        sock.close()
        raise


_SLOW_HINT_SECONDS = 1.0
_SLOW_MIN_BYTES = 5 * 1024 * 1024
_SLOW_FALLBACK = "当前查询耗时较长（超过 1 秒），请耐心等待"


def _estimate_wait_seconds(size_bytes, src=""):
    """按文件体积估算剩余解析秒数区间（已等待 _SLOW_HINT_SECONDS）。"""
    import math
    mb = size_bytes / (1024.0 * 1024.0)
    if src == "dsh":
        lo_rate, hi_rate = 1.0, 2.5
    elif src == "codex":
        lo_rate, hi_rate = 3.5, 8.5
    else:
        lo_rate, hi_rate = 4.0, 12.0
    lo = max(1, int(round(mb / hi_rate - _SLOW_HINT_SECONDS)))
    hi = max(lo + 1, int(math.ceil(mb / lo_rate - _SLOW_HINT_SECONDS)))
    return lo, hi


def _format_slow_hint(total_bytes, count=1, src="", compressed=False):
    if total_bytes < _SLOW_MIN_BYTES:
        return _SLOW_FALLBACK
    mb = total_bytes / (1024.0 * 1024.0)
    size_text = ("%.0f MB" if mb >= 100 else "%.1f MB") % mb
    lo, hi = _estimate_wait_seconds(total_bytes, src)
    if count > 1:
        return "正在解析 %d 个候选会话（共 %s），预估还需 %d~%d 秒，请耐心等待" % (count, size_text, lo, hi)
    if compressed:
        return "当前文件较大（%s 压缩文件），预估还需解析 %d~%d 秒，请耐心等待" % (size_text, lo, hi)
    return "当前文件较大（%s），预估还需解析 %d~%d 秒，请耐心等待" % (size_text, lo, hi)


def _slow_message(path, params, port, token):
    """查询超过 1 秒后做一次轻量内存探测（绝不触发全文解析），拼装一次性等待提示。"""
    try:
        m = re.match(r"^/api/s/([0-9A-Za-z_-]+)(?:/|$)", path)
        sid = m.group(1) if m else params.get("sid")
        if sid and isinstance(sid, str) and re.fullmatch(r"[0-9A-Za-z_-]+", sid):
            doc = fetch("/api/s/%s/diagnose" % sid, {"detail": 0}, port, token,
                        timeout=1.0, start=False, notify_slow=False)
            sess = (doc.get("data") or {}).get("session") or {}
            size = int(sess.get("source_bytes") or 0)
            src = sess.get("src") or ""
            return _format_slow_hint(size, 1, src, compressed=(src == "dsh"))
        if path in ("/api/handoff", "/api/audit") and params.get("ws"):
            if path == "/api/handoff" and params.get("preview") == 0:
                return _SLOW_FALLBACK
            default_limit = 3 if path == "/api/handoff" else 5
            limit = int(params.get("limit") or default_limit)
            if path == "/api/audit" and params.get("status"):
                limit = min(int(params.get("max_sessions") or 10), 10)
            probe = {"ws": params["ws"], "ws_mode": params.get("ws_mode") or "here",
                     "sort": "latest", "fields": "id,src,source_bytes",
                     "limit": limit, "offset": int(params.get("offset") or 0)}
            for key in ("src", "exclude_sid"):
                if params.get(key):
                    probe[key] = params[key]
            doc = fetch("/api/sessions", probe, port, token,
                        timeout=1.0, start=False, notify_slow=False)
            rows = doc.get("data")
            if isinstance(rows, list) and rows:
                total = sum(int(r.get("source_bytes") or 0) for r in rows if isinstance(r, dict))
                srcs = {r.get("src") or "" for r in rows if isinstance(r, dict) and r.get("source_bytes")}
                src_kind = "codex" if "codex" in srcs else ("dsh" if srcs == {"dsh"} else "")
                return _format_slow_hint(total, len(rows), src_kind,
                                         compressed=(srcs == {"dsh"} and len(rows) == 1))
    except Exception:
        pass
    return _SLOW_FALLBACK


def fetch(path, params, port, token, *, timeout=120, start=True, no_start=False,
          scan=False, progress=None, notify_slow=False):
    # 热态直发业务请求，仅在 ConnectionRefusedError 时才走 ready() 拉起服务并重试一次，省去一趟 /health RTT。
    auto_started = False
    url, headers = desktop._auth_req(path + "?" + desktop._encode_query(params), token)
    if scan:
        headers["X-Token-Trace-Progress"] = "1"
    done = timer = lock = None
    if notify_slow and progress is not False:
        import threading
        done = threading.Event()
        lock = threading.Lock()

        def _notify():
            if done.is_set():
                return
            msg = _slow_message(path, params, port, token)
            with lock:
                if not done.is_set():
                    print(msg, file=sys.stderr, flush=True)

        timer = threading.Timer(_SLOW_HINT_SECONDS, _notify)
        timer.daemon = True
        timer.start()

    def _stop_hint():
        if done is not None:
            with lock:
                done.set()
            timer.cancel()

    try:
        for attempt in range(2):
            response = None
            try:
                try:
                    response = _loopback_response(port, url, headers, timeout)
                except ConnectionRefusedError:
                    if not start or attempt > 0:
                        raise
                    auto_started = ready(port, token, no_start=no_start)
                    continue
                server = response.headers.get("server", "")
                if not server.lower().startswith("tokentrace/"):
                    raise RuntimeError("端口上的服务未通过 TokenTrace 校验")
                _check_stale_source(port, response.headers.get(desktop.SOURCE_HEADER.lower(), ""))
                status = response.status
                if scan and response.headers.get("content-type", "").split(";")[0] == "application/x-ndjson":
                    if progress is None and sys.stderr.isatty() and params.get("max_sessions") == 0:
                        progress = True
                    if progress:
                        _stop_hint()
                    status, body = _read_scan(response, progress)
                else:
                    if scan and progress and status == 200:
                        print("当前服务不支持扫描进度，已按普通查询返回。", file=sys.stderr)
                    body = json.loads(response.read())
                if status != 200 or not body.get("ok"):
                    msg = body.get("error", "查询失败")
                    if status == 404:
                        msg = "记录不可访问或当前服务版本不支持此查询"
                    raise RuntimeError("HTTP %d %s" % (status, msg))
                if auto_started:
                    body.setdefault("meta", {})["auto_started"] = True
                    data = body.get("data")
                    if (path in ("/api/sessions", "/api/handoff")
                            and ((isinstance(data, list) and not data)
                                 or (isinstance(data, dict) and data.get("mode") == "empty"))):
                        print("提示：未检测到运行中的服务，已自动启动本机服务；当前索引为空，请核对数据目录或目标端口。",
                              file=sys.stderr)
                return body
            finally:
                if response is not None:
                    response.close()
    finally:
        _stop_hint()


def _fetch_image(path, port, token, *, no_start=False, timeout=120):
    """读取单张图片的原始二进制，只接受 image/* 响应。"""
    url, headers = desktop._auth_req(path, token)
    for attempt in range(2):
        try:
            response = _loopback_response(port, url, headers, timeout)
        except ConnectionRefusedError:
            if attempt > 0:
                raise
            ready(port, token, no_start=no_start)
            continue
        try:
            server = response.headers.get("server", "")
            if not server.lower().startswith("tokentrace/"):
                raise RuntimeError("端口上的服务未通过 TokenTrace 校验")
            status = response.status
            ctype = response.headers.get("content-type", "")
            body = response.read()
            if status == 200 and ctype.startswith("image/"):
                return body
            if status == 200:
                raise RuntimeError("服务返回了非图片响应")
            try:
                msg = json.loads(body).get("error", "下载失败")
            except (ValueError, TypeError):
                msg = "下载失败"
            raise RuntimeError("HTTP %d %s" % (status, msg))
        finally:
            response.close()


def _env_port():
    port = int(os.environ.get("TRACE_PORT") or 8765)
    if not 1 <= port <= 65535:
        raise ValueError("TRACE_PORT 必须在 1..65535 内")
    return port


def _parse_block_idxs(raw_idxs, max_count, *, label="读取"):
    idxs, seen = [], set()
    for token in raw_idxs:
        for part in str(token).split(","):
            part = part.strip()
            if not (part.isascii() and part.isdigit()):
                raise ValueError("块号必须为非负整数：%s" % part)
            val = int(part)
            if val not in seen:
                seen.add(val)
                idxs.append(val)
    if not 1 <= len(idxs) <= max_count:
        raise ValueError("每次最多批量%s %d 个块" % (label, max_count))
    return idxs


def _run_images(args):
    """按需查询 Codex 块内嵌图片：默认只打印元信息，--save 时落盘并打印路径。"""
    import hashlib as _hashlib

    sid_arg = args.sid
    if not re.fullmatch(r"[0-9A-Za-z_-]+", sid_arg or ""):
        raise ValueError("会话 ID 格式不正确")
    idxs = _parse_block_idxs(args.idx, 20, label="查询")
    image_index = args.image_index
    if image_index is not None and not 0 <= image_index <= 9999:
        raise ValueError("--image 必须为 0..9999 的整数")
    save_dir = args.save
    if save_dir is not None and not str(save_dir).strip():
        raise ValueError("--save 需要目录路径")
    port = _env_port()
    token = os.environ.get("TRACE_TOKEN", "")
    no_start = getattr(args, "no_start", False)
    params = {"fresh": 1} if args.fresh else {}
    docs = []
    for idx in idxs:
        docs.append(fetch("/api/s/%s/blocks/%d/images" % (sid_arg, idx), params,
                          port, token, no_start=no_start, notify_slow=False))
    if save_dir is not None:
        os.makedirs(save_dir, exist_ok=True)
    prepared = []
    for idx, doc in zip(idxs, docs):
        data = doc["data"]
        images = data.get("images") or []
        selected = images if image_index is None else [im for im in images if im.get("i") == image_index]
        if image_index is not None and not selected:
            raise RuntimeError("块 #%d 没有第 %d 张图片（共 %d 张）" % (idx, image_index, len(images)))
        if image_index is not None and save_dir is not None and not selected[0].get("downloadable"):
            raise RuntimeError("块 #%d 第 %d 张图片不是可取的内嵌位图" % (idx, image_index))
        saved_paths = {}
        if save_dir is not None:
            for im in selected:
                if not im.get("downloadable"):
                    continue
                i = im.get("i", 0)
                url = im.get("url")
                if not url:
                    raise RuntimeError("图片地址缺失")
                raw = _fetch_image(url, port, token, no_start=no_start)
                sha = im.get("sha256")
                if sha and _hashlib.sha256(raw).hexdigest() != sha:
                    raise RuntimeError("图片校验失败：sha256 与元信息不一致")
                fmt = im.get("format") or "bin"
                ext = "jpg" if fmt == "jpeg" else fmt
                dest = os.path.abspath(os.path.join(str(save_dir),
                                                    "%s-b%d-i%d.%s" % (sid_arg, idx, i, ext)))
                with open(dest, "wb") as fh:
                    fh.write(raw)
                saved_paths[i] = dest
                im["saved_path"] = dest
        if image_index is not None:
            data = dict(data, images=selected, count=len(selected))
            doc = dict(doc, data=data)
        prepared.append((idx, doc, selected, saved_paths))
    if args.json:
        if len(prepared) == 1:
            print(json.dumps(prepared[0][1], ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps({
                "ok": True,
                "data": [p[1]["data"] for p in prepared],
                "meta": {"total": sum(p[1]["data"].get("count", 0) for p in prepared),
                         "blocks": len(prepared), "ts_unit": "unix_ms"},
            }, ensure_ascii=False, separators=(",", ":")))
        return 0
    for idx, doc, selected, saved_paths in prepared:
        data = doc["data"]
        images = data.get("images") or []
        label = data.get("label") or data.get("kind") or "块"
        if not images:
            print("#%d %s · 无内嵌图片" % (idx, label))
            continue
        tail = "（只列前 %d 张）" % len(images) if data.get("truncated") else ""
        print("#%d %s · %d 张图片%s" % (idx, label, data.get("count", len(images)), tail))
        for im in selected:
            i = im.get("i", 0)
            if im.get("kind") == "url":
                print("  [%d] 链接 %s（仅引用，不代下）" % (i, im.get("url") or ""))
                continue
            desc = im.get("meta") or "%s %dB" % (im.get("format") or "image", im.get("bytes", 0))
            sha = im.get("sha256")
            sha_txt = ("  sha256:%s" % sha[:12]) if sha else ""
            if i in saved_paths:
                print("  [%d] %s%s  → %s" % (i, desc, sha_txt, saved_paths[i]))
            elif im.get("oversized"):
                print("  [%d] %s  超过大小上限，不可读取" % (i, desc))
            elif not im.get("downloadable"):
                print("  [%d] %s  无法识别为 PNG/JPEG/GIF/WebP，不可读取" % (i, desc))
            else:
                print("  [%d] %s%s" % (i, desc, sha_txt))
    return 0


def _wait_reader(port, token, *, start=True):
    import threading
    from concurrent.futures import Future, TimeoutError as Deadline

    # 只在首次连接时按需启动。验收已有接力时始终只读，断线也不重启服务。
    connected = not start

    def poll(path, params, remaining):
        nonlocal connected
        result = Future()
        deadline = time.monotonic() + remaining

        def request():
            try:
                if not connected:
                    ready(port, token)
                budget = deadline - time.monotonic()
                if budget <= 0:
                    raise TimeoutError()
                result.set_result(fetch(path, params, port, token, start=False, timeout=min(120, budget)))
            except Exception as exc:
                result.set_exception(exc)

        # socket timeout 只限制单次 I/O，慢响应、启动锁和连续分段读取也要受总期限约束。
        threading.Thread(target=request, name="tt-wait-read", daemon=True).start()
        try:
            doc = result.result(timeout=max(0, deadline - time.monotonic()))
        except Deadline:
            raise TimeoutError() from None
        connected = True
        return doc
    return poll


def _wait(args):
    from core import waiting

    try:
        port = _env_port()
        token = os.environ.get("TRACE_TOKEN", "")
        no_start = getattr(args, "no_start", False)
        doc = waiting.wait(args.sid, _wait_reader(port, token, start=not no_start),
                           timeout=args.timeout, allow_idle=args.allow_idle,
                           reply=args.reply, next_turn=args.next_turn, cursor=args.cursor)
    except KeyboardInterrupt:
        print("已停止本地等待，未向目标会话发送中断。", file=sys.stderr)
        return 130
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, AttributeError):
        msg = "无法读取轮次状态，请核对会话 ID、可见范围、连接和服务版本。"
        if args.json:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        else:
            print(msg, file=sys.stderr)
        return 7
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
    else:
        waiting.render(doc)
    return waiting.exit_code(doc)


def _relay(args):
    if args.mode == "new":
        import secrets
        nonce = secrets.token_hex(12)
        print(json.dumps({"nonce": nonce}) if args.json else nonce)
        return 0

    from core import relay
    try:
        port = _env_port()
        fetch = _wait_reader(port, os.getenv("TRACE_TOKEN", ""), start=False)
        code, result = relay.check(args.sid, args.nonce, fetch, cursor=getattr(args, "cursor", None),
                                   from_ready=getattr(args, "from_ready", None), timeout=args.timeout)
    except KeyboardInterrupt:
        print("已停止本地核对。", file=sys.stderr)
        return 130
    except (ValueError, OSError, RuntimeError, KeyError,
            TypeError, AttributeError, OverflowError):
        code, result = 7, dict(status="stopped", reason="invalid_input_or_unavailable")
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        relay.render(result)
    return code


def _seconds(raw):
    import math
    n = float(raw)
    if not math.isfinite(n) or n <= 0:
        raise argparse.ArgumentTypeError("需要正数秒")
    return n


_ISO_DAY_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXCLUDE_SID_HELP = "排除指定会话，多个用逗号隔开（完整 SID 或裸 UUID；会合并环境变量 TT_EXCLUDE_SID）"
_KIND_CHOICES = ("user", "injected", "tool_result", "tool_call", "assistant")
# 出现在 tt --help 主列表中的命令。around/carry/relay/demo 保留兼容但不在主列表展开。
_VISIBLE_COMMANDS = ("sessions", "search", "handoff", "brief", "audit", "compare", "timeline",
                     "block", "images", "actions", "commands", "waste", "tree", "wait", "mcp")


def _iso_day(raw):
    value = raw.strip() if isinstance(raw, str) else ""
    try:
        if not _ISO_DAY_RX.fullmatch(value):
            raise ValueError
        date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("日期需为 YYYY-MM-DD：%r" % raw)
    return value


def _clean_csv(raw):
    return list(dict.fromkeys(x.strip() for x in (raw or "").split(",") if x.strip()))


def _is_multi_cmd(cmd, params):
    return cmd in ("sessions", "search", "actions", "commands", "waste", "carry", "compare") or (
        cmd in ("handoff", "audit") and "ws" in params)


def _self_session_sids(env=None):
    """在调用方进程按环境变量识别当前会话在 tt 中的 SID（WB 为裸 UUID，Codex 为 codex-<uuid>）。

    必须在 CLI 侧识别：tt 服务是常驻进程，其环境变量停留在服务启动时刻，不能代表调用者会话。
    """
    env = os.environ if env is None else env
    out = []
    for key in ("CODEBUDDY_SESSION_ID", "CLAUDE_SESSION_ID"):
        val = (env.get(key) or "").strip()
        if re.fullmatch(r"[0-9A-Za-z_-]+", val):
            out.append(val)
    thread = (env.get("CODEX_THREAD_ID") or "").strip()
    if re.fullmatch(r"[0-9A-Za-z_-]+", thread):
        out.append(thread if thread.startswith("codex-") else "codex-" + thread)
    return list(dict.fromkeys(out))


def _prepare_argparse():
    """缓存 argparse 构建子解析器时重复执行的 gettext 与终端宽度查询。

    每次构建 20+ 个子解析器会为内置文案反复调用 gettext.find、为每个
    HelpFormatter 调用 shutil.get_terminal_size（合计约 24 ms）；同一进程内
    结果不变，缓存后不改变帮助/报错文案。
    """
    import shutil

    translate = getattr(argparse, "_", None)
    if callable(translate) and not getattr(translate, "_tt_cached", False):
        translations = {}

        def cached_translate(message):
            try:
                return translations[message]
            except KeyError:
                value = translations[message] = translate(message)
                return value

        cached_translate._tt_cached = True
        argparse._ = cached_translate
    size = shutil.get_terminal_size
    if not getattr(size, "_tt_cached", False):
        measured = []

        def cached_terminal_size(fallback=(80, 24)):
            if not measured:
                measured.append(size(fallback))
            return measured[0]

        cached_terminal_size._tt_cached = True
        shutil.get_terminal_size = cached_terminal_size


def _check_cursor_option(value):
    from core.waiting import check_cursor
    return check_cursor(value)


def parser():
    _prepare_argparse()
    root = argparse.ArgumentParser(
        prog="tt", description="查询本机 Token 轨迹",
        epilog="兼容与辅助命令（用 tt CMD --help 查看）：around（等价 timeline --around）、"
               "carry（等价 waste --by-tool）、relay（接力核对）、demo（离线演示）")
    root.add_argument("--no-start", action="store_true", help="目标端口未运行服务时不自动启动")
    subs = root.add_subparsers(dest="cmd", required=True,
                               metavar="{" + ",".join(_VISIBLE_COMMANDS) + "}")
    wait = subs.add_parser("wait", help="等待指定会话的当前轮或下一轮任务结束")
    wait.add_argument("sid", metavar="SID", help="公开会话的完整 ID")
    target = wait.add_mutually_exclusive_group()
    target.add_argument("--next", dest="next_turn", action="store_true", help="只等启动后新出现的第一轮")
    target.add_argument("--cursor", type=_check_cursor_option,
                        help="用超时的 meta.wait_cursor 续等原目标，或用终态的 meta.next_cursor 接收下一轮")
    wait.add_argument("--reply", action="store_true", help="附上本轮公开答复，最多 4000 字符")
    wait.add_argument("--timeout", type=_seconds, default=1800, metavar="SEC", help="总等待上限，默认 1800 秒")
    wait.add_argument("--allow-idle", type=_seconds, metavar="SEC", help="允许连续静默后返回疑似结束，退出码 5")
    wait.add_argument("--json", action="store_true", help="只输出一次 JSON 结果")
    wait.add_argument("--no-start", action="store_true", default=argparse.SUPPRESS,
                      help="目标端口未运行服务时不自动启动")
    relay = subs.add_parser("relay")
    modes = relay.add_subparsers(dest="mode", required=True)
    new = modes.add_parser("new", help="离线生成一次性接力编号")
    new.add_argument("--json", action="store_true", help="只输出 JSON")
    for mode, seconds, label in (("arm", 5, "确认 READY 并取得下一轮起点"),
                                 ("verify", 120, "按原起点核对第一轮 ACK")):
        p = modes.add_parser(mode, help=label)
        p.add_argument("sid", metavar="SID", help="公开的 codex- 会话 ID")
        p.add_argument("nonce", metavar="NONCE", help="tt relay new 生成的 24 位编号")
        p.add_argument("--timeout", type=float, default=seconds, help="等待秒数，最多 600")
        p.add_argument("--json", action="store_true", help="只输出 JSON，不包含答复正文")
        if mode == "arm":
            p.add_argument("--from-ready", metavar="CURSOR",
                           help="已收到 READY 时，按该轮的 meta.next_cursor 核对原起点")
        else:
            p.add_argument("--cursor", required=True, help="上一步返回的 wait_cursor")
    mcp = subs.add_parser("mcp", help="通过 MCP stdio 只读查询一个预先指定的会话")
    scope = mcp.add_mutually_exclusive_group(required=True)
    scope.add_argument("--sid", help="绑定一个公开会话的完整 ID")
    scope.add_argument("--demo", action="store_true", help="只提供虚构交接，不查询本机历史")
    mcp.add_argument("--with-wait", action="store_true", help="为指定会话开放只读短等待，不返回答复正文")
    mcp.add_argument("--no-start", action="store_true", default=argparse.SUPPRESS,
                     help="目标端口未运行服务时不自动启动")
    demo = subs.add_parser("demo")
    demo.add_argument("--lang", choices=("zh", "en"), default="zh", help="演示说明和分享图语言")
    demo.add_argument("--block", type=int, help="查看演示块原文")
    demo.add_argument("--handoff", action="store_true", help="查看虚构会话的交接单")
    demo.add_argument("--relay", action="store_true", help="离线回放跨 Agent 接力和投递前后的用户插话")
    demo.add_argument("--json", action="store_true", help="输出演示数据")
    demo.add_argument("--svg", metavar="FILE", help="保存演示分享图，不覆盖已有文件")
    demo.add_argument("--html", metavar="FILE", help="保存可离线展开证据的交接练习，不覆盖已有文件")
    for name, help_text in (
            ("sessions", "最近的会话"), ("search", "查找历史消息"), ("brief", "读取接续摘录"),
            ("handoff", "按证据交接开发进度"),
            ("audit", "核验助手完成声明与执行证据"),
            ("compare", "对照相邻等长日期区间的输入、缓存未命中与失败后重试"),
            ("around", "查看命中块前后文"), ("timeline", "读取最近或新增消息"),
            ("block", "读取原文片段"), ("images", "按需读取 Codex 块内嵌图片"), ("actions", "查询工具和文件操作"),
            ("commands", "查询 Shell 命令"), ("carry", "按来源统计工具结果累计携带量"),
            ("waste", "定位重复操作和大返回"), ("tree", "主会话和子代理合计")):
        # 兼容别名不传 help 参数（传 help=SUPPRESS 会渲染出 ==SUPPRESS==），主列表只展示 _VISIBLE_COMMANDS。
        p = subs.add_parser(name) if name in ("around", "carry") else subs.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true", help="输出 API 原始 JSON")
        p.add_argument("--fresh", action="store_true", help="立即核对源记录是否有更新")
        p.add_argument("--no-start", action="store_true", default=argparse.SUPPRESS,
                       help="目标端口未运行服务时不自动启动")
        if name == "handoff":
            p.add_argument("--lang", choices=("zh", "en"), default="zh",
                           help="交接单和候选列表的显示语言，JSON 不变")
            g = p.add_mutually_exclusive_group(required=True)
            g.add_argument("sid", nargs="?", metavar="SID", help="已选定的会话 ID")
            g.add_argument("--here", action="store_true", help="查当前工作区，有多个候选时先列出（默认排除当前会话）")
            p.add_argument("--src", choices=("workbuddy", "codex", "antigravity", "dsh", "zcode"),
                           help="按平台筛选候选会话")
            p.add_argument("--exclude-sid", help=_EXCLUDE_SID_HELP)
            sg = p.add_mutually_exclusive_group()
            sg.add_argument("--exclude-self", action="store_true",
                            help="排除当前会话（按环境变量识别；--here 默认已排除）")
            sg.add_argument("--include-self", action="store_true",
                            help="--here 时保留当前会话（默认自动排除）")
            p.add_argument("--limit", type=int, help="候选条数，默认 3，最多 10")
            p.add_argument("--offset", type=int, help="跳过前 N 个候选")
            p.add_argument("--no-preview", action="store_true",
                           help="候选列表仅读取索引元数据，不解析会话全文")
            p.add_argument("--evidence-only", action="store_true",
                           help="只输出证据，不附最近对话节选（含 JSON）")
            p.add_argument("--context-chars", type=int,
                           help="对话节选总字数，含 JSON 默认 1600，0 关闭。候选每条最多 160 字")
        elif name == "audit":
            g = p.add_mutually_exclusive_group(required=True)
            g.add_argument("sid", nargs="?", metavar="SID", help="已选定的会话 ID")
            g.add_argument("--here", action="store_true", help="审计当前工作区的最近会话")
            g.add_argument("--ws", help="审计指定工作区的最近会话")
            p.add_argument("--src", choices=("workbuddy", "codex", "antigravity", "dsh", "zcode"),
                           help="按平台筛选会话")
            p.add_argument("--exclude-sid", help=_EXCLUDE_SID_HELP)
            p.add_argument("--exclude-self", action="store_true",
                           help="排除当前会话（按环境变量识别，需配合 --here 或 --ws）")
            p.add_argument("--days", type=int, help="含今天的最近 N 天（按会话修改日，与 --from/--to 互斥）")
            p.add_argument("--from", metavar="YYYY-MM-DD", type=_iso_day,
                           help="起始修改日期 YYYY-MM-DD（含），与 --days 互斥")
            p.add_argument("--to", metavar="YYYY-MM-DD", type=_iso_day,
                           help="结束修改日期 YYYY-MM-DD（含），与 --days 互斥")
            p.add_argument("--status", help="按核验状态筛选：verified,unverified,contradicted,stale（逗号分隔）")
            p.add_argument("--limit", type=int, help="最多返回的会话条数，默认 5，最多 20")
            p.add_argument("--offset", type=int, help="跳过前 N 个匹配会话")
            p.add_argument("--max-sessions", type=int, help="单次最多深查的会话数，默认 10，最多 30")
            p.add_argument("--evidence-only", action="store_true",
                           help="不附断言原文摘录，只输出固定类型标签")
            p.add_argument("--context-chars", type=int,
                           help="每条断言原文摘录字数上限，默认 160，0 关闭")
        elif name in ("brief", "around", "timeline", "tree", "block"):
            p.add_argument("sid", help="完整会话 ID")
        elif name == "images":
            p.add_argument("sid", help="完整会话 ID")
            p.add_argument("idx", nargs="+", help="块号，支持多个（如 378 411 或 378,411）")
            p.add_argument("--image", dest="image_index", type=int,
                           help="只查看或保存块内指定序号的图片（从 0 起）")
            p.add_argument("--save", metavar="DIR",
                           help="把可取的内嵌图片保存到该目录并打印文件路径")
        else:
            if name != "sessions":
                p.add_argument("--sid", help="只查指定会话（完整 SID）")
            p.add_argument("--src", choices=("workbuddy", "codex", "antigravity", "dsh", "zcode"),
                           help="按平台筛选（单选）")
            g = p.add_mutually_exclusive_group()
            g.add_argument("--here", action="store_true", help="当前目录最近的上级工作区（与 --ws 互斥）")
            g.add_argument("--ws", help="指定工作区路径（与 --here 互斥）")
            p.add_argument("--exclude-sid", help=_EXCLUDE_SID_HELP)
            p.add_argument("--exclude-self", action="store_true",
                           help="排除当前会话（按环境变量识别，如 CODEBUDDY_SESSION_ID / CODEX_THREAD_ID）")
        if name not in ("brief", "handoff", "audit", "compare", "around", "tree", "images"):
            if name == "block":
                p.add_argument("--limit", type=int, default=2000,
                               help="单次返回的最大字符数（默认 2000），配合 --offset 续读")
            else:
                scope_hint = "；只分页，扫描会话数见 --max-sessions" if name in ("actions", "commands", "waste") else ""
                p.add_argument("--limit", type=int, default=10,
                               help="返回条数上限（默认 10%s）" % scope_hint)
        if name in ("sessions", "actions", "commands", "waste", "carry", "search", "compare"):
            p.add_argument("--days", type=int, help="含今天的最近 N 天（与 --from/--to 互斥）")
        if name in ("sessions", "actions", "commands", "waste", "carry", "search"):
            p.add_argument("--from", metavar="YYYY-MM-DD", type=_iso_day,
                           help="起始日期 YYYY-MM-DD（含），与 --days 互斥")
            p.add_argument("--to", metavar="YYYY-MM-DD", type=_iso_day,
                           help="结束日期 YYYY-MM-DD（含），与 --days 互斥")
        if name == "compare":
            p.add_argument("--from", metavar="YYYY-MM-DD", help="观察期首日，同 --to 一起指定，默认最近 7 天")
            p.add_argument("--to", metavar="YYYY-MM-DD", help="观察期末日，含当天")
        if name in ("actions", "commands", "waste", "carry", "sessions", "search"):
            offset_help = ("跳过前 N 条匹配结果（带关键词时按块精确检索分页，不支持 --group）"
                           if name == "search" else "跳过前 N 条匹配结果（分页偏移）")
            p.add_argument("--offset", type=int, help=offset_help)
        if name in ("actions", "commands", "waste", "carry", "compare"):
            progress = p.add_mutually_exclusive_group()
            progress.add_argument("--progress", action="store_true", default=None,
                                  help="在 stderr 输出扫描进度，含管道。Ctrl+C 可取消")
            progress.add_argument("--no-progress", dest="progress", action="store_false",
                                  help="关闭终端自动进度提示")
        if name in ("actions", "commands", "waste", "compare"):
            p.add_argument("--max-sessions", type=int, help=(
                "默认 0，覆盖两期全部匹配会话。正数按最近修改时间限量" if name == "compare" else
                "默认 12，0 表示全部匹配会话"))
        if name in ("actions", "commands"):
            p.add_argument("term", nargs="?", metavar="q",
                           help="关键词位置参数，等价于 --q")
            p.add_argument("--q", help="子串匹配工具名、参数或结果正文（不区分大小写，等价于位置参数）")
            p.add_argument("--tool", help="按工具名精确筛选（不区分大小写）")
            g = p.add_mutually_exclusive_group()
            g.add_argument("--failed", action="store_true", help="只看失败结果（等价于 --status failed）")
            g.add_argument("--status", choices=("ok", "failed", "unknown"),
                           help="按结果状态筛选（与 --failed 互斥）")
        if name in ("search", "around", "timeline", "brief"):
            kind_help = ("对话类型筛选：user 和/或 assistant，逗号分隔（默认两者）" if name == "brief"
                         else "块类型筛选，逗号分隔（可选 %s）" % ",".join(_KIND_CHOICES))
            p.add_argument("--kind", help=kind_help)
        if name == "search":
            p.add_argument("q", nargs="?", help="检索关键词（2..200 字，也可用 --q）；指定 --sid 时可省略以列块")
            p.add_argument("--q", dest="q_opt", help="检索关键词（与位置参数二选一）")
            p.add_argument("--from-idx", dest="from_idx", type=int,
                           help="起始块号（含），等价于 --after，需配合 --sid")
            p.add_argument("--to-idx", dest="to_idx", type=int,
                           help="结束块号（含），等价于 --before，需配合 --sid")
            p.add_argument("--after", type=int,
                           help="起始绝对块号（含，须 <= --before，需配合 --sid）；也可用 --from-idx")
            p.add_argument("--before", type=int,
                           help="结束绝对块号（含，须 >= --after，需配合 --sid）；也可用 --to-idx")
            p.add_argument("--per", type=int, help="每会话上限，默认 2。指定 --sid 且不分组时默认只受 --limit 限制")
            p.add_argument("--scope", choices=("blocks", "turns", "outputs", "all"), default="blocks",
                           help="检索范围：blocks 块正文 / turns 轮次 / outputs 模型输出段 / all 全部（CLI 默认 blocks）")
            p.add_argument("--group", action="store_const", const="session",
                           help="按会话分组返回命中（无关键词列表模式不支持）")
        if name in ("brief", "handoff", "timeline", "around"):
            p.add_argument("--budget", dest="budget_chars", type=int, help="正文字符预算")
        if name == "brief":
            p.add_argument("--last", type=int, help="最近用户与助手消息各取几条（1..20，默认 5）")
            p.add_argument("--no-actions", action="store_true", help="不包含操作记录，预算全留给对话")
            p.add_argument("--no-background", action="store_true", help="不包含较早背景和压缩摘要")
            p.add_argument("--per-turn", action="store_true", help="每轮仅保留最后一条助手回复")
        if name == "around":
            p.add_argument("around", type=int, metavar="idx", help="中心块号")
            p.add_argument("--before", type=int, help="中心块之前显示的块数（0..49，默认 5）")
            p.add_argument("--after", type=int, help="中心块之后显示的块数（0..49，默认 8）")
        if name == "timeline":
            p.add_argument("idx", nargs="?", type=int, metavar="idx",
                           help="可选中心块号：给出后查看该块前后文（等价于 --around）")
            tg = p.add_mutually_exclusive_group()
            tg.add_argument("--after-idx", type=int, help="只读取该块号之后的新增块（不含该块）")
            tg.add_argument("--around", type=int, metavar="CENTER",
                            help="围绕该中心块号查看前后文（替代 around 命令的推荐写法）")
            p.add_argument("--before", type=int, help="仅围绕中心块时生效：之前显示的块数（0..49，默认 5）")
            p.add_argument("--after", type=int, help="仅围绕中心块时生效：之后显示的块数（0..49，默认 8）")
        if name == "block":
            p.add_argument("idx", nargs="+", help="块号，支持多个（如 378 411 或 378,411）")
            p.add_argument("--decode", action="store_true", help="将 tool_call 的 JSON 参数解析为可读字段")
            g = p.add_mutually_exclusive_group()
            g.add_argument("--offset", type=int, help="块内起始字符位置（默认 0）")
            g.add_argument("--around-pos", type=int, help="从块内该字符位置附近开始读取（与 --offset 互斥）")
        if name == "waste":
            p.add_argument("--min-tokens", type=int, help="估算 token 达到该阈值才计入大返回（默认 2000）")
            p.add_argument("--reason", choices=("all", "large_result", "repeated_read",
                                                "repeated_shell", "repeated_failure", "repeated_injection"),
                           help="只看指定命中原因（--by-tool 视图不支持）")
            vg = p.add_mutually_exclusive_group()
            vg.add_argument("--priority", dest="view", action="store_const", const="priority",
                            help="合并同一块的多个原因，显示核查依据和建议")
            vg.add_argument("--by-tool", dest="view", action="store_const", const="carry",
                            help="按平台与工具汇总全部匹配会话的结果携带量（等价原 carry，不受 12 会话扫描上限约束）")
        if name == "actions":
            p.add_argument("--file", help="匹配文件操作的路径或文件名，搜索命令内容请用 commands --q")
            p.add_argument("--operation", choices=("read", "write", "shell", "other"),
                           help="按操作类型筛选（read / write / shell / other）")
    return root


def build_request(args):
    internal = ("cmd", "json", "lang", "progress", "no_start",
                "exclude_self", "include_self", "q_opt", "term", "from_idx", "to_idx")
    params = {k: v for k, v in vars(args).items() if v is not None and k not in internal}
    cmd = args.cmd
    exclude_self = bool(getattr(args, "exclude_self", False))
    include_self = bool(getattr(args, "include_self", False))
    if "sid" in params and not re.fullmatch(r"[0-9A-Za-z_-]+", params["sid"]):
        raise ValueError("会话 ID 格式不正确")
    if "ws" in params and not params["ws"].strip():
        raise ValueError("--ws 需要工作区路径")
    here = bool(params.pop("here", False))
    if here:
        params.update(ws=os.getcwd(), ws_mode="here")
    elif cmd == "handoff" and (any(k in params for k in ("src", "exclude_sid", "limit", "offset"))
                               or params.get("no_preview")):
        raise ValueError("候选筛选和分页参数只能与 --here 同用")
    if include_self and not (cmd == "handoff" and here):
        raise ValueError("--include-self 仅用于 handoff --here")
    if exclude_self and cmd in ("handoff", "audit") and "ws" not in params:
        raise ValueError("指定单会话时不支持 --exclude-self")
    no_preview = bool(params.pop("no_preview", False))
    evidence_only = bool(params.pop("evidence_only", False))
    if cmd == "handoff":
        if evidence_only and params.get("context_chars"):
            raise ValueError("--evidence-only 与 --context-chars 不能同时指定非零值")
        params.setdefault("context_chars", 0 if evidence_only else 1600)
        if no_preview:
            params["preview"] = 0
    if cmd == "audit":
        if evidence_only and params.get("context_chars"):
            raise ValueError("--evidence-only 与 --context-chars 不能同时指定非零值")
        params.setdefault("context_chars", 0 if evidence_only else 160)
        if "sid" in params and any(k in params for k in (
                "src", "exclude_sid", "days", "from", "to", "status", "limit", "offset", "max_sessions")):
            raise ValueError("单会话审计不支持工作区筛选或分页参数")
        if "status" in params:
            vals = [x.strip() for x in params["status"].split(",") if x.strip()]
            valid = {"verified", "unverified", "contradicted", "stale"}
            if not vals or any(x not in valid for x in vals):
                raise ValueError("--status 仅支持 verified,unverified,contradicted,stale")
            params["status"] = ",".join(vals)
    if cmd == "compare":
        if "sid" not in params and "ws" not in params:
            raise ValueError("compare 需要 --here、--ws 或 --sid 指定比较范围")
        if "ws" in params:
            params.setdefault("max_sessions", 0)  # 复用旧服务时也覆盖整个日期区间。
        if "from" in params or "to" in params:
            if "days" in params or not ("from" in params and "to" in params):
                raise ValueError("--from 与 --to 必须成对出现，不能与 --days 同用")
        else:
            params.setdefault("days", 7)
    if cmd != "compare" and "days" in params and ("from" in params or "to" in params):
        raise ValueError("--days 与 --from/--to 不能同时指定")
    if params.get("from") and params.get("to") and params["from"] > params["to"]:
        raise ValueError("--from 日期不能晚于 --to")
    if "kind" in params:
        allowed = {"user", "assistant"} if cmd == "brief" else set(_KIND_CHOICES)
        vals = _clean_csv(params["kind"])
        if vals:
            if any(v not in allowed for v in vals):
                raise ValueError("--kind 仅支持 %s（逗号分隔）" % ",".join(sorted(allowed)))
            params["kind"] = ",".join(vals)
        else:
            del params["kind"]
    if params.pop("fresh", False) or cmd in ("brief", "handoff", "audit", "around", "timeline"):
        params["fresh"] = 1
    if params.pop("failed", False):
        params["status"] = "failed"
    if "days" in params:
        days = params.pop("days")
        if not 1 <= days <= 36500:
            raise ValueError("--days 必须为 1 到 36500 之间的整数")
        today = date.today()
        params["from"] = (today - timedelta(days=days-1)).isoformat()
        if cmd == "compare":
            params["to"] = today.isoformat()
        if cmd == "search":
            params["time_by"] = "event"
    elif cmd == "search" and ("from" in params or "to" in params):
        params["time_by"] = "event"
    if cmd == "brief":
        if params.pop("no_actions", False):
            params["actions"] = 0
        if params.pop("no_background", False):
            params["background"] = 0
        if params.pop("per_turn", False):
            params["per_turn"] = 1
    if cmd == "search":
        q_opt = getattr(args, "q_opt", None)
        if q_opt is not None:
            if "q" in params and params["q"] != q_opt:
                raise ValueError("位置关键词与 --q 内容不同，请只指定一个")
            params["q"] = q_opt
        from_idx, to_idx = getattr(args, "from_idx", None), getattr(args, "to_idx", None)
        if from_idx is not None or to_idx is not None:
            if "after" in params or "before" in params:
                raise ValueError("--from-idx/--to-idx 与 --after/--before 不能同时指定")
            if from_idx is not None:
                params["after"] = from_idx
            if to_idx is not None:
                params["before"] = to_idx
        if params.get("kind") and params.get("scope", "blocks") not in ("blocks", "all"):
            raise ValueError("--kind 仅支持 --scope blocks 或 all")
    if cmd in ("actions", "commands"):
        term = getattr(args, "term", None)
        if term is not None:
            if "q" in params and params["q"] != term:
                raise ValueError("位置关键词与 --q 内容不同，请只指定一个")
            params["q"] = term
    if cmd == "timeline":
        pos_idx = params.pop("idx", None)
        opt_around = params.get("around")
        if pos_idx is not None and opt_around is not None:
            raise ValueError("timeline 的位置块号与 --around 不能同时指定")
        center = pos_idx if pos_idx is not None else opt_around
        if center is not None:
            if center < 0:
                raise ValueError("中心块号必须为非负整数")
            if "after_idx" in params:
                raise ValueError("timeline 的中心块号与 --after-idx 不能同时指定")
            params["around"] = center
        elif "before" in params or "after" in params:
            raise ValueError("timeline 的 --before/--after 仅在指定中心块号时支持")
    if cmd == "waste" and params.get("view") == "carry":
        if any(k in params for k in ("reason", "min_tokens", "max_sessions")):
            raise ValueError("waste --by-tool 视图按工具汇总全量结果，不支持 --reason、--min-tokens 或 --max-sessions")
    # 排除项统一在 CLI 合并：显式 --exclude-sid、环境变量 TT_EXCLUDE_SID、当前会话。
    # TT_EXCLUDE_SID 只作用于跨会话查询，避免污染 handoff SID 等单会话调用。
    is_multi = _is_multi_cmd(cmd, params)
    manual_excl = _clean_csv(params.get("exclude_sid"))
    auto_excl = []
    if cmd == "handoff" and here and not include_self:
        auto_excl.extend(_self_session_sids())
    if exclude_self:
        own = _self_session_sids()
        if not own:
            raise ValueError("--exclude-self 未能识别当前会话（需要有效的 CODEBUDDY_SESSION_ID、CLAUDE_SESSION_ID 或 CODEX_THREAD_ID）")
        auto_excl.extend(own)
    merged = list(manual_excl)
    for item in auto_excl:
        if item not in merged:
            merged.append(item)
    if is_multi:
        for item in _clean_csv(os.environ.get("TT_EXCLUDE_SID")):
            if item not in merged:
                merged.append(item)
    if merged:
        params["exclude_sid"] = ",".join(merged)
    elif "exclude_sid" in params:
        del params["exclude_sid"]
    if cmd == "handoff" and "ws" in params:
        return "/api/handoff", params
    if cmd == "audit":
        if "sid" in params:
            return "/api/s/%s/audit" % params.pop("sid"), params
        return "/api/audit", params
    if cmd == "images":
        idxs = _parse_block_idxs(params.pop("idx"), 20, label="查询")
        if len(idxs) != 1:
            raise ValueError("API 路径一次只对应一个块号；CLI 会自动逐个查询多个块")
        params.pop("save", None)
        suffix = "blocks/%d/images" % idxs[0]
        n = params.pop("image_index", None)
        if n is not None:
            if n < 0 or n > 9999:
                raise ValueError("--image 必须为 0..9999 的整数")
            params["raw"] = 1
            params["i"] = n
        return "/api/s/%s/%s" % (params.pop("sid"), suffix), params
    if cmd in ("brief", "handoff", "timeline", "around", "tree", "block"):
        suffix = "timeline" if cmd == "around" else cmd
        if cmd == "block":
            idxs = _parse_block_idxs(params.pop("idx"), 50, label="读取")
            if params.pop("decode", False):
                params["decode"] = 1
            if len(idxs) == 1:
                suffix = "blocks/%d" % idxs[0]
            else:
                if "around_pos" in params:
                    raise ValueError("--around-pos 仅支持单块读取")
                suffix = "blocks"
                params["idxs"] = ",".join(str(i) for i in idxs)
        return "/api/s/%s/%s" % (params.pop("sid"), suffix), params
    if cmd == "sessions":
        params.update(fields="title,src,ws,mtime,calls", sort="latest")
    if cmd == "search":
        if "q" not in params:
            if "sid" not in params:
                raise ValueError("不带关键词查询时必须指定 --sid")
        if "offset" in params and params["offset"] < 0:
            raise ValueError("--offset 必须为非负整数")
        if ("after" in params or "before" in params) and "sid" not in params:
            raise ValueError("--after / --before 需要配合 --sid 使用")
        params["sort"] = "latest"
        params.setdefault("per", 0 if "sid" in params and "group" not in params else 2)
    if cmd == "commands":
        params["operation"] = "shell"
        cmd = "actions"
    if cmd == "carry" or (cmd == "waste" and params.get("view") == "carry"):
        cmd = "tools"
        params["view"] = "carry"
    if cmd == "search" and "q" in params and "offset" in params:
        # 关键词翻页走块级精确检索 /api/find（原生支持 offset 与分页 meta）。
        if params.get("group") == "session":
            raise ValueError("关键词 --offset 翻页不支持 --group，请去掉 --group 后翻页")
        if params.get("scope", "blocks") != "blocks":
            raise ValueError("关键词 --offset 翻页仅支持 --scope blocks（块级检索）")
        params.pop("per", None)
        return "/api/find", params
    return "/api/" + cmd, params


def render(doc, cmd, lang="zh"):
    data, meta = doc["data"], doc["meta"]
    if cmd == "handoff":
        return print_handoff(data, meta, lang)
    if cmd == "audit":
        return print_audit(data, meta)
    scope = meta.get("scope", {})
    if scope.get("partial"):
        selected, matched = scope["selected_sessions"], scope["matched_sessions"]
        print("仅查了最近 %d / %d 个匹配会话（%.1f%%）。用 --max-sessions 0 查全部。" %
              (selected, matched, 100 * selected / matched))
    if cmd == "waste" and meta.get("view") == "priority":
        return print_priority(data, meta)
    if cmd == "compare":
        return print_comparison(data, meta)
    if cmd == "block":
        if isinstance(data, list):
            for pos, item in enumerate(data):
                if pos:
                    print()
                print("=== #%d %s ===" % (item["idx"], item["label"]))
                _print_block(item)
        else:
            _print_block(data)
        return
    if cmd == "brief":
        print("%s · %s · %s" % (data["src"], data["title"], data["sid"]))
        print("最近块 #%s · 最近压缩 %s" % (meta["last_idx"], meta["last_compaction"]))
        if "user_count" in meta and (meta["truncated_rows"] or
                                     max(meta["user_count"], meta["reply_count"]) > meta["last"]):
            last = meta["last"]
            hints = []
            if max(meta["user_count"], meta["reply_count"]) > last:
                hints.append("用 --last N 调整条数（最多 20）")
            if meta["truncated_rows"]:
                hints.append("%d 条截短，用 --budget N 调整字数或按块号回查" % meta["truncated_rows"])
            print("用户 %d/%d 条 · 助手 %d/%d 条%s%s" % (
                min(last, meta["user_count"]), meta["user_count"],
                min(last, meta["reply_count"]), meta["reply_count"],
                "（按轮取末条助手回复）" if meta.get("per_turn") else "",
                " · " + " · ".join(hints) if hints else ""))
        if not meta["tool_results"]:
            print("未观察到工具返回，执行结果待核实。")
        for key, title in (("dialogue", "近期对话"), ("actions", "操作记录"), ("background", "较早背景")):
            if data[key]:
                print("\n" + title)
                print_messages(data[key])
        return
    if cmd in ("around", "timeline"):
        print_messages(data)
        print("下一次 --after-idx %d" % meta["next_after_idx"])
        return
    if cmd == "carry" and meta.get("date_basis") == "session_mtime":
        print("按会话修改日圈选整段会话（%s ~ %s · 全量 %d 个会话，不受 12 会话上限约束）" %
              (meta.get("from") or "最早", meta.get("to") or "今天", meta.get("sessions", 0)))
    for r in data:
        if cmd == "sessions":
            print("%s · %s · %s · %s" % (r["id"], r["src"], r["title"], r["ws"]))
        elif cmd == "search":
            for m in r.get("matches", [r]):
                idx = m.get("block_idx", m.get("idx"))
                ref = "#%s" % idx if idx is not None else "seq=%s" % m.get("seq")
                cnt = " [%d 处]" % m["count"] if m.get("count", 1) > 1 else ""
                print("%s %s %s%s  %s" % (r["sid"], ref, m["label"], cnt, m["snippet"]))
        elif cmd in ("actions", "commands"):
            print("%s #%d %s [%s/%s]%s %s\n%s" % (
                r["sid"], r["idx"], r["tool"], r["status"], r["status_basis"], execution_label(r),
                r["command"] or ", ".join(r["files"]),
                r.get("execution", {}).get("final_snippet", r["result_snippet"])))
        elif cmd == "waste":
            print("%s #%d %s%s · ≈%d token·次 · %s" % (r["sid"], r["idx"], r["reason"],
                  "（压缩后重读）" if r["after_compaction"] else "", r["usage_carry_tokens"], r["target"]))
        elif cmd == "carry":
            print("%s %s · %d 次结果 · ≈%d token·次 · 最大块 %s #%d · %s" %
                  (r["src"], r["tool"], r["results"], r["usage_carry_tokens"], r["sid"], r["idx"], r["coverage"]))
        elif cmd == "tree":
            print("%s%s [%s] %s  in=%d out=%d" % ("  "*r["depth"], r["sid"],
                                                   r["basis"], r["title"], r["pin"], r["pout"]))
    if cmd == "tree":
        print("关系覆盖 %s" % meta["coverage"])
        print("合计 " + json.dumps(meta["totals"], ensure_ascii=False))
    if not data:
        print("没有匹配记录")
    if cmd == "search" and (meta.get("next") or meta.get("has_more")) and "offset" in meta and meta.get("limit"):
        if meta.get("mode") == "list":
            print("下一页可加 --offset %d（共 %d 块）。" % (
                meta["offset"] + meta["limit"], meta.get("total", 0)))
        else:
            hits_note = "，%d 处匹配" % meta["total_hits"] if meta.get("total_hits") else ""
            print("下一页可加 --offset %d（共 %d 块命中%s）。" % (
                meta["offset"] + meta["limit"], meta.get("total", 0), hits_note))
    elif cmd == "search" and meta.get("capped_sessions") and meta.get("per_session"):
        print("搜索触及上限，可调大每会话条数 --per 和总条数 --limit（块级翻页可加 --offset 0）。")
    elif cmd == "search" and meta.get("truncated"):
        print("结果受限，可调整 --limit 或缩小查询范围（块级翻页可加 --offset 0）。")
    elif meta.get("next") or meta.get("has_more") or meta.get("truncated") or meta.get("capped_sessions"):
        print("结果受限，可调整 --limit 或缩小查询范围。")


def _print_block(data):
    decoded = data.get("decoded")
    if isinstance(decoded, dict):
        for key, value in decoded.items():
            if isinstance(value, str):
                if "\n" in value:
                    print("%s:\n%s" % (key, value))
                else:
                    print("%s: %s" % (key, value))
            else:
                print("%s: %s" % (key, json.dumps(value, ensure_ascii=False)))
        return
    if data.get("decoded_skipped"):
        print("（参数过大，未自动解转义，可加 --limit 增大上限）")
    print(data["text"])
    if not data["eof"]:
        print("下一片 --offset %d" % (data["offset"] + data["limit"]))


def print_comparison(data, meta):
    from core.cost_text import comparison_rows, comparison_notes
    before, after = data["before"], data["after"]
    print("前期 %s 至 %s  →  观察期 %s 至 %s" % (before["from"], before["to"], after["from"], after["to"]))
    scope = meta["scope"]
    print("两期共选 %d / %d 个会话 · 前期 %d 个 · 观察期 %d 个" % (
        scope["selected_sessions"], scope["matched_sessions"], before["sessions"], after["sessions"]))
    if scope["partial"] and not (before["calls"] and after["calls"]):
        print("样本未覆盖两期调用，显示为 0 的一侧可能被会话上限截掉。")
    for title, left, right, diff in comparison_rows(data):
        print("%s  %s → %s  （差值 %s）" % (title, left, right, diff))
    for name, p in (("前期", before), ("观察期", after)):
        for row in p["retry_evidence"][:3]:
            print("  %s %s  #%d 失败 → #%d 重试 [%s]" %
                  (name, row["sid"], row["failed_idx"], row["retry_idx"], row["retry_status"]))
        if p["retries"] > 3:
            print("  当前只展示 3 条重试，--json 可查更多。")
    print(comparison_notes(data, meta))


def print_priority(rows, meta):
    from core.cost_text import REASONS, label, limits, top_summary
    reason = meta.get("reason", "all")
    summary = meta.get("filtered", meta)
    if reason != "all" and "filtered" not in meta:
        # 旧版服务按原因筛选行，但累计值仍按全部原因返回。
        info = meta.get("by_reason", {}).get(reason, {})
        summary = dict(observations=meta["total"], unique_blocks=meta["total"],
                       usage_carry_tokens=info.get("usage_carry_tokens", 0))
    scope = meta.get("scope", {})
    heading = "所选 %d 个会话" % scope.get("selected_sessions", 1)
    if reason != "all":
        heading += " · 当前筛选 " + REASONS[reason]
    print("%s · %d 次命中 · %d 个不同块 · 其中 %d 个跨压缩边界 · 累计约 %s token·次" %
          (heading, summary["observations"], summary["unique_blocks"], meta["after_compaction"],
           format(summary["usage_carry_tokens"], ",")))
    for group, title in (("sessions", "会话"), ("tools", "工具")):
        top = top_summary(meta, group)
        if top:
            print("%s（按 token·次）  %s" % (title, top))
    if summary.get("repeated_reads") or summary.get("reads_after_compaction"):
        print("重复读取  同一压缩区间 %d 块 · 跨压缩 %d 块，可能需要恢复上下文" %
              (summary["repeated_reads"], summary["reads_after_compaction"]))
    if reason == "all":
        _print_waste_totals(meta)
    else:
        print("所选会话全部原因合计 %d 次命中，约 %s token·次" %
              (meta["observations"], format(meta["usage_carry_tokens"], ",")))
    if not rows:
        print("本页无匹配记录" if meta["total"] else "没有符合当前条件的记录")
    for row in rows:
        tool_tag = (" · " + row["tool"]) if row.get("tool") else ""
        print("\n%s #%d%s · %s · ≈%s token·次" %
              (row["sid"], row["idx"], tool_tag, label(row), format(row["usage_carry_tokens"], ",")))
        print("  " + row["basis"])
        print("  " + row["suggestion"])
        print("  回查  tt around %s %d" % (row["sid"], row["idx"]))
    if meta.get("next"):
        print("保留当前筛选并加 --offset %d 继续。" % (meta["offset"] + meta["limit"]))
    print(limits(meta))


def _print_waste_totals(meta):
    from core.cost_text import injection_summary, other_large_summary, reason_summary
    rs = reason_summary(meta)
    if rs:
        print("按原因：" + rs)
    if meta.get("session_pin"):
        extra = "（高于实测输入，系压缩边界未知或估算偏高所致）" if meta.get("carry_exceeds_pin") else ""
        print("对照实测总输入：%s token%s" % (format(meta["session_pin"], ","), extra))
    inj_s = injection_summary(meta)
    if inj_s:
        print("重复注入汇总：" + inj_s)
    other_s = other_large_summary(meta)
    if other_s:
        print("另有未计入清单的大块：" + other_s)


def _claim_ref_label(row):
    if "part" in row:
        return "分片 %d #%d" % (row["part"], row["idx"])
    return " → ".join("#%d" % i for i in row.get("refs") or ())


def print_audit(data, meta):
    labels = {"verified": "已印证", "unverified": "未见印证",
              "contradicted": "与记录矛盾", "stale": "已过期"}
    types = {"test": "测试", "build": "构建", "ci": "CI",
             "push": "推送", "commit": "提交", "deploy": "部署/发布"}

    def _print_claims(rows):
        for c in rows:
            ev = " · 证据 " + " ".join("#%d" % i for i in c["evidence_refs"]) if c.get("evidence_refs") else ""
            retry = " · 此前失败 " + " ".join("#%d" % i for i in c["retry_refs"]) if c.get("retry_refs") else ""
            print("  [%s] %s · %s  %s" % (labels.get(c["status"], c["status"]),
                                          types.get(c["type"], c["type"]),
                                          _claim_ref_label(c), c["text"]))
            print("    依据：%s%s%s" % (c["reason"], ev, retry))

    if data["mode"] == "empty":
        print("未找到符合条件的声明记录。")
        if meta.get("truncated") and meta.get("next_offset") is not None:
            print("仅检查了前 %d 个会话（共匹配 %d 个），可加 --offset %d 继续。"
                  % (meta["audited_sessions"], meta["matched_sessions"], meta["next_offset"]))
        return
    if data["mode"] == "audit":
        s = data["summary"]
        print("%s · %s · %d 条声明（已印证 %d · 未见印证 %d · 矛盾 %d · 过期 %d）"
              % (data["src"], data["sid"], s["total"], s["verified"],
                 s["unverified"], s["contradicted"], s["stale"]))
        if data.get("evidence_scope") == "main_part_only":
            print("范围：多分片会话，操作证据仅来自主分片。")
        if not data["claims"]:
            print("最近一轮答复未识别到待核验的完成声明。")
        else:
            _print_claims(data["claims"])
        return
    s = data["summary"]
    print("匹配 %d 个会话 · 已检查 %d 个 · 命中 %d 个会话 · %d 条声明（已印证 %d · 未见印证 %d · 矛盾 %d · 过期 %d）"
          % (meta["matched_sessions"], meta["audited_sessions"], len(data["sessions"]),
             s["total"], s["verified"], s["unverified"], s["contradicted"], s["stale"]))
    for item in data["sessions"]:
        try:
            stamp = datetime.fromtimestamp(item["mtime"]).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = "时间未知"
        extra = " · 仅主分片证据" if item.get("evidence_scope") == "main_part_only" else ""
        print("\n%s · %s · %s%s" % (stamp, item["src"], item["sid"], extra))
        _print_claims(item["claims"])
    if meta.get("truncated") and meta.get("next_offset") is not None:
        print("\n未全部检查，继续请在原命令中加 --offset %d。" % meta["next_offset"])


def print_handoff(data, meta, lang="zh"):
    en = lang == "en"
    if data["mode"] == "empty":
        print("No matching public session in this workspace." if en else "当前工作区没有匹配的公开会话。")
        print("Check the project directory and filters, or try the offline example." if en else
              "请核对当前项目目录与筛选条件。也可以先体验离线示例。")
        print("  tt demo --handoff" + (" --lang en" if en else ""))
        return
    if data["mode"] == "candidates":
        if en:
            from core.handoff_en import ACTIONS, GOALS, REASONS
        heading = ("Workspace matches %d · showing %d. Choose one with tt handoff SID --lang en" if en else
                   "工作区有 %d 个候选，本页列出 %d 个。复制对应命令查看交接单。")
        print(heading % (meta["matched_sessions"], len(data["candidates"])))
        budget = meta.get("context_chars")
        flags = " --lang en" if en else ""
        if budget == 0:
            flags += " --evidence-only"
        elif budget is not None and budget != 1600:
            flags += " --context-chars %d" % budget
        if not data["candidates"]:
            print("Start over with --offset 0." if en else "已超出候选范围，用 --offset 0 返回首页。")
        for row in data["candidates"]:
            try:
                stamp = datetime.fromtimestamp(row["mtime"]).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError, OverflowError, OSError):
                stamp = "Unknown time" if en else "时间未知"
            last = row["last"]
            if en:
                detail = ("Latest %s #%d" % (ACTIONS.get(last["label"], "tool"), last["idx"])
                          if last else "No tool record")
                reason = REASONS.get(row["reason"], "Review this candidate")
            else:
                if last:
                    detail = "最近 %s #%d" % (last["label"], last["idx"])
                elif row.get("source_bytes"):
                    mb = row["source_bytes"] / (1024.0 * 1024.0)
                    sz = ("%.1f MB" % mb) if mb >= 0.1 else ("%d KB" % max(1, row["source_bytes"] // 1024))
                    detail = "%s · %d 次调用" % (sz, row.get("calls") or 0)
                else:
                    detail = "无工具记录"
                reason = row["reason"]
            if row.get("topic"):
                topic = GOALS.get(row["topic"], "Review request") if en else row["topic"]
                reason = topic + " · " + reason
            preview = {} if en else row.get("preview", {})
            title = " · " + preview["title"] if preview.get("title") else ""
            print("%s · %s%s" % (stamp, row["src"], title))
            for pos, request in enumerate(preview.get("requests", [])):
                label = "此前" if pos else ("主分片" if preview.get("main_part_only") else "最近请求")
                print("  %s #%d  %s" % (label, request["idx"], request["text"]))
            print("  %s · %s" % (detail, reason))
            if re.fullmatch(r"[0-9A-Za-z_][0-9A-Za-z_-]*", row["sid"]):
                print("  tt handoff %s%s" % (row["sid"], flags))
            else:
                print("  Invalid session ID" if en else "  会话 ID 格式异常，无法生成接手命令")
        if meta["next_offset"] is not None:
            print(("For the next page, add --offset %d" if en else "下一页在原命令中使用 --offset %d") % meta["next_offset"])
        return
    from core.handoff_text import sheet
    print(sheet(data, meta, en=en))


def execution_label(item):
    refs = " → #%d" % item["result_idx"] if item.get("result_idx") is not None else ""
    run = item.get("execution")
    if not run:
        return refs
    steps = run["steps"][1:]
    refs += "".join(" → #%d" % idx for step in steps
                    for idx in (step["idx"], step["result_idx"]) if idx is not None)
    state = {"pending": "未见最终结果", "ambiguous": "编号关联有歧义"}.get(run["state"], "进程结果待核实")
    if run["state"] == "exited":
        state = "进程退出码 %d" % run["exit_code"]
    if run["state"] == "reported":
        state = "后台输出已返回"
        if run["reported_exit"] is not None:
            state += "，脚本输出 EXIT=%d" % run["reported_exit"]
    if any(s["via"] == "session_hint" for s in steps):
        state += "，进程编号来自脚本提示"
    return "%s [%s]" % (refs, state)


def print_messages(items):
    for item in items:
        status = " [%s/%s]" % (item["status"], item["status_basis"]) if "status" in item else ""
        if item.get("result_has_failure"):
            status += " [结果含失败信息]"
        status += execution_label(item)
        origin = item.get("origin")
        label = item.get("tool") or (origin if origin and origin != "other" else item["kind"])
        text = item["text"]
        if item.get("execution") and text.startswith(label + "\n"):
            text = text[len(label)+1:]
        print("#%d %s%s  %s" % (item["idx"], label, status, text))


def main(argv=None):
    root = parser()
    args = root.parse_args(argv)
    try:
        if args.cmd == "wait":
            return _wait(args)
        if args.cmd == "relay":
            return _relay(args)
        if args.cmd == "mcp":
            from core.mcp import serve
            if args.demo:
                if args.with_wait:
                    root.error("--with-wait 需要 --sid")
                return serve(None, None)
            if not re.fullmatch(r"[0-9A-Za-z_-]+", args.sid):
                raise ValueError("会话 ID 格式不正确")
            port = _env_port()
            token = os.environ.get("TRACE_TOKEN", "")
            no_start = getattr(args, "no_start", False)
            return serve(args.sid, lambda path, params: fetch(path, params, port, token, no_start=no_start),
                         wait_reader=_wait_reader(port, token, start=not no_start) if args.with_wait else None)
        if args.cmd == "demo":
            if args.html is not None and (not args.html or args.handoff or args.relay or args.json
                                          or args.svg is not None or args.block is not None):
                root.error("--html 需要文件名，且仅可与 --lang 组合")
            if args.relay and (args.handoff or args.svg or args.block is not None):
                root.error("--relay 仅可与 --json 和 --lang 组合")
            if args.handoff and (args.svg or args.block is not None):
                root.error("--handoff 仅可与 --json 和 --lang 组合")
            if args.svg and (args.json or args.block is not None):
                root.error("--svg cannot be combined with --block or --json")
            from core import demo
            return demo.run(args)
        if args.cmd == "images":
            return _run_images(args)
        path, params = build_request(args)
        port = _env_port()
        doc = fetch(path, params, port, os.environ.get("TRACE_TOKEN", ""),
                    no_start=getattr(args, "no_start", False),
                    scan=args.cmd in ("actions", "commands", "waste", "carry", "compare"),
                    progress=getattr(args, "progress", None),
                    notify_slow=(getattr(args, "progress", None) is not False))
        # 旧服务可能忽略筛选参数并返回全库结果。拒绝把它当成本次查询。
        if (args.cmd == "search" and "time_by" not in doc["meta"]
                or args.cmd == "waste" and args.view == "priority" and doc["meta"].get("view") != "priority"
                or args.cmd == "compare" and (not isinstance(doc["data"], dict)
                    or not {"before", "after", "delta"}.issubset(doc["data"]))
                or args.cmd == "handoff" and (not isinstance(doc["data"], dict)
                    or doc["data"].get("mode") not in ("handoff", "candidates", "empty"))
                or args.cmd == "audit" and (not isinstance(doc["data"], dict)
                    or doc["data"].get("mode") not in ("audit", "audit_list", "empty"))
                or args.cmd == "sessions" and doc["meta"].get("sort") != "latest"
                or (args.cmd == "carry" or (args.cmd == "waste" and args.view == "carry")) and not doc["meta"].get("estimated")
                or args.cmd == "brief" and any(k in params for k in ("actions", "background", "per_turn", "kind"))
                    and "actions_included" not in doc["meta"]
                or args.cmd == "block" and "idxs" in params and not isinstance(doc["data"], list)
                or (params.get("exclude_sid") and "excluded_sids" not in doc["meta"])):
            raise RuntimeError("当前服务不支持这些筛选条件，请从新版启动器重新启动服务")
        if path == "/api/find" and getattr(args, "per", None) is not None:
            print("提示：关键词 --offset 翻页按块全局分页，已忽略 --per", file=sys.stderr)
        has_explicit_excl = bool(
            getattr(args, "exclude_sid", None)
            or (_is_multi_cmd(args.cmd, params) and _clean_csv(os.environ.get("TT_EXCLUDE_SID"))))
        if has_explicit_excl and doc["meta"].get("excluded_sids") == []:
            print("提示：--exclude-sid / TT_EXCLUDE_SID 未匹配到任何公开会话（--json 可见 meta.excluded_sids）", file=sys.stderr)
        if args.json:
            print(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
        else:
            if args.cmd == "handoff" and doc["data"]["mode"] == "candidates":
                # 旧服务未回传预算。复制候选命令时仍须保留纯证据选择。
                doc["meta"].setdefault("context_chars", params["context_chars"])
            render_cmd = "carry" if (args.cmd == "waste" and getattr(args, "view", None) == "carry") else args.cmd
            render(doc, render_cmd, getattr(args, "lang", "zh"))
        return 0
    except KeyboardInterrupt:
        print("已取消本次查询。", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print("tt 查询失败，%s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
