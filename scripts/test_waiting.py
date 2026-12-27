"""等待客户端回归。全部响应、耗时、断线来自内存，不使用真实服务或会话。"""
from contextlib import redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import waiting


SID = "codex-test"
END = "2026-12-26T23:59:59+08:00"
OBSERVED = "2026-12-27T00:00:03+08:00"


def snapshot(status="running", *, anchor="A", turn="a", cursor="C", activity="1",
             eligible=False, retryable=False, pending=False, **fields):
    data = dict(sid=SID, status=status, turn_id=turn, observed_at=OBSERVED,
                basis="event", reason=None, last_activity_at=END,
                ended_at=END if status in ("completed", "failed", "aborted") else None,
                reply_idx=None, refs=[{"event_id": "id"}], truncated=False)
    data.update(fields)
    meta = dict(cursor=cursor, anchor=anchor, activity=activity, idle_eligible=eligible,
                retryable=retryable, reply_pending=pending)
    return dict(ok=True, data=data, meta=meta)


class Feed:
    """用 (秒数, 响应或异常) 指定单次读取耗时，默认瞬时完成。"""
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.now = 0
        self.times, self.params, self.budgets = [], [], []

    def sleep(self, delay):
        assert delay > 0
        self.now += delay

    def fetch(self, path, params, remaining):
        assert path == "/api/s/%s/turn-status" % SID and remaining > 0
        self.times.append(self.now)
        self.params.append(dict(params))
        self.budgets.append(remaining)
        doc = next(self.replies)
        if isinstance(doc, tuple):
            duration, doc = doc
            self.now += duration
        if isinstance(doc, BaseException):
            raise doc
        return doc

    def wait(self, **kwargs):
        return waiting.wait(SID, self.fetch, clock=lambda: self.now, sleep=self.sleep, **kwargs)


def rendered(doc):
    out = io.StringIO()
    with redirect_stdout(out):
        waiting.render(doc)
    return out.getvalue()


class Targets(unittest.TestCase):
    def test_next_cursor_starts_after_result_not_tail(self):
        a, b, c = "a"*32, "b"*32, "c"*32
        for status in ("completed", "failed", "aborted"):
            result = Feed(snapshot(status, anchor=b, turn="B", cursor=c)).wait(cursor="after:"+a)
            self.assertEqual(result["meta"]["next_cursor"], "after:"+b)
            self.assertNotIn("wait_cursor", result["meta"])
            later = Feed(snapshot("completed", anchor=c, turn="C", cursor=c))
            self.assertEqual(later.wait(cursor=result["meta"]["next_cursor"])["data"]["turn_id"], "C")
            self.assertEqual(later.params, [{"after": b}])
        for doc in (Feed(snapshot(anchor=b)).wait(timeout=1), Feed(snapshot("unknown", anchor=b)).wait(),
                    Feed(*([snapshot(anchor=b, eligible=True)]*2)).wait(allow_idle=1)):
            self.assertNotIn("next_cursor", doc["meta"])

    def test_sustained_growth_preserves_target_beyond_short_retries(self):
        a, b = "a"*32, "b"*32
        growing = snapshot("unknown", src="codex", reason="unstable_snapshot",
                           cursor=a, anchor=None, turn=None, retryable=True)
        growing["meta"]["growing"] = True
        for next_turn in (False, True):
            target = b if next_turn else a
            feed = Feed(snapshot(anchor=a, cursor=a), *([growing]*4),
                        snapshot("completed", anchor=target, turn=target[0], final_reply="done"))
            doc = feed.wait(next_turn=next_turn, reply=True)
            self.assertEqual(doc["data"]["final_reply"], "done")
            self.assertEqual(feed.params[1:], [{"after" if next_turn else "turn": a, "reply": 1}] * 5)
            short = Feed(snapshot(anchor=a, cursor=a), *([growing]*4))
            limited = short.wait(next_turn=next_turn, timeout=16)
            self.assertEqual(limited["data"]["status"], "timeout")
            self.assertEqual(limited["meta"]["wait_cursor"], ("after:" if next_turn else "turn:")+a)
        self.assertEqual(waiting.exit_code(Feed(growing).wait()), 6)

    def test_pending_user_can_wait_but_unknown_end_cannot_select_another_task(self):
        a, b = "a"*32, "b"*32
        pending = snapshot("unknown", src="codex", reason="pending_start", cursor=a,
                           anchor=None, turn=None, retryable=True)
        pending["meta"].update(part_issue="unbound_user", parts=27)
        done = snapshot("completed", anchor=b, turn="b", final_reply="answer")
        feed = Feed(pending, done)
        self.assertEqual(feed.wait(reply=True)["data"]["turn_id"], "b")
        self.assertEqual(feed.params[-1], dict(after=a, reply=1))
        pending["meta"]["part_issue"] = "unbound_end"
        self.assertEqual(waiting.exit_code(Feed(pending).wait()), 6)
        self.assertEqual(Feed(pending, done).wait(next_turn=True)["data"]["turn_id"], "b")
        for reason in ("unverified_parts", "multiple_parts", "ambiguous_turn"):
            unsafe = snapshot("unknown", src="codex", reason=reason, cursor=a, anchor=None, turn=None)
            unsafe["meta"].update(part_issue="private/path", parts=27)
            result = Feed(unsafe).wait(next_turn=True, reply=True)
            self.assertEqual(waiting.exit_code(result), 6)
            self.assertNotIn("private", str(result))

    def test_timeout_cursor_modes(self):
        a, b = "a"*32, "b"*32
        current = Feed(snapshot(anchor=a)).wait(timeout=.3)
        self.assertEqual(current["meta"]["wait_cursor"], "turn:"+a)
        self.assertIn("--cursor turn:"+a, rendered(current))
        later = Feed(snapshot("completed", turn="a", anchor=a))
        self.assertEqual(later.wait(cursor="turn:"+a)["data"]["turn_id"], "a")
        self.assertEqual(later.params, [{"turn": a}])
        target = Feed(snapshot(anchor=a, cursor=a)).wait(next_turn=True, timeout=.3)
        self.assertEqual(target["meta"]["wait_cursor"], "after:"+a)
        fresh = Feed(snapshot(anchor=b, turn="b"))
        selected = fresh.wait(cursor="after:"+a, timeout=.3)
        self.assertEqual(fresh.params, [{"after": a}])
        self.assertEqual(selected["meta"]["wait_cursor"], "turn:"+b)

    def test_cursor_validation_and_conflicts(self):
        for val in ("", "after:x", "turn:"+"f"*33, "x/"+"0"*32, "turn:../../a", 123):
            with self.assertRaises(ValueError):
                Feed().wait(cursor=val)
        with self.assertRaises(ValueError):
            Feed().wait(cursor="turn:"+"a"*32, next_turn=True)
        bad = Feed(snapshot("completed", anchor="b"*32, final_reply="secret"))
        result = bad.wait(cursor="turn:"+"a"*32, reply=True)
        self.assertEqual(result["data"]["status"], "unknown")
        self.assertNotIn("secret", str(result))

    def test_already_finished_and_default_privacy(self):
        for status, code in (("completed", 0), ("failed", 1), ("aborted", 3)):
            src = snapshot(status, final_reply="secret", candidate_reply="secret", raw="secret")
            src["meta"]["private"] = "secret"
            feed = Feed(src)
            doc = feed.wait()
            self.assertEqual(feed.params, [{}])
            self.assertEqual(waiting.exit_code(doc), code)
            self.assertTrue(doc["data"]["already_finished"])
            self.assertEqual(doc["data"]["ended_at"], END)
            self.assertEqual(doc["data"]["observed_at"], OBSERVED)
            self.assertEqual(doc["data"]["refs"], [{"event_id": "id"}])
            self.assertNotIn("secret", str(doc) + rendered(doc))
            self.assertIn("开始等待时已结束", rendered(doc))

    def test_backoff_recovers_on_activity(self):
        feed = Feed(*([snapshot()] * 5), snapshot(activity="2"), snapshot("completed"))
        doc = feed.wait()
        self.assertEqual(feed.times, [0, 2, 6, 14, 24, 34, 36])
        self.assertEqual(feed.params, [{}] + [{"turn": "A"}] * 6)
        self.assertEqual(doc["meta"], dict(elapsed_seconds=36, polls=7))
        self.assertFalse(doc["data"]["already_finished"])

    def test_next_keeps_first_cursor_then_first_anchor(self):
        feed = Feed(snapshot("completed", final_reply="old", pending=True),
                    snapshot("waiting", turn=None, anchor=None, cursor="C2"),
                    snapshot(anchor="B", turn="b", cursor="C3"),
                    snapshot("completed", anchor="B", turn="b", cursor="C4", final_reply="new"))
        doc = feed.wait(next_turn=True, reply=True)
        self.assertEqual(feed.params, [{}, {"after": "C", "reply": 1}, {"after": "C", "reply": 1},
                                       {"turn": "B", "reply": 1}])
        self.assertEqual(doc["data"]["turn_id"], "b")
        self.assertEqual(doc["data"]["final_reply"], "new")
        self.assertNotIn("old", str(doc))
        self.assertFalse(doc["data"]["already_finished"])

    def test_next_finishes_between_reads(self):
        feed = Feed(snapshot(), snapshot("completed", turn="b", anchor="B", cursor="C2"))
        doc = feed.wait(next_turn=True)
        self.assertEqual(feed.params, [{}, {"after": "C"}])
        self.assertEqual(waiting.exit_code(doc), 0)
        self.assertFalse(doc["data"]["already_finished"])

    def test_next_rejects_replayed_starting_snapshot(self):
        old = snapshot("completed", final_reply="old")
        doc = Feed(old, old).wait(next_turn=True, reply=True)
        self.assertEqual(waiting.exit_code(doc), 6)
        self.assertIsNone(doc["data"]["turn_id"])
        self.assertNotIn("old", str(doc))

    def test_never_follow_changed_target_or_reuse_its_evidence(self):
        for changed in (dict(turn="b"), dict(anchor="B")):
            feed = Feed(snapshot(), snapshot("completed", final_reply="secret", refs=["secret"], **changed))
            doc = feed.wait(reply=True)
            self.assertEqual(waiting.exit_code(doc), 6)
            self.assertEqual(doc["data"]["turn_id"], "a")
            self.assertIsNone(doc["data"]["ended_at"])
            self.assertNotIn("secret", str(doc))

    def test_late_reply_and_truncation(self):
        feed = Feed(snapshot("completed", pending=True), snapshot("completed", pending=True),
                    snapshot("completed", final_reply="reply", reply_idx=0, truncated=True))
        doc = feed.wait(reply=True)
        self.assertEqual(feed.params, [{"reply": 1}] + [{"turn": "A", "reply": 1}] * 2)
        self.assertTrue(doc["data"]["already_finished"])
        self.assertEqual(doc["data"]["final_reply"], "reply")
        self.assertIn("#0", rendered(doc))
        self.assertIn("已截断", rendered(doc))

    def test_pending_is_bounded_and_optional(self):
        src = snapshot("completed", pending=True, final_reply="unverified")
        self.assertEqual(Feed(src).wait()["meta"]["polls"], 1)
        self.assertEqual(Feed(src).wait(reply=True, timeout=0.25)["meta"]["polls"], 1)
        feed = Feed(src, src, src)
        doc = feed.wait(reply=True)
        self.assertEqual(waiting.exit_code(doc), 0)
        self.assertIsNone(doc["data"]["final_reply"])
        self.assertEqual(feed.times, [0, 0.5, 1])

    def test_pending_recheck_cannot_overwrite_terminal_status(self):
        for status in ("running", "failed", "aborted"):
            feed = Feed(snapshot("completed", pending=True), snapshot(status, final_reply="secret"))
            doc = feed.wait(reply=True)
            self.assertEqual(waiting.exit_code(doc), 6)
            self.assertNotIn("secret", str(doc))

    def test_permission_loss_or_ctrl_c_never_returns_cached_reply(self):
        for error in (RuntimeError("403"), RuntimeError("404"), KeyboardInterrupt()):
            feed = Feed(snapshot("completed", pending=True, final_reply="secret"), error)
            out = io.StringIO()
            with redirect_stdout(out), self.assertRaises(type(error)):
                feed.wait(reply=True)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(feed.params[-1], dict(turn="A", reply=1))


class Idle(unittest.TestCase):
    def test_strict_mode_and_unknown(self):
        no_signal = snapshot("unknown", reason="no_terminal_signal", eligible=True)
        self.assertEqual(waiting.exit_code(Feed(no_signal).wait()), 6)
        self.assertEqual(waiting.exit_code(Feed(snapshot(eligible=True)).wait(timeout=1)), 4)
        for why in ("history_replaced", "turn_ambiguous", "unsupported"):
            doc = Feed(snapshot("unknown", reason=why, eligible=True, final_reply="secret")).wait(
                allow_idle=5, reply=True)
            self.assertEqual(waiting.exit_code(doc), 6)
            self.assertNotIn("secret", str(doc))
        feed = Feed(no_signal, no_signal, no_signal)
        self.assertEqual(waiting.exit_code(feed.wait(allow_idle=5)), 5)
        self.assertEqual(feed.times, [0, 2, 5])
        self.assertEqual(feed.params[-1], {"turn": "A"})

    def test_slow_read_crossing_threshold_needs_new_confirmation(self):
        first = snapshot(eligible=True)
        feed = Feed((1, first), (3, first),
                    snapshot(eligible=True, ended_at=END, final_reply="secret", candidate_reply="maybe"))
        doc = feed.wait(allow_idle=4, reply=True)
        self.assertEqual(feed.times, [0, 3, 6])
        self.assertNotIn("candidate", feed.params[1])
        self.assertEqual(feed.params[-1], dict(turn="A", reply=1, candidate=1))
        self.assertEqual(doc["data"]["candidate_reply"], "maybe")
        self.assertNotIn("final_reply", doc["data"])
        self.assertIsNone(doc["data"]["ended_at"])
        self.assertNotIn("secret", str(doc))
        self.assertIn("候选答复", rendered(doc))

    def test_candidate_race_with_activity_or_terminal(self):
        feed = Feed(snapshot(eligible=True),
                    snapshot(eligible=True, activity="2", candidate_reply="stale"),
                    snapshot("completed", final_reply="done", candidate_reply="stale"))
        doc = feed.wait(allow_idle=2, reply=True)
        self.assertEqual(feed.times, [0, 2, 4])
        self.assertEqual(waiting.exit_code(doc), 0)
        self.assertEqual(doc["data"]["final_reply"], "done")
        self.assertNotIn("stale", str(doc))

    def test_approval_or_missing_activity_resets_timer(self):
        ready = snapshot(eligible=True)
        for blocked in (snapshot(eligible=False), snapshot(eligible=True, activity="")):
            feed = Feed(ready, blocked, ready, ready)
            doc = feed.wait(allow_idle=2)
            self.assertEqual(waiting.exit_code(doc), 5)
            self.assertEqual(feed.times, [0, 2, 4, 6])

    def test_disconnect_or_partial_line_resets_timer_not_target(self):
        ready = snapshot(eligible=True)
        for error in (OSError(), http.client.IncompleteRead(b"secret"),
                      snapshot("unknown", turn=None, anchor=None, retryable=True)):
            feed = Feed(ready, error, ready, ready)
            doc = feed.wait(allow_idle=2, reply=True)
            self.assertEqual(waiting.exit_code(doc), 5)
            self.assertEqual(feed.times, [0, 2, 2.5, 4.5])
            self.assertEqual(feed.params[2], dict(turn="A", reply=1))
            self.assertNotIn("secret", str(doc))


class Limits(unittest.TestCase):
    def test_timeout_includes_reads_and_clamps_sleep(self):
        feed = Feed((1, snapshot()), (1, snapshot()))
        doc = feed.wait(timeout=5)
        self.assertEqual(feed.times, [0, 3])
        self.assertEqual(feed.budgets, [5, 2])
        self.assertEqual(waiting.exit_code(doc), 4)
        self.assertEqual(doc["meta"]["elapsed_seconds"], 5)
        self.assertEqual(doc["data"]["turn_id"], "a")

    def test_late_response_or_socket_timeout_discards_all_evidence(self):
        for response in (snapshot("completed", final_reply="secret", refs=["secret"]),
                         TimeoutError("secret")):
            doc = Feed(snapshot(), (1, response)).wait(timeout=3, reply=True)
            self.assertEqual(waiting.exit_code(doc), 4)
            self.assertFalse(doc["data"]["already_finished"])
            for key in ("ended_at", "observed_at", "last_activity_at", "reply_idx"):
                self.assertIsNone(doc["data"][key])
            self.assertFalse(doc["data"]["refs"])
            self.assertNotIn("secret", str(doc) + rendered(doc))

    def test_retries_are_limited(self):
        transient = snapshot("unknown", retryable=True, reason="incomplete")
        feed = Feed(transient, transient, transient)
        self.assertEqual(waiting.exit_code(feed.wait(allow_idle=1)), 6)
        self.assertEqual(feed.params, [{}, {"turn": "A"}, {"turn": "A"}])
        with self.assertRaises(RuntimeError) as caught:
            Feed(OSError(), OSError(), http.client.BadStatusLine("secret")).wait()
        self.assertNotIn("secret", str(caught.exception))

    def test_unidentified_retry_never_picks_a_later_turn(self):
        partial = snapshot("unknown", retryable=True, turn=None, anchor=None)
        self.assertEqual(waiting.exit_code(Feed(partial).wait()), 6)
        feed = Feed(snapshot(), partial, snapshot("completed", turn="b", anchor="B"))
        doc = feed.wait(next_turn=True)
        self.assertEqual(feed.params, [{}, {"after": "C"}, {"after": "C"}])
        self.assertEqual(doc["data"]["turn_id"], "b")

    def test_incompatible_responses_are_not_evidence(self):
        for response in (None, {"ok": True, "data": [], "meta": {}}, snapshot("bogus"),
                         snapshot(sid="secret"), snapshot("completed", anchor=None),
                         snapshot("waiting"), snapshot(eligible="false")):
            with self.assertRaises(RuntimeError) as caught:
                Feed(response).wait()
            self.assertNotIn("secret", str(caught.exception))
        with self.assertRaises(RuntimeError):
            Feed(snapshot(cursor=None)).wait(next_turn=True)

    def test_invalid_arguments_never_fetch(self):
        for key in ("timeout", "allow_idle"):
            for value in (0, -1, float("nan"), float("inf")):
                with self.assertRaises(ValueError):
                    Feed().wait(**{key: value})
        with self.assertRaises(ValueError):
            waiting.wait("../abc", Feed().fetch)


class Command(unittest.TestCase):
    def invoke(self, response, *args):
        from core import cli
        buf = io.StringIO()
        with patch.dict(os.environ, TRACE_PORT="8888"), patch.object(cli, "ready"), \
                patch.object(cli, "fetch", side_effect=[response]), redirect_stdout(buf):
            code = cli.main(["wait", SID, "--json", *args])
        self.assertEqual(len(buf.getvalue().splitlines()), 1)
        return code, json.loads(buf.getvalue())

    def test_json_exit_codes(self):
        for status, expected in (("completed", 0), ("failed", 1), ("aborted", 3), ("unknown", 6)):
            response = snapshot(status, final_reply="answer")
            response["meta"]["time_basis"] = "event"
            code, doc = self.invoke(response)
            self.assertEqual(code, expected)
            self.assertNotIn("answer", str(doc))
            if not expected:
                self.assertTrue(doc["data"]["already_finished"])
                self.assertEqual(doc["meta"]["time_basis"], "event")
                self.assertEqual(self.invoke(response, "--reply")[1]["data"]["final_reply"], "answer")

    def test_bad_service(self):
        code, doc = self.invoke(RuntimeError("HTTP 404: SECRET"))
        self.assertEqual(code, 7)
        self.assertFalse(doc["ok"])
        self.assertNotIn("SECRET", str(doc))

    def test_no_baseline_on_incomplete_record(self):
        doc = Feed(snapshot("unknown", retryable=True)).wait(next_turn=True)
        self.assertEqual(doc["data"]["status"], "unknown")

    def test_incomplete_baseline_with_trusted_start(self):
        a, b = "a"*32, "b"*32
        f = Feed(snapshot("unknown", anchor=a, cursor=a, retryable=True),
                 snapshot("completed", anchor=b, cursor=b, turn="new"))
        self.assertEqual(f.wait(next_turn=True)["data"]["turn_id"], "new")
        self.assertEqual(f.params, [{}, {"after": a}])


if __name__ == "__main__":
    unittest.main()
