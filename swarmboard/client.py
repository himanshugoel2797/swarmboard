"""Minimal stdlib API client for swarmboard (workers, runners, humans).

Configuration:
  SWARMBOARD_URL         base URL (default http://127.0.0.1:8765)
  SWARMBOARD_TOKEN       bearer token for --auth token mode (preferred for CI/containers)
  SWARMBOARD_TOKEN_FILE  token file (default ~/.config/swarmboard/token)
  SWARMBOARD_ACTOR       actor handle for --auth none mode (default operator)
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
    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        token_file: str | None = None,
        claims_file: str | None = None,
        actor: str | None = None,
        timeout: float = 30.0,
    ):
        self.url = (url or os.environ.get("SWARMBOARD_URL") or DEFAULT_URL).rstrip("/")
        self.token_file = os.path.expanduser(
            token_file or os.environ.get("SWARMBOARD_TOKEN_FILE") or DEFAULT_TOKEN_FILE
        )
        self.token = token or os.environ.get("SWARMBOARD_TOKEN") or self._read_token_file()
        self.actor = actor or os.environ.get("SWARMBOARD_ACTOR")
        self.claims_file = os.path.expanduser(
            claims_file or os.environ.get("SWARMBOARD_CLAIMS_FILE") or DEFAULT_CLAIMS_FILE
        )
        self.timeout = timeout

    # -- low-level --------------------------------------------------------
    def _read_token_file(self) -> str | None:
        try:
            with open(self.token_file, "r", encoding="utf-8") as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        query: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> Any:
        url = self.url + path
        if query:
            clean = {k: v for k, v in query.items() if v is not None and v != ""}
            if clean:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(clean)
        hdrs = dict(headers or {})
        if self.actor:
            hdrs["X-Swarmboard-Actor"] = self.actor
        if auth and self.token:
            hdrs["Authorization"] = "Bearer " + self.token
        body = data
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    return json.loads(raw.decode("utf-8"))
                return raw
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            ctype = exc.headers.get("Content-Type", "")
            payload: Any = None
            if "application/json" in ctype:
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    payload = None
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            raise ClientError(
                exc.code,
                str(err.get("code") or "http_error"),
                str(err.get("message") or exc.reason or f"HTTP {exc.code}"),
                payload,
            )
        except urllib.error.URLError as exc:
            raise ClientError(0, "connection_error", f"cannot reach {self.url}: {exc.reason}")

    # -- claims store -----------------------------------------------------
    def _claims_key(self, card_id: int) -> str:
        return f"{self.url}#{int(card_id)}"

    def _load_claims(self) -> dict[str, Any]:
        try:
            with open(self.claims_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_claims(self, claims: dict[str, Any]) -> None:
        parent = os.path.dirname(self.claims_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.claims_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(claims, fh, indent=2, sort_keys=True)
            fh.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.claims_file)

    def store_claim(self, card_id: int, claim: dict[str, Any]) -> None:
        claims = self._load_claims()
        claims[self._claims_key(card_id)] = {
            "claim_token": claim["claim_token"],
            "lease_expires_at": claim.get("lease_expires_at"),
            "version": claim.get("version"),
            "url": self.url,
            "card_id": int(card_id),
        }
        self._save_claims(claims)

    def get_claim(self, card_id: int) -> dict[str, Any] | None:
        return self._load_claims().get(self._claims_key(card_id))

    def clear_claim(self, card_id: int) -> None:
        claims = self._load_claims()
        if claims.pop(self._claims_key(card_id), None) is not None:
            self._save_claims(claims)

    # -- API methods ------------------------------------------------------
    def me(self) -> dict[str, Any]:
        return self.request("GET", "/api/me")

    def boards(self) -> list[dict[str, Any]]:
        return self.request("GET", "/api/boards").get("boards", [])

    def board(self, board_id: int) -> dict[str, Any]:
        return self.request("GET", f"/api/boards/{int(board_id)}")

    def cards(
        self,
        *,
        board_id: int | None = None,
        status: str | None = None,
        ready: bool = False,
        label: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if ready:
            data = self.request(
                "GET",
                "/api/cards",
                query={"ready": 1, "board_id": board_id, "label": label, "limit": limit},
            )
        else:
            data = self.request(
                "GET",
                "/api/cards",
                query={"board_id": board_id, "status": status, "label": label, "limit": limit},
            )
        return data.get("cards", [])

    def card(self, card_id: int, *, event_limit: int = 200) -> dict[str, Any]:
        return self.request("GET", f"/api/cards/{int(card_id)}", query={"event_limit": event_limit})

    def review(
        self, *, board_id: int | None = None, label: str | None = None, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        data = self.request(
            "GET", "/api/review", query={"board": board_id, "label": label, "limit": limit, "offset": offset}
        )
        return data.get("cards", [])

    def create_card(self, board_id: int, title: str, **fields: Any) -> dict[str, Any]:
        body = {"title": title}
        body.update(fields)
        return self.request("POST", f"/api/boards/{int(board_id)}/cards", json_body=body)

    def update_card(self, card_id: int, **fields: Any) -> dict[str, Any]:
        return self.request("PATCH", f"/api/cards/{int(card_id)}", json_body=fields)

    def claim(self, card_id: int, lease_seconds: float = 1800) -> dict[str, Any]:
        result = self.request(
            "POST", f"/api/cards/{int(card_id)}/claim", json_body={"lease_seconds": lease_seconds}
        )
        self.store_claim(card_id, result)
        return result

    def claim_next(
        self,
        *,
        board_id: int | None = None,
        label: str | None = None,
        lease_seconds: float = 1800,
    ) -> dict[str, Any] | None:
        candidates = self.cards(board_id=board_id, ready=True, label=label, limit=100)
        for candidate in candidates:
            try:
                claim = self.claim(candidate["id"], lease_seconds=lease_seconds)
                return {"card": candidate, "claim": claim}
            except ClientError as exc:
                if exc.status == 409:
                    continue
                raise
        return None

    def heartbeat(self, card_id: int, claim_token: str | None = None, lease_seconds: float = 1800) -> dict[str, Any]:
        token = claim_token or (self.get_claim(card_id) or {}).get("claim_token")
        if not token:
            raise ClientError(409, "no_claim_token", f"no stored claim token for card {card_id}")
        result = self.request(
            "POST",
            f"/api/cards/{int(card_id)}/heartbeat",
            json_body={"claim_token": token, "lease_seconds": lease_seconds},
        )
        stored = self.get_claim(card_id)
        if stored:
            stored["lease_expires_at"] = result.get("lease_expires_at")
            claims = self._load_claims()
            claims[self._claims_key(card_id)] = stored
            self._save_claims(claims)
        return result

    def release(self, card_id: int, claim_token: str | None = None) -> dict[str, Any]:
        token = claim_token or (self.get_claim(card_id) or {}).get("claim_token")
        if not token:
            raise ClientError(409, "no_claim_token", f"no stored claim token for card {card_id}")
        result = self.request(
            "POST", f"/api/cards/{int(card_id)}/release", json_body={"claim_token": token}
        )
        self.clear_claim(card_id)
        return result

    def comment(self, card_id: int, body: str, reply_to: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"body": body}
        if reply_to is not None:
            payload["reply_to"] = reply_to
        return self.request("POST", f"/api/cards/{int(card_id)}/comment", json_body=payload)

    def link(self, card_id: int, to_card_id: int, kind: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/cards/{int(card_id)}/link",
            json_body={"to_card_id": int(to_card_id), "kind": kind},
        )

    def verify(self, card_id: int, result: str, evidence: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/cards/{int(card_id)}/verify",
            json_body={"result": result, "evidence": evidence},
        )

    def start_attempt(
        self,
        card_id: int,
        runner: str | None = None,
        model: str | None = None,
        session_id: str | None = None,
        budget_seconds: float | None = None,
        max_steps: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if runner is not None:
            payload["runner"] = runner
        if model is not None:
            payload["model"] = model
        if session_id is not None:
            payload["session_id"] = session_id
        if budget_seconds is not None:
            payload["budget_seconds"] = budget_seconds
        if max_steps is not None:
            payload["max_steps"] = max_steps
        return self.request("POST", f"/api/cards/{int(card_id)}/attempts", json_body=payload)

    def attempt_event(self, attempt_id: int, type_: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/attempts/{int(attempt_id)}/events",
            json_body={"type": type_, "payload": payload or {}},
        )

    def upload_artifact(
        self,
        attempt_id: int,
        filename: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        kind: str = "file",
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/attempts/{int(attempt_id)}/artifacts",
            data=data,
            headers={"Content-Type": content_type},
            query={"filename": filename, "kind": kind},
        )

    def upload_transcript(self, attempt_id: int, data: bytes, filename: str | None = None) -> dict[str, Any]:
        query = {"filename": filename} if filename else None
        return self.request(
            "POST",
            f"/api/attempts/{int(attempt_id)}/transcript",
            data=data,
            headers={"Content-Type": "application/x-ndjson"},
            query=query,
        )

    def finish_attempt(
        self,
        attempt_id: int,
        status: str,
        *,
        summary: str | None = None,
        result_summary: str | None = None,
        release: bool = True,
        session_id: str | None = None,
        steps: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": status, "release": release}
        for key, value in (
            ("summary", summary),
            ("result_summary", result_summary),
            ("session_id", session_id),
            ("steps", steps),
        ):
            if value is not None:
                payload[key] = value
        result = self.request("POST", f"/api/attempts/{int(attempt_id)}/finish", json_body=payload)
        if release and isinstance(result, dict) and result.get("card"):
            self.clear_claim(result["card"]["id"])
        return result

    def search(self, query: str, *, kind: str | None = None, board_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        data = self.request(
            "GET", "/api/search", query={"q": query, "kind": kind, "board": board_id, "limit": limit}
        )
        return data.get("hits", [])

    def stats(self) -> dict[str, Any]:
        return self.request("GET", "/api/stats")

    def metrics(self, *, board_id: int | None = None) -> dict[str, Any]:
        return self.request("GET", "/api/metrics", query={"board": board_id})

    def card_metrics(self, card_id: int) -> dict[str, Any]:
        return self.request("GET", f"/api/cards/{int(card_id)}/metrics")

    def transcript_preview(self, attempt_id: int, *, limit: int = 200) -> dict[str, Any]:
        return self.request("GET", f"/api/attempts/{int(attempt_id)}/transcript/preview", query={"limit": limit})

    def rebuild_summary(self, attempt_id: int) -> dict[str, Any]:
        return self.request("POST", f"/api/attempts/{int(attempt_id)}/summary/rebuild", json_body={})
