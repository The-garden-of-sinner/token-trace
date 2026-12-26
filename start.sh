#!/bin/bash
# Token 轨迹 · 一键启动
#   双击桌面的「Token 轨迹」图标，或直接运行本脚本：
#     服务没在跑 → 后台启动 → 等就绪 → 打开浏览器
#     服务已在跑 → 源码相同则直接打开，更新后重新启动
#   ./start.sh stop            停止服务
#   ./start.sh status          探活：0=运行中，1=未运行 / 端口异常
#   ./start.sh privacy-password 在本机终端设置或更改隐私密码
#   TRACE_NO_BROWSER=1 ./start.sh   只起服务、不开浏览器（无头 / 自动化用）
#
# 仅依赖 Python 3.8+ 标准库，不依赖 curl；优先使用 TRACE_PYTHON 或系统 /usr/bin/python3，
# 找不到时回退 PATH 中的 python3。-B 关掉 __pycache__，保持「运行期零写盘」。

set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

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
        # 老版桌面快捷方式没有 desktop 参数，两种入口使用同一套判断。
        exec "$PY" -B "$DIR/core/desktop.py"
        ;;
    privacy-password)
        exec "$PY" -B "$DIR/trace_server.py" --set-privacy-password
        ;;
    q)
        shift
        exec "$PY" -B "$DIR/core/cli.py" "$@"
        ;;
    stop|status)
        exec "$PY" -B "$DIR/core/desktop.py" "$1"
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
