#!/usr/bin/env bash
# 构建 .deb 安装包（在仓库任意位置执行均可）
#   ./scripts/build_deb.sh            使用 scripts/VERSION
#   ./scripts/build_deb.sh <版本>      指定版本号（默认读 VERSION）
set -eu

DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
ROOT="$(cd "$DIR/.." && pwd)"
PKG="token-trace"
MAINTAINER="The-garden-of-sinner <50914620+The-garden-of-sinner@users.noreply.github.com>"
HOMEPAGE="https://github.com/The-garden-of-sinner/token-trace"

VERSION="${1:-$(cat "$DIR/VERSION")}"
case "$VERSION" in
    ""|*[^0-9A-Za-z.+~-]*)
        echo "非法版本号 '$VERSION'：只允许数字、字母与 . + ~ -（且以数字开头）" >&2
        exit 1 ;;
    [0-9]*) ;;
    *)
        echo "非法版本号 '$VERSION'：必须以数字开头" >&2
        exit 1 ;;
esac
ARCH="all"
STAGE="$ROOT/.build/${PKG}_${VERSION}_${ARCH}"
OUT="$ROOT/dist/${PKG}_${VERSION}_${ARCH}.deb"

command -v dpkg-deb >/dev/null 2>&1 || { echo "缺少 dpkg-deb"; exit 1; }

rm -rf "$ROOT/.build"
mkdir -p "$STAGE/DEBIAN" \
         "$STAGE/usr/bin" \
         "$STAGE/usr/share/$PKG" \
         "$STAGE/usr/share/applications" \
         "$STAGE/usr/share/icons/hicolor/256x256/apps"

# ---- 程序文件（只放运行必需的，不含 trace/ 页面与开发期产物）
install -m 644 "$ROOT/trace_server.py" "$ROOT/gen_trace.py" "$ROOT/pricing.py" "$STAGE/usr/share/$PKG/"
install -m 644 "$ROOT/README.md" "$ROOT/README.en.md" "$ROOT/LICENSE" "$STAGE/usr/share/$PKG/"
# 版本号：trace_server 优先读程序目录的 VERSION，源码运行读 scripts/VERSION。
# 显式传参构建时写入目标版本号，与 DEBIAN/control 保持同一事实源。
printf '%s\n' "$VERSION" > "$STAGE/usr/share/$PKG/VERSION"
chmod 644 "$STAGE/usr/share/$PKG/VERSION"
# v1.3.0：pricing 与 sources/ 是运行期硬依赖（import pricing / from sources
# import bridge），漏装会让 deb 里的服务在第一个请求前就 ImportError。
mkdir -p "$STAGE/usr/share/$PKG/sources"
install -m 644 "$ROOT/sources/"*.py "$STAGE/usr/share/$PKG/sources/"
# v2.0.0.2-exp：core/ 也是运行期硬依赖（from core.text import _ms / est_tokens /
# day_key），漏装会让 deb 里的服务在解析第一条会话时 ModuleNotFoundError。
mkdir -p "$STAGE/usr/share/$PKG/core"
install -m 644 "$ROOT/core/"*.py "$STAGE/usr/share/$PKG/core/"
# server/ 是 trace_server 的内部子包（样式 / HTML 视图 / JSON 分析 / 路由），必须整目录打包。
mkdir -p "$STAGE/usr/share/$PKG/server"
install -m 644 "$ROOT/server/"*.py "$STAGE/usr/share/$PKG/server/"
mkdir -p "$STAGE/usr/share/$PKG/scripts"
install -m 644 "$ROOT/scripts/__init__.py" "$ROOT/scripts/make_demo.py" "$STAGE/usr/share/$PKG/scripts/"
# 应用菜单图标：desktop 里写图标名 token-trace，由 hicolor 主题解析
install -m 644 "$ROOT/assets/token-trace.png" \
         "$STAGE/usr/share/icons/hicolor/256x256/apps/token-trace.png"
# 两个构建入口共用文档清单，保留相对路径，排除本地导出文件。
while IFS= read -r doc; do
    install -Dm644 "$ROOT/docs/$doc" "$STAGE/usr/share/$PKG/docs/$doc"
done < "$DIR/docs.list"
# Agent 技能随包携带，供支持 SKILL.md 约定的客户端读取（不写入用户目录）
mkdir -p "$STAGE/usr/share/$PKG/skills/token-trace"
install -m 644 "$ROOT/skills/token-trace/SKILL.md" \
         "$STAGE/usr/share/$PKG/skills/token-trace/SKILL.md"

# ---- 系统级启动器：幂等、自动开浏览器、支持 stop / status
cat > "$STAGE/usr/bin/$PKG" <<'LAUNCHER'
#!/bin/sh
# token-trace system launcher. Data stays in ~/.workbuddy, read-only.
set -u
APPDIR=/usr/share/token-trace

PY="${TRACE_PYTHON:-}"
if [ -n "$PY" ]; then
    if [ ! -x "$PY" ]; then
        PY="$(command -v "$PY" 2>/dev/null || true)"
    fi
elif [ -x /usr/bin/python3 ]; then
    PY=/usr/bin/python3
else
    PY="$(command -v python3 2>/dev/null || true)"
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
    echo "未找到可用的 Python 3 解释器（可设置 TRACE_PYTHON 指定路径）。" >&2
    exit 1
fi

case "${1:-}" in
    ""|desktop)
        exec "$PY" -B "$APPDIR/core/desktop.py"
        ;;
    privacy-password)
        exec "$PY" -B "$APPDIR/trace_server.py" --set-privacy-password
        ;;
    q)
        shift
        exec "$PY" -B "$APPDIR/core/cli.py" "$@"
        ;;
    stop|status)
        exec "$PY" -B "$APPDIR/core/desktop.py" "$1"
        ;;
    -h|--help|help)
        echo "用法: $0 [desktop|stop|status|privacy-password|help|q ...]"
        exit 0
        ;;
    *)
        echo "未知参数: $1" >&2
        echo "用法: $0 [desktop|stop|status|privacy-password|help|q ...]" >&2
        exit 2
        ;;
esac
LAUNCHER
chmod 755 "$STAGE/usr/bin/$PKG"
cat > "$STAGE/usr/bin/tt" <<'QUERY'
#!/bin/sh
exec /usr/bin/token-trace q "$@"
QUERY
chmod 755 "$STAGE/usr/bin/tt"

# ---- desktop（单个主分类，避免应用菜单出现两次）
cat > "$STAGE/usr/share/applications/$PKG.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Version=1.0
Name=Token 轨迹
Name[en]=Token Trace
GenericName=WorkBuddy Session Trace
Comment=逐次调用回溯 WorkBuddy 会话的 token 与缓存命中
Comment[en]=Trace per-call token usage and cache hits in WorkBuddy sessions
Exec=token-trace desktop
Icon=token-trace
Terminal=false
StartupNotify=true
Categories=Development;
Keywords=workbuddy;token;trace;cache;用量;轨迹;缓存;
DESKTOP
chmod 644 "$STAGE/usr/share/applications/$PKG.desktop"

SIZE_KB="$(du -sk "$STAGE/usr" | cut -f1)"

cat > "$STAGE/DEBIAN/control" <<CONTROL
Package: $PKG
Version: $VERSION
Section: utils
Priority: optional
Architecture: $ARCH
Depends: python3 (>= 3.8)
Installed-Size: $SIZE_KB
Maintainer: $MAINTAINER
Homepage: $HOMEPAGE
Description: WorkBuddy 会话的逐次调用 token 轨迹
 把本地会话记录还原成逐次调用的 token / 积分 / 缓存命中轨迹，
 以零 JavaScript 的按需服务端页面呈现，内容零截断。
 .
 只读 ~/.workbuddy 下的会话文件，不写盘、不需要第三方包。
 联网仅限版本检查（启动时查一次 GitHub 最新 release，只写内存），
 可用 --no-update-check 或 TRACE_NO_UPDATE_CHECK=1 关闭。
 安装后从应用菜单打开「Token 轨迹」，或终端执行 token-trace。
CONTROL

cat > "$STAGE/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
set -e
# 安装期预编译字节码（运行期启动器带 -B 只读不写）：避免每次 tt/token-trace 重新编译源码。
PYBIN=/usr/bin/python3
[ -x "$PYBIN" ] || PYBIN="$(command -v python3 2>/dev/null || true)"
if [ -n "$PYBIN" ]; then
    "$PYBIN" -m compileall -q -f /usr/share/token-trace >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t /usr/share/icons/hicolor || true
fi
exit 0
POSTINST
chmod 755 "$STAGE/DEBIAN/postinst"

cat > "$STAGE/DEBIAN/postrm" <<'POSTRM'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    find /usr/share/token-trace -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database -q /usr/share/applications || true
    fi
fi
exit 0
POSTRM
chmod 755 "$STAGE/DEBIAN/postrm"

mkdir -p "$ROOT/dist"
rm -f "$OUT"
dpkg-deb --build --root-owner-group "$STAGE" "$OUT" >/dev/null

echo "已生成：$OUT"
echo "大小：$(du -h "$OUT" | cut -f1)"
echo "安装：sudo dpkg -i $OUT"
echo "卸载：sudo apt remove $PKG"
