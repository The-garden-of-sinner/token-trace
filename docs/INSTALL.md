# 安装与启动

[文档目录](README.md) · [Linux](#linux) · [Windows](#windows) · [命令行](#命令入口) · [服务参数](guide/config.md) · [安装 Skill](guide/integrations.md#安装-skill)

运行需要 Python 3.8+。浏览网页还需要本机浏览器，命令行可独立使用。读取压缩记录时需要 [zstd 支持](reference/data.md#各平台的统计口径)。

## Linux

Debian、Ubuntu、银河麒麟、统信 UOS 和 Deepin 可使用 deb 包。

```bash
curl -fLO "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/token-trace_all.deb"
sudo dpkg -i token-trace_all.deb
token-trace
```

`token-trace` 启动服务并打开浏览器。`token-trace status` 探活，`token-trace stop` 停止，`token-trace privacy-password` 管理隐私密码，`token-trace help` 查看用法，`TRACE_PORT=9000 token-trace` 换端口（未知参数会打印用法并以退出码 2 拒绝）。deb 附带 Agent 技能文件 `/usr/share/token-trace/skills/token-trace/SKILL.md`。安装时预编译字节码（`compileall`），运行期不写盘且无需每次重新编译。

在源码目录也可以直接启动。

```bash
./start.sh                     # 启动并打开浏览器
./start.sh status              # 探活，0 运行中，1 未运行或端口异常
./start.sh stop                # 停止
./start.sh privacy-password    # 设置或更改隐私密码
./start.sh help                # 查看用法（未知参数返回退出码 2）
TRACE_PORT=9000 ./start.sh     # 换端口
TRACE_NO_BROWSER=1 ./start.sh  # 后台启动，不开浏览器
```

源码未变时复用现有服务。服务、解析器或价格表更新后再次启动会自动重启并加载新源码，文档改动不触发重启。克隆到新机器先运行 `./install-desktop.sh` 安装桌面图标。`start.sh` 仅依赖 Python 3.8+ 标准库（按 `TRACE_PYTHON` → `/usr/bin/python3` → `PATH` 发现解释器），探活与关停均由 `core/desktop.py` 直连 loopback 完成，不依赖 `curl`，关停旧实例走 `POST /shutdown`。[启动性能实测](archive/README.md#桌面启动性能)

## Windows

下载[当前发行版](https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat)后双击即可运行。也可以用 PowerShell 下载。

```powershell
Invoke-WebRequest "https://github.com/The-garden-of-sinner/token-trace/releases/latest/download/TokenTrace.bat" -OutFile TokenTrace.bat
.\TokenTrace.bat
```

首次双击会把程序装到 `%LOCALAPPDATA%\TokenTrace`，自动创建桌面和开始菜单快捷方式，无需管理员权限。新开终端就能用 `tt`。从源码打包可在仓库根目录运行 `python scripts/build_win_bat.py`，再双击 `dist\TokenTrace.bat`。

**从旧版升级**，直接双击新版文件即可。即使下载时改了文件名或换了目录，原来的桌面图标也会指向新版。已有配置保留，安装成功后可以删掉下载的副本。

```powershell
.\TokenTrace.bat start         # 后台启动，不开浏览器
.\TokenTrace.bat status        # 查看运行状态
.\TokenTrace.bat stop          # 停止
.\TokenTrace.bat shortcut      # 修复快捷方式和 tt，不重启服务
```

源码运行需要 PowerShell 5.1+。

```powershell
.\windows\start.cmd                    # 启动并打开浏览器
.\windows\start.ps1 status             # 探活，0 运行中，1 未运行
.\windows\start.ps1 stop               # 停止
.\windows\start.ps1 restart            # 重启
.\windows\start.ps1 -Port 9000         # 换端口
.\windows\start.ps1 start -NoBrowser   # 后台启动，不开浏览器
.\windows\install-shortcut.ps1         # 注册源码版快捷方式和 tt 命令
```

数据目录默认 `%USERPROFILE%\.workbuddy`，可由 `-WorkBuddyHome` 或 `WORKBUDDY_HOME` 覆盖。

### Windows 安装与迁移

网页上的「下载到本地」只下载并校验附件。双击新版时先核实已有服务的身份与令牌，再切换旧版本。`tt` 查询复用已有服务，不更改安装目录或 PATH。

**找不到 `tt` 时**，先重开终端或 Agent 客户端，再用 `where.exe tt` 查看命令位置。若已有同名命令，PowerShell 可以按完整路径调用。

```powershell
& "$env:LOCALAPPDATA\TokenTrace\tt.cmd" sessions --here
```

若旧版因 `TRACE_TOKEN` 含中文而无法响应探活，启动器会保留原进程。手动退出旧服务后，再双击桌面图标。

**源码版**运行 `.\windows\install-shortcut.ps1` 后，`tt` 指向仓库的 `windows\bin\tt.cmd`。移除源码版快捷方式和对应的 PATH 项用 `.\windows\install-shortcut.ps1 -Remove`。

## 命令入口

| 运行方式 | 查看帮助 |
| --- | --- |
| Linux deb | `tt --help` 或 `token-trace q --help` |
| Windows 单文件版 | `tt --help` 或 `.\TokenTrace.bat q --help` |
| Linux 源码 | `./start.sh q --help` |
| Windows 源码 | `.\windows\start.ps1 q --help`，运行 `.\windows\install-shortcut.ps1` 后也可用 `tt --help` |
| 直接运行 Python | `python3 -B core/cli.py --help` |

`tt` 从执行目录匹配工作区。找不到命令时可使用表中同一行的替代入口。升级后服务可能仍运行旧代码，用 `status` 核对进程，用 [`/api/schema`](API.md) 确认支持的接口。端口被占用或令牌不匹配时先查明原因，避免重复启动。

### 用 uv 或 pipx 安装 CLI

已具备 Python 3.8+ 和 uv 或 pipx 时，在本仓库根目录选择一种用法。`.` 指当前源码目录。deb、BAT 或源码快捷方式已经提供 `tt` 时，继续用原入口即可。

| 目的 | 命令 |
| --- | --- |
| 从本地源码安装到 uv 独立环境 | `uv tool install --compile-bytecode --offline .` |
| 从本地源码安装到 pipx 独立环境 | `pipx install .` |

这两种安装方式都只注册 `tt`，不创建桌面快捷方式。安装后切换到真实项目目录运行 `tt handoff --here`。长期查询请使用已安装的工具，避免从临时环境启动后台服务后环境被回收。本机已有服务时查询会复用它。uv 默认不预编译字节码，加上 `--compile-bytecode` 可省去每次 `tt` 启动时重新编译本包（约 35 ms）；已按旧命令安装的环境重跑一次即可升级。pipx 走 pip 安装，默认已预编译。

如需卸载，按所选工具运行 `uv tool uninstall token-trace-local` 或 `pipx uninstall token-trace-local`。pipx 首次配置共享 pip 时可能需要下载，完全离线时优先使用已具备本地解释器的 uv。已在 uv 0.12.12 与 pipx 1.7.1 验证，早期 pipx 可能无法识别目录参数。不要省略本地路径或按同名公开包猜测安装来源。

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

python3 gen_trace.py                          # 静态模式，全部会话 → trace/
python3 gen_trace.py path/to/x.jsonl -o out.html
python3 gen_trace.py --all                    # 取消 150 次调用上限，正文仍截 3000 字
```

`Ctrl+C` 停止前台服务。另见[配置与隐私](guide/config.md)和 [JSON API](API.md)。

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

静态页面可能含原始会话与路径。公开演示请使用 [虚构练习](demo/demo-handoff.html)。
