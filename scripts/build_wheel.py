"""本地命令包的 PEP 517 构建入口。与 BAT 共用运行模块白名单，离线构建。"""
import base64
import csv
import hashlib
import io
from pathlib import Path
import re
import zipfile

from .build_win_bat import SOURCES


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "token_trace_local"
# 入口只运行在 tt 命令进程中，导入外层包本身不会改变解释器搜索路径。
ENTRY = b"""def main():
    import os
    import sys
    sys.dont_write_bytecode = True
    # Windows pipes default to GBK/cp936; emit UTF-8 for JSON/text consumers.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from core.cli import main as cli_main
    return cli_main()
"""


def _read(path):
    source = ROOT / path
    if source.resolve() != source or not source.is_file():
        raise ValueError("invalid runtime file: " + path)
    return source.read_bytes()


def _version():
    v = _read("scripts/VERSION").decode("ascii").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?", v):
        raise ValueError("scripts/VERSION must be a three-part Python release version")
    return v


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    """仅构建纯 Python wheel。没有运行时下载、自动发现文件或项目级构建缓存。"""
    version = _version()
    stem = PACKAGE + "-" + version
    filename = stem + "-py3-none-any.whl"
    info = stem + ".dist-info/"
    p = PACKAGE + "/"
    files = {p + "__init__.py": ENTRY, p + "VERSION": (version + "\n").encode("ascii")}
    for name in (*SOURCES, "skills/token-trace/SKILL.md"):
        files[p + name] = _read(name)
    files[info + "METADATA"] = (
        "Metadata-Version: 2.4\nName: token-trace-local\nVersion: %s\n"
        "Summary: Local coding session handoff and token usage analysis\n"
        "Requires-Python: >=3.8\nLicense-Expression: LicenseRef-MITNC-1.0\n"
        "License-File: LICENSE\n\n" % version).encode("ascii")
    files[info + "licenses/LICENSE"] = _read("LICENSE")
    files[info + "WHEEL"] = b"Wheel-Version: 1.0\nGenerator: token-trace\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[info + "entry_points.txt"] = b"[console_scripts]\ntt = token_trace_local:main\n"
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    with zipfile.ZipFile(Path(wheel_directory) / filename, "w") as wheel:
        for name, data in sorted(files.items()):
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            writer.writerow((name, "sha256=" + digest, len(data)))
            wheel.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
        writer.writerow((info + "RECORD", "", ""))
        wheel.writestr(zipfile.ZipInfo(info + "RECORD"), record.getvalue().encode("utf-8"))
    return filename
