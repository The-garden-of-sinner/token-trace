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
# 用 /usr/bin/python3：系统自带、带标准库即可，不依赖 WorkBuddy 内部解释器。
# -B 关掉 __pycache__，保持「运行期零写盘」。

set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY=/usr/bin/python3
PORT="${TRACE_PORT:-8765}"
TOKEN="${TRACE_TOKEN:-}"
URL="http://127.0.0.1:${PORT}/"

# 配了令牌就给每个请求带上；用函数包装，避免空数组在老 bash 下的 unbound 问题
curl_auth() {
    if [ -n "$TOKEN" ]; then
        curl --noproxy '*' -H "Authorization: Bearer $TOKEN" "$@"
    else
        curl --noproxy '*' "$@"
    fi
}

if [ "${1:-}" = "privacy-password" ]; then
    exec "$PY" -B "$DIR/trace_server.py" --set-privacy-password
fi

if [ "${1:-}" = "stop" ]; then
    # 只停止指定端口接受本次请求的实例。
    code="$(curl_auth -s -o /dev/null -w '%{http_code}' --max-time 2 -X POST "${URL}shutdown" 2>/dev/null || true)"
    if [ "$code" = "200" ]; then
        echo "Token 轨迹服务已停止（$URL）"
    elif [ "$code" = "000" ]; then
        echo "未连接到端口 $PORT 上的 Token 轨迹服务"
    else
        echo "端口 $PORT 停止失败（HTTP $code），请检查端口和访问令牌。" >&2
        exit 1
    fi
    exit 0
fi

if [ "${1:-}" = "status" ]; then
    # 探活并要求响应头来自 Token 轨迹（避免端口被其它程序占用时误判），供脚本 / Agent 使用。
    resp="$(curl_auth -s -D - -w '\n__HTTP__%{http_code}' --max-time 2 "${URL}api/health" 2>/dev/null || true)"
    code="${resp##*__HTTP__}"
    if [ "$code" = "200" ] && printf '%s\n' "$resp" | grep -qi '^Server: TokenTrace/'; then
        echo "Token 轨迹服务正在运行（$URL）"
        exit 0
    fi
    if printf '%s\n' "$resp" | grep -qi '^Server: TokenTrace/'; then
        echo "Token 轨迹服务响应异常（HTTP ${code:-000}），请检查端口和访问令牌（TRACE_TOKEN）。" >&2
    elif [ "$code" = "200" ]; then
        echo "端口 $PORT 被其它服务占用（不是 Token 轨迹），未确认服务状态。" >&2
    else
        echo "未连接到端口 $PORT 上的 Token 轨迹服务（可用 TRACE_NO_BROWSER=1 ./start.sh 启动）。" >&2
    fi
    exit 1
fi

# 老版桌面快捷方式没有 desktop 参数，两种入口使用同一套判断。
exec "$PY" -B "$DIR/core/desktop.py"
