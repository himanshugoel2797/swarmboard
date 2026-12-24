"""Reference worker adapter: claim -> context pack -> run an agent command -> record -> finish.

The substrate does not embed a model loop. A worker is any command (an existing harness such as
OpenCode/DeepSeek Harness, a custom script, or the built-in `mock`) that receives a task brief
and workspace, does the work, and leaves results/artifacts for the worker to record on the attempt.
"""

from __future__ import annotations

import json
import mimetypes
import os
import shlex
import subprocess
import threading
import time
from typing import Any

from .client import ClientError, SwarmboardClient
from .formatting import fmt_card_brief


def _jsonl_line(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n"


def _mock_run(card: dict[str, Any], attempt: dict[str, Any], workspace: str) -> tuple[int, str, str, dict[str, Any]]:
    artifacts_dir = os.path.join(workspace, "artifacts")
    os.makedirs(artifacts_dir, exist_ok=True)
    summary = f"Mock worker completed card #{card['id']}: {card['title']}"
    with open(os.path.join(artifacts_dir, "demo.txt"), "w", encoding="utf-8") as fh:
        fh.write(summary + "\n")
    result = {
        "summary": summary,
        "session_id": f"mock-session-{attempt['id']}",
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_usd": 0.0,
    }
    with open(os.path.join(workspace, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
    stdout = f"mock worker: processed card #{card['id']} (attempt #{attempt['id']})\n"
    return 0, stdout, "", result


def _adapter_env(client: SwarmboardClient, card: dict[str, Any], attempt: dict[str, Any], workspace: str, brief_path: str, context_path: str, timeout: float) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "SWARMBOARD_URL": client.url,
            "SWARMBOARD_CARD_ID": str(card["id"]),
            "SWARMBOARD_ATTEMPT_ID": str(attempt["id"]),
            "SWARMBOARD_WORKSPACE": workspace,
            "SWARMBOARD_BRIEF": brief_path,
            "SWARMBOARD_CONTEXT": context_path,
            "SWARMBOARD_TIMEOUT": str(int(timeout)),
        }
    )
    if client.actor:
        env["SWARMBOARD_ACTOR"] = client.actor
    if client.token:
        env["SWARMBOARD_TOKEN"] = client.token
    if client.token_file:
        env["SWARMBOARD_TOKEN_FILE"] = client.token_file
    return env


def _upload_workspace_artifacts(client: SwarmboardClient, attempt_id: int, workspace: str) -> list[dict[str, Any]]:
    uploaded = []
    artifacts_dir = os.path.join(workspace, "artifacts")
    if not os.path.isdir(artifacts_dir):
        return uploaded
    for root, _dirs, files in os.walk(artifacts_dir):
        for name in sorted(files):
            full = os.path.join(root, name)
            rel = os.path.relpath(full, artifacts_dir).replace(os.sep, "/")
            try:
                with open(full, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            uploaded.append(client.upload_artifact(attempt_id, rel, data, content_type=ctype, kind="file"))
    result_path = os.path.join(workspace, "result.json")
    if os.path.isfile(result_path):
        try:
            with open(result_path, "rb") as fh:
                uploaded.append(client.upload_artifact(attempt_id, "result.json", fh.read(), content_type="application/json", kind="result"))
        except OSError:
            pass
    return uploaded


def run_worker_once(
    client: SwarmboardClient,
    *,
    exec_cmd: str = "mock",
    workspace_root: str | None = None,
    timeout: float = 600.0,
    runner: str | None = None,
    model: str | None = None,
    lease_seconds: float = 1800.0,
) -> dict[str, Any] | None:
    """Claim one ready card, run the adapter command, and finish the attempt.

    A background heartbeat thread renews the lease while the adapter runs so long-running adapters
    do not lose their claim mid-flight. `exec_cmd` is trusted/operator-configured and runs through
    the shell; adapters inherit the worker environment plus SWARMBOARD_* variables (including the
    actor token in token mode), so only run trusted adapters. Workspaces are kept for debugging/audit;
    clean them up according to your retention policy.
    """
    claimed = client.claim_next(lease_seconds=lease_seconds)
    if claimed is None:
        return None
    card_id = claimed["card"]["id"]
    card = client.card(card_id)
    runner_name = runner or (exec_cmd if exec_cmd in ("mock", "echo") else f"exec:{shlex.split(exec_cmd)[0] if exec_cmd.strip() else 'adapter'}")
    model_name = model or os.environ.get("SWARMBOARD_MODEL")
    attempt = client.start_attempt(card_id, runner=runner_name, model=model_name)
    attempt_id = attempt["id"]

    stop_heartbeat = threading.Event()
    heartbeat_state: dict[str, Any] = {"error": None}

    def _heartbeat_loop() -> None:
        interval = max(1.0, min(60.0, float(lease_seconds) / 3.0))
        while not stop_heartbeat.wait(interval):
            try:
                client.heartbeat(card_id, lease_seconds=lease_seconds)
            except Exception as exc:  # lease lost or server unavailable; finish will report the failure
                heartbeat_state["error"] = exc
                return

    heartbeat_thread = threading.Thread(target=_heartbeat_loop, name=f"swarmboard-heartbeat-{card_id}", daemon=True)
    heartbeat_thread.start()
    try:
        root = os.path.abspath(workspace_root or os.path.join(os.getcwd(), "swarmboard-workspaces"))
        workspace = os.path.join(root, f"card-{card_id}-attempt-{attempt_id}")
        os.makedirs(os.path.join(workspace, "artifacts"), exist_ok=True)
        brief_path = os.path.join(workspace, "brief.md")
        context_path = os.path.join(workspace, "context.json")
        with open(brief_path, "w", encoding="utf-8") as fh:
            fh.write(fmt_card_brief(card) + "\n")
        with open(context_path, "w", encoding="utf-8") as fh:
            json.dump({"card": card, "attempt": attempt, "workspace": workspace}, fh, indent=2, ensure_ascii=False, sort_keys=True)

        transcript: list[dict[str, Any]] = [
            {"ts": time.time(), "type": "attempt_started", "card_id": card_id, "attempt_id": attempt_id, "runner": runner_name, "model": model_name}
        ]
        exit_code = 1
        stdout = ""
        stderr = ""
        result: dict[str, Any] = {}
        try:
            if exec_cmd in ("mock", "echo"):
                exit_code, stdout, stderr, result = _mock_run(card, attempt, workspace)
            else:
                env = _adapter_env(client, card, attempt, workspace, brief_path, context_path, timeout)
                proc = subprocess.run(
                    exec_cmd,
                    shell=True,
                    cwd=workspace,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                exit_code, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
                result_path = os.path.join(workspace, "result.json")
                if os.path.isfile(result_path):
                    try:
                        with open(result_path, "r", encoding="utf-8") as fh:
                            parsed = json.load(fh)
                            if isinstance(parsed, dict):
                                result = parsed
                    except (OSError, ValueError) as exc:
                        stderr += f"\n[worker] invalid result.json: {exc}\n"
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + f"\n[worker] adapter timed out after {timeout}s\n"
        except Exception as exc:  # adapter failed to launch
            exit_code = 1
            stderr += f"\n[worker] adapter error: {exc}\n"

        for line in stdout.splitlines():
            transcript.append({"ts": time.time(), "type": "stdout", "line": line})
        for line in stderr.splitlines():
            transcript.append({"ts": time.time(), "type": "stderr", "line": line})
        transcript.append({"ts": time.time(), "type": "exit", "code": exit_code})
        transcript.append({"ts": time.time(), "type": "result", "result": result})
        transcript_bytes = "".join(_jsonl_line(x) for x in transcript).encode("utf-8")
        artifacts: list[dict[str, Any]] = []
        try:
            client.upload_transcript(attempt_id, transcript_bytes, filename=f"attempt-{attempt_id}-transcript.jsonl")
            artifacts = _upload_workspace_artifacts(client, attempt_id, workspace)
        except ClientError as exc:
            stderr += f"\n[worker] upload error: {exc}\n"

        summary = result.get("summary")
        if not summary:
            tail = (stdout.strip() or stderr.strip()).splitlines()[-8:]
            summary = " | ".join(tail)[:500] if tail else ("adapter succeeded" if exit_code == 0 else f"adapter failed (exit {exit_code})")
        for key in ("prompt_tokens", "completion_tokens", "cost_usd"):
            try:
                if float(result.get(key, 0) or 0):
                    client.attempt_event(
                        attempt_id,
                        "model_call",
                        {
                            "prompt_tokens": int(result.get("prompt_tokens", 0) or 0),
                            "completion_tokens": int(result.get("completion_tokens", 0) or 0),
                            "cost_usd": float(result.get("cost_usd", 0) or 0),
                        },
                    )
                    break
            except (TypeError, ValueError, ClientError):
                break
        requested = result.get("status")
        if exit_code == 0:
            status = requested if requested in ("succeeded", "failed", "cancelled", "preempted") else "succeeded"
        else:
            status = requested if requested in ("cancelled", "preempted") else "failed"
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=2)
        finished = client.finish_attempt(
            attempt_id,
            status,
            summary=str(summary),
            result_summary=str(summary),
            session_id=result.get("session_id"),
            release=True,
        )
        return {
            "card": finished["card"],
            "attempt": finished["attempt"],
            "workspace": workspace,
            "exit_code": exit_code,
            "result": result,
            "artifacts": artifacts,
        }
    finally:
        stop_heartbeat.set()
        if heartbeat_thread.is_alive():
            heartbeat_thread.join(timeout=2)
