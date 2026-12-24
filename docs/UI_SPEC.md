# UI spec (responsive)

Vanilla JS SPA served by the board server (`/`, `/static/app.js`, `/static/styles.css`). Mobile-first, dark/light via `prefers-color-scheme`, no build step.

## Shell

- Top bar: project switcher (`select`), nav (Board, Ideas, Graph, Search, Status, Admin), identity (`whoami`) + Sign in/out (token stored in `localStorage` only; `auth_mode=none` uses default actor).
- Board tabs row: one tab per flat board in the selected project.
- Mobile (≤ 820px): nav wraps into its own scrollable row; board columns become horizontally snap-scrolling cards (86vw); drawer is full-screen; touch targets ≥ 30–36px.

## Views

1. **Board** — columns from board config (Backlog, Pending, In Progress, Pending Review, Needs Improvement, Done, Blocked, Cancelled) with colour dots, counts and WIP limits. Card tiles: `#id title`, kind badge, in-review badge (review lease + reviewer), claimed badge (owner), blocked-by-dependency badge, labels, priority, epic progress bar, verified badge. Toolbar: Refresh, New card. Empty states guide project/board creation.
2. **Ideas** — `idea`/`question` cards grouped Open vs Promoted; new idea; card opens drawer with Promote action.
3. **Graph** — explore neighborhood by `type:id` (default first card); SVG nodes by type (card/attempt/artifact/actor/verification/…) and labelled edges; click card node opens card, other nodes re-root.
4. **Search** — FTS query over cards/comments/attempts/artifacts with snippets; human-only Reindex.
5. **Status & observability** — real metrics from `/api/stats` and `/api/proxy/status`: ready queue, active work claims, active review leases, verified/needs-improvement counts, attempts total, token/cost totals, cards-by-status bars, proxy panel (active human/swarm, queued, swarm paused/idle window, concurrency, upstream, paused attempts, TTFT), recent activity feed with links.
6. **Admin** — projects (repo/branch/test/protected paths), actors with Rotate token (human only), New project/board/actor, Load sample data.

## Card drawer

Header: `#id title`, status/kind/lease badges, close. Action bar contextual to actor + state: Approve, Promote, Claim, Claim review, Resume improvement, Finish succeeded/failed, Verify → Done, Needs improvement, Release, Edit, Block, Cancel, Unblock, Override status (human, reason required).

Tabs:
- **Overview** — description, acceptance criteria, verification instructions, result summary, details (board/project, parent, creator, builder + session, owner + lease, reviewer + lease, priority, dependencies, links), add link/dependency form, children list (epic), verification history (append-only records with evidence).
- **Discussion** — threaded comments with reply.
- **Attempts** — separate work/improvement/review attempts with kind/status/actor/model/session/tokens/cost/steps/resumed-from/summary/error; View transcript (modal viewer) + Download JSONL.
- **Artifacts** — kind, filename, size, sha256, open/download.
- **Graph** — card neighborhood SVG.
- **Timeline** — events with actor and payload.

## Observability honesty

No fake data: stats/proxy/status/transcript viewer read live server state; transcripts are validated canonical JSONL; attempts without transcripts show "no transcript uploaded"; sample data is explicitly labelled `[SAMPLE]` and creates no fake attempts.
