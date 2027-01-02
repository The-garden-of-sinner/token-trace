#!/usr/bin/env python3
"""加载耗时探针：测量 tt 服务冷启动与首次打开页面的耗时，定位慢点。

默认会重启 127.0.0.1:8765 上的 tt 服务（先 `./start.sh stop`，再 `./start.sh`），
像桌面浏览器那样在端口可连的第一时间请求首页，并轮询 /api/health 记录各个
就绪里程碑：
    listen → health_ok → index_ready(轻索引) → home 首字节/完成 → deep_ready → digest 稳定
随后（最后一轮样本）按固定顺序测常用页面/接口的首次与二次响应耗时。

用法：
    python3 -B scripts/probe_load.py                 # 默认 2 个冷启动样本 + 页面测速
    python3 -B scripts/probe_load.py --samples 3
    python3 -B scripts/probe_load.py --no-restart    # 不重启，仅测当前服务已就绪后的页面
    python3 -B scripts/probe_load.py --stages        # 进程内分阶段测 scan_all(light) / scan_all(deep)
    python3 -B scripts/probe_load.py --json-out /tmp/probe.json

只发只读 GET（外加 stop/start 控制服务），不修改任何会话数据。
"""
import argparse
import http.client
import json
import os
import socket
import statistics
import subprocess
import sys
import threading
import time
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
DEFAULT_PORT = 8765
POLL_INTERVAL = 0.12
STABLE_FOR = 5.0
MAX_WAIT = 240.0


def http_get(port, path, timeout=180.0):
    """GET path 并记录分块到达时间（TTFB 与总耗时）；返回 dict 或 raise。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t_start = time.monotonic()
    try:
        conn.request("GET", path)
        res = conn.getresponse()
        first = None
        size = 0
        marks = []
        while True:
            try:
                buf = res.read1(16384)
            except AttributeError:          # Python 3.2 及更早没有 read1
                buf = res.read(16384)
            if not buf:
                break
            if first is None:
                first = time.monotonic() - t_start
            size += len(buf)
            if len(marks) < 6:
                marks.append((round(time.monotonic() - t_start, 3), size))
        total = time.monotonic() - t_start
        return {"status": res.status, "ttfb": first, "total": total,
                "bytes": size, "marks": marks}
    finally:
        conn.close()


def health(port, timeout=3.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/api/health")
        res = conn.getresponse()
        body = res.read()
        if res.status != 200:
            return None
        return json.loads(body.decode("utf-8")).get("data")
    except Exception:
        return None
    finally:
        conn.close()


def port_open(port):
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=0.1)
        s.close()
        return True
    except OSError:
        return False


def stop_service(root, port):
    """停止旧服务并等端口释放；返回 stop 命令耗时（秒）。"""
    t = time.monotonic()
    subprocess.run(["/bin/bash", os.path.join(root, "start.sh"), "stop"],
                   cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and port_open(port):
        time.sleep(0.03)
    return time.monotonic() - t


class Timeline(object):
    """冷启动样本的时间线：按 key 记录「自 t0 起」的秒数。"""

    def __init__(self, port):
        self.port = port
        self.t0 = None
        self.stop_s = None
        self.milestones = {}
        self.health_samples = []
        self.home = None
        self.home_err = None
        self.log_lines = []
        self.script_rc = None

    def mark(self, key, detail=None):
        now = time.monotonic() - self.t0
        if key not in self.milestones:
            self.milestones[key] = (round(now, 3), detail)

    def elapsed(self):
        return time.monotonic() - self.t0

    def record_health(self, h, now):
        """保存一次健康快照并更新里程碑；返回是否已稳定完成。"""
        self.health_samples.append((round(now, 3), {
            k: h.get(k) for k in ("uptime_s", "index_ready", "deep_ready",
                                  "sessions", "cached_sessions", "digest_sessions", "rss_mb")
        }))
        if "health_ok" not in self.milestones:
            self.mark("health_ok", "index_ready=%s deep_ready=%s" % (h.get("index_ready"), h.get("deep_ready")))
        if h.get("index_ready") is True:
            self.mark("index_ready", "sessions=%s" % h.get("sessions"))
        if h.get("deep_ready") is True:
            self.mark("deep_ready", "sessions=%s digest=%s" % (h.get("sessions"), h.get("digest_sessions")))
        ds = h.get("digest_sessions")
        if h.get("deep_ready") is True and "digest_stable" not in self.milestones and ds is not None:
            # 只有 deep 就绪之后仍连续 STABLE_FOR 秒不再变动，才算摘要预热收尾
            # （浅索引阶段 digest 数可能已满，不能提前判稳定）。
            last = self.milestones.get("_digest_last")
            if last is None or last[0] != ds:
                self.milestones["_digest_last"] = (ds, now)
            elif now - last[1] >= STABLE_FOR:
                self.mark("digest_stable", "digest=%s sessions=%s" % (ds, h.get("sessions")))
        return "deep_ready" in self.milestones and "digest_stable" in self.milestones


def poll_health_until_stable(tl):
    while True:
        now = tl.elapsed()
        if now > MAX_WAIT:
            tl.mark("probe_timeout", "%.0fs" % now)
            return
        h = health(tl.port)
        if h is not None and tl.record_health(h, now):
            return
        time.sleep(POLL_INTERVAL)


def read_lines(stream, tl):
    for raw in iter(stream.readline, b""):
        line = raw.decode("utf-8", "replace").rstrip()
        if line:
            tl.log_lines.append((round(tl.elapsed(), 3), line))


def cold_sample(root, port, sample_no):
    log_path = "/tmp/tt-probe-load-%d-%d.log" % (os.getpid(), sample_no)
    try:
        os.unlink(log_path)
    except OSError:
        pass
    stop_s = stop_service(root, port)
    if port_open(port):
        raise RuntimeError("端口 %d 未被释放，无法冷启动采样" % port)

    tl = Timeline(port)
    tl.stop_s = stop_s
    env = dict(os.environ)
    env["TRACE_NO_BROWSER"] = "1"
    env["TRACE_LOG"] = log_path
    env.pop("TRACE_VERBOSE", None)
    tl.t0 = time.monotonic()
    proc = subprocess.Popen(["/bin/bash", os.path.join(root, "start.sh")],
                            cwd=root, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    reader = threading.Thread(target=read_lines, args=(proc.stdout, tl), daemon=True)
    reader.start()

    def wait_script():
        tl.script_rc = proc.wait()
        tl.mark("start_sh_exit", "rc=%s" % tl.script_rc)

    th_script = threading.Thread(target=wait_script, daemon=True)
    th_script.start()

    # 端口一可连就发首页请求（与桌面浏览器行为一致）
    while time.monotonic() - tl.t0 < 30:
        if port_open(port):
            tl.mark("listen")
            break
        if proc.poll() is not None and not port_open(port):
            raise RuntimeError("start.sh 已退出（rc=%s），端口 %d 未监听：%s"
                               % (proc.returncode, port, "\n".join(tl.log_lines)))
        time.sleep(0.01)
    else:
        raise RuntimeError("端口 %d 在 30s 内未监听" % port)

    def fetch_home():
        try:
            r = http_get(port, "/", timeout=180.0)
            tl.home = r
            tl.mark("home_done", "status=%s ttfb=%.2fs total=%.2fs bytes=%d"
                    % (r["status"], r["ttfb"], r["total"], r["bytes"]))
        except Exception as e:                                  # noqa: BLE001
            tl.home_err = repr(e)
            tl.mark("home_err", repr(e))

    th_home = threading.Thread(target=fetch_home, daemon=True)
    th_home.start()
    poll_health_until_stable(tl)
    th_home.join(timeout=180)
    th_script.join(timeout=10)
    # 稳定后再取一次快照（含 rss / digest 数）
    final = health(port)
    if final is not None:
        tl.milestones["final_snapshot"] = (round(tl.elapsed(), 3), {
            k: final.get(k) for k in ("sessions", "cached_sessions", "digest_sessions", "rss_mb", "index_ready", "deep_ready")
        })
    lines = []
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip("\n") for ln in fh]
    except OSError:
        pass
    tl.milestones["service_log"] = lines[-30:]
    return tl


def sample_summary(tl):
    ms = tl.milestones
    def at(key):
        return ms.get(key, (None,))[0]
    out = {
        "stopped_old_s": tl.stop_s,
        "listen_s": at("listen"),
        "start_sh_exit_s": at("start_sh_exit"),
        "health_ok_s": at("health_ok"),
        "index_ready_s": at("index_ready"),
        "home_ttfb_s": None,
        "home_done_s": at("home_done"),
        "home_bytes": None,
        "home_marks": None,
        "deep_ready_s": at("deep_ready"),
        "digest_stable_s": at("digest_stable"),
        "sessions": (ms.get("final_snapshot", (None, {}))[1] or {}).get("sessions"),
        "digest_sessions": (ms.get("final_snapshot", (None, {}))[1] or {}).get("digest_sessions"),
        "rss_mb": (ms.get("final_snapshot", (None, {}))[1] or {}).get("rss_mb"),
        "home_err": tl.home_err,
        "service_log": [ln for ln in (ms.get("service_log") or []) if "GET /" not in ln],
    }
    if tl.home:
        out["home_status"] = tl.home["status"]
        out["home_ttfb_s"] = round(out["home_done_s"] - tl.home["total"] + tl.home["ttfb"], 3) if out["home_done_s"] is not None else None
        out["home_bytes"] = tl.home["bytes"]
        out["home_marks"] = tl.home["marks"]
    return out


def print_sample(no, s):
    def fmt(v, unit="s"):
        return ("%.2f%s" % (v, unit)) if isinstance(v, (int, float)) else "-"
    print("-- 冷启动样本 %d --" % no)
    print("  停止旧服务       %s" % fmt(s["stopped_old_s"]))
    print("  端口可连(listen) %s" % fmt(s["listen_s"]))
    print("  start.sh 退出    %s" % fmt(s["start_sh_exit_s"]))
    print("  health 首次 200  %s" % fmt(s["health_ok_s"]))
    print("  轻索引 index_ready %s" % fmt(s["index_ready_s"]))
    print("  首页首字节       %s（%s）" % (fmt(s["home_ttfb_s"]), s["home_bytes"]))
    print("  首页完成         %s" % fmt(s["home_done_s"]))
    print("  全量 deep_ready  %s" % fmt(s["deep_ready_s"]))
    print("  摘要预热稳定     %s（digest=%s/%s）" % (fmt(s["digest_stable_s"]), s["digest_sessions"], s["sessions"]))
    print("  完成后 RSS       %s MB" % s["rss_mb"])
    if s["home_marks"]:
        print("  首页分块到达     %s" % (s["home_marks"],))
    if s.get("home_err"):
        print("  首页错误         %s" % s["home_err"])


# ---------------------------------------------------------------- 页面测速

def biggest_sid(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("GET", "/api/sessions")
        res = conn.getresponse()
        data = json.loads(res.read().decode("utf-8")).get("data") or []
    finally:
        conn.close()
    if not data:
        return None
    top = max(data, key=lambda s: s.get("source_bytes") or 0)
    return top.get("id"), top.get("source_bytes"), top.get("src")


def page_list(port):
    pages = [
        ("首页 /", "/"),
        ("首页 / (二次)", "/"),
        ("/stats", "/stats"),
        ("/stats (二次)", "/stats"),
        ("/rank", "/rank"),
        ("/rank (二次)", "/rank"),
        ("/search?q=性能", "/search?q=" + quote("性能")),
        ("/find?q=error", "/find?q=error"),
        ("/tools", "/tools"),
        ("/api/sessions", "/api/sessions"),
        ("/api/stats", "/api/stats"),
        ("/api/analytics/calls", "/api/analytics/calls?limit=200"),
        ("/api/tools", "/api/tools"),
        ("/api/rank", "/api/rank"),
    ]
    big = biggest_sid(port)
    if big:
        sid, nbytes, src = big
        pages += [
            ("最大会话页 %s (%s, %.1fMB)" % (sid[:8], src, (nbytes or 0) / 1048576.0), "/s/" + sid),
            ("最大会话页 (二次)", "/s/" + sid),
            ("最大会话 handoff 页", "/s/%s?view=handoff" % sid),
            ("最大会话 calls 页", "/s/%s?view=calls" % sid),
            ("/api/s/%s/handoff" % sid[:8], "/api/s/%s/handoff" % sid),
        ]
    return pages


def run_pages(port, quiet=False):
    rows = []
    for label, path in page_list(port):
        try:
            r = http_get(port, path, timeout=180)
            rows.append({"label": label, "path": path, "status": r["status"],
                         "ttfb": round(r["ttfb"], 3) if r["ttfb"] is not None else None,
                         "total": round(r["total"], 3), "bytes": r["bytes"]})
            if not quiet:
                print("  %-44s %s ttfb=%6.3fs total=%7.3fs %8dB"
                      % (label, r["status"], r["ttfb"] or 0, r["total"], r["bytes"]))
        except Exception as e:                                  # noqa: BLE001
            rows.append({"label": label, "path": path, "err": repr(e)})
            if not quiet:
                print("  %-44s ERR %s" % (label, e))
    return rows


# ---------------------------------------------------------------- 进程内阶段剖析

def stages_profile(root):
    """在独立进程里复现服务冷启动的扫描阶段：scan_all(light) 与 scan_all(deep)。"""
    sys.path.insert(0, root)
    os.chdir(root)
    t_import = time.monotonic()
    import gen_trace as G
    import_t = time.monotonic() - t_import

    mark = {}
    t = time.monotonic()
    idx_light = G.scan_all(light=True)
    mark["scan_light_s"] = round(time.monotonic() - t, 3)
    mark["light_sessions"] = len(idx_light)

    t = time.monotonic()
    idx_deep = G.scan_all(force=False)
    mark["scan_deep_s"] = round(time.monotonic() - t, 3)
    mark["deep_sessions"] = len(idx_deep)
    mark["import_s"] = round(import_t, 3)
    return mark


# ---------------------------------------------------------------- 汇总与入口

def median(vals):
    vals = [v for v in vals if isinstance(v, (int, float))]
    return round(statistics.median(vals), 3) if vals else None


def main(argv=None):
    ap = argparse.ArgumentParser(description="tt 加载耗时探针")
    ap.add_argument("--port", type=int, default=int(os.environ.get("TRACE_PORT") or DEFAULT_PORT))
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--samples", type=int, default=2, help="冷启动样本数（默认 2）")
    ap.add_argument("--no-restart", action="store_true", help="不重启服务，仅测当前已就绪服务的页面")
    ap.add_argument("--no-pages", action="store_true", help="冷启动后不测页面清单")
    ap.add_argument("--stages", action="store_true", help="额外在子进程做 scan_all(light/deep) 阶段计时")
    ap.add_argument("--json-out", default="", help="把结构化结果写到该路径")
    args = ap.parse_args(argv)

    result = {"port": args.port, "samples": [], "stages": None, "pages": [], "ok": True}
    if args.stages:
        result["stages"] = stages_profile(args.root)
        print("阶段剖析（独立进程）:")
        for k, v in result["stages"].items():
            print("  %-18s %s" % (k, v))

    if args.no_restart:
        if not port_open(args.port):
            print("端口 %d 未监听，--no-restart 无法测页面" % args.port)
            result["ok"] = False
        elif not args.no_pages:
            print("当前服务页面测速:")
            result["pages"] = run_pages(args.port)
    else:
        summaries = []
        for i in range(1, max(1, args.samples) + 1):
            tl = cold_sample(args.root, args.port, i)
            s = sample_summary(tl)
            print_sample(i, s)
            summaries.append(s)
        result["samples"] = summaries
        print("\n中位数（%d 个样本）:" % len(summaries))
        for key in ("stopped_old_s", "listen_s", "health_ok_s", "index_ready_s",
                    "home_ttfb_s", "home_done_s", "deep_ready_s", "digest_stable_s"):
            print("  %-16s %s" % (key, median([s.get(key) for s in summaries])))
        if not args.no_pages:
            print("\n页面测速（冷启动就绪后按固定顺序首访）:")
            result["pages"] = run_pages(args.port)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1)
        print("\nJSON -> %s" % args.json_out)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
