"""同一批内存样本比较三种 CLI 的证据引用。只测输出结构，不代替 Agent 盲测。"""
import argparse
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import cli, demo
from scripts.handoff_cases import edit, sample, shell
from server import analytics, handoff, history


def cases():
    # 每例预先标出应能直接回查的块、允许放入已完成的结果块、必要的失败/待核对锚点及下一步。
    # 以真实块序号判断，不在正文里搜索数字，防止日志伪造引用。
    noise = [("assistant", "处理中") for i in range(7)]
    yield ("order", demo.sample(), {54, 55, 57, 58, 62, 63, 72, 73, 74, 75}, {58, 63, 77}, {55}, {73, 74}, "ci_log")
    yield ("retry", sample(shell("pytest a", "1 failed", 1), edit(), shell("pytest a", "1 passed", 0), *noise),
           {1, 3, 5}, {3, 5}, {1}, set(), "workspace")
    yield ("different-tests", sample(shell("pytest a", "1 failed", 1), shell("pytest b", "1 passed", 0)),
           {1, 3}, {3}, {1}, set(), "failure")
    yield ("stale", sample(shell("pytest", "5 passed"), edit(), *noise),
           {1, 3}, {1, 3}, set(), {1, 3}, "recheck")
    yield ("conflict", sample(shell("pytest", "FAIL cache", 0), ("assistant", "所有测试通过")),
           {0, 1}, set(), set(), {1}, "conflict")
    yield ("reader", sample(shell("cat pytest.log", "Exit code: 0\n1 failed", 0)),
           {0, 1}, set(), set(), {1}, "log")
    yield ("missing", sample(("user", "跑测试"), shell("pytest", None), *noise, src="antigravity"),
           {0, 1}, set(), set(), {1}, "missing")
    yield ("correction", sample(("user", "请上线"), ("user", "先审查，不要操作"), ("assistant", "已部署"), *noise),
           {1, 2}, set(), set(), {2}, "claim")
    yield ("marker", sample(edit(), ("user", "继续复测"), shell("go test ./...", "ok demo"),
                            parts=2, skipped=1, compaction=2),
           {1, 2, 3, 4}, {1, 4}, set(), set(), "workspace")
    yield ("pipeline", sample(shell("pytest | tail", "10 passed", 0)),
           {0, 1}, set(), set(), {1}, "compound")
    running = "Wall time: 0.1 seconds\nProcess running with session ID 7\nOutput:\n"
    ended = "Wall time: 1.0 seconds\nProcess exited with code 1\nOutput:\n1 failed"
    poll = ("write_stdin", {"session_id": 7, "chars": ""}, ended)
    yield ("async", sample(shell("pytest", running), *noise, poll),
           {0, 1, 9, 10}, set(), {10}, set(), "failure")
    yield ("collision", sample(shell("pytest a", running), shell("pytest b", running), poll),
           {0, 1, 2, 3}, set(), set(), {1, 3}, "missing")
    yield ("unknown-write", sample(edit(result=None), ("assistant", "已部署")),
           {0, 1}, set(), set(), {0, 1}, "write")
    yield ("large-log", sample(("user", "检查 CI"), shell("gh run view 12 --log-failed",
           "line\n"*4500+"FAIL: fixture\n"+"tail\n"*4500), *noise),
           {0, 1, 2}, set(), set(), {2}, "ci_log")
    # 压力例。让首屏取舍可见，不因默认展示条数限制而缩小必查集合。
    yield ("many-writes", sample(*(edit("src/item%d.py" % n) for n in range(6))),
           {1, 3, 5, 7, 9, 11}, {1, 3, 5, 7, 9, 11}, set(), {11}, "recheck")


def refs(mode, data):
    if mode == "handoff":
        rows = data["completed"] + data["failed"] + data["pending"] + [data["goal"], data["next"]]
        return {idx for row in rows if row for idx in row["refs"] + row.get("retry_refs", [])}
    rows = data if mode == "timeline" else data["dialogue"] + data["actions"] + data["background"]
    return {idx for row in rows for step in row.get("execution", {}).get("steps", [row])
            for idx in (step["idx"], step.get("result_idx")) if idx is not None}


def check(data, allowed, failed, pending, next_kind):
    got = {key: {idx for item in data[key] for idx in item["refs"]} for key in ("failed", "pending")}
    unexpected = [r["refs"][-1] for r in data["completed"] if r["refs"][-1] not in allowed]
    return dict(unexpected_completed=unexpected, missed_failures=sorted(failed-got["failed"]),
                missed_pending=sorted(pending-got["pending"]), expected_next=next_kind,
                actual_next=data["next"]["kind"])


def run(rounds=5):
    from types import SimpleNamespace
    host = SimpleNamespace(env=analytics.env, TYPES={"user", "assistant", "tool_call", "tool_result", "injected"})
    result = []
    modes = {"timeline": history.timeline, "brief": history.brief, "handoff": handoff.report}
    for name, d, required, allowed, failed, pending, next_kind in cases():
        original = deepcopy(d)
        task = {"case": name, "required": sorted(required)}
        for mode, make in modes.items():
            q = dict(budget_chars=["900"])
            if mode == "timeline":
                q["limit"] = ["5"]
            times = []
            for _ in range(rounds):
                start = time.perf_counter()
                doc = make(host, d, q)
                out = io.StringIO()
                with redirect_stdout(out):
                    cli.render(doc, mode)
                times.append(time.perf_counter()-start)
            ids = refs(mode, doc["data"])
            assert all(0 <= i < len(d["ctx"]) for i in ids), name
            task[mode] = dict(missing=sorted(required-ids), chars=len(out.getvalue()),
                              median_ms=round(statistics.median(times)*1000, 3))
            if mode == "handoff":
                task["checks"] = check(doc["data"], allowed, failed, pending, next_kind)
        assert d == original, name
        result.append(task)
    summary = {}
    for mode in modes:
        rows = [task[mode] for task in result]
        summary[mode] = dict(complete=sum(not r["missing"] for r in rows),
                             chars=sum(r["chars"] for r in rows),
                             median_chars=statistics.median(r["chars"] for r in rows),
                             median_ms=statistics.median(r["median_ms"] for r in rows))
    checks = [task["checks"] for task in result]
    return dict(tasks=len(result), rounds=rounds, budget_chars=900, modes=summary, cases=result,
                correct_next=sum(row["expected_next"] == row["actual_next"] for row in checks),
                unexpected_completed=sum(len(row["unexpected_completed"]) for row in checks),
                missed_failures=sum(len(row["missed_failures"]) for row in checks),
                missed_pending=sum(len(row["missed_pending"]) for row in checks))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    report = run()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("已知 SID，每例正文预算 900 字。完整指首屏引用覆盖该例全部必查块。")
        for mode, stats in report["modes"].items():
            print("%-9s %2d/%d 完整 · 输出 %d 字 · 单例中位 %.3f ms" %
                  (mode, stats["complete"], report["tasks"], stats["chars"], stats["median_ms"]))
        print("handoff 下一步命中 %(correct_next)d/%(tasks)d，意外完成项 %(unexpected_completed)d，"
              "遗漏失败引用 %(missed_failures)d，遗漏待核对引用 %(missed_pending)d" % report)
        for case in report["cases"]:
            c = case["checks"]
            if case["handoff"]["missing"] or c["actual_next"] != c["expected_next"] or any(
                    c[k] for k in ("unexpected_completed", "missed_pending", "missed_failures")):
                print(case["case"], "缺少块号", case["handoff"]["missing"], c)
    return int(report["correct_next"] != report["tasks"] or report["modes"]["handoff"]["complete"] != report["tasks"]
               or bool(report["unexpected_completed"] or report["missed_pending"] or report["missed_failures"]))


if __name__ == "__main__":
    sys.exit(main())
