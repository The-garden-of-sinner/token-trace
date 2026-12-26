"""WorkBuddy 交接回归。所有文本均为人工构造，不依赖真实历史或网络。"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.handoff_cases import edit, sample
from server import analytics, history, handoff


def bash(cmd, output, code=0):
    return ("Bash", {"command": cmd},
            "Stdout: %s\r\n\nStderr: (empty)\nExit Code: %s\nSignal: (none)" % (output, code))


def start(task="abc", command='python3 -B scripts/selftest.py > sample.log 2>&1; echo "EXIT=$?"; tail sample.log'):
    return ("Bash", {"command": command, "run_in_background": True},
            "Status: Running in background with task_id: %s\nCurrent Output (partial):" % task)


def poll(launch, output, state="completed", task=None, start_at=0):
    task_id = launch[2].splitlines()[0].split()[-1]
    return ("TaskOutput", {"task_id": task_id},
            "Shell ID: %s\nCommand: %s\nStatus: %s\nDuration: 1s\nTimestamp: 2026-01-01\n\n"
            "Stdout (delta; chars=%d-100; caught_up=true; more_expected=false):\n%s\n\n"
            "Stderr (delta; chars=0-0; caught_up=true; more_expected=false):\n(no new output)"
            % (task or task_id, launch[1]["command"], state, start_at, output))


def evaluate(*events):
    d = sample(*events, src="workbuddy")
    return list(history.actions(d["s"], d["ctx"])), handoff.report(analytics, d, {})["data"]


class WorkBuddyTests(unittest.TestCase):
    def test_shell_footer(self):
        ok = bash("cat foo.log", "Exit Code: 1\nFAIL unrelated")
        failure = bash("python3 -B scripts/selftest.py", "FAIL", 1)
        raw = ("Bash", {"command": "cat log"}, "Stdout: log\nExit Code: 0\nSignal: (none)")
        rows, data = evaluate(ok, failure, raw)
        self.assertEqual([r["exit_code"] for r in rows], [0, 1, None])
        self.assertEqual(data["failed"][0]["refs"], [2, 3])
        self.assertEqual(data["pending"][0]["kind"], "log")
        d = sample(failure, src="codex")
        self.assertIsNone(next(history.actions(d["s"], d["ctx"]))["exit_code"])

    def test_user_wrapper_and_receipt(self):
        path = "/hidden/path/example.py"
        _, data = evaluate(("user", "<user_query>修复错误</user_query>"),
                           edit(path, "Successfully edited file: "+path),
                           ("user", "<send_user_message_question_reply>approve</send_user_message_question_reply>"))
        self.assertEqual(data["goal"]["refs"], [0])
        self.assertEqual(data["completed"][0]["basis"], "receipt")
        self.assertNotIn(path, str(data))
        _, diff = evaluate(edit(path, "Successfully edited file: another.py"))
        self.assertFalse(diff["completed"])

    def test_unique_and_parallel(self):
        a, b = start(), start("xyz")
        ok = "EXIT=0\n共 16 项检查，失败 0 项"
        rows, doc = evaluate(a, b, poll(a, "EXIT=0", "running"), poll(b, "EXIT=1\nTraceback"),
                             poll(a, ok))
        self.assertEqual([x["status"] for x in rows[:2]], ["ok", "failed"])
        self.assertEqual(rows[0]["status_basis"], "heuristic")
        self.assertIsNone(rows[0]["exit_code"])
        self.assertEqual(rows[0]["result_idx"], 1)
        self.assertEqual(doc["completed"][0]["refs"], [0, 1, 4, 5, 8, 9])
        self.assertEqual(doc["failed"][0]["refs"], [2, 3, 6, 7])
        self.assertNotIn("sample.log", str(doc))

    def test_untrusted_or_missing(self):
        a = start()
        ok = "EXIT=0\n共 16 项检查，失败 0 项"
        fake = start(command="cat report.log")
        for events in [(a,), (a, poll(a, ok, "running")), (a, poll(a, ok, task="different")),
                       (a, poll(a, ok, start_at=12)), (a, poll(a, "EXIT=0")),
                       (a, poll(a, ok+"\nEXIT=1")), (a, poll(a, "EXIT=0\n共 16 项检查，失败 1 项")),
                       (a, a, poll(a, ok)), (fake, poll(fake, ok)), (poll(a, ok),)]:
            rows, doc = evaluate(*events)
            self.assertTrue(all(row["status"] == "unknown" for row in rows))
            self.assertFalse(doc["completed"])

    def test_closeout(self):
        events = []
        for i in range(5):
            events.append(bash("cat old.log", "FAIL previous step"))
        for i in range(2):
            a = start("a%d" % i)
            events.extend((a, poll(a, "EXIT=0\n共 %d 项检查，失败 0 项" % (10+i))))
        events.extend([edit(".workbuddy/memory/progress.md", "Successfully edited file: .workbuddy/memory/progress.md"),
                       ("user", "<user_query>清理后 push</user_query>"),
                       bash("git push upstream stage 2>&1 | tail", "To host:org/project\n   a123456..b234567  stage -> stage"),
                       bash("git status -sb", "## stage...upstream/stage")])
        _, data = evaluate(*events)
        self.assertEqual(data["next"]["kind"], "workspace")
        self.assertEqual(data["goal"]["refs"], [20])
        self.assertEqual(data["next"]["refs"], [21, 22, 23, 24])
        self.assertEqual(sum(row["kind"]=="test" for row in data["completed"]), 2)
        self.assertNotIn("recheck", [row["kind"] for row in data["pending"]])
        self.assertNotIn("upstream", str(data))
        for bad in (bash("git status -sb", "## stage...upstream/stage [ahead 1]"),
                    bash("echo test", "## stage...upstream/stage")):
            _, other = evaluate(*events[:-1], bad)
            self.assertFalse(any(r["kind"] == "git_tracking" for r in other["completed"]))

    def test_full_snapshot_and_performance_audit(self):
        a = start()
        name, args, raw = poll(a, "EXIT=0\n共 22 项检查，失败 0 项")
        full = (name, args, raw.replace("delta;", "full snapshot;"))
        note = ("Write", {"file_path": "review.md"}, "Successfully created and wrote to new file: review.md")
        rows, doc = evaluate(("user", "<user_query>请审计性能</user_query>"),
                             bash("git show HEAD:stats", "RSS 1.2 GB · 60 fps"),
                             bash("git pull", "Updating abc..def\nFast-forward"),
                             a, full, bash("python measure.py", "p50 (ms) 14.30, p95 23.0"), note)
        self.assertEqual(rows[2]["status"], "ok")
        self.assertEqual(doc["next"]["refs"], [1, 2, 9, 10])
        self.assertEqual(doc["next"]["kind"], "baseline")
        self.assertTrue({"git_pull", "test", "document"} <= {r["kind"] for r in doc["completed"]})
        self.assertFalse(any(r["kind"] == "recheck" for r in doc["pending"]))
        self.assertEqual(evaluate(a, (name, args, full[2].replace("chars=0-", "chars=10-")))[0][0]["status"],
                         "unknown")


if __name__ == "__main__":
    unittest.main()
