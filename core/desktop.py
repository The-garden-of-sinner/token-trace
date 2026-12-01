"""Linux 桌面启动器。按服务启动时的源码指纹决定是否复用进程。"""
import hashlib
import http.client
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parent.parent
SOURCE_HEADER = "X-Token-Trace-Source"


def runtime_files():
    files = [ROOT / name for name in ("trace_server.py", "gen_trace.py", "pricing.py")]
    for directory in ("core", "sources"):
        files.extend(sorted((ROOT / directory).glob("*.py")))
    version = ROOT / "VERSION"
    if not version.is_file():
        version = ROOT / "scripts" / "VERSION"
    if version.is_file():
        files.append(version)
    return files


def source_digest():
    digest = hashlib.sha256()
    for path in runtime_files():
        digest.update(str(path.relative_to(ROOT)).encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def request(port, token, method, path, timeout=3):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Authorization": "Bearer " + token} if token else {}
        conn.request(method, path, headers=headers)
        res = conn.getresponse()
        if res.status != 200 or not (res.getheader("Server") or "").startswith("TokenTrace/"):
            raise RuntimeError("端口 %d 未通过 Token 轨迹服务校验（HTTP %d），请检查端口和访问令牌。"
                               % (port, res.status))
        if path == "/health" and res.read(3) != b"ok":
            raise RuntimeError("端口 %d 的健康检查响应异常。" % port)
        return res.getheader(SOURCE_HEADER, "")
    finally:
        conn.close()


def probe(port, token, timeout=3):
    try:
        return request(port, token, "GET", "/health", timeout)
    except ConnectionRefusedError:
        return None


def stop_previous(port, token):
    request(port, token, "POST", "/shutdown")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            # 收到关停回执后只等监听端口释放。退出中的 HTTP 线程可能只发出响应头。
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                pass
        except ConnectionRefusedError:
            return
        except (ConnectionResetError, socket.timeout):
            pass
        time.sleep(0.025)
    raise RuntimeError("旧实例未释放端口 %d。" % port)


def ensure_service(port, token):
    # 在同一 checkout 同时双击只会重启一次。锁随启动器退出释放，无需写 PID 文件。
    import fcntl
    fd = os.open(str(ROOT), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        wanted = source_digest()
        try:
            running = probe(port, token)
        except socket.timeout:
            # 较早版本的探活会等索引锁。长扫描期间给它一次确认身份的机会。
            running = probe(port, token, timeout=15)
        if running == wanted:
            return
        if running is not None:
            for path in runtime_files():
                if path.suffix == ".py":
                    compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
        with open(os.environ.get("TRACE_LOG") or os.devnull, "ab") as log:
            if running is not None:
                stop_previous(port, token)
            child = subprocess.Popen([sys.executable, "-B", str(ROOT / "trace_server.py"),
                                      "--port", str(port)], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=log, start_new_session=True)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError("服务启动失败，可设置 TRACE_LOG 查看启动日志。")
            running = probe(port, token)
            if running is not None:
                if running == wanted or running == source_digest():
                    return
                raise RuntimeError("运行源码与启动时不一致，请再次打开桌面图标。")
            time.sleep(0.025)
        raise RuntimeError("服务未在预期时间内开始监听端口 %d。" % port)
    finally:
        os.close(fd)


def main():
    port = int(os.environ.get("TRACE_PORT") or 8765)
    token = os.environ.get("TRACE_TOKEN") or ""
    ensure_service(port, token)
    base = "http://127.0.0.1:%d/" % port
    if os.environ.get("TRACE_NO_BROWSER") != "1":
        params = {"_desktop": "1"}
        if token:
            params["token"] = token
        subprocess.Popen(["xdg-open", base + "?" + urlencode(params)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    print("Token 轨迹服务可连接 %s" % base)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, SyntaxError, RuntimeError, http.client.HTTPException) as exc:
        sys.exit("Token 轨迹启动失败：%s" % exc)
