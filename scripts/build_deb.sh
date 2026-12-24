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
install -m 644 "$ROOT/README.md" "$ROOT/token-trace-accelerate.md" "$ROOT/LICENSE" "$STAGE/usr/share/$PKG/"
# 版本号：trace_server 优先读程序目录的 VERSION，源码运行读 scripts/VERSION。
# 只有这一个来源，代码里不再抄常量，发版时不会两边对不上。
install -m 644 "$ROOT/scripts/VERSION" "$STAGE/usr/share/$PKG/VERSION"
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
# 应用菜单图标：desktop 里写图标名 token-trace，由 hicolor 主题解析
install -m 644 "$ROOT/assets/token-trace.png" \
         "$STAGE/usr/share/icons/hicolor/256x256/apps/token-trace.png"
# README 用相对路径引用架构图，docs/ 必须一起打包，否则离线阅读会裂图
mkdir -p "$STAGE/usr/share/$PKG/docs"
install -m 644 "$ROOT/docs/"* "$STAGE/usr/share/$PKG/docs/"
# Agent 技能随包携带，供支持 SKILL.md 约定的客户端读取（不写入用户目录）
mkdir -p "$STAGE/usr/share/$PKG/skills/token-trace"
install -m 644 "$ROOT/skills/token-trace/SKILL.md" \
         "$STAGE/usr/share/$PKG/skills/token-trace/SKILL.md"

# ---- 系统级启动器：幂等、自动开浏览器、支持 stop / status
cat > "$STAGE/usr/bin/$PKG" <<'LAUNCHER'
#!/bin/sh
# token-trace system launcher. Data stays in ~/.workbuddy, read-only.
set -u
PORT="${TRACE_PORT:-8765}"
URL="http://127.0.0.1:$PORT"
APPDIR=/usr/share/token-trace

case "${1:-}" in
    privacy-password)
        exec python3 -B "$APPDIR/trace_server.py" --set-privacy-password
        ;;
    stop)
        if python3 -c "import urllib.request;urllib.request.urlopen(urllib.request.Request('$URL/shutdown',data=b'',method='POST'),timeout=3).read()" >/dev/null 2>&1; then
            echo "Stopped."
        else
            echo "Not running on port $PORT."
        fi
        exit 0
        ;;
    status)
        # 探活并确认响应来自 Token 轨迹：0=运行中，1=未运行 / 端口被其它程序占用 / 令牌不符。
        python3 - "$URL/api/health" "${TRACE_TOKEN:-}" "$PORT" <<'PY'
import http.client, sys
from urllib.parse import urlsplit
u = urlsplit(sys.argv[1])
token, port = sys.argv[2], sys.argv[3]
conn = http.client.HTTPConnection(u.hostname, u.port, timeout=2)
try:
    conn.request("GET", u.path, headers={"Authorization": "Bearer " + token} if token else {})
    res = conn.getresponse()
    server = res.getheader("Server") or ""
except OSError:
    print("未连接到端口 %s 上的 Token 轨迹服务（可用 TRACE_NO_BROWSER=1 token-trace 启动）。" % port,
          file=sys.stderr)
    sys.exit(1)
finally:
    conn.close()
if not server.startswith("TokenTrace/"):
    print("端口 %s 被其它服务占用（不是 Token 轨迹）。" % port, file=sys.stderr)
    sys.exit(1)
if res.status != 200:
    print("Token 轨迹服务响应异常（HTTP %d），请检查端口和访问令牌（TRACE_TOKEN）。" % res.status,
          file=sys.stderr)
    sys.exit(1)
print("Token 轨迹服务正在运行（%s://%s:%s）" % (u.scheme, u.hostname, u.port))
PY
        exit $?
        ;;
esac

exec python3 -B "$APPDIR/core/desktop.py"
LAUNCHER
chmod 755 "$STAGE/usr/bin/$PKG"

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
