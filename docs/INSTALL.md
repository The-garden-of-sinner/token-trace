# 安装与启动

[返回首页](../README.md) · [Linux](#linux) · [Windows](#windows) · [配置](USAGE.md#配置) · [Agent 技能](USAGE.md#agent-接入skill)

会话数据全程只读，首次运行无需配置，只需 Python 3.8+ 与浏览器。

## Linux

Debian、Ubuntu、银河麒麟、统信 UOS 和 Deepin 可使用 deb 包。

```bash
curl -fLO "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb"
sudo dpkg -i token-trace_all.deb
token-trace
```

`token-trace` 启动服务并打开浏览器。`token-trace status` 探活，`token-trace stop` 停止，`token-trace privacy-password` 管理隐私密码，`token-trace help` 查看用法，`TRACE_PORT=9000 token-trace` 换端口（未知参数会打印用法并以退出码 2 拒绝）。deb 附带 Agent 技能文件 `/usr/share/token-trace/skills/token-trace/SKILL.md`。

在源码目录也可以直接启动。

```bash
./start.sh                     # 启动并打开浏览器
./start.sh status              # 探活：0 运行中，1 未运行或端口异常
./start.sh stop                # 停止
./start.sh privacy-password    # 设置或更改隐私密码
./start.sh help                # 查看用法（未知参数返回退出码 2）
TRACE_PORT=9000 ./start.sh     # 换端口
TRACE_NO_BROWSER=1 ./start.sh  # 后台启动，不开浏览器
```

源码未变时复用现有服务。服务、解析器或价格表更新后再次启动会自动重启并加载新源码，文档改动不触发重启。克隆到新机器先运行 `./install-desktop.sh` 安装桌面图标。`start.sh` 仅依赖 Python 3.8+ 标准库（按 `TRACE_PYTHON` → `/usr/bin/python3` → `PATH` 发现解释器），探活与关停均由 `core/desktop.py` 直连 loopback 完成，不依赖 `curl`，关停旧实例走 `POST /shutdown`。[启动性能实测](../token-trace-accelerate.md)

## Windows

下载[当前发行版](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)后双击即可运行。也可以用 PowerShell 下载。

```powershell
Invoke-WebRequest "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat" -OutFile TokenTrace.bat
.\TokenTrace.bat
```

首次双击会把程序装到 `%LOCALAPPDATA%\TokenTrace`，自动创建桌面和开始菜单快捷方式，无需管理员权限。新开终端就能用 `tt`。从源码打包可在仓库根目录运行 `python scripts/build_win_bat.py`，再双击 `dist\TokenTrace.bat`。

**从旧版升级**，直接双击新版文件即可。即使下载时改了文件名或换了目录，原来的桌面图标也会指向新版。已有配置保留，安装成功后可以删掉下载的副本。

双击新版时会检查并切换旧服务。**用 `tt` 查询不会重启服务**。找不到命令或快捷方式失效时，见 [Windows 安装与迁移](USAGE.md#windows-安装与迁移)。

```powershell
.\TokenTrace.bat start         # 后台启动，不开浏览器
.\TokenTrace.bat status        # 查看运行状态
.\TokenTrace.bat stop          # 停止
.\TokenTrace.bat shortcut      # 修复快捷方式和 tt，不重启服务
```

源码运行需要 PowerShell 5.1+。

```powershell
.\windows\start.cmd                    # 启动并打开浏览器
.\windows\start.ps1 status             # 探活：0 运行中，1 未运行
.\windows\start.ps1 stop               # 停止
.\windows\start.ps1 restart            # 重启
.\windows\start.ps1 -Port 9000         # 换端口
.\windows\start.ps1 start -NoBrowser   # 后台启动，不开浏览器
.\windows\install-shortcut.ps1         # 注册源码版快捷方式和 tt 命令
```

数据目录默认 `%USERPROFILE%\.workbuddy`，可由 `-WorkBuddyHome` 或 `WORKBUDDY_HOME` 覆盖。

## 核对附件

Release 附 `SHA256SUMS`，列出全部附件（含始终指向最新版的 `token-trace_all.deb`）。`.bat` 为文本脚本，不适用 Authenticode 签名，完整性靠哈希核对。只下载一个附件时，Linux 可加 `--ignore-missing`。

```bash
sha256sum -c --ignore-missing SHA256SUMS
```
```powershell
Get-FileHash .\TokenTrace.bat -Algorithm SHA256
```

> GitHub 不可达或本地代理失效时，页面「检查更新」与「下载到本地」会自动绕过失效代理并回退到公共镜像（`ghfast.top` / `gh-proxy.com`）。自定义镜像用 `TRACE_MIRROR=https://ghfast.top token-trace` 启动，手动下载可在 URL 前加镜像前缀。镜像由第三方提供，仅改变下载来源，`SHA256SUMS` 校验不变。

## 直接运行 Python

```bash
python3 trace_server.py                       # 启动服务，默认 http://127.0.0.1:8765/
python3 trace_server.py --port 9000 --warm    # 换端口并预解析会话
python3 trace_server.py --cache 4             # 限制已解析会话缓存数

python3 gen_trace.py                          # 静态模式：全部会话 → trace/
python3 gen_trace.py path/to/x.jsonl -o out.html
python3 gen_trace.py --all                    # 取消 150 次调用上限，正文仍截 3000 字
```

`Ctrl+C` 停止服务。端口、访问令牌、缓存、隐私等配置项与 JSON API 速查见 [USAGE.md](USAGE.md)。

## 双模式

| 维度 | 完整模式（推荐） | 静态模式（离线兜底） |
| --- | --- | --- |
| 入口 | `trace_server.py` + 浏览器 | `gen_trace.py` → `trace/index.html` |
| 内容 | 零截断 | 最近 150 次调用，每块 3000 字 |
| 前端负担 | 每屏 10–67 KB | 单页 1–4.6 MB |
| 搜索 / 筛选 / JSON API | 有 | 无 |
| 额外要求 | 本地起服务 | 无，`file://` 双击即开 |
| 适用 | 日常排查、看全文、脚本取数 | 本地归档、无 Python 环境查看 |

双模式共用同一套解析原语，同一份数据的统计结果一致。

静态页面可能含原始会话与路径。公开演示请使用 [虚构练习](demo-handoff.html)。
