"""Production runner / reference worker adapter.

The substrate does not embed a model loop. A worker is any command (an existing harness such as
OpenCode/DeepSeek Harness, a custom script, or the built-in ``mock``) that receives a task brief,
context pack, workspace and budget, does the work, and leaves results/artifacts for the runner to
record on the attempt.

Runner loop: claim ready card -> start attempt (budget/max_steps) -> build workspace/context pack
(including resume_session_id from the previous attempt) -> run adapter with a wall-clock budget,
lease heartbeat, cancellation/preemption handling -> redact secrets from transcript/artifacts ->
record events/transcript/artifacts -> finish attempt (succeeded -> Review, failed -> Ready,
cancelled/preempted -> Ready/Cancelled).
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

REDACTED = "[REDACTED]"


def _jsonl_line(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n"


def _secret_values(client: SwarmboardClient) -> list[str]:
    """Known credential values that must never end up in transcripts/artifacts."""
    vals: list[str] = []
    for candidate in (getattr(client, "token", None), os.environ.get("SWARMBOARD_TOKEN")):
        if candidate and isinstance(candidate, str) and len(candidate) >= 8:
            vals.append(candidate)
    token_file = getattr(client, "token_file", None)
    if token_file:
        try:
            with open(token_file, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
            if len(val) >= 8:
                vals.append(val)
        except OSError:
            pass
    return sorted(set(vals), key=len, reverse=True)


def _redact_text(text: str | None, secrets: list[str]) -> str:
    out = "" if text is None else str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, REDACTED)
    return out


def _redact_obj(obj: Any, secrets: list[str]) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj, secrets)
    if isinstance(obj, dict):
        return {k: _redact_obj(v, secrets) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(v, secrets) for v in obj]
    return obj


def _redact_bytes(data: bytes, secrets: list[str]) -> bytes:
    out = data
    for secret in secrets:
        if secret:
            out = out.replace(secret.encode("utf-8"), REDACTED.encode("utf-8"))
    return out


def _mock_run(
    card: dict[str, Any],
    attempt: dict[str, Any],
    workspace: str,
    resume_session_id: str | None = None,
    max_steps: int | None = None,
) -> tuple[int, str, str, dict[str, Any]]:
    artifacts_dir = os.path.join(workspace, "artifacts")
    os.makedirs(artifacts_dir, exist_ok=True)
    summary = f"Mock worker completed card #{card['id']}: {card['title']}"
    with open(os.path.join(artifacts_dir, "demo.txt"), "w", encoding="utf-8") as fh:
        fh.write(summary + "\n")
    result = {
        "summary": summary,
        "session_id": resume_session_id or f"mock-session-{attempt['id']}",
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_usd": 0.0,
        "steps": 1,
    }
    with open(os.path.join(workspace, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
    stdout = f"mock worker: processed card #{card['id']} (attempt #{attempt['id']})\n"
    return 0, stdout, "", result


def _adapter_env(
    client: SwarmboardClient,
    card: dict[str, Any],
    attempt: dict[str, Any],
    workspace: str,
    brief_path: str,
    context_path: str,
    timeout: float,
    budget_seconds: float | None = None,
    max_steps: int | None = None,
    max_tokens: int | None = None,
    resume_session_id: str | None = None,
) -> dict[str, str]:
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
    if budget_seconds is not None:
        env["SWARMBOARD_BUDGET_SECONDS"] = str(int(budget_seconds))
    if max_steps is not None:
        env["SWARMBOARD_MAX_STEPS"] = str(int(max_steps))
    if max_tokens is not None:
        env["SWARMBOARD_MAX_TOKENS"] = str(int(max_tokens))
    if resume_session_id:
        env["SWARMBOARD_RESUME_SESSION_ID"] = resume_session_id
    if client.actor:
        env["SWARMBOARD_ACTOR"] = client.actor
    if client.token:
        env["SWARMBOARD_TOKEN"] = client.token
    if client.token_file:
        env["SWARMBOARD_TOKEN_FILE"] = client.token_file
    return env


def _upload_workspace_artifacts(
    client: SwarmboardClient, attempt_id: int, workspace: str, secrets: list[str] | None = None
) -> list[dict[str, Any]]:
    secrets = secrets or []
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
            data = _redact_bytes(data, secrets)
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            uploaded.append(client.upload_artifact(attempt_id, rel, data, content_type=ctype, kind="file"))
    result_path = os.path.join(workspace, "result.json")
    if os.path.isfile(result_path):
        try:
            with open(result_path, "rb") as fh:
                data = _redact_bytes(fh.read(), secrets)
            uploaded.append(client.upload_artifact(attempt_id, "result.json", data, content_type="application/json", kind="result"))
        except OSError:
            pass
    return uploaded


def _read_result(workspace: str) -> tuple[dict[str, Any], str | None]:
    result_path = os.path.join(workspace, "result.json")
    if not os.path.isfile(result_path):
        return {}, None
    try:
        with open(result_path, "r", encoding="utf-8") as fh:
            parsed = json.load(fh)
        if isinstance(parsed, dict):
            return parsed, None
        return {}, "result.json must be a JSON object"
    except (OSError, ValueError) as exc:
        return {}, f"invalid result.json: {exc}"


def _run_adapter_process(
    exec_cmd: str,
    workspace: str,
    env: dict[str, str],
    hard_limit: float,
    cancel_event: threading.Event | None,
    heartbeat_error: dict[str, Any],
) -> tuple[int, str, str, bool, bool, str | None]:
    """Run adapter; return (exit_code, stdout, stderr, timed_out, cancelled, cancel_reason)."""
    start = time.monotonic()
    popen_kwargs: dict[str, Any] = {
        "shell": True,
        "cwd": workspace,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(exec_cmd, **popen_kwargs)
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _reader(stream, chunks):
        try:
            for chunk in iter(lambda: stream.read(1024), ""):
                if chunk:
                    chunks.append(chunk)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    out_thread = threading.Thread(target=_reader, args=(proc.stdout, out_chunks), daemon=True)
    err_thread = threading.Thread(target=_reader, args=(proc.stderr, err_chunks), daemon=True)
    out_thread.start()
    err_thread.start()
    timed_out = False
    cancelled = False
    cancel_reason: str | None = None
    while proc.poll() is None:
        now = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            cancel_reason = "preempted"
            break
        if heartbeat_error.get("error") is not None:
            cancelled = True
            cancel_reason = "preempted"
            break
        if now - start >= hard_limit:
            timed_out = True
            break
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            if os.name != "nt":
                import signal

                os.killpg(proc.pid, signal.SIGKILL)
            else:
                # shell=True on Windows: kill the whole process tree so child adapters don't hold pipes.
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=5,
                    )
                except Exception:
                    pass
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    out_thread.join(timeout=2)
    err_thread.join(timeout=2)
    stdout = "".join(out_chunks)
    stderr = "".join(err_chunks)
    exit_code = proc.returncode if proc.returncode is not None else (124 if timed_out else 1)
    return exit_code, stdout, stderr, timed_out, cancelled, cancel_reason


def run_worker_once(
    client: SwarmboardClient,
    *,
    exec_cmd: str = "mock",
    workspace_root: str | None = None,
    timeout: float = 600.0,
    runner: str | None = None,
    model: str | None = None,
    lease_seconds: float = 1800.0,
    budget_seconds: float | None = None,
    max_steps: int | None = None,
    max_tokens: int | None = None,
    resume: bool = True,
    cancel_event: threading.Event | None = None,
    card_id: int | None = None,
) -> dict[str, Any] | None:
    """Claim one ready card, run the adapter command, and finish the attempt.

    The runner enforces the wall-clock budget (`budget_seconds`, default `timeout`), optional
    adapter-reported `max_steps` / `max_tokens` limits, lease heartbeats, cancellation/preemption
    (`cancel_event` or lost lease), and redacts known credentials from transcripts/artifacts.
    `exec_cmd` is trusted/operator-configured and runs through the shell; adapters inherit the
    worker environment plus SWARMBOARD_* variables (including the actor token in token mode), so
    only run trusted adapters. Workspaces are kept for debugging/audit; clean them up according to
    your retention policy.
    """
    if card_id is not None:
        # Dispatcher-directed mode: claim the specific card (claims are the lock; 409 on conflict).
        client.claim(int(card_id), lease_seconds=lease_seconds)
        card = client.card(int(card_id))
    else:
        claimed = client.claim_next(lease_seconds=lease_seconds)
        if claimed is None:
            return None
        card_id = claimed["card"]["id"]
        card = client.card(card_id)
    runner_name = runner or (exec_cmd if exec_cmd in ("mock", "echo") else f"exec:{shlex.split(exec_cmd)[0] if exec_cmd.strip() else 'adapter'}")
    model_name = model or os.environ.get("SWARMBOARD_MODEL")
    resume_session_id: str | None = None
    if resume:
        for prev in reversed(card.get("attempts") or []):
            if prev.get("session_id"):
                resume_session_id = str(prev["session_id"])
                break
    attempt = client.start_attempt(
        card_id,
        runner=runner_name,
        model=model_name,
        budget_seconds=budget_seconds,
        max_steps=max_steps,
    )
    attempt_id = attempt["id"]
    secrets = _secret_values(client)

    stop_heartbeat = threading.Event()
    heartbeat_state: dict[str, Any] = {"error": None}

    def _heartbeat_loop() -> None:
        interval = max(1.0, min(60.0, float(lease_seconds) / 3.0))
        while not stop_heartbeat.wait(interval):
            try:
                client.heartbeat(card_id, lease_seconds=lease_seconds)
            except Exception as exc:  # lease lost or server unavailable; adapter will be preempted
                heartbeat_state["error"] = exc
                return

    heartbeat_thread = threading.Thread(target=_heartbeat_loop, name=f"swarmboard-heartbeat-{card_id}", daemon=True)
    heartbeat_thread.start()
    try:
        root = os.path.abspath(workspace_root or os.path.join(os.getcwd(), "swarmboard-workspaces"))
        os.makedirs(root, exist_ok=True)
        workspace = os.path.abspath(os.path.join(root, f"card-{card_id}-attempt-{attempt_id}"))
        if os.path.commonpath([root, workspace]) != root:
            raise RuntimeError("workspace escapes workspace root")
        os.makedirs(os.path.join(workspace, "artifacts"), exist_ok=True)
        try:
            os.chmod(workspace, 0o700)
        except OSError:
            pass
        brief_path = os.path.join(workspace, "brief.md")
        context_path = os.path.join(workspace, "context.json")
        with open(brief_path, "w", encoding="utf-8") as fh:
            fh.write(fmt_card_brief(card) + "\n")
        previous_attempts = [
            {
                "id": a.get("id"),
                "status": a.get("status"),
                "session_id": a.get("session_id"),
                "summary": a.get("summary"),
            }
            for a in (card.get("attempts") or [])
        ]
        context = {
            "card": card,
            "attempt": attempt,
            "workspace": workspace,
            "resume_session_id": resume_session_id,
            "budget_seconds": budget_seconds,
            "max_steps": max_steps,
            "max_tokens": max_tokens,
            "previous_attempts": previous_attempts,
        }
        with open(context_path, "w", encoding="utf-8") as fh:
            json.dump(context, fh, indent=2, ensure_ascii=False, sort_keys=True)

        transcript: list[dict[str, Any]] = [
            {
                "ts": time.time(),
                "type": "attempt_started",
                "card_id": card_id,
                "attempt_id": attempt_id,
                "runner": runner_name,
                "model": model_name,
                "budget_seconds": budget_seconds,
                "max_steps": max_steps,
                "max_tokens": max_tokens,
                "resume_session_id": resume_session_id,
            }
        ]
        hard_limit = float(min(timeout, budget_seconds)) if budget_seconds is not None else float(timeout)
        started = time.monotonic()
        exit_code = 1
        stdout = ""
        stderr = ""
        result: dict[str, Any] = {}
        timed_out = False
        cancelled = False
        cancel_reason: str | None = None
        reason: str | None = None
        try:
            if exec_cmd in ("mock", "echo"):
                exit_code, stdout, stderr, result = _mock_run(
                    card, attempt, workspace, resume_session_id=resume_session_id, max_steps=max_steps
                )
            else:
                env = _adapter_env(
                    client,
                    card,
                    attempt,
                    workspace,
                    brief_path,
                    context_path,
                    timeout,
                    budget_seconds=budget_seconds,
                    max_steps=max_steps,
                    max_tokens=max_tokens,
                    resume_session_id=resume_session_id,
                )
                exit_code, stdout, stderr, timed_out, cancelled, cancel_reason = _run_adapter_process(
                    exec_cmd, workspace, env, hard_limit, cancel_event, heartbeat_state
                )
                result, parse_err = _read_result(workspace)
                if parse_err:
                    stderr += f"\n[worker] {parse_err}\n"
                if timed_out:
                    elapsed = time.monotonic() - started
                    if budget_seconds is not None and elapsed >= budget_seconds - 0.25:
                        reason = "budget_exceeded"
                        stderr += f"\n[worker] adapter exceeded budget_seconds={budget_seconds}\n"
                    else:
                        reason = "timeout"
                        stderr += f"\n[worker] adapter timed out after {hard_limit}s\n"
                    exit_code = 124
        except Exception as exc:  # adapter failed to launch
            exit_code = 1
            stderr += f"\n[worker] adapter error: {exc}\n"

        elapsed = time.monotonic() - started
        stdout = _redact_text(stdout, secrets)
        stderr = _redact_text(stderr, secrets)
        result = _redact_obj(result, secrets)
        steps: int | None = None
        if isinstance(result.get("steps"), (int, float)):
            try:
                steps = int(result["steps"])
            except (TypeError, ValueError):
                steps = None
        prompt_tokens = int(result.get("prompt_tokens", 0) or 0) if str(result.get("prompt_tokens", 0) or 0).replace(".", "", 1).isdigit() else 0
        completion_tokens = int(result.get("completion_tokens", 0) or 0) if str(result.get("completion_tokens", 0) or 0).replace(".", "", 1).isdigit() else 0
        if max_steps is not None and steps is not None and steps > max_steps and reason is None:
            reason = "steps_exceeded"
        if max_tokens is not None and (prompt_tokens + completion_tokens) > max_tokens and reason is None:
            reason = "token_budget_exceeded"
        if cancelled and cancel_reason is not None:
            reason = cancel_reason

        # Budget observability event (always recorded) + explicit exceeded event when applicable.
        try:
            client.attempt_event(
                attempt_id,
                "budget",
                {
                    "budget_seconds": budget_seconds,
                    "max_steps": max_steps,
                    "max_tokens": max_tokens,
                    "elapsed_seconds": round(elapsed, 3),
                    "steps": steps,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "exceeded": reason in ("budget_exceeded", "steps_exceeded", "token_budget_exceeded"),
                },
            )
            if reason in ("budget_exceeded", "steps_exceeded", "token_budget_exceeded"):
                client.attempt_event(
                    attempt_id,
                    "budget_exceeded",
                    {
                        "reason": reason,
                        "elapsed_seconds": round(elapsed, 3),
                        "steps": steps,
                        "max_steps": max_steps,
                        "tokens": prompt_tokens + completion_tokens,
                        "max_tokens": max_tokens,
                    },
                )
        except ClientError:
            pass

        for line in stdout.splitlines():
            transcript.append({"ts": time.time(), "type": "stdout", "line": line})
        for line in stderr.splitlines():
            transcript.append({"ts": time.time(), "type": "stderr", "line": line})
        transcript.append({"ts": time.time(), "type": "exit", "code": exit_code})
        transcript.append({"ts": time.time(), "type": "result", "result": result})
        if reason:
            transcript.append({"ts": time.time(), "type": "budget_or_cancel", "reason": reason, "elapsed_seconds": round(elapsed, 3)})
        transcript_bytes = "".join(_jsonl_line(x) for x in transcript).encode("utf-8")
        artifacts: list[dict[str, Any]] = []
        try:
            client.upload_transcript(attempt_id, transcript_bytes, filename=f"attempt-{attempt_id}-transcript.jsonl")
            artifacts = _upload_workspace_artifacts(client, attempt_id, workspace, secrets=secrets)
        except ClientError as exc:
            stderr += f"\n[worker] upload error: {exc}\n"

        summary = result.get("summary")
        if not summary:
            tail = (stdout.strip() or stderr.strip()).splitlines()[-8:]
            summary = " | ".join(tail)[:500] if tail else ("adapter succeeded" if exit_code == 0 else f"adapter failed (exit {exit_code})")
        summary = _redact_text(str(summary), secrets)
        if reason:
            summary = f"[{reason}] {summary}"
        for key in ("prompt_tokens", "completion_tokens", "cost_usd"):
            try:
                if float(result.get(key, 0) or 0):
                    client.attempt_event(
                        attempt_id,
                        "model_call",
                        {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "cost_usd": float(result.get("cost_usd", 0) or 0),
                        },
                    )
                    break
            except (TypeError, ValueError, ClientError):
                break
        requested = result.get("status")
        if reason in ("preempted", "cancelled"):
            status = "preempted" if reason == "preempted" else "cancelled"
        elif reason in ("budget_exceeded", "timeout", "steps_exceeded", "token_budget_exceeded"):
            status = "failed"
        elif exit_code == 0:
            status = requested if requested in ("succeeded", "failed", "cancelled", "preempted") else "succeeded"
        else:
            status = requested if requested in ("cancelled", "preempted") else "failed"
        session_id = result.get("session_id") or resume_session_id
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=2)
        finished = client.finish_attempt(
            attempt_id,
            status,
            summary=summary,
            result_summary=summary,
            session_id=session_id,
            steps=steps,
            release=True,
        )
        return {
            "card": finished["card"],
            "attempt": finished["attempt"],
            "workspace": workspace,
            "exit_code": exit_code,
            "result": result,
            "artifacts": artifacts,
            "reason": reason,
            "elapsed_seconds": round(elapsed, 3),
            "session_id": session_id,
        }
    finally:
        stop_heartbeat.set()
        if heartbeat_thread.is_alive():
            heartbeat_thread.join(timeout=2)
