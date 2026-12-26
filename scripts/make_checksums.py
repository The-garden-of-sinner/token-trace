#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 Release 附件的完整性清单 dist/SHA256SUMS。

    python3 -B scripts/make_checksums.py

只列本次真正上传的附件：当前版本的 .deb、固定别名 token-trace_all.deb、
TokenTrace.bat。dist/ 里会留着历史版本的 deb，全部列进去会让 `sha256sum -c`
去找 Release 页上并不存在的文件。.bash / .bat 这类纯文本脚本无法做
Windows Authenticode 签名，所以由本清单提供可核对的哈希。GitHub Actions 会把它
作为第四个附件上传。
校验：Linux `sha256sum -c --ignore-missing SHA256SUMS`（只下载单个附件时）；
Windows `Get-FileHash <文件> -Algorithm SHA256`。
"""
import hashlib
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(BASE, "dist")
OUT = os.path.join(DIST, "SHA256SUMS")


def main():
    if len(sys.argv) > 1:
        version = sys.argv[1].strip()
    else:
        with open(os.path.join(BASE, "scripts", "VERSION"), encoding="utf-8") as f:
            version = f.read().strip()
    deb_name = "token-trace_%s_all.deb" % version
    alias_name = "token-trace_all.deb"
    want = {"TokenTrace.bat", deb_name, alias_name}
    if not os.path.isdir(DIST):
        raise SystemExit("dist/ 目录不存在（先构建 deb 与 bat）")
    files = sorted(p for p in os.listdir(DIST)
                   if p in want and os.path.isfile(os.path.join(DIST, p)))
    missing = want - set(files)
    if missing:
        raise SystemExit("dist/ 缺少本次发布产物：%s（先构建 deb 与 bat）"
                         % ", ".join(sorted(missing)))
    hashes = {}
    lines = ["# token-trace release assets - SHA256",
             "# Linux: sha256sum -c --ignore-missing SHA256SUMS"]
    for name in files:
        with open(os.path.join(DIST, name), "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        hashes[name] = digest
        lines.append("%s  %s" % (digest, name))
    if hashes[alias_name] != hashes[deb_name]:
        raise SystemExit("固定别名 %s 与 %s 的 SHA256 不一致，请先重新复制覆盖"
                         % (alias_name, deb_name))
    with open(OUT, "w", encoding="ascii", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print("SHA256SUMS: %d 个产物 -> %s" % (len(files), OUT))
    for line in lines[2:]:
        print("  " + line)


if __name__ == "__main__":
    main()
