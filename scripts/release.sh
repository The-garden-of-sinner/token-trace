#!/usr/bin/env bash
# 创建 GitHub Release 并上传四个附件：版本化 .deb、固定别名 .deb、单文件 Windows .bat、SHA256SUMS
#
#   ./scripts/release.sh            使用 scripts/VERSION
#   ./scripts/release.sh <版本>      指定版本号（默认读 VERSION）
#
# 前置：远端已存在同版本 tag（本脚本不隐式改 git 历史），dist/ 里有 deb。
# 每次发版都用当前源码重建 bat，避免附件落后于代码。
set -eu

DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
ROOT="$(cd "$DIR/.." && pwd)"
REPO="The-garden-of-sinner/token-trace"
VERSION="${1:-$(cat "$DIR/VERSION")}"
NOTES="${RELEASE_NOTES:-}"   # 可选：本次更新说明，插到 Release 正文「本次更新」一节
DEB="$ROOT/dist/token-trace_${VERSION}_all.deb"
ALIAS="$ROOT/dist/token-trace_all.deb"   # 不带版本号的固定别名，供 releases/latest/download 直链
BAT="$ROOT/dist/TokenTrace.bat"
SUMS="$ROOT/dist/SHA256SUMS"

[ -f "$DEB" ] || { echo "找不到 $DEB，先运行 ./scripts/build_deb.sh $VERSION"; exit 1; }

# 校验文档版本号同步
if ! grep -Fq -- "$VERSION" "$ROOT/README.md"; then
    echo "README.md 缺少当前版本号 $VERSION，请先同步文档"
    exit 1
fi
if ! grep -Fq -- "$VERSION" "$ROOT/docs/API.md"; then
    echo "docs/API.md 缺少当前版本号 $VERSION，请先同步文档"
    exit 1
fi

# 确认 tag 已在远端，否则 GitHub 会悄悄用默认分支 HEAD 造一个不受控的 tag
if ! git -C "$ROOT" ls-remote --exit-code --tags origin "refs/tags/v$VERSION" >/dev/null 2>&1; then
    echo "远端缺少 tag v$VERSION，请先打 tag 并推送："
    echo "  git -C $ROOT tag -a v$VERSION -m 'v$VERSION'"
    echo "  git -C $ROOT push origin v$VERSION"
    exit 1
fi

echo "重建图标与单文件 Windows 启动器 ..."
/usr/bin/python3 -B "$DIR/make_icon.py" >/dev/null
/usr/bin/python3 -B "$DIR/build_win_bat.py" "$VERSION" >/dev/null
[ -f "$BAT" ] || { echo "生成 $BAT 失败"; exit 1; }
cp "$DEB" "$ALIAS"
echo "生成完整性清单 ..."
/usr/bin/python3 -B "$DIR/make_checksums.py" "$VERSION" >/dev/null
[ -f "$SUMS" ] || { echo "生成 SHA256SUMS 失败"; exit 1; }

TOKEN_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/github/token"
[ -f "$TOKEN_FILE" ] || { echo "缺少 $TOKEN_FILE"; exit 1; }
GH_TOKEN="$(cat "$TOKEN_FILE")"

BODY="$(/usr/bin/python3 -B - "$VERSION" "$NOTES" <<'PY'
import json, sys
v, notes = sys.argv[1], sys.argv[2]
text = """## 安装

从本页 **Assets** 下载附件即可，不用 clone 仓库。README 的
[安装与启动](https://github.com/The-garden-of-sinner/token-trace#安装与启动)
有可直接复制的命令。

**Linux（Debian / Ubuntu / 麒麟等）**

```bash
sudo dpkg -i token-trace_{v}_all.deb
```

不想记录版本号可直接用固定别名（始终指向最新版）：

```bash
curl -fLO https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb
sudo dpkg -i token-trace_all.deb
```

装好后从应用菜单打开「Token 轨迹」，或终端执行 `token-trace`。
`token-trace stop` 停止，`token-trace status` 查看状态，`token-trace privacy-password` 管理隐私密码，`TRACE_PORT=9000 token-trace` 换端口。

**Windows（单文件）**

双击 `TokenTrace.bat` 即可安装，无需管理员权限。程序装到 `%LOCALAPPDATA%\\TokenTrace`，
自动更新桌面和开始菜单快捷方式，启动后打开 http://127.0.0.1:8765。
从旧版升级时直接双击新文件。启动器会切换旧服务，原来的桌面图标和设置都能继续用。

`TokenTrace.bat start` 后台启动，`status` 查看状态，`stop` 停止，`shortcut` 修复快捷方式和 `tt`。
`privacy-password` 管理隐私密码，`version` 查看版本，`help` 查看用法。
`TRACE_PORT=9000` 换端口，`TRACE_TOKEN` 设置访问令牌，`TRACE_PYTHON` 指定 Python 3.8+ 解释器。

**用 tt 查会话**

Linux 和 Windows 都可以在项目目录运行 `tt sessions --here` 查看最近的会话。
Windows 安装后需新开终端。服务已在运行时，`tt` 直接复用，不会重启。

## 完整性校验

Release 附 `SHA256SUMS`。`.bat` 是纯文本脚本，Windows 不支持对它做
Authenticode 签名，因此用哈希清单核对发布产物：

```bash
sha256sum -c --ignore-missing SHA256SUMS
```
```powershell
Get-FileHash .\\TokenTrace.bat -Algorithm SHA256
```

## 说明

- 两个产物只读本机会话数据（WorkBuddy `~/.workbuddy`、Codex `~/.codex`、ZCode `~/.zcode`、DSH `~/.dsh`、Antigravity `~/.gemini/antigravity`），不写源文件、不需要第三方包；外部平台目录不存在时自动跳过，不影响 WorkBuddy 主源。唯一的外联是可选的 GitHub 最新版本检查（默认关闭，只写内存，可 `--no-update-check` 彻底禁用）。
- 页面零 JavaScript，每次只渲染一屏；全部调用与原文均可逐条回溯。
- Windows 版已在真机初步试用，覆盖边界见 [docs/LIMITS.md](https://github.com/The-garden-of-sinner/token-trace/blob/main/docs/LIMITS.md)。Linux deb 内的源码已在本机实跑验证。
""".format(v=v)
if notes:
    text = text.replace("## 说明", "## 本次更新\n\n" + notes + "\n\n## 说明")
# 版本号带 -exp / -beta / -rc 后缀视为预发布：GitHub 标 Pre-release，
# 不进「Latest release」位，/releases/latest 也不会把它当正式版推给用户。
pre = "-" in v
print(json.dumps({"tag_name": "v" + v, "name": "v" + v, "body": text,
                  "draft": False, "prerelease": pre}, ensure_ascii=False))
PY
)"

echo "创建 release v$VERSION ..."
RESP="$(curl -sS -X POST \
  -H "Authorization: Bearer $GH_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/$REPO/releases" \
  -d "$BODY")"
REL_ID="$(printf '%s' "$RESP" | /usr/bin/python3 -B -c 'import json,sys;print(json.load(sys.stdin).get("id",""))' 2>/dev/null || true)"
if [ -z "$REL_ID" ]; then
    echo "创建失败："; printf '%s\n' "$RESP" | head -20; exit 1
fi
echo "release id = $REL_ID"

upload() {
    local file="$1" ctype="$2" name="$3" enc resp url
    enc="$(/usr/bin/python3 -B -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$name")"
    echo "上传 $name ..."
    resp="$(curl -sS -X POST \
      -H "Authorization: Bearer $GH_TOKEN" \
      -H "Content-Type: $ctype" \
      --data-binary "@$file" \
      "https://uploads.github.com/repos/$REPO/releases/$REL_ID/assets?name=$enc")"
    url="$(printf '%s' "$resp" | /usr/bin/python3 -B -c 'import json,sys;print(json.load(sys.stdin).get("browser_download_url",""))' 2>/dev/null || true)"
    [ -n "$url" ] || { echo "上传失败："; printf '%s\n' "$resp" | head -20; exit 1; }
    echo "  $url"
}

upload "$DEB" "application/vnd.debian.binary-package" "$(basename "$DEB")"
upload "$ALIAS" "application/vnd.debian.binary-package" "$(basename "$ALIAS")"
upload "$BAT" "application/octet-stream" "$(basename "$BAT")"
upload "$SUMS" "text/plain" "SHA256SUMS"

echo
echo "发布完成：https://github.com/$REPO/releases/tag/v$VERSION"
