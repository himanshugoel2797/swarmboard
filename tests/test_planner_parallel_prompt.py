"""Planner/reviewer prompt guidance: parallel waves with disjoint ownership instead of needless serial chains."""

from __future__ import annotations

import types
import unittest

from swarmboard import agent


class PlannerParallelPromptTest(unittest.TestCase):
    def _dummy(self, role: str):
        d = types.SimpleNamespace()
        d.cfg = types.SimpleNamespace(role=role)
        return d

    def test_planner_prompt_requires_parallel_waves_and_disjoint_ownership(self):
        prompt = agent.AgentRuntime._system_prompt(self._dummy("planner"), "work", "plan")
        low = prompt.lower()
        self.assertIn("parallelism", low)
        self.assertIn("same priority", low)
        self.assertIn("disjoint file/module ownership", low)
        self.assertIn("no depends_on/needs edges", low)
        self.assertIn("only when one task genuinely consumes another task's output", low)
        self.assertIn("parallel waves", low)

    def test_plan_reviewer_prompt_flags_unnecessary_serialization(self):
        prompt = agent.AgentRuntime._system_prompt(self._dummy("builder"), "review", "plan")
        low = prompt.lower()
        self.assertIn("check parallelism", low)
        self.assertIn("disjoint file ownership", low)
        self.assertIn("unnecessary needs/depends_on edges", low)
        self.assertIn("needlessly serializes", low)

    def test_builder_prompt_unaffected(self):
        prompt = agent.AgentRuntime._system_prompt(self._dummy("builder"), "work", "task")
        self.assertNotIn("Parallelism: multiple builder identities", prompt)


if __name__ == "__main__":
    unittest.main()
