"""Windows 单文件入口。只有桌面启动或显式 shortcut 才部署到用户目录。"""
import base64
import http.client
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

from core import cli, desktop


class RegistrationError(RuntimeError):
    """文件已就绪，但本次系统注册未完成。"""


ALIAS = (b"@echo off\r\nsetlocal DisableDelayedExpansion\r\n"
         b'"%~dp0TokenTrace.bat" q %*\r\n')


def app_dir():
    return Path(os.environ["LOCALAPPDATA"]) / "TokenTrace"


def write_changed(path, data):
    """只替换内容发生变化的文件，保留同目录里的用户配置和缓存。"""
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(data)
        os.replace(name, str(path))
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return True


def register(root):
    # 打包服务回归用：隔离环境跳过真实快捷方式与用户 PATH 注册。
    if os.environ.get("TRACE_TEST_SKIP_REGISTER") == "1":
        return
    # PowerShell 脚本与源码版共享。目录由环境变量传递，避免引号和中文路径的转义。
    script = sys._tt_bundle_files["windows/install-shortcut.ps1"]
    command = "& {\n" + script + "\n} -PackageRoot $env:TT_PACKAGE_ROOT"
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                        "Bypass", "-EncodedCommand", encoded], check=True,
                       env=dict(os.environ, TT_PACKAGE_ROOT=str(root)))
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RegistrationError("快捷方式或用户 PATH 注册失败。可运行 TokenTrace.bat shortcut 重试。") from exc


def install(root, bat, loader, version, bundle_id, icon, force=False):
    target = root / "TokenTrace.bat"
    version_file = root / "VERSION"
    if target.exists() and version_file.exists():
        installed = version_file.read_text(encoding="ascii").strip()
        current = desktop.version_key(installed)
        if current and current > desktop.version_key(version):
            raise RuntimeError("已安装更新的版本 %s，请从桌面快捷方式启动。" % installed)
    # 旧版 .shortcut-done 只有空文件，不记录指向哪个下载目录。首次迁移必须重建。
    stamp = root / ".shortcut-done"
    expected = (bundle_id + "\n" + str(target) + "\n").encode("utf-8")
    changed = write_changed(root / "launcher.py", loader)
    changed |= write_changed(root / "TokenTrace.ico", icon)
    changed |= write_changed(root / "tt.cmd", ALIAS)
    changed |= write_changed(target, bat)
    changed |= write_changed(version_file, (version + "\n").encode("ascii"))
    if force or changed or not stamp.is_file() or stamp.read_bytes() != expected:
        register(root)
        write_changed(stamp, expected)
        return True
    return False


def server_script():
    """仅在服务没运行时调用。另一个目录的 q/start 不得改写已安装的程序。"""
    bat, loader = sys._tt_bat
    root = app_dir()
    target = root / "TokenTrace.bat"
    if not target.exists() or target.read_bytes() != bat:
        root = root / "portable"
    path = root / "launcher.py"
    write_changed(path, loader)
    return str(path)


def activate(port, token, version, bundle_id):
    """桌面启动时，仅替换已确认身份、认证成功的旧服务。查询不会进入此路径。"""
    try:
        live, digest = desktop.request(port, token, "GET", "/health", with_version=True)
    except ConnectionRefusedError:
        pass
    except (http.client.RemoteDisconnected, ConnectionResetError) as exc:
        if not token.isascii():
            raise RuntimeError("旧服务可能不支持含中文的 TRACE_TOKEN。请手动停止旧实例，"
                               "然后从桌面重新打开。未强制关闭任何进程。") from exc
        raise
    else:
        old, new = desktop.version_key(live), desktop.version_key(version)
        if not old or not live.lstrip("vV")[:1].isdigit():
            raise RuntimeError("当前服务的版本未知，已保留运行中的实例。")
        if old > new or (old == new and digest == bundle_id):
            return
        # 在停止旧实例之前先验证新包可以加载服务，避免导入错误导致原服务被中断。
        import trace_server
        if trace_server.SOURCE_DIGEST != bundle_id or trace_server.APP_VERSION != version:
            raise RuntimeError("安装包版本与运行模块不一致，已保留旧实例。")
        desktop.stop_previous(port, token)
    cli.ready(port, token)


def run(args):
    action = args[0].lower() if args else ""
    if action == "q":
        return cli.main(args[1:])
    if action == "privacy-password":
        from trace_server import main
        sys.argv[1:] = ["--set-privacy-password"]
        return main()
    if action not in ("", "start", "shortcut") or len(args) > 1:
        print("Unknown command. Run TokenTrace.bat help.", file=sys.stderr)
        return 2
    try:
        port = int(os.environ.get("TRACE_PORT") or 8765)
        if not 1 <= port <= 65535:
            raise ValueError("TRACE_PORT must be between 1 and 65535")
        token = os.environ.get("TRACE_TOKEN", "")
        if action == "start":
            cli.ready(port, token)
            return 0
        version = sys._tt_bundle_files["VERSION"]
        bat, loader = sys._tt_bat
        try:
            installed = install(app_dir(), bat, loader, version, sys._tt_bundle_id,
                                base64.b64decode(sys._tt_bundle_files["icon.ico"]), action == "shortcut")
        except RegistrationError as exc:
            if action == "shortcut":
                raise
            # 与旧 BAT 一致，桌面注册受策略限制时仍能使用服务，下一次双击重新注册。
            print(str(exc), file=sys.stderr)
            installed = False
        if installed:
            print("Token Trace %s installed. Open a new terminal to use tt." % version)
        if action == "shortcut":
            return 0
        activate(port, token, version, sys._tt_bundle_id)
        if os.environ.get("TRACE_NO_BROWSER") != "1":
            url = "http://127.0.0.1:%d/" % port
            os.startfile(url + ("?" + urlencode({"token": token}) if token else ""))
        return 0
    except (OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
        print("Token Trace: %s" % exc, file=sys.stderr)
        return 1
