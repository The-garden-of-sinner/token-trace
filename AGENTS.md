# AGENTS.md — Token Trace 安装、升级与仓库护栏

本文件面向执行安装、升级、配置 Skill 或维护本仓库的 Agent。日常查询语法以 [skills/token-trace/SKILL.md](skills/token-trace/SKILL.md) 为准，完整安装参数以 [docs/INSTALL.md](docs/INSTALL.md) 为准，不在此重复。

## 定位与红线

- **运行环境**：Python 3.8+ 纯标准库，零第三方 Python 依赖；读取 `.zst` / `.zstd` 压缩记录时按平台依赖系统 `zstd` 或 Python 3.14+ `compression.zstd`。
- **无 PyPI 包**：严禁执行 `pip install token-trace`、`uv tool install token-trace` 或按同名公开包猜测安装来源；包内标识为 `token-trace-local`，仅从本仓库路径 `.` 或 GitHub Releases 产物安装。
- **只读边界**：本工具只读本机六平台会话记录（WorkBuddy / Codex / ZCode / DSH / Antigravity / OpenCode）。安装与自检过程中不得修改、清理或写入任何真实会话文件，也不得在未授权时重启或关闭用户正在使用的其他端口服务。
- **凭据安全**：严禁在输出、日志、文档或共享配置中打印或回显 `TRACE_TOKEN` 明文及带 `?token=` 的链接。

## 安装与升级前先识别环境

动手前先检测操作系统、Python 版本与已有入口（`which tt` / `which token-trace` / `where.exe tt`），不确定用户偏好时**先询问再安装**，不要擅自混装多套入口：

| 平台与方式 | 命令 / 入口 | 适用场景 |
| --- | --- | --- |
| Linux deb（推荐桌面/长期） | 下载最新 `token-trace_all.deb` 后 `sudo dpkg -i`；附带 `tt`、`token-trace` 与 `/usr/share/token-trace/skills/token-trace/SKILL.md` | Debian / Ubuntu / 麒麟 / UOS / Deepin |
| Linux / macOS 仅装 CLI（uv） | 在仓库根目录运行 `uv tool install --compile-bytecode --offline .` | 已有 `uv` 且只需 `tt` 命令（离线可用） |
| Linux / macOS 仅装 CLI（pipx） | 在仓库根目录运行 `pipx install .` | 已有 `pipx` 且只需 `tt` 命令 |
| Linux 源码直启 | `./start.sh`（无头用 `TRACE_NO_BROWSER=1 ./start.sh`）；`./start.sh q --help` | 开发调试或不装系统包 |
| Windows 单文件（推荐） | 下载并运行 `TokenTrace.bat`（装至 `%LOCALAPPDATA%\TokenTrace`，注册 `tt` 与快捷方式；升级直接重跑新版） | 无需管理员权限 |
| Windows 源码 | `.\windows\start.ps1 start -NoBrowser`；注册命令用 `.\windows\install-shortcut.ps1` | 源码开发 |

- 已有 `deb`、`TokenTrace.bat` 或源码快捷方式提供 `tt` 时，优先沿用原入口；升级后若旧进程仍在跑（`tt` 提示源码指纹不一致），经用户确认再在具备完整数据目录读取权限的宿主机终端重启服务（受限沙箱内勿擅自重启常驻进程，见 [docs/INSTALL.md](docs/INSTALL.md) 与 [docs/reference/maintenance.md](docs/reference/maintenance.md)）。
- 从 Releases 下载附件时按 `SHA256SUMS` 校验完整性（GitHub 不可达时可参考 [docs/INSTALL.md](docs/INSTALL.md) 的 `TRACE_MIRROR` 说明）；卸载 uv/pipx 入口用 `uv tool uninstall token-trace-local` 或 `pipx uninstall token-trace-local`。
- Windows 安装 `TokenTrace.bat` 后若当前终端找不到 `tt`，提示用户重开终端或改用 `%LOCALAPPDATA%\TokenTrace\tt.cmd` 全路径。

## 安装 Agent Skill

1. 优先复用 [skills/token-trace/SKILL.md](skills/token-trace/SKILL.md)（deb 位于 `/usr/share/token-trace/skills/token-trace`），或在服务启动后从 `http://127.0.0.1:8765/skill` 下载。
2. 将 `skills/token-trace` 目录软链或复制到目标宿主的用户级技能目录；WorkBuddy、Codex、DSH、Antigravity 的默认路径见 [docs/guide/integrations.md](docs/guide/integrations.md#安装-skill)。
3. **未列出的宿主（如 OpenCode、ZCode 或自定义路径）**：`docs/guide/integrations.md` 目前未登记 OpenCode 的技能目录，写入前先核实本机实际技能目录或向用户确认，禁止凭猜测创建目录。

## 最小验收清单

按顺序执行并向用户回报结果（自定义端口时替换 `8765`，启用令牌时附带 `Authorization: Bearer` 而不打印令牌值）：

1. **CLI 入口**：`tt --help`（或对应替代入口如 `./start.sh q --help`、`python3 -B core/cli.py --help`）退出码 0。
2. **离线自检（不读真实会话库）**：`python3 -B core/cli.py demo --handoff`（或 `tt demo --handoff`）正常输出虚构交接单。
3. **服务状态与健康检查**（若已启动服务）：运行对应 `status`（`token-trace status` / `./start.sh status` / `.\TokenTrace.bat status`），并请求 `GET http://127.0.0.1:8765/api/health`，核对 `ok`、`version`、`index_ready`。

## 修改本仓库时的护栏

- **文档清单与链接**：新增、删除或移动 `docs/` 下文件时同步更新 `scripts/docs.list`，并运行 `python3 -B scripts/test_docs.py` 校验清单、相对链接、锚点与 API 路由一致性（详见 [docs/reference/maintenance.md](docs/reference/maintenance.md)）。
- **测试隔离**：跑单测或 `scripts/selftest.py` 时隔离真实数据目录与端口，默认不开启持久化索引缓存写盘（参数见 [docs/guide/config.md](docs/guide/config.md)）。
- **与本地规则共存**：若工作区存在 `GEMINI.md`（如本地工具托管块），保持其托管区块原样；通用安装与仓库约束只维护在本文件。
