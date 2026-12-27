# Token Trace 文档

[项目首页](../README.md) · [English overview](../README.en.md) · [版本记录](RELEASE.md#版本与更新)

## 使用

| 任务 | 文档 |
| --- | --- |
| 启动本机服务或安装命令行 | [Linux](INSTALL.md#linux) · [Windows](INSTALL.md#windows) · [命令入口](INSTALL.md#命令入口) |
| 浏览会话和工具记录 | [使用手册](USAGE.md) · [命令速查](USAGE.md#命令速查) · [功能与界面](FEATURES.md) |
| 继续上次的工作 | [会话接续](USAGE.md#会话接续) · [压缩前后的原文](USAGE.md#压缩后找回用户要求和验证命令) · [轮次等待](USAGE.md#轮次等待) |
| 核对用量 | [数据来源](DATA.md) · [日期与可见范围](DATA.md#首页范围与对账) · [用量对照](USAGE.md#用量对照) |
| 管理可见范围和资源占用 | [隐私模式](CONFIG.md#隐私模式) · [端口与缓存](CONFIG.md) · [已知限制](LIMITS.md) |

## 接入

- **Agent**　[安装 Skill](INTEGRATIONS.md#安装-skill) · [只读 MCP](INTEGRATIONS.md#只读-mcp) · [跨平台接力案例与验收](RELAY.md)
- **HTTP**　[第一个请求与接口表](API.md) · [会话与工具](API-SESSIONS.md) · [轮次状态](API-TURNS.md) · [用量分析与导出](API-ANALYTICS.md)

## 开发与验证

[架构与实现](ARCHITECTURE.md) · [实测数据](BENCHMARKS.md) · [目录与自检](MAINTENANCE.md) · [发行产物](RELEASE.md)

[离线示例](USAGE.md#不读取本机历史的离线演示)使用虚构记录，可在没有本机会话的环境中复查命令和输出。
