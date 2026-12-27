"""只读接力实验的进程测试。临时服务和虚构记录，不调用任何模型。"""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import cli
from core.privacy import PrivacyRules
from scripts import check_relay, test_wait_e2e
from scripts.test_codex_turns import event, message, rollout
from scripts.test_wait_e2e import SID
from scripts.test_wait_multipart import append, at


NONCE = "1234567890abcdef12345678"
READY = "TT-READY/1 " + NONCE
ACK = "TT-ACK/1 " + NONCE


def turn(tid, second, answer):
    return at(second, event("task_started", tid), message("test input", role="user"),
              message(answer, phase="final_answer"),
              event("task_complete", tid, last_agent_message=answer))


class Replay(unittest.TestCase):
    def test_demo_uses_real_checks_and_stops_on_mismatch(self):
        from core import demo, relay

        # 让真实判定拒收第二个标记。演示不能在实际未收件时仍打印成功。
        with patch.object(cli, "fetch", side_effect=AssertionError("unexpected service call")), \
                patch.object(relay, "matches", side_effect=[True, False]) as matches:
            with self.assertRaisesRegex(ValueError, "confirmed"):
                demo.relay_walkthrough(demo.sample())
        self.assertEqual([c.args[2].split()[0] for c in matches.call_args_list], ["TT-READY/1", "TT-ACK/1"])


class Relay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proc = test_wait_e2e.WaitProcess()
        cls.addClassCleanup(cls.proc.doClassCleanups)
        cls.proc.setUpClass()

    def setUp(self):
        self.proc.source.write_bytes(rollout(turn("A", 0, "private\n" + READY)))

    def run_check(self, expected, cursor=None, nonce=NONCE, *, legacy=False, from_ready=None):
        args = ["arm" if cursor is None else "verify", SID, nonce, "--timeout", "5" if from_ready else "0.6"]
        if cursor is not None:
            args += ["--cursor", cursor]
        if from_ready is not None:
            args += ["--from-ready", from_ready]
        command = ([str(ROOT/"scripts/check_relay.py")] if legacy else
                   [str(ROOT/"core/cli.py"), "relay"])
        p = subprocess.run([sys.executable, "-B", *command, *args, *([] if legacy else ["--json"])],
                           env=self.proc.env, cwd=self.proc.home, capture_output=True,
                           encoding="utf8", timeout=10)
        self.assertEqual(p.returncode, expected, p.stdout+p.stderr)
        for text in ("private", self.proc.env["TRACE_TOKEN"], NONCE):
            self.assertNotIn(text, p.stdout+p.stderr)
        return json.loads(p.stdout)

    def arm(self):
        d = self.run_check(0)
        self.assertEqual((d["status"], d["turn_id"]), ("ready", "A"))
        self.assertTrue(d["wait_cursor"].startswith("after:"))
        return d["wait_cursor"]

    def test_cli_and_script_share_cursors(self):
        current = self.arm()
        self.assertEqual(self.run_check(0, legacy=True)["wait_cursor"], current)
        append(self.proc.source, turn("B", 10, "private\n" + ACK))
        self.assertEqual(self.run_check(0, current), self.run_check(0, current, legacy=True))

    def test_arm_from_receipt_uses_one_read(self):
        code, ready = self.proc.launch("--reply", "--timeout", "5")
        self.assertEqual(code, 0)
        cursor = ready["meta"]["next_cursor"]
        with patch.object(cli, "fetch", wraps=cli.fetch) as fetch:
            code, arm = check_relay.check(SID, NONCE, cli._wait_reader(
                self.proc.port, self.proc.env["TRACE_TOKEN"], start=False), timeout=5, from_ready=cursor)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual((code, arm), (0, dict(status="ready", wait_cursor=cursor, turn_id="A")))
        self.assertEqual(self.run_check(0, from_ready=cursor), arm)
        self.assertEqual(self.run_check(0, legacy=True, from_ready=cursor), arm)
        self.assertNotIn("review_cursor", self.run_check(6, nonce="0"*24, from_ready=cursor))
        self.assertEqual(self.run_check(7, from_ready="turn:"+cursor[6:])["status"], "stopped")

    def test_pinned_ready_cannot_hide_unbound_user(self):
        for i in range(26):
            path = self.proc.source.with_name("rollout-copy-%d.jsonl" % i)
            self.addCleanup(path.unlink, missing_ok=True)
            path.write_bytes(self.proc.source.read_bytes())
        code, ready = self.proc.launch("--reply", "--timeout", "5")
        self.assertEqual((code, ready["meta"]["parts"]), (0, 27))
        cursor = ready["meta"]["next_cursor"]
        self.assertEqual(self.run_check(0, from_ready=cursor)["turn_id"], "A")
        append(path, at(9, message("pause", role="user")))
        # 按 turn 仍能回查上一轮正式回执，但已有新请求等待原生起点。
        code, old = self.proc.launch("--cursor", "turn:"+cursor[6:], "--reply", "--timeout", "5")
        self.assertEqual((code, old["data"]["turn_id"]), (0, "A"))
        self.assertEqual(self.run_check(6, from_ready=cursor), dict(status="stopped", reason="ready_not_current"))

    def test_user_speaks_before_arm(self):
        cursor = self.arm()
        update = turn("pause", 10, "private pause")
        append(self.proc.source, update[:2])
        running = self.run_check(6, from_ready=cursor)
        self.assertEqual(running["turn_status"], "running")
        # 最新轮就算再次出现相同 READY，也不能覆盖用户的暂停要求。
        append(self.proc.source, update[2:]+turn("later", 20, READY))
        stopped = self.run_check(6, from_ready=cursor)
        self.assertEqual((stopped["reason"], stopped["turn_status"]), ("ready_not_current", "completed"))
        self.assertNotIn("wait_cursor", stopped)
        self.assertEqual(stopped["review_cursor"], running["review_cursor"])
        code, first = self.proc.launch("--cursor", stopped["review_cursor"], "--reply", "--timeout", "5")
        self.assertEqual((code, first["data"]["turn_id"]), (0, "pause"))
        self.proc.source.write_bytes(rollout(turn("replacement", 30, READY)))
        self.assertNotIn("review_cursor", self.run_check(6, from_ready=cursor))

    def test_local_nonce_and_no_autostart(self):
        command = [sys.executable, "-B", str(ROOT/"core/cli.py"), "relay", "new"]
        nonce = subprocess.check_output(command, cwd=self.proc.home,
                                        env=dict(self.proc.env, TRACE_PORT="disabled"), text=True).strip()
        self.assertRegex(nonce, r"^[0-9a-f]{24}$")
        with patch.object(cli, "ready", side_effect=AssertionError("unexpected service startup")), \
                patch.object(cli, "fetch", side_effect=ConnectionRefusedError) as fetch:
            with self.assertRaises(ConnectionRefusedError):
                cli._wait_reader(8765, "", start=False)("/api/s/demo/turn-status", {}, 1)
            self.assertFalse(fetch.call_args.kwargs["start"])

    def test_resume_and_catch_first_turn(self):
        start = self.arm()
        self.assertEqual(self.run_check(4, start)["wait_cursor"], start)
        b = turn("B", 10, "private\n" + ACK)
        append(self.proc.source, b[:2])
        pinned = self.run_check(4, start)["wait_cursor"]
        self.assertTrue(pinned.startswith("turn:"))
        append(self.proc.source, b[2:]+turn("C", 20, "unrelated"))
        for cursor in (start, pinned):
            result = self.run_check(0, cursor)
            self.assertEqual((result["status"], result["turn_id"]), ("confirmed", "B"))
            self.assertEqual(result["reply_idx"], 3)
            self.assertTrue(result["ended_at"])
            self.assertTrue(result["next_cursor"].startswith("after:"))
            self.assertNotEqual(result["next_cursor"], start)

    def test_no_search_past_wrong_target(self):
        cursor = self.arm()
        append(self.proc.source, turn("X", 10, ">" + ACK)+turn("Y", 20, ACK))
        stopped = self.run_check(6, cursor)
        self.assertEqual(stopped["reason"], "ack_unconfirmed")
        self.assertNotIn("next_cursor", stopped)
        self.assertNotIn("wait_cursor", stopped)
        self.assertTrue(stopped["review_cursor"].startswith("turn:"))
        code, actual = self.proc.launch("--cursor", stopped["review_cursor"], "--reply", "--timeout", "5")
        self.assertEqual((code, actual["data"]["turn_id"]), (0, "X"))
        self.assertEqual(actual["data"]["final_reply"], ">"+ACK)
        code, later = self.proc.launch("--cursor", actual["meta"]["next_cursor"], "--timeout", "5")
        self.assertEqual((code, later["data"]["turn_id"]), (0, "Y"))
        self.assertNotIn("final_reply", later["data"])

    def test_lost_history_cannot_issue_review_cursor(self):
        cursor = self.arm()
        self.proc.source.write_bytes(rollout(turn("different", 10, ACK)))
        stopped = self.run_check(6, cursor)
        self.assertEqual(stopped["turn_status"], "unknown")
        self.assertNotIn("review_cursor", stopped)

    def test_revocation(self):
        cursor = self.arm()
        PrivacyRules(sessions={SID: True}).save(self.proc.privacy)
        try:
            append(self.proc.source, turn("B", 10, ACK))
            self.assertEqual(self.run_check(7, cursor)["status"], "stopped")
            self.assertNotIn("review_cursor", self.run_check(7, from_ready=cursor))
        finally:
            PrivacyRules().save(self.proc.privacy)

    def test_boundary_changes_between_wait_and_check(self):
        def fetch(path, params, remaining):
            if params.get("reply"):
                append(self.proc.source, turn("B", 10, READY))
            return cli.fetch(path, params, self.proc.port, self.proc.env["TRACE_TOKEN"],
                             start=False, timeout=remaining)
        code, doc = check_relay.check(SID, NONCE, fetch, timeout=.6)
        self.assertEqual((code, doc["reason"]), (6, "ready_not_current"))
        self.assertTrue(doc["review_cursor"].startswith("turn:"))

    def test_incomplete_or_quoted_markers(self):
        data = dict(sid=SID, status="completed", turn_id="a", basis="task_complete",
                    ended_at="2026-12-27T00:00:00Z", truncated=False, final_reply=ACK)
        self.assertTrue(check_relay.matches(data, SID, ACK))
        for bad in (dict(sid="another"), dict(truncated=True), dict(ended_at=None),
                    dict(status="failed"), dict(status="aborted"), dict(basis="idle"),
                    dict(final_reply=None), dict(final_reply="> "+ACK), dict(final_reply=READY),
                    dict(final_reply=ACK+"\nextra"), dict(final_reply=READY+"\n"+ACK),
                    dict(final_reply=ACK+"\n"+ACK)):
            self.assertFalse(check_relay.matches(dict(data, **bad), SID, ACK))
        self.assertEqual(self.run_check(6, nonce="0"*24)["status"], "stopped")
        self.assertEqual(self.run_check(7, cursor="invalid")["status"], "stopped")


if __name__ == "__main__":
    unittest.main()
