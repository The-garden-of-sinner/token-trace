#!/usr/bin/env bash
# 维护者发布已推送的标签。安装包和校验清单由 Release packages 工作流构建并上传。
# RELEASE_NOTES 可覆盖本版说明。凭据由 gh-release 代理保管。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
REPO="The-garden-of-sinner/token-trace"
VERSION="$(cat scripts/VERSION)"
TAG="v$VERSION"
if [[ "$#" -gt 1 || "${1:-$VERSION}" != "$VERSION" ]]; then
    echo "请切换到待发布版本，当前 scripts/VERSION 为 $VERSION" >&2
    exit 2
fi
for file in README.md docs/API.md; do
    grep -Fq "$TAG" "$file" || { echo "$file 缺少 $TAG" >&2; exit 1; }
done

# 同时检查本地和远端标签，避免 GitHub 在分支最新提交上自动创建标签。
ref="refs/tags/$TAG"
local_tag="$(git rev-parse --verify "$ref")"
remote_tag="$(git ls-remote --refs --exit-code origin "$ref" | cut -f1)"
if [[ "$local_tag" != "$remote_tag" || "$(git rev-parse "$ref^{commit}")" != "$(git rev-parse HEAD)" ]]; then
    echo "$TAG 与当前提交或远端标签不一致，取消发布。" >&2
    exit 1
fi

BODY="$(python3 -B - "$TAG" <<'PY'
import os
import re
import subprocess
import sys

tag = sys.argv[1]
base = "https://github.com/The-garden-of-sinner/token-trace/blob/" + tag
notes = os.environ.get("RELEASE_NOTES", "").strip()
if not notes:
    doc = subprocess.check_output(["git", "show", "refs/tags/" + tag + ":docs/RELEASE.md"]).decode("utf-8")
    section = re.search(r"^### " + re.escape(tag) + r"(?![\w.-])[^\n]*\n(.*?)(?=^#{1,3} |\Z)", doc, re.M | re.S)
    if not section:
        sys.exit("docs/RELEASE.md 缺少本版更新说明，请补充或指定 RELEASE_NOTES")
    notes = section[1].strip()
print(f"""## 本次更新

{notes}

## 安装与升级

需要 Python 3.8+。从本页 **Assets** 下载对应系统的文件。

- **Windows** 下载并双击 `TokenTrace.bat`，首次安装或升级均无需管理员权限。新开终端即可运行 `tt`。
- **Linux** 在 Debian、Ubuntu 等系统下载 `token-trace_{tag[1:]}_all.deb`，运行 `sudo dpkg -i ./token-trace_{tag[1:]}_all.deb`，然后执行 `token-trace`。`token-trace_all.deb` 是同一个安装包的固定别名。

升级后先从新版启动器打开一次应用，确保命令和服务均已更新。项目目录使用 `tt handoff --here`，没有历史记录时可用 `tt demo --handoff` 查看虚构样本。

[快速开始]({base}/README.md#快速开始) · [示例提示词]({base}/README.md#示例提示词) · [轮次等待]({base}/docs/USAGE.md#轮次等待) · [API 文档]({base}/docs/API.md) · [已知限制]({base}/docs/reference/limits.md)

## 校验下载文件

同时下载 `SHA256SUMS`。Linux 使用 `sha256sum -c --ignore-missing SHA256SUMS`，Windows 使用 PowerShell 的 `Get-FileHash .\\TokenTrace.bat -Algorithm SHA256` 对照清单。""")
PY
)"

command=release_create
if [[ "$VERSION" == *-* ]]; then
    command=release_create_pre
fi
gh-release "$command" "$REPO" "$TAG" "$TAG" "$BODY"
echo "已发出 $TAG 发布请求，请核对 Release packages 工作流和四个附件。"
