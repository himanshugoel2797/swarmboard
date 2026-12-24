"""Derived retrieval index + budgeted context packs for swarmboard.

Everything here is *derived* and rebuildable from the durable ledger tables
(cards/comments/attempts/artifacts): the chunk table, FTS index, and local
hashed-embedding vectors can be dropped and rebuilt at any time without
touching the substrate.

Design:
- Chunking: deterministic ~700-char chunks with overlap over card text,
  comments, attempt summaries/transcript summaries, and artifact metadata
  (metadata only — raw artifact files are never read or embedded here).
- Embeddings: local, dependency-free hashed bag-of-words vectors (256 dims,
  signed hashing, L2-normalized). Deterministic across processes/versions.
- Hybrid retrieval: SQLite FTS5 (BM25) + local vector cosine fused with
  reciprocal-rank fusion (RRF).
- Vector store: behind the `VectorStore` interface. `local` (SQLite table) is
  the default. External adapters (`sqlite-vec`, `qdrant`, `meilisearch`) are
  recognized but only enabled behind the config flag
  `SWARMBOARD_ENABLE_EXTERNAL_VECTOR=1` and are not bundled.
- Context packs: budgeted (token estimate) bundle of cited chunks for a card,
  optionally focused by a query; citations carry chunk id, kind, ref id,
  card id and sha256.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from typing import Any

from . import db

EMBED_DIM = 256
CHUNK_CHARS = 700
CHUNK_OVERLAP = 100
RRF_K = 60
DEFAULT_BUDGET_TOKENS = 1500

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with", "is", "are",
    "was", "were", "be", "as", "at", "by", "it", "this", "that", "from", "but", "not",
}


def _api_error(status: int, code: str, message: str):
    from .service import ApiError

    return ApiError(status, code, message)


# ---------------------------------------------------------------------------
# tokenization / chunking / embeddings


def tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def estimate_tokens(text: str) -> int:
    """Cheap, deterministic token estimate (~4 chars per token, min 1 for non-empty)."""
    text = text or ""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into deterministic overlapping chunks, preferring line/space boundaries."""
    text = (text or "").strip()
    if not text:
        return []
    size = max(80, int(size))
    overlap = max(0, min(int(overlap), size // 2))
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + size)
        if end < n:
            window = text[start:end]
            cut = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(" "))
            if cut >= size // 2:
                end = start + cut
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def embed(text: str, dim: int = EMBED_DIM) -> list[float]:
    """Deterministic hashed bag-of-words embedding (signed hashing + sublinear tf)."""
    counts: dict[str, int] = {}
    for tok in tokens(text):
        if tok in _STOPWORDS or len(tok) < 2:
            continue
        counts[tok] = counts.get(tok, 0) + 1
    vec = [0.0] * dim
    for tok, tf in counts.items():
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest[:4], "big")
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[h % dim] += sign * (1.0 + math.log(tf))
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))


# ---------------------------------------------------------------------------
# vector store interface


class VectorStore:
    """Pluggable vector store interface (local SQLite implementation by default)."""

    name = "base"

    def rebuild(self, conn: sqlite3.Connection, chunks: list[dict[str, Any]]) -> int:
        raise NotImplementedError

    def search(
        self,
        conn: sqlite3.Connection,
        query_vec: list[float],
        limit: int = 20,
        *,
        card_id: int | None = None,
        board_id: int | None = None,
    ) -> list[tuple[int, float]]:
        raise NotImplementedError

    def count(self, conn: sqlite3.Connection) -> int:
        raise NotImplementedError


class LocalVectorStore(VectorStore):
    """SQLite-backed brute-force cosine store (no external services or deps)."""

    name = "local"

    def rebuild(self, conn: sqlite3.Connection, chunks: list[dict[str, Any]]) -> int:
        conn.execute("DELETE FROM retrieval_vectors")
        n = 0
        for ch in chunks:
            vec = embed(ch["text"])
            conn.execute(
                "INSERT INTO retrieval_vectors (chunk_id, dim, vector) VALUES (?,?,?)",
                (int(ch["id"]), len(vec), json.dumps([round(v, 6) for v in vec])),
            )
            n += 1
        return n

    def search(
        self,
        conn: sqlite3.Connection,
        query_vec: list[float],
        limit: int = 20,
        *,
        card_id: int | None = None,
        board_id: int | None = None,
    ) -> list[tuple[int, float]]:
        sql = (
            "SELECT v.chunk_id, v.vector FROM retrieval_vectors v "
            "JOIN retrieval_chunks c ON c.id=v.chunk_id WHERE 1=1"
        )
        params: list[Any] = []
        if card_id is not None:
            sql += " AND c.card_id=?"
            params.append(int(card_id))
        if board_id is not None:
            sql += " AND c.board_id=?"
            params.append(int(board_id))
        scored: list[tuple[int, float]] = []
        for row in conn.execute(sql, params).fetchall():
            try:
                vec = json.loads(row["vector"])
            except (TypeError, ValueError):
                continue
            score = cosine(query_vec, vec)
            if score > 0:
                scored.append((int(row["chunk_id"]), score))
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored[: max(1, int(limit))]

    def count(self, conn: sqlite3.Connection) -> int:
        return int(conn.execute("SELECT COUNT(*) AS n FROM retrieval_vectors").fetchone()["n"])


class _ExternalVectorStore(VectorStore):
    """Placeholder for optional external adapters (enabled only behind a config flag)."""

    def __init__(self, name: str):
        self.name = name

    def _unavailable(self):
        return _api_error(
            400,
            "vector_backend_unavailable",
            f"vector backend '{self.name}' is optional and not bundled; use 'local' "
            "(or implement/install the adapter behind SWARMBOARD_ENABLE_EXTERNAL_VECTOR=1)",
        )

    def rebuild(self, conn: sqlite3.Connection, chunks: list[dict[str, Any]]) -> int:
        raise self._unavailable()

    def search(self, conn, query_vec, limit=20, *, card_id=None, board_id=None):
        raise self._unavailable()

    def count(self, conn: sqlite3.Connection) -> int:
        return 0


VECTOR_BACKENDS = ("local", "sqlite-vec", "qdrant", "meilisearch")


def get_vector_store(name: str | None = None) -> VectorStore:
    """Resolve the configured vector backend (default local; externals behind a flag)."""
    backend = (name or os.environ.get("SWARMBOARD_VECTOR_BACKEND") or "local").strip().lower()
    if backend == "local":
        return LocalVectorStore()
    if backend in VECTOR_BACKENDS:
        if os.environ.get("SWARMBOARD_ENABLE_EXTERNAL_VECTOR") != "1":
            raise _api_error(
                400,
                "vector_backend_disabled",
                f"external vector backend '{backend}' requires SWARMBOARD_ENABLE_EXTERNAL_VECTOR=1; "
                "default is 'local'",
            )
        return _ExternalVectorStore(backend)
    raise _api_error(400, "invalid_vector_backend", f"unknown vector backend '{backend}'")


# ---------------------------------------------------------------------------
# chunk sources


def _source_chunks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Deterministically enumerate source texts to chunk (metadata only; no raw files)."""
    items: list[dict[str, Any]] = []

    def add(board_id: int | None, card_id: int | None, kind: str, ref_id: int, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        for ordinal, piece in enumerate(chunk_text(text)):
            items.append(
                {
                    "board_id": board_id,
                    "card_id": card_id,
                    "kind": kind,
                    "ref_id": int(ref_id),
                    "ordinal": ordinal,
                    "text": piece,
                }
            )

    for row in conn.execute(
        "SELECT id, board_id, title, description, result_summary, verification_note, status, labels FROM cards ORDER BY id"
    ).fetchall():
        labels = " ".join(db.json_load(row["labels"], []) or [])
        text = "\n".join(
            part
            for part in (
                f"Card #{row['id']}: {row['title']}",
                f"Status: {row['status']}",
                ("Labels: " + labels) if labels else "",
                row["description"] or "",
                ("Result: " + row["result_summary"]) if row["result_summary"] else "",
                ("Verification: " + row["verification_note"]) if row["verification_note"] else "",
            )
            if part
        )
        add(row["board_id"], row["id"], "card", row["id"], text)

    for row in conn.execute(
        """SELECT cm.id, cm.card_id, c.board_id, cm.body FROM comments cm
           JOIN cards c ON c.id=cm.card_id ORDER BY cm.id"""
    ).fetchall():
        add(row["board_id"], row["card_id"], "comment", row["id"], row["body"])

    for row in conn.execute(
        """SELECT a.id, a.card_id, c.board_id, a.runner, a.model, a.status, a.summary, a.transcript_summary, a.outcome_note
           FROM attempts a JOIN cards c ON c.id=a.card_id ORDER BY a.id"""
    ).fetchall():
        parts = [
            f"Attempt #{row['id']} ({row['status']}) on card #{row['card_id']}",
            ("runner: " + str(row["runner"])) if row["runner"] else "",
            ("model: " + str(row["model"])) if row["model"] else "",
            row["summary"] or "",
            row["transcript_summary"] or "",
            row["outcome_note"] or "",
        ]
        add(row["board_id"], row["card_id"], "attempt", row["id"], "\n".join(p for p in parts if p))

    for row in conn.execute(
        """SELECT ar.id, ar.card_id, c.board_id, ar.filename, ar.kind, ar.content_type, ar.sha256, ar.size_bytes
           FROM artifacts ar JOIN cards c ON c.id=ar.card_id ORDER BY ar.id"""
    ).fetchall():
        parts = [
            f"Artifact: {row['filename']}",
            f"kind: {row['kind']}",
            ("content_type: " + str(row["content_type"])) if row["content_type"] else "",
            ("sha256: " + str(row["sha256"])) if row["sha256"] else "",
            f"size_bytes: {int(row['size_bytes'] or 0)}",
        ]
        add(row["board_id"], row["card_id"], "artifact", row["id"], "\n".join(p for p in parts if p))

    return items


# ---------------------------------------------------------------------------
# index build / rebuild / status


def reindex_retrieval(conn: sqlite3.Connection, backend: str | None = None) -> dict[str, Any]:
    """Drop and rebuild the derived retrieval index from source tables."""
    store = get_vector_store(backend)
    items = _source_chunks(conn)
    now = db.now()
    counts: dict[str, int] = {}
    with db.transaction(conn):
        conn.execute("DELETE FROM retrieval_chunks")
        conn.execute("DELETE FROM retrieval_fts")
        conn.execute("DELETE FROM retrieval_vectors")
        conn.execute("DELETE FROM retrieval_meta")
        for item in items:
            sha = hashlib.sha256(item["text"].encode("utf-8")).hexdigest()
            tok_count = estimate_tokens(item["text"])
            cur = conn.execute(
                """INSERT INTO retrieval_chunks
                   (board_id, card_id, kind, ref_id, ordinal, text, sha256, token_count, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    item["board_id"],
                    item["card_id"],
                    item["kind"],
                    item["ref_id"],
                    item["ordinal"],
                    item["text"],
                    sha,
                    tok_count,
                    now,
                ),
            )
            chunk_id = int(cur.lastrowid)
            conn.execute("INSERT INTO retrieval_fts (chunk_id, body) VALUES (?,?)", (chunk_id, item["text"]))
            counts[item["kind"]] = counts.get(item["kind"], 0) + 1
        stored_chunks = [
            {
                "id": int(r["id"]),
                "text": r["text"],
                "kind": r["kind"],
                "ref_id": int(r["ref_id"]),
                "card_id": r["card_id"],
                "board_id": r["board_id"],
            }
            for r in conn.execute("SELECT id, text, kind, ref_id, card_id, board_id FROM retrieval_chunks ORDER BY id").fetchall()
        ]
        vectors = store.rebuild(conn, stored_chunks)
        meta = {
            "built_at": str(now),
            "backend": store.name,
            "embed_dim": str(EMBED_DIM),
            "chunks": str(len(items)),
            "vectors": str(vectors),
            "sources": json.dumps(counts, sort_keys=True),
        }
        for k, v in meta.items():
            conn.execute("INSERT INTO retrieval_meta (key, value) VALUES (?,?)", (k, v))
    return {
        "chunks": len(items),
        "vectors": vectors,
        "sources": counts,
        "backend": store.name,
        "embed_dim": EMBED_DIM,
        "built_at": now,
    }


def retrieval_status(conn: sqlite3.Connection) -> dict[str, Any]:
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM retrieval_meta").fetchall()}
    chunks = int(conn.execute("SELECT COUNT(*) AS n FROM retrieval_chunks").fetchone()["n"])
    vectors = int(conn.execute("SELECT COUNT(*) AS n FROM retrieval_vectors").fetchone()["n"])
    sources = {r["kind"]: int(r["n"]) for r in conn.execute("SELECT kind, COUNT(*) AS n FROM retrieval_chunks GROUP BY kind").fetchall()}
    return {
        "built": bool(meta),
        "chunks": chunks,
        "vectors": vectors,
        "sources": sources,
        "meta": meta,
    }


# ---------------------------------------------------------------------------
# hybrid search


def _fts_search(
    conn: sqlite3.Connection,
    q: str,
    limit: int = 30,
    *,
    card_id: int | None = None,
    board_id: int | None = None,
) -> list[dict[str, Any]]:
    from . import service

    terms = service._parse_search_terms(q)
    if not terms:
        return []

    def run(mode: str) -> list[sqlite3.Row]:
        match = service._fts_match_query(q, mode)
        sql = (
            "SELECT f.chunk_id AS chunk_id, bm25(retrieval_fts) AS rank, "
            "snippet(retrieval_fts, 1, '[', ']', '...', 16) AS snippet "
            "FROM retrieval_fts f WHERE retrieval_fts MATCH ? ORDER BY rank, f.chunk_id"
        )
        try:
            rows = conn.execute(sql, (match,)).fetchall()
        except sqlite3.OperationalError as exc:
            raise _api_error(400, "invalid_query", f"invalid retrieval query: {exc}")
        out = []
        for r in rows:
            chunk = conn.execute("SELECT * FROM retrieval_chunks WHERE id=?", (int(r["chunk_id"]),)).fetchone()
            if chunk is None:
                continue
            if card_id is not None and chunk["card_id"] != int(card_id):
                continue
            if board_id is not None and chunk["board_id"] != int(board_id):
                continue
            out.append((chunk, r))
        return out

    rows = run("and")
    if not rows and len(terms) > 1:
        rows = run("or")
    results: list[dict[str, Any]] = []
    for i, (chunk, r) in enumerate(rows[: max(1, int(limit))]):
        results.append(
            {
                "chunk_id": int(chunk["id"]),
                "kind": chunk["kind"],
                "ref_id": int(chunk["ref_id"]),
                "card_id": chunk["card_id"],
                "board_id": chunk["board_id"],
                "ordinal": int(chunk["ordinal"]),
                "sha256": chunk["sha256"],
                "snippet": r["snippet"],
                "fts_rank": i + 1,
            }
        )
    return results


def hybrid_search(
    conn: sqlite3.Connection,
    q: str,
    *,
    limit: int = 10,
    card_id: int | None = None,
    board_id: int | None = None,
    mode: str = "hybrid",
    backend: str | None = None,
) -> list[dict[str, Any]]:
    """Search chunks with FTS + local vector cosine fused via reciprocal-rank fusion."""
    q = (q or "").strip()
    if not q:
        return []
    if mode not in ("hybrid", "fts", "vector"):
        raise _api_error(400, "invalid_mode", "mode must be hybrid, fts, or vector")
    limit = max(1, min(int(limit), 100))
    pool = max(limit * 3, 20)
    fts_hits: list[dict[str, Any]] = []
    vec_hits: list[tuple[int, float]] = []
    if mode in ("hybrid", "fts"):
        fts_hits = _fts_search(conn, q, limit=pool, card_id=card_id, board_id=board_id)
    if mode in ("hybrid", "vector"):
        store = get_vector_store(backend)
        vec_hits = store.search(conn, embed(q), limit=pool, card_id=card_id, board_id=board_id)

    scores: dict[int, dict[str, Any]] = {}

    def entry(cid: int) -> dict[str, Any]:
        if cid not in scores:
            scores[cid] = {"chunk_id": cid, "rrf": 0.0, "fts_score": 0.0, "vector_score": 0.0, "fts_rank": None, "snippet": None}
        return scores[cid]

    for i, hit in enumerate(fts_hits):
        e = entry(hit["chunk_id"])
        e["rrf"] += 1.0 / (RRF_K + i + 1)
        e["fts_score"] = 1.0 / (i + 1)
        e["fts_rank"] = hit["fts_rank"]
        e["snippet"] = hit["snippet"]
    for i, (cid, cos) in enumerate(vec_hits):
        e = entry(cid)
        e["rrf"] += 1.0 / (RRF_K + i + 1)
        e["vector_score"] = float(cos)

    if not scores:
        return []
    chunk_ids = list(scores.keys())
    placeholders = ",".join("?" for _ in chunk_ids)
    chunk_rows = {
        int(r["id"]): r
        for r in conn.execute(f"SELECT * FROM retrieval_chunks WHERE id IN ({placeholders})", chunk_ids).fetchall()
    }
    results: list[dict[str, Any]] = []
    for cid, sc in scores.items():
        chunk = chunk_rows.get(cid)
        if chunk is None:
            continue
        text = chunk["text"]
        results.append(
            {
                "chunk_id": cid,
                "kind": chunk["kind"],
                "ref_id": int(chunk["ref_id"]),
                "card_id": chunk["card_id"],
                "board_id": chunk["board_id"],
                "ordinal": int(chunk["ordinal"]),
                "sha256": chunk["sha256"],
                "score": sc["rrf"],
                "fts_score": sc["fts_score"],
                "vector_score": sc["vector_score"],
                "fts_rank": sc["fts_rank"],
                "snippet": sc["snippet"] or (text[:240] + ("..." if len(text) > 240 else "")),
                "text": text,
                "citation": f"[chunk:{cid}]",
            }
        )
    results.sort(key=lambda r: (-r["score"], -r["vector_score"], r["chunk_id"]))
    return results[:limit]


# ---------------------------------------------------------------------------
# context packs


def _pack_item(kind: str, ref_id: int, text: str, *, chunk_id: int | None = None, sha256: str | None = None, card_id: int | None = None) -> dict[str, Any]:
    citation = f"[chunk:{chunk_id}]" if chunk_id is not None else f"[{kind}:{ref_id}]"
    return {
        "chunk_id": chunk_id,
        "kind": kind,
        "ref_id": int(ref_id),
        "card_id": card_id,
        "text": text,
        "token_count": estimate_tokens(text),
        "sha256": sha256,
        "citation": citation,
    }


def _clip_to_tokens(text: str, max_tokens: int) -> str:
    max_chars = max(40, int(max_tokens) * 4)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def build_context_pack(
    conn: sqlite3.Connection,
    card_id: int,
    *,
    budget_tokens: int = DEFAULT_BUDGET_TOKENS,
    q: str | None = None,
    include_links: bool = True,
    backend: str | None = None,
) -> dict[str, Any]:
    """Return a budgeted, cited context bundle for a card (derived from the ledger + index)."""
    card = conn.execute(
        "SELECT c.*, b.name AS board_name FROM cards c JOIN boards b ON b.id=c.board_id WHERE c.id=?",
        (int(card_id),),
    ).fetchone()
    if card is None:
        raise _api_error(404, "card_not_found", f"card {card_id} not found")
    budget = max(64, min(int(budget_tokens or DEFAULT_BUDGET_TOKENS), 32000))
    # Resolve/validate the configured vector backend so the response reports the real backend name.
    resolved_backend = get_vector_store(backend).name if (backend or os.environ.get("SWARMBOARD_VECTOR_BACKEND")) else "local"
    items: list[dict[str, Any]] = []
    seen_chunks: set[int] = set()
    seen_core: set[tuple[str, int]] = set()
    used = 0

    def add_item(item: dict[str, Any]) -> bool:
        nonlocal used
        cost = item["token_count"]
        if used + cost > budget:
            return False
        items.append(item)
        used += cost
        if item.get("chunk_id") is not None:
            seen_chunks.add(int(item["chunk_id"]))
        seen_core.add((item["kind"], item["ref_id"]))
        return True

    # 1) Always seed with the card itself (truncated to fit if needed).
    core_text = "\n".join(
        p
        for p in (
            f"Card #{card['id']}: {card['title']}",
            f"Board: {card['board_name']} / Status: {card['status']}",
            f"Priority: {card['priority']} / Labels: {', '.join(db.json_load(card['labels'], []) or []) or '-'}",
            card["description"] or "",
            ("Result: " + card["result_summary"]) if card["result_summary"] else "",
        )
        if p
    )
    core_item = _pack_item("card", int(card["id"]), _clip_to_tokens(core_text, max(32, budget // 3)), card_id=int(card["id"]))
    if core_item["token_count"] <= budget:
        add_item(core_item)

    # 2) Query-focused retrieval (hybrid) within the card first, then board if needed.
    if q:
        hits = hybrid_search(conn, q, limit=20, card_id=int(card["id"]), backend=backend)
        if len(hits) < 5:
            board_hits = hybrid_search(conn, q, limit=20, board_id=int(card["board_id"]), backend=backend)
            seen = {h["chunk_id"] for h in hits}
            hits.extend(h for h in board_hits if h["chunk_id"] not in seen)
        for h in hits:
            if h["chunk_id"] in seen_chunks:
                continue
            text = h["text"]
            item = _pack_item(h["kind"], h["ref_id"], text, chunk_id=h["chunk_id"], sha256=h["sha256"], card_id=h["card_id"])
            if item["token_count"] > budget - used:
                remaining = budget - used
                if remaining < 32:
                    break
                text = _clip_to_tokens(text, remaining)
                item = _pack_item(h["kind"], h["ref_id"], text, chunk_id=h["chunk_id"], sha256=h["sha256"], card_id=h["card_id"])
            if not add_item(item):
                break

    # 3) Fill remaining budget deterministically: comments, attempts, artifacts, linked cards.
    if not q:
        source_queries = [
            ("comment", "SELECT id, card_id, body AS text FROM comments WHERE card_id=? ORDER BY id"),
            (
                "attempt",
                "SELECT id, card_id, TRIM(COALESCE(summary,'') || ' ' || COALESCE(transcript_summary,'')) AS text FROM attempts WHERE card_id=? ORDER BY id",
            ),
            (
                "artifact",
                "SELECT id, card_id, filename || ' (' || kind || ', ' || COALESCE(size_bytes,0) || ' bytes)' AS text FROM artifacts WHERE card_id=? ORDER BY id",
            ),
        ]
        for kind, sql in source_queries:
            for row in conn.execute(sql, (int(card["id"]),)).fetchall():
                text = (row["text"] or "").strip()
                if not text or (kind, int(row["id"])) in seen_core:
                    continue
                item = _pack_item(kind, int(row["id"]), text, card_id=int(row["card_id"]))
                if item["token_count"] > budget - used:
                    remaining = budget - used
                    if remaining < 24:
                        break
                    item = _pack_item(kind, int(row["id"]), _clip_to_tokens(text, remaining), card_id=int(row["card_id"]))
                if not add_item(item):
                    break
        if include_links:
            linked = conn.execute(
                """SELECT DISTINCT c2.* FROM card_links l
                   JOIN cards c2 ON c2.id = CASE WHEN l.from_card_id=? THEN l.to_card_id ELSE l.from_card_id END
                   WHERE (l.from_card_id=? OR l.to_card_id=?) AND c2.id != ? ORDER BY c2.id""",
                (int(card["id"]), int(card["id"]), int(card["id"]), int(card["id"])),
            ).fetchall()
            for lc in linked:
                if ("card", int(lc["id"])) in seen_core:
                    continue
                text = f"Linked card #{lc['id']} ({lc['status']}): {lc['title']}\n{(lc['description'] or '')[:400]}"
                item = _pack_item("card", int(lc["id"]), text, card_id=int(lc["id"]))
                if item["token_count"] > budget - used:
                    remaining = budget - used
                    if remaining < 24:
                        break
                    item = _pack_item("card", int(lc["id"]), _clip_to_tokens(text, remaining), card_id=int(lc["id"]))
                if not add_item(item):
                    break

    citations = [
        {
            "citation": it["citation"],
            "chunk_id": it["chunk_id"],
            "kind": it["kind"],
            "ref_id": it["ref_id"],
            "card_id": it["card_id"],
            "sha256": it["sha256"],
            "token_count": it["token_count"],
        }
        for it in items
    ]
    text_parts = [f"{it['citation']} ({it['kind']} #{it['ref_id']})\n{it['text']}" for it in items]
    return {
        "card_id": int(card["id"]),
        "board_id": int(card["board_id"]),
        "query": q,
        "budget_tokens": budget,
        "used_tokens": used,
        "remaining_tokens": budget - used,
        "items": items,
        "citations": citations,
        "text": "\n\n".join(text_parts),
        "retrieval": {"mode": "hybrid" if q else "structured", "backend": resolved_backend},
    }


# ---------------------------------------------------------------------------
# evaluation


def evaluate_retrieval(
    conn: sqlite3.Connection,
    cases: list[dict[str, Any]] | None = None,
    *,
    k: int = 5,
    backend: str | None = None,
) -> dict[str, Any]:
    """Evaluate retrieval modes (hybrid/fts/vector) on seeded or auto-generated cases.

    Auto-generated cases use each card's title as the query and expect the card
    chunk for that card id to appear in the top-k.
    """
    if cases is None:
        cases = []
        for row in conn.execute("SELECT id, title FROM cards ORDER BY id").fetchall():
            cases.append({"q": row["title"], "expect_kind": "card", "expect_ref_id": int(row["id"])})
    results: dict[str, Any] = {}
    per_case: list[dict[str, Any]] = []
    for mode in ("hybrid", "fts", "vector"):
        hits = 0
        rr_sum = 0.0
        for case in cases:
            q = str(case.get("q") or "").strip()
            expect_kind = case.get("expect_kind", "card")
            expect_ref = int(case.get("expect_ref_id", 0))
            if not q:
                per_case.append({"q": q, "mode": mode, "rank": None, "hit": False})
                continue
            try:
                found = hybrid_search(conn, q, limit=k, mode=mode, backend=backend)
            except Exception:
                found = []
            rank = None
            for i, h in enumerate(found):
                if h["kind"] == expect_kind and int(h["ref_id"]) == expect_ref:
                    rank = i + 1
                    break
            hit = rank is not None
            if hit:
                hits += 1
                rr_sum += 1.0 / rank
            per_case.append(
                {
                    "q": q,
                    "mode": mode,
                    "expect_kind": expect_kind,
                    "expect_ref_id": expect_ref,
                    "rank": rank,
                    "hit": hit,
                    "top": [{"kind": h["kind"], "ref_id": h["ref_id"], "score": round(h["score"], 6)} for h in found],
                }
            )
        n = len(cases)
        results[mode] = {
            "cases": n,
            "hits": hits,
            "hit_rate": (hits / n) if n else None,
            "mrr": (rr_sum / n) if n else None,
            "k": k,
        }
    return {"k": k, "cases": cases, "results": results, "per_case": per_case}
