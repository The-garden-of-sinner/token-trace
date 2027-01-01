#!/usr/bin/env python3
"""Tests and benchmarks for Codex parsing optimizations (#1, #3b, #4).

Covers:
  - Opt #1: byte-verified cross-shard prefix-checkpoint sharing (light + turn_index)
  - Opt #3b: keep_outputs=False in codex.parse / codex.build / gen_trace.build
  - Opt #4: lean=True byte-level fast path for plain function_call_output / custom_tool_call_output

Run tests:  python3 -B scripts/test_codex_opt.py
Run bench:  python3 -B scripts/test_codex_opt.py --bench
"""
import argparse
import collections
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.bloom import BloomBuilder
import gen_trace as G
from server import codex_parts
from sources import codex


def _rec(typ, ts="2026-03-01T00:00:01.000Z", **payload):
    return {"timestamp": ts, "type": typ, "payload": payload}


def _line(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _session_meta(sid="opt-sid-1234", cwd="/tmp/proj", tid=None, extra=None):
    pl = {"session_id": sid, "id": tid or sid, "cwd": cwd, "cli_version": "1.0.0"}
    if extra:
        pl.update(extra)
    return _rec("session_meta", ts="2026-03-01T00:00:00.000Z", **pl)


def _rollout_prefix(sid="opt-sid-1234", cwd="/tmp/proj", n_turns=60, payload_size=6000):
    buf = bytearray()
    buf += _line(_session_meta(sid=sid, cwd=cwd))
    buf += _line(_rec("turn_context", model="gpt-5-codex"))
    for i in range(n_turns):
        ts = "2026-03-01T00:%02d:%02d.000Z" % (i // 60, i % 60)
        tid = "turn-%03d" % i
        buf += _line(_rec("event_msg", ts=ts, type="task_started", turn_id=tid))
        buf += _line(_rec(
            "response_item", ts=ts, type="message", role="user",
            content=[{"type": "input_text", "text": "Request %d: %s" % (i, "ask " * 20)}],
        ))
        buf += _line(_rec(
            "response_item", ts=ts, type="reasoning",
            summary=[{"type": "summary_text", "text": "thinking step %d" % i}],
            encrypted_content="E" * 200,
        ))
        buf += _line(_rec(
            "response_item", ts=ts, type="function_call",
            name="shell_command", call_id="c-%d" % i,
            arguments=json.dumps({"cmd": "echo %d" % i}),
        ))
        buf += _line(_rec(
            "response_item", ts=ts, type="function_call_output",
            call_id="c-%d" % i, name="shell_command",
            output=("line %d " % i + "abcdefghij" * (payload_size // 10)),
        ))
        buf += _line(_rec(
            "response_item", ts=ts, type="message", role="assistant",
            phase="final_answer", turn_id=tid,
            content=[{"type": "output_text", "text": "Done %d." % i}],
        ))
        buf += _line(_rec(
            "token_usage_record", ts=ts, turn_id=tid,
            usage={"input_tokens": 1000 + i * 100, "cached_input_tokens": 500 + i * 50,
                   "output_tokens": 40 + i, "reasoning_output_tokens": 10},
        ))
        buf += _line(_rec(
            "event_msg", ts=ts, type="task_complete", turn_id=tid,
            last_agent_message="Done %d." % i,
        ))
    return bytes(buf)


def _suffix(start_i, n_turns=5):
    buf = bytearray()
    for i in range(start_i, start_i + n_turns):
        ts = "2026-03-01T01:%02d:%02d.000Z" % (i // 60, i % 60)
        tid = "turn-%03d" % i
        buf += _line(_rec("event_msg", ts=ts, type="task_started", turn_id=tid))
        buf += _line(_rec(
            "response_item", ts=ts, type="message", role="user",
            content=[{"type": "input_text", "text": "Follow-up %d" % i}],
        ))
        buf += _line(_rec(
            "response_item", ts=ts, type="message", role="assistant",
            phase="final_answer", turn_id=tid,
            content=[{"type": "output_text", "text": "Reply %d." % i}],
        ))
        buf += _line(_rec(
            "token_usage_record", ts=ts, turn_id=tid,
            usage={"input_tokens": 5000 + i * 10, "cached_input_tokens": 4000, "output_tokens": 55},
        ))
        buf += _line(_rec(
            "event_msg", ts=ts, type="task_complete", turn_id=tid,
            last_agent_message="Reply %d." % i,
        ))
    return bytes(buf)


def _reset_ckpts():
    with codex._TAIL_LOCK:
        codex._TAIL_CKPT.clear()
        codex._TURN_CKPT.clear()
        for k in codex._PREFIX_STATS:
            codex._PREFIX_STATS[k] = 0
    codex._PARSED.clear()


class _FakePrivacy:
    def __init__(self, blocked=()):
        self.blocked = set(blocked)

    def enabled(self, s):
        return s.get("id") in self.blocked


class _FakeStore:
    def __init__(self, blocked=()):
        import threading
        self.lock = threading.Lock()
        self._wait_parts = collections.OrderedDict()
        self.privacy = _FakePrivacy(blocked)


class PrefixCheckpointTest(unittest.TestCase):
    def setUp(self):
        _reset_ckpts()

    def tearDown(self):
        _reset_ckpts()

    def test_cross_shard_borrow_exact_hit_and_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = _rollout_prefix(n_turns=80, payload_size=5000)
            a = Path(tmp) / "rollout-a.jsonl"
            b = Path(tmp) / "rollout-b.jsonl"
            a.write_bytes(prefix)
            b.write_bytes(prefix + _suffix(80, n_turns=6))
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0):
                ra = codex.parse_one(str(a))[1]
                self.assertEqual(ra, codex.parse(str(a), keep_ctx=False))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 0)
                rb = codex.parse_one(str(b))[1]
                self.assertEqual(rb, codex.parse(str(b), keep_ctx=False))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 1)
                self.assertEqual(codex._PREFIX_STATS["borrow_bytes"], len(prefix))

    def test_mid_file_one_byte_divergence_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = _rollout_prefix(n_turns=80, payload_size=5000)
            # Flip 1 byte in the middle of an output string (well past 4 KB head).
            target = prefix.find(b"line 40 ")
            self.assertGreater(target, codex._TAIL_HEAD_BYTES * 2)
            diverged = bytearray(prefix)
            diverged[target + 12] ^= 1
            # Make sure diverged line is still valid JSON with changed content.
            diverged = bytes(diverged)
            a = Path(tmp) / "rollout-a.jsonl"
            b = Path(tmp) / "rollout-b.jsonl"
            a.write_bytes(prefix)
            b.write_bytes(diverged + _suffix(80, n_turns=3))
            # Case 1: no mid-file marks -> full reject.
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0), \
                    patch.object(codex, "_PREFIX_MARK_MIN", 1 << 30):
                codex.parse_one(str(a))
                rb = codex.parse_one(str(b))[1]
                self.assertEqual(rb, codex.parse(str(b), keep_ctx=False))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 0)
                self.assertEqual(codex._PREFIX_STATS["reject"], 1)
            # Case 2: mid-file marks enabled -> borrows ONLY up to a mark strictly before divergence.
            _reset_ckpts()
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0), \
                    patch.object(codex, "_PREFIX_MARK_MIN", 64 * 1024):
                codex.parse_one(str(a))
                rb2 = codex.parse_one(str(b))[1]
                self.assertEqual(rb2, codex.parse(str(b), keep_ctx=False))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 1)
                self.assertLess(codex._PREFIX_STATS["borrow_bytes"], target + 12)

    def test_mid_file_divergence_changes_call_metrics_without_false_borrow(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = _rollout_prefix(n_turns=40, payload_size=5000)
            needle = b'"input_tokens":3000,'
            pos = prefix.index(needle)
            self.assertGreater(pos, codex._TAIL_HEAD_BYTES * 2)
            b_bytes = prefix.replace(needle, b'"input_tokens":9999,', 1) + _suffix(40, 2)
            a = Path(tmp) / "rollout-a.jsonl"
            b = Path(tmp) / "rollout-b.jsonl"
            a.write_bytes(prefix)
            b.write_bytes(b_bytes)
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0), \
                    patch.object(codex, "_PREFIX_MARK_MIN", 1 << 30):
                codex.parse_one(str(a))
                rb = codex.parse_one(str(b))[1]
                expected = codex.parse(str(b), keep_ctx=False)
                self.assertEqual(rb, expected)
                self.assertIn(9999, [c["pin"] for c in rb["calls"]])
                self.assertEqual(codex._PREFIX_STATS["reject"], 1)

    def test_shorter_sibling_borrows_mid_mark_and_source_mutation_invalidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = _rollout_prefix(n_turns=40, payload_size=5000)
            p2 = p1 + _suffix(40, 40)
            big = Path(tmp) / "rollout-big.jsonl"
            small = Path(tmp) / "rollout-small.jsonl"
            big.write_bytes(p2)
            small.write_bytes(p1 + _suffix(100, 3))
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0), \
                    patch.object(codex, "_PREFIX_MARK_MIN", 32 * 1024):
                codex.parse_one(str(big))
                rs = codex.parse_one(str(small))[1]
                self.assertEqual(rs, codex.parse(str(small), keep_ctx=False))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 1)
                self.assertLessEqual(codex._PREFIX_STATS["borrow_bytes"], len(p1))
                # Mutating source file invalidates its fsig so a new sibling won't borrow it.
                _reset_ckpts()
                codex.parse_one(str(big))
                big.write_bytes(p2 + _suffix(200, 1))
                c = Path(tmp) / "rollout-c.jsonl"
                c.write_bytes(p2 + _suffix(300, 1))
                rc = codex.parse_one(str(c))[1]
                self.assertEqual(rc, codex.parse(str(c), keep_ctx=False))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 0)

    def test_turn_index_borrowing_isolation_privacy_and_collect(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = _rollout_prefix(sid="shared-turn-sid", cwd=tmp, n_turns=60, payload_size=5000)
            a = Path(tmp) / "rollout-a.jsonl"
            b = Path(tmp) / "rollout-b.jsonl"
            sub = Path(tmp) / "rollout-sub.jsonl"
            a.write_bytes(prefix)
            b.write_bytes(prefix + _suffix(60, n_turns=4))
            sub.write_bytes(
                _line(_session_meta(sid="shared-turn-sid", tid="child-tid", cwd=tmp,
                                    extra={"parent_thread_id": "shared-turn-sid"}))
                + prefix
            )
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0):
                # Mode isolation: light ckpt must NOT be borrowed by turn_index.
                codex.parse_one(str(a))
                ra_turn = codex.parse_turns(str(a))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 0)
                self.assertEqual(ra_turn, codex.parse(str(a), turn_index=True))
                rb_turn = codex.parse_turns(str(b))
                self.assertEqual(rb_turn, codex.parse(str(b), turn_index=True))
                self.assertEqual(codex._PREFIX_STATS["borrow"], 1)
                self.assertEqual(codex._PREFIX_STATS["borrow_bytes"], len(prefix))
                # Sub-thread early break must not poison _TURN_CKPT.
                r_sub = codex.parse_turns(str(sub))
                self.assertTrue(r_sub["meta"].get("_turn_other_thread"))
                self.assertNotIn(str(sub), codex._TURN_CKPT)
                # Privacy cache=False drops existing entry and does not save.
                codex.parse_turns(str(a), cache=False)
                self.assertNotIn(str(a), codex._TURN_CKPT)

                # codex_parts.collect parses main (larger shard b) first, then shorter shard a.
                _reset_ckpts()
                sa, sb = os.stat(str(a)), os.stat(str(b))
                group = (
                    (str(a), (sa.st_mtime_ns, sa.st_size)),
                    (str(b), (sb.st_mtime_ns, sb.st_size)),
                )
                sess = {
                    "id": "codex-shared-turn-sid",
                    "file": str(b),
                    "ws": tmp,
                    "root": "",
                    "_parts": 2,
                    "_rev": ("codex", str(b), (sb.st_mtime_ns, sb.st_size), group),
                }
                store = _FakeStore()
                with patch.object(codex, "_PREFIX_MARK_MIN", 64 * 1024):
                    joined = codex_parts.collect(store, sess)
                    self.assertEqual(len(joined["rows"]), 64)
                    self.assertEqual(codex._PREFIX_STATS["borrow"], 1)
                    self.assertGreater(codex._PREFIX_STATS["borrow_bytes"], 0)
                    self.assertLessEqual(codex._PREFIX_STATS["borrow_bytes"], len(prefix))
                # Privacy-enabled session must not persist to _TURN_CKPT.
                _reset_ckpts()
                priv_store = _FakeStore(blocked=[sess["id"]])
                with patch.object(codex, "_PREFIX_MARK_MIN", 64 * 1024):
                    codex_parts.collect(priv_store, sess)
                self.assertEqual(len(codex._TURN_CKPT), 0)

    def test_turn_index_divergence_and_legacy_fresh_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = bytearray()
            prefix += _line(_session_meta(sid="mix-sid"))
            prefix += _line(_rec(
                "event_msg", type="token_count",
                info={"total_token_usage": {"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 10}},
            ))
            prefix += _line(_rec(
                "response_item", type="message", role="user",
                content=[{"type": "input_text", "text": "pad " * 80000}],
            ))
            prefix_b = bytes(prefix)
            a = Path(tmp) / "rollout-a.jsonl"
            b = Path(tmp) / "rollout-b.jsonl"
            a.write_bytes(prefix_b)
            b.write_bytes(prefix_b + _line(_rec(
                "token_usage_record",
                usage={"input_tokens": 123, "cached_input_tokens": 0, "output_tokens": 7},
            )))
            with patch.object(codex, "_TAIL_CKPT_MIN_BYTES", 0):
                codex.parse_one(str(a))
                rb = codex.parse_one(str(b))[1]
                self.assertEqual(rb, codex.parse(str(b), keep_ctx=False))
                self.assertEqual([c["pin"] for c in rb["calls"]], [123])


class KeepOutputsTest(unittest.TestCase):
    def test_keep_outputs_false_parity_and_skips_reasoning(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-ko.jsonl"
            data = (
                _line(_session_meta(sid="ko-sid-0001", cwd=tmp))
                + _line(_rec("turn_context", model="gpt-5-codex"))
                + _line(_rec("event_msg", type="task_started", turn_id="t1"))
                + _line(_rec("response_item", type="message", role="user",
                             content=[{"type": "input_text", "text": "hello world"}]))
                + _line(_rec("response_item", type="reasoning",
                             summary=[{"type": "summary_text", "text": "secret reasoning text"}],
                             encrypted_content="Z" * 128))
                + _line(_rec("response_item", type="function_call", name="shell_command",
                             call_id="c1", arguments='{"cmd":"ls"}'))
                + _line(_rec("response_item", type="message", role="assistant",
                             phase="final_answer", turn_id="t1",
                             content=[{"type": "output_text", "text": "here are files"}]))
                + _line(_rec("token_usage_record", turn_id="t1",
                             usage={"input_tokens": 200, "cached_input_tokens": 100,
                                    "output_tokens": 30, "reasoning_output_tokens": 5}))
                + _line(_rec("response_item", type="function_call_output", call_id="c1",
                             name="shell_command", output="file1\nfile2"))
                + _line(_rec("event_msg", type="compaction"))
                + _line(_rec("compacted", replacement_history=[]))
                + _line(_rec("event_msg", type="task_complete", turn_id="t1",
                             last_agent_message="here are files"))
            )
            p.write_bytes(data)
            full_r = codex.parse(str(p), keep_ctx=True, tokens=True, keep_outputs=True)
            with patch.object(codex, "_reasoning_summary_text",
                              side_effect=AssertionError("must not decode reasoning")):
                thin_r = codex.parse(str(p), keep_ctx=True, tokens=True, keep_outputs=False)
            self.assertEqual(thin_r["ctx"], full_r["ctx"])
            self.assertEqual(thin_r["sid"], full_r["sid"])
            self.assertEqual(thin_r["cwd"], full_r["cwd"])
            self.assertEqual(thin_r["title"], full_r["title"])
            self.assertEqual(thin_r["bad"], full_r["bad"])
            # Same want_reason_out gating as lean=True: reasoning lines skipped, _reasoning_tokens kept.
            rkeys = ("_enc_reasoning_count", "_enc_reasoning_bytes", "_reasoning_summary_count")
            self.assertEqual(
                thin_r["meta"],
                {k: v for k, v in full_r["meta"].items() if k not in rkeys},
            )
            self.assertEqual(thin_r["meta"]["_reasoning_tokens"], 5)
            self.assertTrue(full_r["calls"][0].get("out"))
            self.assertEqual(thin_r["calls"][0].get("out", []), [])
            stripped_full = [{k: v for k, v in c.items() if k != "out"} for c in full_r["calls"]]
            stripped_thin = [{k: v for k, v in c.items() if k != "out"} for c in thin_r["calls"]]
            self.assertEqual(stripped_thin, stripped_full)

            # gen_trace.build pass-through for codex://
            ctx_f, calls_f, meta_f, turns_f = G.build(
                "codex://ko-sid-0001", full=True, tokens=True, file_hint=str(p), keep_outputs=True)
            ctx_t, calls_t, meta_t, turns_t = G.build(
                "codex://ko-sid-0001", full=True, tokens=True, file_hint=str(p), keep_outputs=False)
            self.assertEqual(ctx_t, ctx_f)
            self.assertEqual(meta_t, {k: v for k, v in meta_f.items() if k not in rkeys})
            self.assertEqual(turns_t, turns_f)
            self.assertTrue(calls_f[0]["out"])
            self.assertEqual(calls_t[0]["out"], [])
            self.assertEqual(
                [{k: v for k, v in c.items() if k != "out"} for c in calls_t],
                [{k: v for k, v in c.items() if k != "out"} for c in calls_f],
            )


class LeanFastOutputTest(unittest.TestCase):
    def _build_fixture(self):
        lines = [
            _line(_session_meta(sid="fo-sid-0001")),
            _line(_rec("turn_context", model="gpt-5-codex")),
            _line(_rec("response_item", type="function_call", name="shell_command",
                       call_id="c-plain", arguments='{"cmd":"echo hi"}')),
            # 1. plain ASCII function_call_output
            _line(_rec("response_item", type="function_call_output", call_id="c-plain",
                       name="shell_command", output="plain ascii output 12345")),
            # 2. custom_tool_call_output with escaped quotes/newlines/tabs/backslashes/slash
            _line(_rec("response_item", type="custom_tool_call_output", call_id="c-esc",
                       name="apply_patch", output='line1\nline2\t"quoted"\\slash/\b\f')),
            # 3. empty string output
            _line(_rec("response_item", type="function_call_output", call_id="c-empty",
                       name="shell_command", output="")),
            # 4. raw UTF-8 CJK output (no \u escape)
            _line(_rec("response_item", type="function_call_output", call_id="c-cjk",
                       name="shell_command", output="中文输出测试 mixed ASCII 123")),
            # 5. Unicode \u escape -> must fall back
            b'{"timestamp":"2026-03-01T00:00:05.000Z","type":"response_item",'
            b'"payload":{"type":"function_call_output","call_id":"c-u","name":"shell_command",'
            b'"output":"\\u4e2d\\u6587 \\u0041 \\ud83d\\ude00"}}\n',
            # 6. exit_code in payload and metadata
            _line(_rec("response_item", type="function_call_output", call_id="c-ec1",
                       name="shell_command", exit_code=2, output="failed cmd")),
            _line(_rec("response_item", type="function_call_output", call_id="c-ec2",
                       name="shell_command", metadata={"returncode": 7}, output="rc 7")),
            _line(_rec("response_item", type="function_call_output", call_id="c-ec3",
                       name="shell_command", metadata={"exitCode": 0}, output="ok 0")),
            # 7. list output (input_text) -> must fall back to _lean_output_metrics
            _line(_rec("response_item", type="function_call_output", call_id="c-list",
                       name="view_image", output=[{"type": "input_text", "text": "hello\n世界"}])),
            # 8. dict output with exit_code -> must fall back
            _line(_rec("response_item", type="function_call_output", call_id="c-dict",
                       name="shell_command", output={"exit_code": 9, "stdout": "nope"})),
            # 9. nested metadata.output -> must fall back
            _line(_rec("response_item", type="function_call_output", call_id="c-nest",
                       name="shell_command", metadata={"output": "shadow"}, output="real output")),
            # 10. top-level "output" -> must fall back
            b'{"timestamp":"2026-03-01T00:00:10.000Z","type":"response_item","output":"top",'
            b'"payload":{"type":"function_call_output","call_id":"c-top","name":"shell_command","output":"real"}}\n',
            # 11. escaped key "\u006futput" -> must fall back
            b'{"timestamp":"2026-03-01T00:00:11.000Z","type":"response_item",'
            b'"payload":{"type":"function_call_output","call_id":"c-ku","name":"shell_command","output":"a","\\u006futput":"b"}}\n',
            # 12. escaped name "\u006eame" -> must fall back
            b'{"timestamp":"2026-03-01T00:00:12.000Z","type":"response_item",'
            b'"payload":{"type":"function_call_output","call_id":"c-nu","\\u006eame":"sh","output":"hi"}}\n',
            # 13. raw control byte (invalid JSON) -> must fall back and count bad
            b'{"timestamp":"2026-03-01T00:00:13.000Z","type":"response_item",'
            b'"payload":{"type":"function_call_output","call_id":"c-ctrl","output":"bad\x01byte"}}\n',
            # 14. invalid UTF-8 bytes -> must fall back
            b'{"timestamp":"2026-03-01T00:00:14.000Z","type":"response_item",'
            b'"payload":{"type":"function_call_output","call_id":"c-utf8","output":"x\xffy"}}\n',
            # 15. value containing literal \"output\" text
            _line(_rec("response_item", type="function_call_output", call_id="c-lit",
                       name="shell_command", output='saw "output": "fake" here')),
            # 16. output before call_id/name (reversed key order)
            b'{"timestamp":"2026-03-01T00:00:16.000Z","type":"response_item",'
            b'"payload":{"output":"rev order","call_id":"c-rev","name":"exec","type":"function_call_output"}}\n',
            _line(_rec("token_usage_record",
                       usage={"input_tokens": 500, "cached_input_tokens": 200, "output_tokens": 50})),
        ]
        return b"".join(lines)

    def test_fast_output_parity_with_and_without_bloom(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-fo.jsonl"
            p.write_bytes(self._build_fixture())
            for tokens in (True, False):
                for use_bloom in (False, True):
                    bf = BloomBuilder() if use_bloom else None
                    bs = BloomBuilder() if use_bloom else None
                    fast = codex.parse(str(p), keep_ctx=True, tokens=tokens, lean=True, bloom=bf)
                    with patch.object(codex, "_fast_output_row", return_value=None):
                        slow = codex.parse(str(p), keep_ctx=True, tokens=tokens, lean=True, bloom=bs)
                    self.assertEqual(fast, slow, msg="tokens=%s bloom=%s" % (tokens, use_bloom))
                    if use_bloom:
                        self.assertEqual(bf.finish(), bs.finish())
            # Also verify exit_code values explicitly.
            r = codex.parse(str(p), keep_ctx=True, tokens=True, lean=True)
            by_cid = {b.get("cid"): b for b in r["ctx"]}
            self.assertEqual(by_cid["c-ec1"]["exit_code"], 2)
            self.assertEqual(by_cid["c-ec2"]["exit_code"], 7)
            self.assertEqual(by_cid["c-ec3"]["exit_code"], 0)
            self.assertIsNone(by_cid["c-plain"]["exit_code"])
            # Confirm fast-path eligibility vs intentional fallbacks.
            self.assertIsNotNone(codex._fast_output_row(
                _line(_rec("response_item", type="function_call_output",
                           call_id="c1", name="sh", output="plain text")).rstrip(b"\n"),
                False, True,
            ))
            self.assertIsNotNone(codex._fast_output_row(
                _line(_rec("response_item", type="custom_tool_call_output",
                           call_id="c2", name="patch", output="line1\nline2")).rstrip(b"\n"),
                False, True,
            ))
            # Escaped quotes / \u / list / nested / duplicate keys fall back cleanly to C json.loads.
            self.assertIsNone(codex._fast_output_row(
                _line(_rec("response_item", type="custom_tool_call_output",
                           call_id="c2", name="patch", output='a\n"b"')).rstrip(b"\n"),
                False, True,
            ))
            self.assertIsNone(codex._fast_output_row(
                b'{"type":"response_item","payload":{"type":"function_call_output","output":"}}',
                False, True,
            ))
            self.assertIsNone(codex._fast_output_row(
                b'{"type":"response_item","payload":{"type":"function_call_output","output":"a\\\\nb"}}',
                False, True,
            ))
            self.assertIsNone(codex._fast_output_row(
                b'{"type":"response_item","payload":{"type":"function_call_output","output":"\\u4e2d"}}',
                False, True,
            ))
            self.assertIsNone(codex._fast_output_row(
                b'{"type":"response_item","payload":{"type":"function_call_output","output":[{"type":"input_text","text":"x"}]}}',
                False, True,
            ))
            self.assertIsNone(codex._fast_output_row(
                b'{"type":"response_item","payload":{"type":"function_call_output","metadata":{"output":"s"},"output":"r"}}',
                False, True,
            ))
            self.assertIsNone(codex._fast_output_row(
                b'{"type":"response_item","payload":{"type":"function_call_output","output":"a","\\u006futput":"b"}}',
                False, True,
            ))

    def test_fast_output_stream_path_and_non_lean_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-stream.jsonl"
            p.write_bytes(self._build_fixture())
            bf = BloomBuilder()
            bs = BloomBuilder()
            # Force non-mmap streaming branch via mmap failure.
            with patch("mmap.mmap", side_effect=OSError("no mmap")):
                fast = codex.parse(str(p), keep_ctx=True, tokens=True, lean=True, bloom=bf)
            with patch("mmap.mmap", side_effect=OSError("no mmap")), \
                    patch.object(codex, "_fast_output_row", return_value=None):
                slow = codex.parse(str(p), keep_ctx=True, tokens=True, lean=True, bloom=bs)
            self.assertEqual(fast, slow)
            self.assertEqual(bf.finish(), bs.finish())
            # lean=False pure input_text list contract stays json.dumps string.
            non_lean = codex.parse(str(p), keep_ctx=True, tokens=True, lean=False)
            c_list = next(b for b in non_lean["ctx"] if b.get("cid") == "c-list")
            self.assertEqual(c_list["t"], json.dumps([{"type": "input_text", "text": "hello\n世界"}], ensure_ascii=False))


def _run_bench():
    print("=== Codex Opt Benchmark ===")
    with tempfile.TemporaryDirectory() as tmp:
        # 1. Opt #1: 4-shard replayed family (16 MiB base + 2 MiB increments)
        base = _rollout_prefix(sid="bench-sid", cwd=tmp, n_turns=600, payload_size=28000)
        shards = []
        for k in range(4):
            p = Path(tmp) / ("rollout-s%d.jsonl" % k)
            data = base if k == 0 else base + _rollout_prefix(sid="bench-sid", cwd=tmp, n_turns=60 * k, payload_size=28000)[len(_line(_session_meta(sid="bench-sid", cwd=tmp))):]
            p.write_bytes(data)
            shards.append(str(p))
        total_mb = sum(os.path.getsize(s) for s in shards) / (1024 * 1024)
        print("Multi-shard family: %d files, %.1f MiB total (base %.1f MiB)" % (
            len(shards), total_mb, len(base) / (1024 * 1024)))

        t0 = time.perf_counter()
        ref_l = [codex.parse(s, keep_ctx=False) for s in shards]
        dt_cold_l = (time.perf_counter() - t0) * 1000
        _reset_ckpts()
        t0 = time.perf_counter()
        opt_l = [codex.parse_one(s)[1] for s in shards]
        dt_opt_l = (time.perf_counter() - t0) * 1000
        assert opt_l == ref_l
        print("  Opt #1 light: cold=%.1f ms  shared=%.1f ms  speedup=%.2fx  borrows=%d  skipped=%.1f MiB" % (
            dt_cold_l, dt_opt_l, dt_cold_l / dt_opt_l,
            codex._PREFIX_STATS["borrow"], codex._PREFIX_STATS["borrow_bytes"] / (1024 * 1024)))

        t0 = time.perf_counter()
        ref_t = [codex.parse(s, turn_index=True) for s in shards]
        dt_cold_t = (time.perf_counter() - t0) * 1000
        _reset_ckpts()
        t0 = time.perf_counter()
        opt_t = [codex.parse_turns(s) for s in shards]
        dt_opt_t = (time.perf_counter() - t0) * 1000
        assert opt_t == ref_t
        print("  Opt #1 turn_index: cold=%.1f ms  shared=%.1f ms  speedup=%.2fx  borrows=%d  skipped=%.1f MiB" % (
            dt_cold_t, dt_opt_t, dt_cold_t / dt_opt_t,
            codex._PREFIX_STATS["borrow"], codex._PREFIX_STATS["borrow_bytes"] / (1024 * 1024)))

        # 2. Opt #4: big lean=True rollouts (plain, newlines-only, and escaped quotes)
        plain_chunk = "src/foo/bar.py:123: const value = 42; // ok status " * 600
        nl_chunk = "src/foo/bar.py:123: const value = 42; // ok status\n" * 600
        qt_chunk = 'src/foo/bar.py:123: const value = "42"; // ok\n' * 600
        for shape, chunk in (("plain", plain_chunk), ("newlines", nl_chunk), ("quotes+nl", qt_chunk)):
            big = Path(tmp) / ("rollout-lean-%s.jsonl" % shape)
            buf = bytearray()
            buf += _line(_session_meta(sid="lean-bench-" + shape))
            buf += _line(_rec("turn_context", model="gpt-5-codex"))
            for i in range(500):
                typ = "function_call_output" if i % 4 else "custom_tool_call_output"
                buf += _line(_rec("response_item", type=typ, call_id="c-%d" % i, name="shell_command", output=chunk))
                buf += _line(_rec("token_usage_record", usage={"input_tokens": 1000 + i, "cached_input_tokens": 900, "output_tokens": 20}))
            big.write_bytes(bytes(buf))
            big_mb = os.path.getsize(str(big)) / (1024 * 1024)
            for label, use_bloom in (("bloom=None", False), ("bloom=BloomBuilder()", True)):
                bs = BloomBuilder() if use_bloom else None
                bf = BloomBuilder() if use_bloom else None
                t0 = time.perf_counter()
                with patch.object(codex, "_fast_output_row", return_value=None):
                    rs = codex.parse(str(big), keep_ctx=True, tokens=True, lean=True, bloom=bs)
                dt_slow = (time.perf_counter() - t0) * 1000
                t0 = time.perf_counter()
                rf = codex.parse(str(big), keep_ctx=True, tokens=True, lean=True, bloom=bf)
                dt_fast = (time.perf_counter() - t0) * 1000
                assert rf == rs
                if use_bloom:
                    assert bf.finish() == bs.finish()
                print("  Opt #4 %-9s %.1f MiB (%s): slow=%.1f ms  fast=%.1f ms  speedup=%.2fx" % (
                    shape, big_mb, label, dt_slow, dt_fast, dt_slow / dt_fast))

        # 3. Opt #3b: keep_outputs=True vs False (reasoning + assistant replies)
        ko = Path(tmp) / "rollout-ko-bench.jsonl"
        ko_buf = bytearray()
        ko_buf += _line(_session_meta(sid="ko-bench", cwd=tmp))
        ko_buf += _line(_rec("turn_context", model="gpt-5-codex"))
        for i in range(400):
            ko_buf += _line(_rec("response_item", type="reasoning",
                                 summary=[{"type": "summary_text", "text": "step %d " % i * 200}],
                                 encrypted_content="E" * 16000))
            ko_buf += _line(_rec("response_item", type="message", role="assistant",
                                 phase="final_answer", turn_id="t-%d" % i,
                                 content=[{"type": "output_text", "text": "answer %d " % i * 300}]))
            ko_buf += _line(_rec("token_usage_record", turn_id="t-%d" % i,
                                 usage={"input_tokens": 1000 + i, "cached_input_tokens": 500, "output_tokens": 50}))
        ko.write_bytes(bytes(ko_buf))
        t0 = time.perf_counter()
        rt = codex.parse(str(ko), keep_ctx=True, tokens=True, keep_outputs=True)
        dt_ko_t = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        rf = codex.parse(str(ko), keep_ctx=True, tokens=True, keep_outputs=False)
        dt_ko_f = (time.perf_counter() - t0) * 1000
        out_bytes = sum(len(o["text"]) for c in rt["calls"] for o in c.get("out", ()))
        assert all(not c.get("out") for c in rf["calls"])
        print("  Opt #3b (%.1f MiB, 400x16KB reasoning): True=%.1f ms  False=%.1f ms  speedup=%.2fx  out_dropped=%.2f MiB" % (
            os.path.getsize(str(ko)) / (1024 * 1024), dt_ko_t, dt_ko_f, dt_ko_t / dt_ko_f, out_bytes / (1024 * 1024)))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", action="store_true")
    args, rest = ap.parse_known_args()
    if args.bench:
        _run_bench()
    else:
        unittest.main(argv=[sys.argv[0]] + rest)
