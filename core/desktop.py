"""通用 loopback 探活、版本比较，以及 Linux 桌面启动器。"""
import os
import sys
import time


# 用字符串路径而非 pathlib.Path：CLI 每次启动都要导入 desktop，pathlib 会额外拉入
# urllib.parse 等模块（约 10 ms）；运行期只用得到拼接与哈希。
ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SOURCE_HEADER = "X-Token-Trace-Source"
_QUERY_SAFE = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~")


def _quote_query(value):
    """与 urllib.parse.quote_plus 等价的 UTF-8 百分号编码。"""
    data = value if isinstance(value, bytes) else str(value).encode("utf-8")
    return "".join(chr(b) if b in _QUERY_SAFE else ("+" if b == 32 else "%%%02X" % b) for b in data)


def _encode_query(params):
    return "&".join("%s=%s" % (_quote_query(k), _quote_query(v)) for k, v in params.items())


def version_key(text):
    """版本号折成 ((主版本四元组), 正式版权重)——字符串比会把 1.4.10 判成小于 1.4.9。

    预发布后缀（-exp / -rc1）不参与数字比较，改用独立权重位：同数字的正式版
    严格大于预发布版。旧实现按 [.+-] 切，"2.0.0-exp" 得 4 元组而 "2.0.0" 得
    3 元组，Python 里 (2,0,0) > (2,0,0,0) 为 False，预发布用户查不到同名正式版。
    """
    import re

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


def runtime_files():
    files = [os.path.join(ROOT, name) for name in ("trace_server.py", "gen_trace.py", "pricing.py")]
    for directory in ("core", "server", "sources"):
        sub = os.path.join(ROOT, directory)
        if os.path.isdir(sub):
            files.extend(os.path.join(sub, name) for name in sorted(os.listdir(sub)) if name.endswith(".py"))
    version = os.path.join(ROOT, "VERSION")
    if not os.path.isfile(version):
        version = os.path.join(ROOT, "scripts", "VERSION")
    if os.path.isfile(version):
        files.append(version)
    return files


def source_digest():
    import hashlib

    digest = hashlib.sha256()
    for path in runtime_files():
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        # 源码目录用 scripts/VERSION，wheel 安装包把它放在包根 VERSION；
        # 两者内容相同，按同一逻辑路径参与指纹，避免本机 CLI 误报源码不一致。
        if rel in ("VERSION", "scripts/VERSION"):
            rel = "VERSION"
        digest.update(rel.encode("utf-8") + b"\0")
        with open(path, "rb") as source:
            digest.update(hashlib.sha256(source.read()).digest())
    return digest.hexdigest()


def _auth_req(path, token):
    """ASCII 令牌走 Authorization: Bearer；含非 ASCII（如中文）时回退 URL 编码 ?token=。

    http.client 按 latin-1 编码请求头，而服务端按 UTF-8 对比 Authorization；
    直接发非 ASCII 头会抛 UnicodeEncodeError 或编码错位。本机 127.0.0.1 路由已
    剥离日志查询串并全端点接受 ?token=。
    """
    if not token:
        return path, {}
    if all(ord(ch) < 128 for ch in token):
        return path, {"Authorization": "Bearer " + token}
    sep = "&" if "?" in path else "?"
    return path + sep + _encode_query({"token": token}), {}


def request(port, token, method, path, timeout=3, with_version=False):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        req_path, headers = _auth_req(path, token)
        conn.request(method, req_path, headers=headers)
        res = conn.getresponse()
        if res.status != 200 or not (res.getheader("Server") or "").lower().startswith("tokentrace/"):
            raise RuntimeError("端口 %d 未通过 Token 轨迹服务校验（HTTP %d），请检查端口和访问令牌。"
                               % (port, res.status))
        if path == "/health" and res.read(3) != b"ok":
            raise RuntimeError("端口 %d 的健康检查响应异常。" % port)
        digest = res.getheader(SOURCE_HEADER, "")
        if with_version:
            version = res.getheader("Server").split("/", 1)[1].split()
            return (version[0] if version else ""), digest
        return digest
    finally:
        conn.close()


def probe(port, token, timeout=3, allow_reset=False):
    try:
        return request(port, token, "GET", "/health", timeout)
    except ConnectionRefusedError:
        return None
    except (ConnectionResetError, BrokenPipeError):
        if allow_reset:
            return None
        raise


def _open_browser(port, token):
    import subprocess

    if os.environ.get("TRACE_NO_BROWSER") == "1":
        return False
    base = "http://127.0.0.1:%d/" % port
    url = base + ("?" + _encode_query({"token": token}) if token else "")
    try:
        subprocess.Popen(["xdg-open", url], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except OSError:
        return False


def _bind_listen_socket(port):
    """在拉起后端前抢先监听端口，使浏览器可并行弹出而绝不触发 ERR_CONNECTION_REFUSED。"""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(64)
        sock.set_inheritable(True)
        return sock
    except OSError:
        sock.close()
        return None


def stop_previous(port, token):
    import socket

    request(port, token, "POST", "/shutdown")
    deadline = time.monotonic() + 10
    # Windows 对已关闭的回环端口要约 2 秒才返回 WSAECONNREFUSED；0.25 秒会一直超时误判未释放。
    connect_timeout = 3.0 if os.name == "nt" else 0.25
    while time.monotonic() < deadline:
        try:
            # 收到关停回执后只等监听端口释放。退出中的 HTTP 线程可能只发出响应头。
            with socket.create_connection(("127.0.0.1", port), timeout=connect_timeout):
                pass
        except ConnectionRefusedError:
            return
        except (ConnectionResetError, socket.timeout):
            pass
        time.sleep(0.025)
    raise RuntimeError("旧实例未释放端口 %d。" % port)


def cmd_stop(port, token):
    """只停止指定端口通过身份校验的 Token 轨迹实例，不按进程名发送信号。"""
    import http.client

    url = "http://127.0.0.1:%d/" % port
    h_path, h_headers = _auth_req("/health", token)
    s_path, s_headers = _auth_req("/shutdown", token)
    # 先探活确认 Server 头来自 TokenTrace/，避免向占用同端口的其它服务盲发 POST /shutdown。
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", h_path, headers=h_headers)
        res = conn.getresponse()
        res.read()
        probe_status = res.status
        probe_server = res.getheader("Server") or ""
    except (OSError, http.client.HTTPException):
        print("未连接到端口 %d 上的 Token 轨迹服务" % port)
        return 0
    finally:
        conn.close()
    if not probe_server.lower().startswith("tokentrace/"):
        print("端口 %d 被其它服务占用（不是 Token 轨迹），已取消停止操作。" % port, file=sys.stderr)
        return 1
    if probe_status != 200:
        print("端口 %d 停止失败（HTTP %d），请检查端口和访问令牌。" % (port, probe_status), file=sys.stderr)
        return 1
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("POST", s_path, headers=s_headers)
        res = conn.getresponse()
        res.read()
        status = res.status
        server = res.getheader("Server") or ""
    except (OSError, http.client.HTTPException):
        print("未连接到端口 %d 上的 Token 轨迹服务" % port)
        return 0
    finally:
        conn.close()
    if status == 200 and server.lower().startswith("tokentrace/"):
        print("Token 轨迹服务已停止（%s）" % url)
        return 0
    print("端口 %d 停止失败（HTTP %d），请检查端口和访问令牌。" % (port, status), file=sys.stderr)
    return 1


def cmd_status(port, token):
    """探活并要求响应头来自 Token 轨迹，避免端口被其它程序占用时误判。"""
    import http.client

    url = "http://127.0.0.1:%d/" % port
    a_path, a_headers = _auth_req("/api/health", token)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", a_path, headers=a_headers)
        res = conn.getresponse()
        res.read()
        status = res.status
        server = res.getheader("Server") or ""
    except (OSError, http.client.HTTPException):
        print("未连接到端口 %d 上的 Token 轨迹服务（可用 TRACE_NO_BROWSER=1 ./start.sh 启动）。" % port,
              file=sys.stderr)
        return 1
    finally:
        conn.close()
    is_tt = server.lower().startswith("tokentrace/")
    if status == 200 and is_tt:
        print("Token 轨迹服务正在运行（%s）" % url)
        return 0
    if is_tt:
        print("Token 轨迹服务响应异常（HTTP %d），请检查端口和访问令牌（TRACE_TOKEN）。" % status,
              file=sys.stderr)
        return 1
    print("端口 %d 被其它服务占用（不是 Token 轨迹），未确认服务状态。" % port, file=sys.stderr)
    return 1


def _check_replacement_access():
    """受限客户端可查询现有服务，但不能用缺少目录权限的进程替换它。"""
    from pathlib import Path

    home = os.environ.get("WORKBUDDY_HOME") or (Path.home() / ".workbuddy")
    projects = Path(home) / "projects"
    try:
        projects.stat()
    except FileNotFoundError:
        return  # 未安装 WorkBuddy 的机器仍可正常升级。
    except PermissionError:
        pass
    else:
        if projects.is_dir() and os.access(projects, os.R_OK | os.X_OK):
            return
    raise RuntimeError("当前启动环境不能读取 WorkBuddy 项目目录，已保留运行中的服务。"
                       "请从原来可读取该目录的桌面环境打开新版启动器。")


def ensure_service(port, token, open_early=False, reuse_running=False):
    # 在同一 checkout 同时双击只会重启一次。锁随启动器退出释放，无需写 PID 文件。
    import fcntl
    import socket
    import subprocess
    fd = os.open(str(ROOT), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            running = probe(port, token)
        except socket.timeout:
            # 较早版本的探活会等索引锁。长扫描期间给它一次确认身份的机会。
            running = probe(port, token, timeout=15)
        if reuse_running and running is not None:
            return False
        wanted = None
        if running is not None:
            wanted = source_digest()
            if running == wanted:
                return False
            _check_replacement_access()
            for path in runtime_files():
                if path.endswith(".py"):
                    with open(path, "rb") as source:
                        compile(source.read(), path, "exec", dont_inherit=True)
        listen_sock = None
        with open(os.environ.get("TRACE_LOG") or os.devnull, "ab") as log:
            if running is not None:
                stop_previous(port, token)
            listen_sock = _bind_listen_socket(port)
            cmd = [sys.executable, "-B", os.path.join(ROOT, "server", "__main__.py"), "--port", str(port)]
            popen_kw = dict(cwd=str(ROOT), stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log, start_new_session=True)
            if listen_sock is not None:
                cmd.extend(["--listen-fd", str(listen_sock.fileno())])
                popen_kw["pass_fds"] = (listen_sock.fileno(),)
            try:
                child = subprocess.Popen(cmd, **popen_kw)
            finally:
                if listen_sock is not None:
                    listen_sock.close()
        opened = False
        if open_early and listen_sock is not None:
            # 监听套接字已就绪，立即与后端初始化并行弹出浏览器，浏览器首包将展示加载动画。
            opened = _open_browser(port, token)
        if wanted is None:
            wanted = source_digest()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError("服务启动失败，可设置 TRACE_LOG 查看启动日志。")
            try:
                running = probe(port, token, timeout=min(3.0, max(0.2, deadline - time.monotonic())),
                                allow_reset=True)
            except socket.timeout:
                running = None
            if running is not None:
                if running == wanted or running == source_digest():
                    return opened
                raise RuntimeError("运行源码与启动时不一致，请再次打开桌面图标。")
            time.sleep(0.015)
        raise RuntimeError("服务未在预期时间内开始监听端口 %d。" % port)
    finally:
        os.close(fd)


def main():
    port = int(os.environ.get("TRACE_PORT") or 8765)
    if not 1 <= port <= 65535:
        raise ValueError("TRACE_PORT 必须在 1..65535 之间（当前：%d）" % port)
    token = os.environ.get("TRACE_TOKEN") or ""
    if "\r" in token or "\n" in token:
        raise ValueError("TRACE_TOKEN 不能包含换行符")
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "stop":
        raise SystemExit(cmd_stop(port, token))
    if action == "status":
        raise SystemExit(cmd_status(port, token))
    opened = ensure_service(port, token, open_early=(os.environ.get("TRACE_NO_BROWSER") != "1"))
    base = "http://127.0.0.1:%d/" % port
    if not opened:
        _open_browser(port, token)
    print("Token 轨迹服务可连接 %s" % base)


if __name__ == "__main__":
    import http.client

    try:
        main()
    except (OSError, ValueError, SyntaxError, RuntimeError, http.client.HTTPException) as exc:
        sys.exit("Token 轨迹启动失败：%s" % exc)
