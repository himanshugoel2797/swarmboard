"""Compaction trigger tuning: absolute threshold_tokens prevents huge contexts on 1M-context models."""

from __future__ import annotations

import unittest

from swarmboard import compaction, config


class CompactionThresholdTest(unittest.TestCase):
    def test_defaults(self):
        cfg = compaction.CompactionConfig()
        self.assertEqual(cfg.threshold_tokens, 0)
        self.assertEqual(cfg.inline_output_cap, 64 * 1024)
        defaults = config.DEFAULTS["agents"]["compaction"]
        self.assertEqual(defaults["threshold_tokens"], 0)
        self.assertEqual(defaults["max_tool_output_inline"], 65536)
        # default config must NOT compact a ~60k-token live context on a 1M-context model
        self.assertFalse(compaction.should_compact(60_000, 1_048_576, 262_144, config=cfg))

    def test_absolute_threshold_triggers_well_before_ratio_on_1m_context(self):
        cfg = compaction.CompactionConfig(threshold_ratio=0.5, threshold_tokens=48_000)
        # 1M context: ratio alone would need ~500k tokens; absolute threshold triggers at 48k
        self.assertFalse(compaction.should_compact(40_000, 1_048_576, 262_144, config=cfg))
        self.assertTrue(compaction.should_compact(48_000, 1_048_576, 262_144, config=cfg))
        self.assertTrue(compaction.should_compact(60_000, 1_048_576, 262_144, config=cfg))

    def test_zero_threshold_tokens_falls_back_to_ratio(self):
        cfg = compaction.CompactionConfig(threshold_ratio=0.5, threshold_tokens=0)
        self.assertFalse(compaction.should_compact(50_000, 1_048_576, 262_144, config=cfg))
        self.assertTrue(compaction.should_compact(530_000, 1_048_576, 262_144, config=cfg))

    def test_small_context_still_uses_ratio_when_lower(self):
        cfg = compaction.CompactionConfig(threshold_ratio=0.5, threshold_tokens=48_000)
        # 20k context -> ratio threshold ~7.5k tokens is lower than 48k
        self.assertTrue(compaction.should_compact(8_000, 20_000, 4_096, config=cfg))
        self.assertFalse(compaction.should_compact(5_000, 20_000, 4_096, config=cfg))

    def test_compact_entries_triggers_on_absolute_threshold_for_large_context(self):
        cfg = compaction.CompactionConfig(threshold_ratio=0.5, threshold_tokens=2_000, keep_recent_turns=1)
        entries = [
            {"type": "message", "role": "system", "content": "sys"},
            {"type": "message", "role": "user", "content": "task"},
        ]
        for i in range(8):
            entries.append({"type": "message", "role": "assistant", "content": f"turn {i} " + ("x" * 1200)})
            entries.append({"type": "message", "role": "user", "content": f"result {i} " + ("y" * 1200)})
        res = compaction.compact_entries(entries, context_length=1_048_576, max_output_tokens=262_144, config=cfg)
        self.assertTrue(res["compacted"], "should compact at absolute threshold despite 1M context")
        self.assertLess(res["tokens_after"], res["tokens_before"])
        self.assertTrue(res["dropped"])
        self.assertTrue(res.get("summary") or res.get("event"))


if __name__ == "__main__":
    unittest.main()
