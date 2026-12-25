"""Minimal stdlib API client for swarmboard v7 (agents, runners, humans, CLI).

Configuration:
  SWARMBOARD_URL         base URL (default http://127.0.0.1:8765)
  SWARMBOARD_TOKEN       bearer token
  SWARMBOARD_TOKEN_FILE  token file (default ~/.config/swarmboard/token)
  SWARMBOARD_ACTOR       actor handle for auth_mode=none (default operator)
  SWARMBOARD_CLAIMS_FILE local claim-token store (default ~/.config/swarmboard/claims.json)
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_URL = "http://127.0.0.1:8765"
DEFAULT_TOKEN_FILE = "~/.config/swarmboard/token"
DEFAULT_CLAIMS_FILE = "~/.config/swarmboard/claims.json"


class ClientError(Exception):
    def __init__(self, status: int, code: str, message: str, data: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.data = data

    def __str__(self) -> str:
        return f"HTTP {self.status} {self.code}: {self.message}"


class SwarmboardClient:
    def __init__(self, url: str | None = None, token: str | None = None, token_file: str | None = None, actor: str | None = None, claims_file: str | None = None, timeout: float = 60.0):
        self.url = (url or os.environ.get("SWARMBOARD_URL") or DEFAULT_URL).rstrip("/")
        self.timeout = timeout
        self.actor = actor or os.environ.get("SWARMBOARD_ACTOR") or "operator"
        self.token = token or os.environ.get("SWARMBOARD_TOKEN") or ""
        self.token_file = token_file or os.environ.get("SWARMBOARD_TOKEN_FILE") or os.path.expanduser(DEFAULT_TOKEN_FILE)
        if not self.token and self.token_file and os.path.isfile(self.token_file):
            try:
                with open(self.token_file, "r", encoding="utf-8") as fh:
                    self.token = fh.read().strip()
            except OSError:
                pass
        self.claims_file = claims_file or os.environ.get("SWARMBOARD_CLAIMS_FILE") or os.path.expanduser(DEFAULT_CLAIMS_FILE)

    # -- low level --------------------------------------------------------
    def request(self, method: str, path: str, body: Any = None, raw: bytes | None = None, headers: dict[str, str] | None = None, timeout: float | None = None) -> Any:
        url = self.url + path
        hdrs = {"Accept": "application/json"}
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        else:
            hdrs["X-Swarmboard-Actor"] = self.actor
        data: bytes | None = None
        if raw is not None:
            data = raw
            hdrs["Content-Type"] = "application/octet-stream"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        for k, v in (headers or {}).items():
            hdrs[k] = v
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                payload = resp.read()
                if not payload:
                    return None
                ctype = resp.headers.get("Content-Type", "")
                if "json" in ctype:
                    return json.loads(payload.decode("utf-8"))
                return payload
        except urllib.error.HTTPError as exc:
            raw_body = exc.read()
            try:
                data_json = json.loads(raw_body.decode("utf-8"))
            except Exception:
                data_json = None
            err = (data_json or {}).get("error", {}) if isinstance(data_json, dict) else {}
            raise ClientError(exc.code, err.get("code", "http_error"), err.get("message", raw_body.decode("utf-8", "replace") or str(exc)), data_json)
        except urllib.error.URLError as exc:
            raise ClientError(0, "connection_error", f"cannot reach {url}: {exc.reason}")

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, body: Any = None) -> Any:
        return self.request("POST", path, body if body is not None else {})

    def patch(self, path: str, body: Any = None) -> Any:
        return self.request("PATCH", path, body if body is not None else {})

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    # -- claims store -----------------------------------------------------
    def _load_claims(self) -> dict[str, Any]:
        if not os.path.isfile(self.claims_file):
            return {}
        try:
            with open(self.claims_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_claims(self, data: dict[str, Any]) -> None:
        d = os.path.dirname(self.claims_file)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = self.claims_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.claims_file)

    def save_claim(self, card_id: int, claim: dict[str, Any]) -> None:
        data = self._load_claims()
        data[str(card_id)] = claim
        self._save_claims(data)

    def get_claim(self, card_id: int) -> dict[str, Any] | None:
        return self._load_claims().get(str(card_id))

    def drop_claim(self, card_id: int) -> None:
        data = self._load_claims()
        data.pop(str(card_id), None)
        self._save_claims(data)

    # -- convenience API --------------------------------------------------
    def whoami(self) -> dict[str, Any]:
        return self.get("/api/whoami")

    def meta(self) -> dict[str, Any]:
        return self.get("/api/meta")

    def list_projects(self) -> list[dict[str, Any]]:
        return self.get("/api/projects").get("projects", [])

    def create_project(self, name: str, **fields: Any) -> dict[str, Any]:
        return self.post("/api/projects", {"name": name, **fields})

    def list_boards(self, project_id: int | None = None) -> list[dict[str, Any]]:
        q = f"?project_id={project_id}" if project_id else ""
        return self.get("/api/boards" + q).get("boards", [])

    def create_board(self, project_id: int, name: str, **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/projects/{project_id}/boards", {"name": name, **fields})

    def list_cards(self, **params: Any) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return self.get("/api/cards" + (("?" + q) if q else "")).get("cards", [])

    def get_card(self, card_id: int) -> dict[str, Any]:
        return self.get(f"/api/cards/{card_id}")

    def create_card(self, board_id: int, title: str, **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/boards/{board_id}/cards", {"title": title, **fields})

    def update_card(self, card_id: int, **fields: Any) -> dict[str, Any]:
        return self.patch(f"/api/cards/{card_id}", fields)

    def approve_card(self, card_id: int) -> dict[str, Any]:
        return self.post(f"/api/cards/{card_id}/approve")

    def promote_idea(self, card_id: int, acceptance_criteria: str, verification_instructions: str, **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/cards/{card_id}/promote", {"acceptance_criteria": acceptance_criteria, "verification_instructions": verification_instructions, **fields})

    def claim(self, card_id: int, lease_seconds: float = 1800, **fields: Any) -> dict[str, Any]:
        r = self.post(f"/api/cards/{card_id}/claim", {"lease_seconds": lease_seconds, **fields})
        self.save_claim(card_id, {"claim_token": r["claim_token"], "attempt_id": r["attempt"]["id"], "kind": "work", "lease_expires_at": r["lease_expires_at"]})
        return r

    def claim_review(self, card_id: int, lease_seconds: float = 1800, **fields: Any) -> dict[str, Any]:
        r = self.post(f"/api/cards/{card_id}/claim-review", {"lease_seconds": lease_seconds, **fields})
        self.save_claim(card_id, {"claim_token": r["claim_token"], "attempt_id": r["attempt"]["id"], "kind": "review", "lease_expires_at": r["lease_expires_at"]})
        return r

    def claim_improvement(self, card_id: int, lease_seconds: float = 1800, **fields: Any) -> dict[str, Any]:
        r = self.post(f"/api/cards/{card_id}/claim-improvement", {"lease_seconds": lease_seconds, **fields})
        self.save_claim(card_id, {"claim_token": r["claim_token"], "attempt_id": r["attempt"]["id"], "kind": "improvement", "lease_expires_at": r["lease_expires_at"]})
        return r

    def heartbeat(self, card_id: int, claim_token: str | None = None, lease_seconds: float = 1800) -> dict[str, Any]:
        tok = claim_token or (self.get_claim(card_id) or {}).get("claim_token")
        if not tok:
            raise ClientError(400, "no_claim_token", f"no saved claim token for card {card_id}")
        return self.post(f"/api/cards/{card_id}/heartbeat", {"claim_token": tok, "lease_seconds": lease_seconds})

    def release(self, card_id: int, claim_token: str | None = None) -> dict[str, Any]:
        tok = claim_token or (self.get_claim(card_id) or {}).get("claim_token")
        if not tok:
            raise ClientError(400, "no_claim_token", f"no saved claim token for card {card_id}")
        r = self.post(f"/api/cards/{card_id}/release", {"claim_token": tok})
        self.drop_claim(card_id)
        return r

    def attempt_event(self, attempt_id: int, type_: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.post(f"/api/attempts/{attempt_id}/events", {"type": type_, "payload": payload or {}})

    def upload_artifact(self, attempt_id: int, filename: str, data: bytes, content_type: str = "application/octet-stream", kind: str = "file") -> dict[str, Any]:
        return self.request("POST", f"/api/attempts/{attempt_id}/artifacts", raw=data, headers={"X-Filename": filename, "X-Content-Type": content_type, "X-Artifact-Kind": kind})

    def upload_transcript(self, attempt_id: int, data: bytes, filename: str | None = None) -> dict[str, Any]:
        headers = {"Content-Type": "application/x-ndjson"}
        if filename:
            headers["X-Filename"] = filename
        return self.request("POST", f"/api/attempts/{attempt_id}/transcript", raw=data, headers=headers)

    def get_transcript(self, attempt_id: int) -> dict[str, Any]:
        return self.get(f"/api/attempts/{attempt_id}/transcript")

    def finish_attempt(self, attempt_id: int, status: str, **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/attempts/{attempt_id}/finish", {"status": status, **fields})

    def comment(self, card_id: int, body: str, reply_to: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"body": body}
        if reply_to is not None:
            payload["reply_to"] = reply_to
        return self.post(f"/api/cards/{card_id}/comments", payload)

    def add_link(self, card_id: int, to_card_id: int, kind: str) -> dict[str, Any]:
        return self.post(f"/api/cards/{card_id}/links", {"to_card_id": to_card_id, "kind": kind})

    def search(self, q: str, **params: Any) -> dict[str, Any]:
        p = {"q": q, **{k: v for k, v in params.items() if v is not None}}
        return self.get("/api/search?" + urllib.parse.urlencode(p))

    def stats(self) -> dict[str, Any]:
        return self.get("/api/stats")

    def proxy_status(self) -> dict[str, Any]:
        return self.get("/api/proxy/status")

    # -- ideas (seeds) & planning ----------------------------------------
    def list_ideas(self, **params: Any) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return self.get("/api/ideas" + (("?" + q) if q else "")).get("ideas", [])

    def create_idea(self, title: str, description: str = "", **fields: Any) -> dict[str, Any]:
        return self.post("/api/ideas", {"title": title, "description": description, **fields})

    def get_idea(self, idea_id: int) -> dict[str, Any]:
        return self.get(f"/api/ideas/{idea_id}")

    def promote_idea(self, idea_id: int, **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/ideas/{idea_id}/promote", fields)

    def split_idea(self, idea_id: int, tasks: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/ideas/{idea_id}/split", {"tasks": tasks, **fields})

    def plan_idea(self, idea_id: int, **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/ideas/{idea_id}/plan", fields)

    def dismiss_idea(self, idea_id: int, reason: str = "") -> dict[str, Any]:
        return self.post(f"/api/ideas/{idea_id}/dismiss", {"reason": reason})

    def comment_idea(self, idea_id: int, body: str, reply_to: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"body": body}
        if reply_to is not None:
            payload["reply_to"] = reply_to
        return self.post(f"/api/ideas/{idea_id}/comments", payload)

    def request_plan(self, project_id: int, **fields: Any) -> dict[str, Any]:
        return self.post(f"/api/projects/{project_id}/plan", fields)
