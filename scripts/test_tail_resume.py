#!/usr/bin/env python3
"""Tests & micro-benchmark for Store active-session tail-append incremental resume."""
import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))

import trace_server as T  # noqa: E402
from sources import codex as _codex  # noqa: E402


def _rec(typ, ts="2026-01-01T00:00:01Z", **payload):
    return json.dumps({"timestamp": ts, "type": typ, "payload": payload}, ensure_ascii=False)


def _strip_meta_volatile(d):
    """Return comparable snapshot of derived dict (ignoring timing/flag fields)."""
    out = {}
    for k in ("ctx", "calls", "meta", "turns", "pref", "ctxns", "vfs",
              "by_turn", "cold", "compacts", "billed", "title", "stats"):
        out[k] = d[k]
    return out


def _cold_derive(store, s):
    ctx, calls, meta, turns = T.G.build(s["path"], full=True, file_hint=s.get("file"))
    return store._derive(s, ctx, calls, meta, turns)


def _codex_meta_line(sid, cwd="/tmp/proj"):
    return _rec("session_meta", "2026-01-01T00:00:00Z",
                session_id=sid, id=sid, cwd=cwd, cli_version="0.1", model_provider="openai")


def _make_codex_store(home_dir):
    return T.Store()


def _install_session(store, s):
    with store.lock:
        store._index = [s]
        store._by_id = {s["id"]: s}
        store._index_at = time.time()
        store._deep = True
        store._public_base = None
        store._public_index = None
        store._public_by_id = {}
        store._public_rules = None
    return s


def _install_codex_index(store, sid, path):
    st = os.stat(path)
    rev = ("codex", 1, (st.st_mtime_ns, st.st_size), ((str(path), (st.st_mtime_ns, st.st_size)),))
    s = {
        "id": sid, "src": "codex", "ws": "proj", "title": "test",
        "path": "codex://" + sid, "file": str(path),
        "mtime": st.st_mtime, "calls": 1, "raw_calls": 1,
        "_rev": rev,
    }
    return _install_session(store, s)


def _install_wb_index(store, sid, path):
    st = os.stat(path)
    rev = (st.st_mtime_ns, st.st_size)
    s = {
        "id": sid, "src": "workbuddy", "ws": "proj", "title": "test",
        "path": str(path), "mtime": st.st_mtime, "calls": 1, "raw_calls": 1,
        "_rev": rev,
    }
    return _install_session(store, s)


def _base_codex_lines(sid):
    return [
        _codex_meta_line(sid),
        _rec("turn_context", "2026-01-01T00:00:01Z", model="gpt-5"),
        _rec("event_msg", "2026-01-01T00:00:01Z", type="task_started", turn_id="t1"),
        _rec("response_item", "2026-01-01T00:00:02Z", type="message", role="user",
             content=[{"type": "input_text", "text": "hello world"}]),
        _rec("response_item", "2026-01-01T00:00:03Z", type="reasoning",
             summary=[{"type": "summary_text", "text": "think 1"}],
             encrypted_content="ABCDEFGH"),
        _rec("response_item", "2026-01-01T00:00:04Z", type="message", role="assistant",
             phase="commentary", turn_id="t1",
             content=[{"type": "output_text", "text": "running shell"}]),
        _rec("response_item", "2026-01-01T00:00:05Z", type="function_call",
             name="exec_command", call_id="c1", arguments='{"cmd":"echo hi"}'),
        _rec("token_usage_record", "2026-01-01T00:00:06Z", turn_id="t1",
             usage={"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10,
                    "reasoning_output_tokens": 3}),
        _rec("response_item", "2026-01-01T00:00:07Z", type="function_call_output",
             name="exec_command", call_id="c1", output="Exit code: 0\nhi"),
    ]


class TestTailResume(unittest.TestCase):
    maxDiff = None

    def _assert_parity(self, store, s, got, expect_resumed=None):
        if expect_resumed is not None:
            self.assertEqual(bool(got.get("_tail_resumed")), expect_resumed)
        ref = _cold_derive(store, s)
        self.assertEqual(_strip_meta_volatile(got), _strip_meta_volatile(ref))

    def test_codex_append_partial_compacted_and_immutability(self):
        sid = "00000000-0000-4000-8000-000000000001"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ("rollout-" + sid + ".jsonl")
            p.write_text("\n".join(_base_codex_lines(sid)) + "\n", encoding="utf-8")

            store = T.Store()
            s0 = _install_codex_index(store, sid, p)
            d0 = store.get(sid)
            d0_snap = copy.deepcopy(_strip_meta_volatile(d0))
            self._assert_parity(store, s0, d0, expect_resumed=False)
            self.assertIn(sid, store._tail_ckpt)

            # 1) Append complete tool_call + reasoning + assistant + usage (matches open turn t1)
            more1 = [
                _rec("response_item", "2026-01-01T00:00:08Z", type="reasoning",
                     summary=[], encrypted_content="ZZZZZZZZZZ"),
                _rec("response_item", "2026-01-01T00:00:09Z", type="message", role="assistant",
                     phase="final_answer", turn_id="t1",
                     content=[{"type": "output_text", "text": "done t1"}]),
                _rec("response_item", "2026-01-01T00:00:09Z", type="function_call",
                     name="exec_command", call_id="c2", arguments='{"cmd":"ls"}'),
                _rec("token_usage_record", "2026-01-01T00:00:10Z", turn_id="t1",
                     usage={"input_tokens": 200, "cached_input_tokens": 150, "output_tokens": 15}),
                _rec("event_msg", "2026-01-01T00:00:10Z", type="task_complete", turn_id="t1",
                     last_agent_message="done t1"),
            ]
            with p.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(more1) + "\n")
            s1 = _install_codex_index(store, sid, p)
            d1 = store.get(sid)
            d1_snap = copy.deepcopy(_strip_meta_volatile(d1))
            self._assert_parity(store, s1, d1, expect_resumed=True)
            # Immutability: d0 must not be mutated
            self.assertEqual(_strip_meta_volatile(d0), d0_snap)

            # 2) Append a partial unterminated line (truncated JSON) + complete it later
            # First append a complete tool_result? Wait — leave a complete tool_call waiting for usage,
            # plus a partial valid JSON token_usage_record without trailing '\n' to test pre_partial_ctx!
            unfin_call = [
                _rec("response_item", "2026-01-01T00:00:11Z", type="message", role="user",
                     content=[{"type": "input_text", "text": "turn two"}]),
                _rec("response_item", "2026-01-01T00:00:12Z", type="message", role="assistant",
                     phase="commentary", turn_id="t2",
                     content=[{"type": "output_text", "text": "thinking t2"}]),
                _rec("response_item", "2026-01-01T00:00:12Z", type="function_call",
                     name="exec_command", call_id="c3", arguments='{"cmd":"pwd"}'),
            ]
            partial_valid_result = _rec(
                "response_item", "2026-01-01T00:00:13Z", type="function_call_output",
                name="exec_command", call_id="c2", output="Exit code: 0\nfile.py")
            with p.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(unfin_call) + "\n" + partial_valid_result)
            s2 = _install_codex_index(store, sid, p)
            d2 = store.get(sid)
            d2_snap = copy.deepcopy(_strip_meta_volatile(d2))
            self._assert_parity(store, s2, d2, expect_resumed=True)
            self.assertEqual(_strip_meta_volatile(d1), d1_snap)

            # Now terminate that line and add a truncated garbage half-line
            half = '{"timestamp":"2026-01-01T00:00:14Z","type":"response_item","pay'
            with p.open("a", encoding="utf-8") as fh:
                fh.write("\n" + half)
            s3 = _install_codex_index(store, sid, p)
            d3 = store.get(sid)
            d3_snap = copy.deepcopy(_strip_meta_volatile(d3))
            self._assert_parity(store, s3, d3, expect_resumed=True)
            self.assertEqual(d3["meta"]["_skipped_lines"], 1)
            self.assertEqual(_strip_meta_volatile(d2), d2_snap)

            # Finish the half-line with a valid token_usage_record (completes t2) + compacted + next call
            rest = 'load":{"type":"function_call_output","name":"exec_command","call_id":"c3","output":"Exit code: 0\\n/tmp"}}\n'
            after_compact = [
                _rec("compacted", "2026-01-01T00:00:15Z"),
                _rec("response_item", "2026-01-01T00:00:15Z", type="compaction"),
                _rec("response_item", "2026-01-01T00:00:16Z", type="message", role="user",
                     content=[{"type": "input_text", "text": "after compact"}]),
                _rec("token_usage_record", "2026-01-01T00:00:17Z", turn_id="t3",
                     usage={"input_tokens": 50, "cached_input_tokens": 0, "output_tokens": 5}),
            ]
            with p.open("a", encoding="utf-8") as fh:
                fh.write(rest + "\n".join(after_compact) + "\n")
            s4 = _install_codex_index(store, sid, p)
            d4 = store.get(sid)
            self._assert_parity(store, s4, d4, expect_resumed=True)
            self.assertEqual(d4["meta"]["_skipped_lines"], 0)
            self.assertTrue(d4["calls"][-1].get("reset_before"))
            self.assertEqual(len(d4["meta"]["_compactions"]), 2)
            self.assertEqual(_strip_meta_volatile(d3), d3_snap)

    def test_codex_legacy_to_fresh_transition(self):
        sid = "00000000-0000-4000-8000-000000000002"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ("rollout-" + sid + ".jsonl")
            lines = [
                _codex_meta_line(sid),
                _rec("turn_context", model="gpt-4"),
                _rec("response_item", type="message", role="user",
                     content=[{"type": "input_text", "text": "legacy"}]),
                _rec("event_msg", type="token_count",
                     info={"total_token_usage": {"input_tokens": 100, "cached_input_tokens": 10, "output_tokens": 5}}),
            ]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            store = T.Store()
            s0 = _install_codex_index(store, sid, p)
            d0 = store.get(sid)
            self._assert_parity(store, s0, d0, expect_resumed=False)

            with p.open("a", encoding="utf-8") as fh:
                fh.write(_rec("event_msg", type="token_count",
                              info={"total_token_usage": {"input_tokens": 180, "cached_input_tokens": 60, "output_tokens": 15}}) + "\n")
            s1 = _install_codex_index(store, sid, p)
            d1 = store.get(sid)
            self._assert_parity(store, s1, d1, expect_resumed=True)

            with p.open("a", encoding="utf-8") as fh:
                fh.write(_rec("token_usage_record", turn_id="tf",
                              usage={"input_tokens": 42, "cached_input_tokens": 12, "output_tokens": 7}) + "\n")
            s2 = _install_codex_index(store, sid, p)
            d2 = store.get(sid)
            self._assert_parity(store, s2, d2, expect_resumed=True)
            self.assertEqual(len(d2["calls"]), 1)
            self.assertEqual(d2["calls"][0]["pin"], 42)

    def test_invalidation_midfile_rewrite_truncation_inode_and_privacy(self):
        sid = "00000000-0000-4000-8000-000000000003"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ("rollout-" + sid + ".jsonl")
            p.write_text("\n".join(_base_codex_lines(sid)) + "\n", encoding="utf-8")
            store = T.Store()
            s0 = _install_codex_index(store, sid, p)
            d0 = store.get(sid)
            self._assert_parity(store, s0, d0, expect_resumed=False)

            # 1) Mid-file rewrite (same inode, larger size!)
            raw = bytearray(p.read_bytes())
            idx = raw.index(b"hello world")
            raw[idx:idx + 11] = b"HELLO WORLD"
            raw.extend((_rec("response_item", "2026-01-01T00:00:08Z", type="message",
                             role="user", content=[{"type": "input_text", "text": "more"}]) + "\n").encode("utf-8"))
            with p.open("r+b") as fh:
                fh.seek(0)
                fh.write(raw)
                fh.truncate(len(raw))
            s1 = _install_codex_index(store, sid, p)
            d1 = store.get(sid)
            self._assert_parity(store, s1, d1, expect_resumed=False)
            self.assertIn("HELLO WORLD", d1["ctx"][0]["t"])

            # 2) Truncation invalidation
            short = "\n".join(_base_codex_lines(sid)[:5]) + "\n"
            with p.open("w", encoding="utf-8") as fh:
                fh.write(short)
            s2 = _install_codex_index(store, sid, p)
            d2 = store.get(sid)
            self._assert_parity(store, s2, d2, expect_resumed=False)

            # 3) Inode replacement invalidation (os.replace)
            p2 = Path(tmp) / "replacement.jsonl"
            lines3 = _base_codex_lines(sid) + [
                _rec("response_item", "2026-01-01T00:00:09Z", type="message", role="user",
                     content=[{"type": "input_text", "text": "replaced"}]),
            ]
            p2.write_text("\n".join(lines3) + "\n", encoding="utf-8")
            os.replace(p2, p)
            s3 = _install_codex_index(store, sid, p)
            d3 = store.get(sid)
            self._assert_parity(store, s3, d3, expect_resumed=False)

            # 4) Privacy clears _tail_ckpt and disables caching/resuming
            self.assertIn(sid, store._tail_ckpt)
            rules = T.PrivacyRules(sessions={sid: True})
            with store.lock:
                store._use_privacy(rules, ("v2",))
            self.assertEqual(len(store._tail_ckpt), 0)
            self.assertNotIn(sid, store._cache)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(_rec("response_item", "2026-01-01T00:00:10Z", type="message", role="user",
                              content=[{"type": "input_text", "text": "secret"}]) + "\n")
            s4 = _install_codex_index(store, sid, p)
            d4 = store.get(sid)
            self.assertFalse(d4.get("_tail_resumed"))
            self.assertEqual(len(store._tail_ckpt), 0)
            self.assertNotIn(sid, store._cache)

            # 5) External _cache.clear() safety
            with store.lock:
                store._use_privacy(T.PrivacyRules(), ("v3",))
            _ = store.get(sid)
            self.assertIn(sid, store._tail_ckpt)
            store._cache.clear()
            with p.open("a", encoding="utf-8") as fh:
                fh.write(_rec("response_item", "2026-01-01T00:00:11Z", type="message", role="user",
                              content=[{"type": "input_text", "text": "after-clear"}]) + "\n")
            s5 = _install_codex_index(store, sid, p)
            d5 = store.get(sid)
            self._assert_parity(store, s5, d5, expect_resumed=False)

            # 6) Cache drop & LRU eviction wipe _tail_ckpt
            with store.lock:
                store._cache_drop_locked(sid)
            self.assertNotIn(sid, store._tail_ckpt)

    def test_workbuddy_append_partial_compaction_and_rewrite(self):
        sid = "wb-0001"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "wb.jsonl"
            lines = [
                json.dumps({"type": "session-meta", "timestamp": 1000, "workspace": "/tmp/proj"}),
                json.dumps({"type": "message", "role": "user", "timestamp": 1001,
                            "providerData": {"conversationRequestId": "req-1"},
                            "content": [{"type": "text", "text": "<user_query>hi wb</user_query>"}]}),
                json.dumps({"type": "reasoning", "timestamp": 1002, "text": "plan"}),
                json.dumps({"type": "function_call", "timestamp": 1003, "name": "Bash",
                            "callId": "k1", "arguments": '{"command":"echo ok"}',
                            "providerData": {"requestModelName": "m1",
                                             "rawUsage": {"prompt_tokens": 100, "completion_tokens": 10,
                                                          "prompt_cache_hit_tokens": 0, "credit": 1}}}),
            ]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            store = T.Store()
            s0 = _install_wb_index(store, sid, p)
            d0 = store.get(sid)
            d0_snap = copy.deepcopy(_strip_meta_volatile(d0))
            self._assert_parity(store, s0, d0, expect_resumed=False)

            # Append partial valid function_call_result without trailing newline
            partial_res = json.dumps({"type": "function_call_result", "timestamp": 1004,
                                      "name": "Bash", "callId": "k1", "text": "ok\n"})
            with p.open("a", encoding="utf-8") as fh:
                fh.write(partial_res)
            s1 = _install_wb_index(store, sid, p)
            d1 = store.get(sid)
            d1_snap = copy.deepcopy(_strip_meta_volatile(d1))
            self._assert_parity(store, s1, d1, expect_resumed=True)
            self.assertEqual(_strip_meta_volatile(d0), d0_snap)

            # Finish line + assistant reply + terminal + compaction + next call
            tail2 = [
                json.dumps({"type": "message", "role": "assistant", "timestamp": 1005,
                            "status": "completed",
                            "providerData": {"conversationRequestId": "req-1",
                                             "requestModelName": "m1",
                                             "rawUsage": {"prompt_tokens": 120, "completion_tokens": 20,
                                                          "prompt_cache_hit_tokens": 80, "credit": 1}},
                            "message": {"usage": {"input_tokens": 120, "output_tokens": 20}},
                            "content": [{"type": "text", "text": "all good"}]}),
                json.dumps({"type": "acp-terminal-state", "timestamp": 1006,
                            "requestId": "req-1", "stopReason": "end_turn"}),
                json.dumps({"type": "message", "role": "user", "timestamp": 1007,
                            "providerData": {"isCompacted": True, "isSummary": True, "compactType": "auto"},
                            "content": [{"type": "text", "text": "<cb_summary>sum</cb_summary>"}]}),
                json.dumps({"type": "message", "role": "user", "timestamp": 1008,
                            "providerData": {"conversationRequestId": "req-2"},
                            "content": [{"type": "text", "text": "next q"}]}),
            ]
            with p.open("a", encoding="utf-8") as fh:
                fh.write("\n" + "\n".join(tail2) + "\n")
            s2 = _install_wb_index(store, sid, p)
            d2 = store.get(sid)
            self._assert_parity(store, s2, d2, expect_resumed=True)
            self.assertEqual(_strip_meta_volatile(d1), d1_snap)

            # Partial function_call without newline (tests cur["n"] restoration!)
            partial_fc = json.dumps({"type": "function_call", "timestamp": 1009, "name": "Read",
                                     "callId": "k2", "arguments": '{"path":"a.py"}',
                                     "providerData": {"requestModelName": "m1",
                                                      "rawUsage": {"prompt_tokens": 50, "completion_tokens": 5,
                                                                   "prompt_cache_hit_tokens": 20, "credit": 0}}})
            with p.open("a", encoding="utf-8") as fh:
                fh.write(partial_fc)
            s3 = _install_wb_index(store, sid, p)
            d3 = store.get(sid)
            self._assert_parity(store, s3, d3, expect_resumed=True)

            with p.open("a", encoding="utf-8") as fh:
                fh.write("\n" + json.dumps({"type": "function_call_result", "timestamp": 1010,
                                            "name": "Read", "callId": "k2", "text": "content"}) + "\n")
            s4 = _install_wb_index(store, sid, p)
            d4 = store.get(sid)
            self._assert_parity(store, s4, d4, expect_resumed=True)

            # Mid-file rewrite invalidates WorkBuddy resume
            raw = bytearray(p.read_bytes())
            pos = raw.index(b"hi wb")
            raw[pos:pos + 5] = b"HI WB"
            raw.extend((json.dumps({"type": "reasoning", "timestamp": 1011, "text": "x"}) + "\n").encode("utf-8"))
            with p.open("r+b") as fh:
                fh.seek(0)
                fh.write(raw)
                fh.truncate(len(raw))
            s5 = _install_wb_index(store, sid, p)
            d5 = store.get(sid)
            self._assert_parity(store, s5, d5, expect_resumed=False)

    def test_concurrent_get_after_append(self):
        sid = "00000000-0000-4000-8000-000000000004"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ("rollout-" + sid + ".jsonl")
            p.write_text("\n".join(_base_codex_lines(sid)) + "\n", encoding="utf-8")
            store = T.Store()
            _install_codex_index(store, sid, p)
            _ = store.get(sid)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(_rec("response_item", "2026-01-01T00:00:08Z", type="message", role="user",
                              content=[{"type": "input_text", "text": "concurrent"}]) + "\n")
            s1 = _install_codex_index(store, sid, p)
            results = []
            errors = []

            def worker():
                try:
                    results.append(store.get(sid))
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 6)
            ref = _cold_derive(store, s1)
            for r in results:
                self.assertEqual(_strip_meta_volatile(r), _strip_meta_volatile(ref))


def _run_bench():
    sid = "00000000-0000-4000-8000-00000000beef"
    target_bytes = 128 * 1024 * 1024
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / ("rollout-" + sid + ".jsonl")
        chunk_out = "x" * 16384
        block_lines = [
            _rec("response_item", "2026-01-01T00:00:03Z", type="function_call",
                 name="exec_command", call_id="c___IDX__", arguments='{"cmd":"echo __IDX__"}'),
            _rec("token_usage_record", "2026-01-01T00:00:04Z", turn_id="t1",
                 usage={"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 20}),
            _rec("response_item", "2026-01-01T00:00:05Z", type="function_call_output",
                 name="exec_command", call_id="c___IDX__", output=chunk_out),
        ]
        written = 0
        with p.open("w", encoding="utf-8") as fh:
            first = _codex_meta_line(sid) + "\n" + _rec("turn_context", model="gpt-5") + "\n" + \
                _rec("response_item", type="message", role="user",
                     content=[{"type": "input_text", "text": "bench start"}]) + "\n"
            fh.write(first)
            written += len(first)
            i = 0
            while written < target_bytes:
                txt = "\n".join(line.replace("__IDX__", str(i)) for line in block_lines) + "\n"
                fh.write(txt)
                written += len(txt)
                i += 1
        size_mb = p.stat().st_size / (1024 * 1024)
        store = T.Store()
        _install_codex_index(store, sid, p)

        # Baseline G.build cold timing
        t0 = time.perf_counter()
        _ = _cold_derive(store, store.by_id(sid))
        gbuild_ms = (time.perf_counter() - t0) * 1000.0

        # Cold Store.get (builds tail ckpt)
        t0 = time.perf_counter()
        d0 = store.get(sid)
        cold_ms = (time.perf_counter() - t0) * 1000.0

        # Append 1 new call + output
        tail = [
            _rec("response_item", "2026-01-01T00:01:00Z", type="function_call",
                 name="exec_command", call_id="c_tail", arguments='{"cmd":"echo tail"}'),
            _rec("token_usage_record", "2026-01-01T00:01:01Z", turn_id="t1",
                 usage={"input_tokens": 1200, "cached_input_tokens": 1100, "output_tokens": 25}),
            _rec("response_item", "2026-01-01T00:01:02Z", type="function_call_output",
                 name="exec_command", call_id="c_tail", output="Exit code: 0\ntail ok"),
        ]
        with p.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(tail) + "\n")
        s1 = _install_codex_index(store, sid, p)

        t0 = time.perf_counter()
        d1 = store.get(sid)
        resume_ms = (time.perf_counter() - t0) * 1000.0

        assert d1.get("_tail_resumed") is True
        ref = _cold_derive(store, s1)
        assert _strip_meta_volatile(d1) == _strip_meta_volatile(ref)
        print("BENCH size=%.1f MiB blocks=%d calls=%d g_build_cold=%.1f ms store_get_cold=%.1f ms store_get_tail_resume=%.1f ms speedup=%.2fx"
              % (size_mb, len(d1["ctx"]), len(d1["calls"]), gbuild_ms, cold_ms, resume_ms,
                 (gbuild_ms / resume_ms) if resume_ms > 0 else 0.0))


if __name__ == "__main__":
    if "--bench" in sys.argv:
        _run_bench()
    else:
        unittest.main()
