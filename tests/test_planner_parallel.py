"""Regression tests for parallel-planning guidance in planner and plan-reviewer prompts."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from swarmboard import agent, db, sandbox, service


class PlannerParallelPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "p.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage)
        os.makedirs(self.ws)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.planner = service._get_actor_row(self.conn, service.create_actor(self.conn, "planner-1", "agent", "Planner 1", role="planner")["id"])
        self.reviewer = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-1", "agent", "Reviewer 1")["id"])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _cfg(self, role):
        return agent.AgentConfig(
            proxy_url="http://127.0.0.1:1/v1",
            model="default",
            token="unused",
            actor_handle=f"{role}-1",
            role=role,
            workspace_root=self.ws,
            lease_seconds=60,
            heartbeat_seconds=5,
            max_steps=6,
            max_attempt_seconds=60,
            sandbox=sandbox.SandboxConfig(mode="unprivileged"),
        )

    def test_planner_prompt_requires_parallel_planning_and_disjoint_ownership(self):
        rt = agent.AgentRuntime(self.conn, self.planner, self.storage, self._cfg("planner"))
        for mode in ("work", "improvement"):
            prompt = rt._system_prompt(mode, "plan")
            for phrase in (
                "Parallelism (default)",
                "multiple builder identities can work concurrently",
                "multiple independent leaf tasks at the same priority",
                "disjoint files/modules/directories",
                "file ownership explicitly in its description and/or acceptance criteria",
                "depends_on/needs edges ONLY when a task genuinely consumes another task's output",
                "never add a chain just to avoid conflicts",
                "Avoid unnecessary chains/serialization",
                "parallel waves of 2-4 independent leaf tasks",
            ):
                self.assertIn(phrase, prompt, f"planner prompt ({mode}) missing {phrase!r}")
        # planner branch is also selected when a planner role works on a non-plan card
        self.assertIn("parallel waves of 2-4 independent leaf tasks", rt._system_prompt("work", "task"))
        self.assertIn("resumed Needs Improvement", rt._system_prompt("improvement", "plan"))

    def test_plan_reviewer_prompt_flags_serialization_and_overlapping_ownership(self):
        rt = agent.AgentRuntime(self.conn, self.reviewer, self.storage, self._cfg("reviewer"))
        prompt = rt._system_prompt("review", "plan")
        for phrase in (
            "Parallel-planning check",
            "not needlessly serialized",
            "unnecessary needs/depends_on edges",
            "genuinely consumes another task's output",
            "overlapping file/module ownership",
            "independent tasks must have disjoint ownership",
            "parallel waves of 2-4 independent tasks",
            "needs_improvement for a needlessly linear chain or overlapping ownership",
            "concrete findings naming the tasks/files",
        ):
            self.assertIn(phrase, prompt, f"plan reviewer prompt missing {phrase!r}")
        # regular task reviewer prompt should not get the plan-specific parallel check
        self.assertNotIn("Parallel-planning check", rt._system_prompt("review", "task"))

    def test_parallel_guidance_reaches_planner_model_payload(self):
        proj = service.create_project(self.conn, self.op, "Parallel Demo", description="build a small game")
        plan = service.create_plan_request(self.conn, self.op, proj["id"])
        self.assertTrue(plan["created"])
        payloads = []

        def fake(payload):
            payloads.append(payload)
            msg = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "parallel plan ready"})}}
                ],
            }
            return {
                "id": "chatcmpl-par",
                "object": "chat.completion",
                "model": "default",
                "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }

        rt = agent.AgentRuntime(self.conn, self.planner, self.storage, self._cfg("planner"), proxy_call=fake)
        res = rt.run_once()
        self.assertIsNotNone(res)
        self.assertEqual(res["status"], "succeeded", res)
        self.assertTrue(payloads, "planner model was not called")
        system_prompt = str(payloads[0]["messages"][0].get("content") or "")
        self.assertIn("Parallelism (default)", system_prompt)
        self.assertIn("disjoint files/modules/directories", system_prompt)
        self.assertIn("parallel waves of 2-4 independent leaf tasks", system_prompt)


if __name__ == "__main__":
    unittest.main()
