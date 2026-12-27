# 工程归档

[文档目录](../README.md) · [现行架构](../reference/architecture.md) · [实测数据](../reference/benchmarks.md) · [版本记录](../RELEASE.md#版本与更新)

以下记录按当时的版本、数据集和测试环境整理。当前安装与验证方法见[安装手册](../INSTALL.md)和[维护说明](../reference/maintenance.md)。

## 桌面启动性能

2026-12-01 至 12-02 的测试比较了每次重启服务与按源码指纹复用进程的首屏延迟。基线为 `311cd65`，对应改动见 [`01495ab`](https://github.com/The-garden-of-sinner/token-trace/commit/01495ab)。

### 首屏延迟

同一台 Linux x86_64 设备，8 个逻辑 CPU，Python 3.8.10，Chrome 154。使用 205 个合成会话、37,015 次调用，两个版本的会话摘要与排序一致。每组取 3 轮中位数。

| 已有服务时的操作 | 旧版完整 HTML | 新版完整 HTML | 旧版列表可见 | 新版列表可见 | 可见时间缩短 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 修改源码后启动 | 10.09 s | 3.59 s | 11.06 s | **3.90 s** | **65%** |
| 源码未变，再次启动 | 10.65 s | 0.35 s | 11.64 s | **0.65 s** | **94%** |

计时从执行启动命令开始。完整 HTML 以浏览器的 `responseEnd` 为准。列表可见还要求页面完成加载、已有会话链接、首次内容绘制完成且遮罩已消失。浏览器已启动，测试未计入浏览器自身的冷启动时间。

源码更新组逐轮核对进程更换，复用组逐轮确认 PID 不变。另做 20 轮并发启动，每轮 3 个请求，共触发 20 次进程更换。

### 索引和浏览器绘制

- **冷索引**　独立 Python 进程中，55 个外部会话的索引耗时从 6.80 s 降至 4.87 s。加入 204 个合成 WorkBuddy 会话后，从 15.13 s 降至 5.02 s。两组各测 1 次，终点为索引就绪。
- **平台切换**　另取 200 个已预热的合成会话，使用 Chrome 154、1260 × 840 视口、设备像素比 1.5，前后版本交替测量 5 轮。从全部来源切至 WorkBuddy，列表可见时间中位数从 1213 ms 降至 319 ms。此项从浏览器导航开始计时。

[原始启动报告与复现脚本](https://github.com/The-garden-of-sinner/token-trace/blob/v2.3.1/token-trace-accelerate.md)保留各轮读数、平台分项和绘制测试。报告中的命令行复现脚本只测到 HTML 返回，不含浏览器绘制。

## 初始代码审阅

2026-11-05 以 `c6d2b4f` 为基线，使用 Ubuntu 24.04.3、Python 3.11.1 和临时 HOME 中的隔离样本。下表为各阶段累计通过的检查数。

| 主题 | 验证范围 | 提交 | 累计通过 |
| --- | --- | --- | ---: |
| 输入容错 | 索引与详情对不完整 JSONL 行的处理、跳过行数提示 | [`f2632fc`](https://github.com/The-garden-of-sinner/token-trace/commit/f2632fc) | 10 |
| 访问控制 | 停服请求的来源校验、非本机绑定时的令牌要求 | [`284c98e`](https://github.com/The-garden-of-sinner/token-trace/commit/284c98e) | 23 |
| 正确性与并发 | 搜索高亮、模型识别、递归扫描、同会话并发解析 | [`d3ade7b`](https://github.com/The-garden-of-sinner/token-trace/commit/d3ade7b) | 32 |
| 接口与启动器 | 原文分页、空上下文边界、HEAD 请求、启动日志与路径转义 | [`d165c5e`](https://github.com/The-garden-of-sinner/token-trace/commit/d165c5e) | 43 |
| Windows 适配 | 数据目录、只读 SQLite 路径、启动脚本及编码 | [`e133e32`](https://github.com/The-garden-of-sinner/token-trace/commit/e133e32) | 54 |

Windows 适配阶段采用 Linux 上的路径模拟和脚本静态检查。后续原生测试范围见[部署与显示](../reference/limits.md#部署与显示)。

[原始审阅记录](https://github.com/The-garden-of-sinner/token-trace/blob/v2.3.1/REVIEW_CHANGES.md)保留问题编号、修改依据和逐阶段验证输出。
