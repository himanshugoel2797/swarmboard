from __future__ import annotations

import json
import unittest

from swarmboard import compaction, transcripts


def meta(**overrides):
    m = {
        "type": "meta",
        "schema_version": 1,
        "producer": "swarmboard-agent-loop",
        "harness": "builtin",
        "model": "default",
        "session_id": "sess-1",
        "created_at": 1700000000.0,
        "redacted": True,
    }
    m.update(overrides)
    return m


def entry_lines(*entries):
    return "\n".join(json.dumps(e) for e in (meta(), *entries)) + "\n"


class TranscriptValidationTest(unittest.TestCase):
    def test_valid_transcript_summary_and_fields(self):
        data = entry_lines(
            {"type": "message", "role": "system", "content": "You are a worker."},
            {"type": "message", "role": "user", "content": "Fix the bug."},
            {"type": "message", "role": "assistant", "content": "I will run tests."},
            {"type": "tool_call", "id": "call_1", "name": "shell", "arguments": {"cmd": "pytest"}},
            {"type": "tool_result", "tool_call_id": "call_1", "name": "shell", "ok": True, "output": "1 passed"},
            {"type": "tool_call", "id": "call_2", "name": "read_file", "arguments": {"path": "a.py"}},
            {"type": "tool_result", "tool_call_id": "call_2", "name": "read_file", "ok": True, "output": "big", "truncated": True, "output_artifact": "logs/call_2.txt"},
            {"type": "compaction", "summary": "older turns summarized", "tokens_before": 900, "tokens_after": 300, "fallback": False},
            {"type": "error", "message": "transient warning"},
            {"type": "result", "result": {"summary": "fixed", "session_id": "sess-1", "prompt_tokens": 100, "completion_tokens": 50, "cost_usd": 0.01, "steps": 3}},
        )
        info = transcripts.validate_transcript(data, attempt_id=7, card_id=9, artifact_names={"logs/call_2.txt"})
        self.assertEqual(info["schema_version"], 1)
        self.assertEqual(info["counts"]["messages"], 3)
        self.assertEqual(info["counts"]["tool_calls"], 2)
        self.assertEqual(info["counts"]["tool_results"], 2)
        self.assertEqual(info["counts"]["errors"], 1)
        self.assertEqual(info["counts"]["compactions"], 1)
        self.assertEqual(info["result"]["summary"], "fixed")
        self.assertIn("tool_calls=2", info["summary"])
        self.assertIn("tokens=100+50", info["summary"])
        self.assertIn("result: fixed", info["summary"])
        self.assertEqual(info["size_bytes"], len(data.encode("utf-8")))
        self.assertEqual(len(info["sha256"]), 64)

    def test_meta_and_structure_errors(self):
        cases = [
            ("", "empty_transcript"),
            ("not json\n", "invalid_jsonl"),
            (json.dumps([1, 2]) + "\n", "invalid_jsonl"),
            (json.dumps({"type": "message", "role": "user", "content": "x"}) + "\n", "missing_meta"),
            (json.dumps(meta(schema_version=2)) + "\n", "unsupported_schema_version"),
            (json.dumps(meta(producer="")) + "\n", "invalid_meta"),
            (json.dumps(meta(redacted="yes")) + "\n", "invalid_meta"),
        ]
        for data, code in cases:
            with self.subTest(code=code, data=data[:40]):
                with self.assertRaises(transcripts.TranscriptValidationError) as ctx:
                    transcripts.validate_transcript(data)
                self.assertEqual(ctx.exception.code, code)
        # no attempt_id in meta -> no mismatch
        transcripts.validate_transcript(entry_lines({"type": "message", "role": "user", "content": "x"}), attempt_id=1)
        # mismatching meta
        with self.assertRaises(transcripts.TranscriptValidationError) as ctx:
            transcripts.validate_transcript(json.dumps(meta(attempt_id=5)) + "\n" + json.dumps({"type": "message", "role": "user", "content": "x"}) + "\n", attempt_id=6)
        self.assertEqual(ctx.exception.code, "meta_mismatch")

    def test_entry_validation_rules(self):
        def bad(entries, code, **kwargs):
            with self.assertRaises(transcripts.TranscriptValidationError) as ctx:
                transcripts.validate_transcript(entry_lines(*entries), **kwargs)
            self.assertEqual(ctx.exception.code, code, ctx.exception.message)

        bad([{"type": "message", "role": "tool", "content": "x"}], "invalid_message")
        bad([{"type": "message", "role": "assistant", "content": "x", "tool_calls": []}], "embedded_tool_calls")
        bad([{"type": "message", "role": "user", "content": 123}], "invalid_message")
        bad([{"type": "tool_call", "id": "c1", "name": "shell", "arguments": "not-object"}], "invalid_tool_call")
        bad([{"type": "tool_call", "id": "", "name": "shell", "arguments": {}}], "invalid_tool_call")
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
            ],
            "duplicate_tool_call",
        )
        bad([{"type": "tool_result", "tool_call_id": "nope", "ok": True, "output": "x"}], "orphan_tool_result")
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_result", "tool_call_id": "c1", "name": "other", "ok": True, "output": "x"},
            ],
            "invalid_tool_result",
        )
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_result", "tool_call_id": "c1", "ok": "yes", "output": "x"},
            ],
            "invalid_tool_result",
        )
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_result", "tool_call_id": "c1", "ok": False},
            ],
            "invalid_tool_result",
        )
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "x", "truncated": True},
            ],
            "invalid_tool_result",
        )
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "x", "output_artifact": "../secret.txt"},
            ],
            "invalid_artifact_ref",
        )
        # artifact ref unresolved
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "x", "output_artifact": "logs/missing.txt"},
            ],
            "unresolved_artifact_ref",
            artifact_names={"logs/other.txt"},
        )
        bad([{"type": "result", "result": "not-object"}], "invalid_result")
        bad(
            [
                {"type": "result", "result": {"steps": 1}},
                {"type": "result", "result": {"steps": 2}},
            ],
            "invalid_result",
        )
        bad([{"type": "error", "message": ""}], "invalid_error")
        bad([{"type": "compaction", "summary": ""}], "invalid_compaction")
        bad([{"type": "mystery"}], "unknown_entry_type")
        # duplicate tool result
        bad(
            [
                {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
                {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "a"},
                {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "b"},
            ],
            "duplicate_tool_result",
        )

    def test_limits_and_redaction(self):
        data = entry_lines(*({"type": "message", "role": "user", "content": "x" * 100} for _ in range(5)))
        with self.assertRaises(transcripts.TranscriptValidationError) as ctx:
            transcripts.validate_transcript(data, max_lines=3)
        self.assertEqual(ctx.exception.code, "transcript_too_many_lines")
        with self.assertRaises(transcripts.TranscriptValidationError) as ctx:
            transcripts.validate_transcript(data, max_bytes=50)
        self.assertEqual(ctx.exception.code, "transcript_too_large")
        self.assertEqual(transcripts.redact_text("token abc123 and xyz", ["abc123", "xyz"]), "token [REDACTED] and [REDACTED]")
        # list input accepted
        entries = [meta(), {"type": "message", "role": "user", "content": "hi"}]
        info = transcripts.validate_transcript(entries)
        self.assertEqual(info["counts"]["messages"], 1)
        self.assertEqual(transcripts.transcript_bytes(entries).count(b"\n"), 2)


class CompactionTest(unittest.TestCase):
    def make_entries(self, n_turns=10):
        entries = [
            {"type": "message", "role": "system", "content": "SYSTEM RULES"},
            {"type": "message", "role": "user", "content": "TASK BRIEF acceptance criteria"},
        ]
        for i in range(n_turns):
            entries.append({"type": "message", "role": "assistant", "content": f"assistant turn {i} " + "a" * 80})
            entries.append({"type": "tool_call", "id": f"c{i}", "name": "shell", "arguments": {"cmd": f"cmd{i}"}})
            entries.append({"type": "tool_result", "tool_call_id": f"c{i}", "name": "shell", "ok": True, "output": f"out{i} " + "b" * 80})
        return entries

    def test_should_compact_and_threshold(self):
        cfg = compaction.CompactionConfig(threshold_ratio=0.75, max_output_reserve_tokens=100, tool_schema_reserve_tokens=50)
        avail = compaction.available_context_tokens(1000, 200, config=cfg)
        self.assertEqual(avail, 1000 - 100 - 50)
        self.assertFalse(compaction.should_compact(int(avail * 0.5), 1000, 200, config=cfg))
        self.assertTrue(compaction.should_compact(int(avail * 0.8), 1000, 200, config=cfg))
        self.assertTrue(compaction.should_compact(int(avail * 0.8), 1000, 200, config=cfg))
        # no context_length provided -> compact_entries compacts unconditionally
        res = compaction.compact_entries(self.make_entries(8), config=compaction.CompactionConfig(keep_recent_turns=2))
        self.assertTrue(res["compacted"])
        self.assertGreater(len(res["dropped"]), 0)

    def test_compact_preserves_system_first_user_recent_turns_and_tool_pairs(self):
        entries = self.make_entries(10)
        original_copy = json.loads(json.dumps(entries))
        cfg = compaction.CompactionConfig(keep_recent_turns=2, preserve_first_user=True)
        res = compaction.compact_entries(entries, context_length=10, config=cfg)  # force compaction
        self.assertTrue(res["compacted"])
        self.assertEqual(entries, original_copy)  # input not mutated
        kept = res["entries"]
        # system + first user preserved
        self.assertEqual(kept[0], entries[0])
        self.assertEqual(kept[1], entries[1])
        # last 2 turns (assistant + tool_call + tool_result) preserved
        self.assertEqual(kept[-3]["content"], "assistant turn 9 " + "a" * 80)
        self.assertEqual(kept[-2]["id"], "c9")
        self.assertEqual(kept[-1]["tool_call_id"], "c9")
        # no orphan tool_result
        call_ids = {e["id"] for e in kept if e.get("type") == "tool_call"}
        for e in kept:
            if e.get("type") == "tool_result":
                self.assertIn(e["tool_call_id"], call_ids)
        self.assertIsNotNone(res["summary"])
        self.assertEqual(res["event"]["type"], "compaction")
        self.assertTrue(res["event"]["fallback"])
        self.assertIn("dropped_entries", res["event"])
        self.assertGreater(res["tokens_before"], res["tokens_after"])
        self.assertIn("Compacted older transcript entries", res["summary"])
        # context_messages includes summary + messages/tool calls
        msgs = compaction.context_messages(res)
        self.assertIn("Compacted context summary", msgs[0]["content"])
        self.assertTrue(any(m.get("role") == "tool" for m in msgs))

    def test_model_summary_fn_fallback_and_pruning(self):
        entries = self.make_entries(6)
        seen = {}

        def summary_fn(dropped):
            seen["n"] = len(dropped)
            return "MODEL SUMMARY of older work"

        res = compaction.compact_entries(
            entries, context_length=10, summary_fn=summary_fn, model="default", config=compaction.CompactionConfig(keep_recent_turns=1)
        )
        self.assertTrue(res["compacted"])
        self.assertEqual(res["summary"], "MODEL SUMMARY of older work")
        self.assertFalse(res["event"]["fallback"])
        self.assertEqual(res["event"]["model"], "default")
        self.assertGreater(seen["n"], 0)

        def broken(dropped):
            raise RuntimeError("model unavailable")

        res2 = compaction.compact_entries(entries, context_length=10, summary_fn=broken, config=compaction.CompactionConfig(keep_recent_turns=1))
        self.assertTrue(res2["compacted"])
        self.assertTrue(res2["event"]["fallback"])
        self.assertIn("Compacted older transcript entries", res2["summary"])

        # summary_text explicit
        res3 = compaction.compact_entries(entries, context_length=10, summary_text="EXPLICIT", config=compaction.CompactionConfig(keep_recent_turns=1))
        self.assertEqual(res3["summary"], "EXPLICIT")

        # no compaction needed when context is large
        no = compaction.compact_entries(entries, context_length=1_000_000, config=compaction.CompactionConfig())
        self.assertFalse(no["compacted"])
        self.assertIsNone(no["event"])
        self.assertEqual(len(no["entries"]), len(entries))

        # huge tool output pruned when no older entries dropped
        small = [
            {"type": "message", "role": "user", "content": "task"},
            {"type": "message", "role": "assistant", "content": "done"},
            {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
            {"type": "tool_result", "tool_call_id": "c1", "name": "shell", "ok": True, "output": "x" * 5000},
        ]
        pruned = compaction.compact_entries(small, context_length=10, config=compaction.CompactionConfig(inline_output_cap=1024, keep_recent_turns=1))
        self.assertTrue(pruned["compacted"])
        out_entry = [e for e in pruned["entries"] if e.get("type") == "tool_result"][0]
        self.assertTrue(out_entry["truncated"])
        self.assertLessEqual(len(out_entry["output"]), 1024)

    def test_orphan_tool_result_pulls_call_into_kept(self):
        # construct a scenario where last kept turn starts with tool_result whose tool_call is in dropped
        entries = [
            {"type": "message", "role": "system", "content": "sys"},
            {"type": "message", "role": "user", "content": "task"},
            {"type": "message", "role": "assistant", "content": "turn1"},
            {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {}},
            {"type": "tool_result", "tool_call_id": "c1", "name": "shell", "ok": True, "output": "out1"},
            {"type": "message", "role": "assistant", "content": "turn2"},
            {"type": "tool_call", "id": "c2", "name": "shell", "arguments": {}},
            {"type": "tool_result", "tool_call_id": "c2", "name": "shell", "ok": True, "output": "out2"},
        ]
        res = compaction.compact_entries(entries, context_length=10, config=compaction.CompactionConfig(keep_recent_turns=1))
        kept = res["entries"]
        kept_ids = {e.get("id") for e in kept if e.get("type") == "tool_call"}
        for e in kept:
            if e.get("type") == "tool_result":
                self.assertIn(e["tool_call_id"], kept_ids)


if __name__ == "__main__":
    unittest.main()
