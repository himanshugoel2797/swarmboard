from __future__ import annotations

import json
import unittest

from swarmboard import compaction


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
