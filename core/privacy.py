"""本机隐私设置与密码校验。配置命令和服务共享同一把文件锁。"""

import getpass
import hashlib
import hmac
import json
import os
import sys
import tempfile
import warnings
from contextlib import contextmanager
from pathlib import Path
from core.events import raw_workspace


def privacy_path():
    configured = os.environ.get("TRACE_PRIVACY_FILE")
    if configured:
        return Path(configured).expanduser()
    local = os.environ.get("LOCALAPPDATA") if os.name == "nt" else None
    if local:
        return Path(local) / "TokenTrace" / "session-privacy.json"
    config_home = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config_home) / "token-trace" / "session-privacy.json"


def file_stamp(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


@contextmanager
def settings_lock(path):
    # 锁独立于原子替换的 JSON 文件。关闭 fd 时操作系统会释放锁。
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(str(path) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class PrivacyRules:
    def __init__(self, workspaces=(), sessions=None):
        self.workspaces = frozenset(workspaces)
        self.sessions = sessions or {}

    def enabled(self, summary):
        return self.sessions.get(summary["id"], raw_workspace(summary) in self.workspaces)

    @classmethod
    def load(cls, path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("隐私设置格式错误")
        workspaces, sessions = data.get("workspaces"), data.get("sessions")
        if (not isinstance(workspaces, list) or any(not isinstance(ws, str) for ws in workspaces)
                or not isinstance(sessions, dict)
                or any(type(enabled) is not bool for enabled in sessions.values())):
            raise ValueError("隐私设置格式错误")
        return cls(workspaces, sessions)

    def save(self, path):
        _write_json(path, {"workspaces": sorted(self.workspaces), "sessions": self.sessions})


_ITERATIONS = 600_000
_SCHEME = "pbkdf2-sha256"
MAX_PASSWORD_BYTES = 1024


class PasswordUnavailable(ValueError):
    """缺少可用的密码校验配置。"""


class PasswordRequired(ValueError):
    """本次操作需要正确的隐私密码。"""


def verifier_path(path):
    return path.with_name(path.name + ".verifier")


def _read_verifier(path):
    try:
        data = json.loads(verifier_path(path).read_text(encoding="utf-8"))
        if data["scheme"] != _SCHEME or data["iterations"] != _ITERATIONS:
            raise ValueError
        salt = bytes.fromhex(data["salt"])
        digest = bytes.fromhex(data["digest"])
        if len(salt) != 16 or len(digest) != 32:
            raise ValueError
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PasswordUnavailable("无法读取隐私密码校验文件，请检查文件权限或恢复备份。") from exc
    return salt, digest


def _digest(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)


def _verify(record, password):
    if not password:
        raise PasswordRequired("请输入隐私密码。")
    salt, expected = record
    if (len(password.encode("utf-8")) > MAX_PASSWORD_BYTES
            or not hmac.compare_digest(_digest(password, salt), expected)):
        raise PasswordRequired("隐私密码不正确。")


def require_password(path, password):
    record = _read_verifier(path)
    if record is None:
        raise PasswordUnavailable("请先在本机终端配置隐私密码。")
    _verify(record, password)


def configure_password(path):
    if sys.stdin is None or not sys.stdin.isatty():
        raise ValueError("请在本机交互终端运行密码配置命令。")
    previous = _read_verifier(path)
    with warnings.catch_warnings():
        # getpass 无法关闭回显时默认会退回普通输入。此处必须中止。
        warnings.simplefilter("error", getpass.GetPassWarning)
        if previous is not None:
            _verify(previous, getpass.getpass("当前隐私密码："))
        password = getpass.getpass("新隐私密码：")
        if not 0 < len(password.encode("utf-8")) <= MAX_PASSWORD_BYTES:
            raise ValueError("密码不能为空，UTF-8 编码后最多 %d 字节。" % MAX_PASSWORD_BYTES)
        if password != getpass.getpass("再次输入新隐私密码："):
            raise ValueError("两次输入的密码不同。")
    salt = os.urandom(16)
    record = {"scheme": _SCHEME, "iterations": _ITERATIONS, "salt": salt.hex(),
              "digest": _digest(password, salt).hex()}
    with settings_lock(path):
        if _read_verifier(path) != previous:
            raise ValueError("另一终端已更新隐私密码，请重新运行配置命令。")
        _write_json(verifier_path(path), record)
