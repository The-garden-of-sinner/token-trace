# Token Trace 桌面启动性能报告

在旧实例仍在运行时，更新源码后再次点击图标，首屏会话列表可见的中位数从 **11.06 秒降到 3.90 秒**，缩短约 **65%**。源码相同的连续点击从 **11.64 秒降到 0.65 秒**，三轮都保留了原 PID 和内存缓存。以上是本机 205 个合成会话的 Chrome 实测。

## 回来后怎么用

照常点击桌面图标。当前机器的应用菜单项调用 `token-trace-relaunch.sh`，这个入口已接入仓库的启动器。直接运行 `./start.sh` 或 `./start.sh desktop` 也采用相同规则。

| 点击时的状态 | 启动器的行为 |
| --- | --- |
| 服务正在运行，运行源码内容相同 | 直接打开现有服务，保留索引和已解析的详情 |
| 服务正在运行，运行源码内容有变化 | 先检查新源码语法和启动日志路径，再优雅重启、打开新服务 |
| 只有文档、Git 提交信息或源码 mtime 变化 | 继续复用原进程 |
| 当前运行的是升级前、没有源码指纹的 Token Trace | 第一次点击时迁移一次，以后按内容判断 |
| 端口空闲 | 创建新实例，开始建索引 |
| 端口由其他程序占用，或访问令牌校验失败 | 报错退出，当前监听程序继续运行 |

新机器从源码安装桌面图标时，运行 `./install-desktop.sh`。已安装的旧图标如果直接调用无参数的 `start.sh`，同样会进入新逻辑。服务访问令牌仍由 `TRACE_TOKEN` 提供，关闭会话隐私所需的密码仍在本机终端由本人配置。性能测试使用独立的临时隐私配置。

## 原先的时间花在哪里

1. **桌面图标每次都重启。** 本机旧启动器每次点击都向旧实例发送关停请求，再按 250 毫秒的间隔轮询。即使只想重新打开网页，进程内已经建好的索引也要重做。
2. **旧版在监听端口前同步扫描全部会话。** 浏览器要等建索引结束才能开始导航。在 55 个可读外部会话的一次分段测试里，旧版扫描花了 6.80 秒，其中 Codex 为 3.89 秒，Antigravity 为 2.74 秒。
3. **HTML 收齐后还有显示延迟。** 旧首页带有 850 毫秒的启动遮罩，后台同时开始解析会话全文。作为对照，对原在线实例连续请求首页，已有缓存时完整 HTML 约 27～36 毫秒就返回。同一轮的首次请求约 956 毫秒。单次 HTTP 计时覆盖不到前面的重启和后面的浏览器绘制。

## 更新源码后的启动路径

**识别正在运行的代码。** 服务在启动时计算一次 SHA-256 指纹，通过已认证的 `/health` 响应头 `X-Token-Trace-Source` 返回。启动器按同一规则计算磁盘指纹。范围包括 `trace_server.py`、`gen_trace.py`、`pricing.py`、`core/*.py`、`sources/*.py` 和版本文件。文件名和内容都参与计算，因此未提交的修改、模块增删也能生效。启动脚本本身由每次点击直接执行。会话内容与密码配置均在指纹范围之外。[启动器实现](core/desktop.py)

**关停时等端口释放。** 旧进程确认收到 `POST /shutdown` 后，启动器改用短 TCP 连接观察监听端口。连续更新测试曾遇到旧进程在发送 HTTP 响应头后刚好退出，导致第二次更新误报探活失败。现在等待系统明确返回连接被拒绝，再让新进程绑定端口。

**把端口就绪和首页就绪分开。** 默认启动先绑定本机端口，后台线程随即建索引。`/health` 只检查进程，浏览器可以提前开始导航。首页请求等待这次索引完成，再返回统计和会话链接。详情预热在首个成功的首页 GET 返回后开始。后台启动且没人打开首页时，索引完成一秒后也会开始预热。显式指定 `trace_server.py --warm` 仍会先完成预热再监听。[服务与首页实现](trace_server.py)

**让不同 CPU 同时处理大库。** WorkBuddy 继续按每个 JSONL 的 mtime 和大小复用摘要。在 Linux 上，待解析文件至少 4 个且合计达到 32 MiB 时，最多使用 4 个 worker。它们解析 WorkBuddy 的同时，主进程扫描其他平台。结果按原文件顺序组装，首页源文件体积也直接复用扫描时的 stat。小库和单文件追加走原进程。索引和详情缓存都保存在内存中。[索引实现](gen_trace.py)

**首页摘要只做它需要的工作。** Codex 逐行解码 JSONL，摘要路径只处理标题候选、用量和块数，省去为工具输出等详情生成展示文本的工作。`.zst` 目前仍先解压，再逐行解析。Antigravity 的摘要直接查询用户步骤编号，完整 transcript 可以直接提供调用时间。旧格式需要从 SQLite 补时间时，只读取对应调用的 metadata。打开详情时仍会读取完整内容。[Codex 解析](sources/codex.py) · [Antigravity 解析](sources/antigravity.py)

**桌面首屏直接显示内容。** 启动器打开 `/?_desktop=1`。收到 HTML 即可显示列表，翻页也会去除这个一次性参数。常规浏览器直接访问 `/` 保留原有入场动画。多次快速点击通过目录锁串行判断是否需要重启，后续点击会看到已经就绪的新实例。[桌面入口](token-trace.desktop)

## 浏览器对照实测

测试于 2026-12-01，在同一台 Linux x86_64 机器上完成。系统 Python 为 3.8.10，Chrome 为 154.0.8037.57，进程可用 8 个逻辑 CPU。旧版取自 Git 提交 `311cd65`，使用当时已安装的强制重启脚本。两版均使用独立端口、相同数据和相同的浏览器判定条件。

| 已有实例时的点击场景 | 旧版完整 HTML | 新版完整 HTML | 旧版列表可见 | 新版列表可见 | 可见时间缩短 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 修改运行源码后点击 | 10.09 s | 3.59 s | 11.06 s | **3.90 s** | **65%** |
| 源码相同，再次点击 | 10.65 s | 0.35 s | 11.64 s | **0.65 s** | **94%** |

每格取三轮中位数。源码更新组三轮的新版可见时间分别为 **4.04、3.90、3.80 秒**，每轮都验证了 PID 更换。复用组三轮为 **0.78、0.65、0.53 秒**，PID 始终相同。每轮首页都有 32 个会话链接，API 报告总计 205 个会话。

- **数据**来自 `scripts/make_demo.py`。将最大的合成 WorkBuddy JSONL 克隆至总计 204 个文件，每份克隆的内容重复 8 遍，约 107 MiB。另有演示平台数据。两版对这 205 个会话的全部原有摘要字段和顺序逐项一致，合计 37,015 次调用。
- **起点**是执行桌面启动命令。测试把系统打开 URL 的动作转交给已经运行的隔离 Chrome 页签。每轮从空白页导航，源码更新组在临时 checkout 修改 `pricing.py`。
- **完整 HTML**耗时取启动器派发 URL 的时间加上浏览器导航的 `responseEnd`。**列表可见**用同一个单调时钟计时，要求文档加载完成、出现会话链接、Chrome 记录了首次内容绘制，并且启动遮罩已经隐藏或页面直接显示内容。
- **覆盖边界**包括服务切换、统计解析、HTML 传输和浏览器绘制。桌面环境派发物理双击以及从零启动整个浏览器的时间另计。操作系统文件缓存保持自然状态。真实历史库的文件大小、磁盘速度和同时运行的软件都会影响绝对秒数。

## 多平台冷索引实测

这里直接计时新 Python 进程里的索引构建，终点为完整的会话索引可用。此项独立于上面的 Chrome 测试。

| 数据范围 | 旧版 | 优化版 | 结果如何理解 |
| --- | ---: | ---: | --- |
| 当前环境可读的 55 个外部会话 | 6.80 s | 4.87 s | Codex 从 3.89 s 降到 3.20 s，Antigravity 从 2.74 s 降到 1.49 s |
| 上述外部源加 204 个合成 WorkBuddy 会话，共 259 个 | 15.13 s | **5.02 s** | 分步对照中，各平台仍串行时为 7.57 s，同时扫描后为 5.37 s。最终采用 spawn worker，再次测得 5.02 s |

这两行均为单次分段对照。当前环境对真实 WorkBuddy 目录的访问受限，混合库中的 WorkBuddy 部分使用合成数据。在线 8765 实例继续提供服务，已安装图标的真实启动命令在随机端口完成了旧版迁移、再次点击复用及令牌转义验证。

## 回归和复现

仓库自检 **381 项全部通过**，覆盖源码内容与 mtime 的区别、访问令牌不匹配、更新中出现语法错误、启动日志不可写，以及既有的隐私、详情、搜索和统计规则。另做了 **20 轮连续更新**，每轮并发启动三次，60 次启动请求恰好产生 20 次进程更换。抽取 Debian 包检查了桌面入口与源码指纹，并运行了 Windows 单文件包的内存加载器及服务 CLI 帮助入口。[回归用例](scripts/selftest.py)

下面的脚本可在仓库根目录直接运行。它在临时目录复制运行文件、生成同规模的合成数据，分别测量源码更新和复用时拿到完整首页的时间。它会核对 PID，退出时关闭自己的临时服务。这个快速复现只计到 HTML，适合日后修改代码时做对照。

```bash
python3 -B - <<'PY'
import http.client, json, os, secrets, shutil, socket, subprocess, sys, tempfile, time
from pathlib import Path

repo = Path.cwd()
with tempfile.TemporaryDirectory(prefix="tt-launch-") as tmp:
    root = Path(tmp)
    app, wb = root / "app", root / "wb"
    runtime = ["start.sh", "trace_server.py", "gen_trace.py", "pricing.py", "scripts/VERSION"]
    for folder in ("core", "sources"):
        runtime.extend(str(p.relative_to(repo)) for p in (repo / folder).glob("*.py"))
    for name in runtime:
        dest = app / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(repo / name), str(dest))
    subprocess.run([sys.executable, "-B", "scripts/make_demo.py", str(wb)], check=True,
                   stdout=subprocess.DEVNULL)
    logs = list((wb / "projects").rglob("*.jsonl"))
    largest = max(logs, key=lambda p: p.stat().st_size)
    data = (largest.read_bytes().rstrip(b"\n") + b"\n") * 8
    for i in range(204 - len(logs)):
        (largest.parent / ("bench-%04d.jsonl" % i)).write_bytes(data)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = secrets.token_hex(16)
    env = dict(os.environ, TRACE_PORT=str(port), TRACE_TOKEN=token, TRACE_NO_BROWSER="1", TRACE_IDLE_TIMEOUT="90",
               TRACE_PRIVACY_FILE=str(root / "privacy.json"), TRACE_MONITOR_URL=" ",
               TRACE_NO_UPDATE_CHECK="1", TRACE_LOG=os.devnull, WORKBUDDY_HOME=str(wb))
    for key, folder in (("CODEX_HOME", "codex"), ("DSH_HOME", "dsh"),
                        ("ZCODE_HOME", "zcode"), ("AG_HOME", "ag")):
        env[key] = str(wb / folder)

    def request(path, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        try:
            conn.request(method, path, headers={"Authorization": "Bearer " + token})
            res = conn.getresponse()
            assert res.status == 200, res.status
            return res.read()
        finally:
            conn.close()

    def measure(label):
        begin = time.perf_counter()
        subprocess.run([str(app / "start.sh"), "desktop"], env=env, check=True,
                       stdout=subprocess.DEVNULL)
        assert b'class="session-row"' in request("/?_desktop=1")
        elapsed = time.perf_counter() - begin
        health = json.loads(request("/api/health"))["data"]
        print("%s  %.3f s  PID %d  %d 个会话" %
              (label, elapsed, health["pid"], health["sessions"]))
        return health["pid"]

    started = False
    try:
        old = measure("首次启动")
        started = True
        with (app / "pricing.py").open("a", encoding="utf-8") as f:
            f.write("\n# local benchmark\n")
        new = measure("源码更新")
        assert new != old
        assert measure("源码未变") == new
    finally:
        if started:
            try:
                request("/shutdown", "POST")
            except OSError:
                pass
PY
```

下次定位慢启动时，先区分**等端口、等完整 HTML、等浏览器绘制**。若多个历史库同时变大，优先复测混合索引。若 HTML 已很快而列表仍晚出现，浏览器 Performance 面板里的导航、首次绘制与长任务更能解释剩余时间。
