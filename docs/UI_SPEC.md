# UI spec (responsive)

Vanilla JS SPA served by the board server (`/`, `/static/app.js`, `/static/styles.css`). Mobile-first, dark/light via `prefers-color-scheme`, no build step.

## Shell

- Top bar: project switcher (`select` with a "+ New project…" option and a `+` button for humans; creates additional projects and switches between them), nav (Board, Ideas, Integrate, Graph, Search, Status, Admin), identity (`whoami`) + Sign in/out (token stored in `localStorage` only; `auth_mode=none` uses default actor).
- Board tabs row: one tab per flat board in the selected project.
- Mobile (≤ 820px): nav wraps into its own scrollable row; board columns become horizontally snap-scrolling cards (86vw); drawer is full-screen; touch targets ≥ 30–36px.

## Views

1. **Board** — columns from board config (Backlog, Pending, In Progress, Pending Review, Needs Improvement, Done, Blocked, Cancelled) with colour dots, counts and WIP limits; toolbar shows project plan status, paused badge, "Plan project" and "Pause project"/"Resume project" buttons (human/planner); card kinds task/bug/epic/plan. Card tiles: `#id title`, kind badge, in-review badge (review lease + reviewer), claimed badge (owner), blocked-by-dependency badge, labels, priority, epic progress bar, verified badge. Toolbar: Refresh, New card. Empty states guide project/board creation.
2. **Ideas** — seed inbox: sections New project ideas (seeds for new projects), Project ideas (current project), Task ideas (current project), Promoted/dismissed; New idea form with scope (task / project / new project); idea modal with description, threaded comments, Dismiss and Promote actions (human/planner): Promote → new project form (creates project + board + plan card) or Promote → task form (creates linked Pending task with acceptance criteria + verification instructions).
3. **Integrate** (Ready-to-integrate queue) — reads `/api/integrations` (filtered to current project when selected), `/api/cards/{id}` for lineage and `/api/projects/{id}` for protected paths: stat cards (Pending approval, Problems, Integrated, Rejected), filter buttons (All / Pending / Problems / Integrated / Rejected), and integration cards showing card link/title, status pill (pending approval, integrated, conflict, protected-path violation, failed, rejected), policy (human_approval/auto), **lineage chips** for idea-split derived tasks and planner auto-intake cards (idea origin + relation, `idea split` badge, `planner intake` badge, plan-card link, parent epic, rationale), branch → target branch, commit/diff sha, error callout, and changed files as chips. Changed files matching `.github/workflows/`, `.forgejo/workflows/` or project `protected_paths` get protected-path styling (🔒 chip + callout) and `protected_path_violation` cards get a danger border. Humans/planners get **Integrate** (pending) / **Retry integration** (problems) and **Reject integration** actions inline; actions refresh the queue and toast the result. Empty state explains that verified cards with workspace snapshots appear here.
4. **Graph** — explore neighborhood by `type:id` (default first card); SVG nodes by type (card/attempt/artifact/actor/verification/…) and labelled edges; click card node opens card, other nodes re-root.
5. **Search** — FTS query over cards/comments/attempts/artifacts with snippets; human-only Reindex.
6. **Status & observability** — real metrics from `/api/stats`, `/api/proxy/status`, `/api/proxy/usage`, `/api/attention`, `/api/workers`: ready queue, active work claims, active review leases, verified/needs-improvement counts, attempts total, token/cost totals, cards-by-status bars, **Needs attention** panel (blocked/quarantined, Needs Improvement, stalled reviews, pending plans, paused projects; each item has an "Acknowledge" button for humans/planners -> `POST /api/attention/ack`, and acknowledged items are dimmed with an "acknowledged by <actor>" pill; header count shows unacknowledged items), **Workers** panel (handle, role, status, model, last poll, error), proxy panel (active human/swarm, queued, swarm paused/idle window, concurrency, upstream, paused attempts, TTFT, persisted usage totals by class), recent activity feed with links.
7. **Admin** — projects (repo/branch/test/protected paths, plan status, autonomy policy pills, Plan project + Edit policy buttons), actors (kind, role badge, Rotate token for humans), New project/board/actor (role select includes planner), Load sample data.

## Card drawer

Header: `#id title`, status/kind/lease badges, close. Action bar contextual to actor + state: Approve, Promote, Claim, Claim review, Resume improvement, Finish succeeded/failed, Verify → Done, Needs improvement, Release, Edit, Block, Cancel, Unblock, Override status (human, reason required).

Tabs:
- **Overview** - description, acceptance criteria, verification instructions, result summary, **Provenance** summary (card origin lineage chips — own idea promoted_from/derived_from, idea-split/planner-intake badges, plan cards, rationale — plus project origin idea, planned_by plan card, attempts with actor/model/tokens, workspace diff artifacts, verification results, cost, integration status/branch/commit with protected-path file chips), details; Done cards with pending integration show "Integrate" / "Reject integration" actions for humans/planners. (board/project, parent, creator, builder + session, owner + lease, reviewer + lease, priority, dependencies, links), add link/dependency form, children list (epic), verification history (append-only records with evidence). A button opens the full Provenance timeline tab.
- **Provenance** - read-only end-to-end timeline (stages with `data-stage` = origin, planning, work, review, integration, cost): Origin (card-level idea origin from `promoted_from`/`derived_from` edges with relation text, `idea split` badge + rationale for split-derived tasks, `planner intake` badge for planner auto-intake plan cards, project origin idea, creator/time), Planning (planned_by plan-card links, `plan_for` project, idea/plan request event actor + time, planner auto-intake explanation), Work (each work/improvement attempt with actor, model, session, tokens/cost/steps, resumed-from, summary/error, transcript viewer and workspace diff/tar artifact downloads), Review (append-only verifications with reviewer/result/evidence + review attempts), Integration (all integration records with status/policy/branch→target/commit/diff sha, changed-file chips with protected-path highlighting and violation callouts, error, timestamps), and Cost (total tokens/cost + per-attempt breakdown). No synthetic data: stages render only real API fields.
- **Discussion** — threaded comments with reply.
- **Attempts** — separate work/improvement/review attempts with kind/status/actor/model/session/tokens/cost/steps/resumed-from/summary/error; View transcript (modal viewer) + Download JSONL.
- **Artifacts** — kind, filename, size, sha256, open/download.
- **Graph** — card neighborhood SVG.
- **Timeline** — events with actor and payload.

## Parallel planning visibility

Plans are parallel by default: independent leaf tasks share the same priority and are claimable concurrently by multiple builder identities, with disjoint file/module ownership stated in task descriptions/acceptance criteria. Only genuine sequential prerequisites get `needs` edges; a task waiting on an unmet dependency stays `Pending` with the `waiting on #N` badge (distinct from Blocked/quarantine) and becomes claimable automatically when prerequisites reach Done. The plan reviewer flags needlessly linear chains, unnecessary dependency edges, and overlapping ownership, so a needlessly serialized plan returns to the planner with concrete findings instead of serializing the swarm.

## Observability honesty

No fake data: stats/proxy/status/transcript viewer read live server state; transcripts are validated canonical JSONL; attempts without transcripts show "no transcript uploaded"; sample data is explicitly labelled `[SAMPLE]` and creates no fake attempts.

## Ideas & provenance additions (Slice A completion)

- Idea modal (human/planner, Open project-scoped ideas): "Split into tasks" opens a multi-row form (title, acceptance criteria, verification instructions per task + rationale) posting to `/api/ideas/{id}/split`; "Plan with planner" posts `/api/ideas/{id}/plan` and opens the created plan card. The modal lists **Derived tasks** (all tasks linked to the idea) and **Plan cards** (plans derived from the idea) with status pills and click-through to the card.
- Card drawer provenance: idea -> plan card / idea -> task links are exposed in card detail `edges` (`derived_from`/`promoted_from`/`planned_by`); deeper provenance timeline / Ready-to-integrate UI is owned by the UI slice.
- Plan cards for ideas are titled "Plan idea: <title>" and show the source idea + planner transcript/rationale through the standard attempts/provenance UI.

### Idea lineage in Provenance / Integrate UI (Slice A2, on top of the provenance lineage polish)

- Builds on the `lineageOf`/`lineageChips` helpers and provenance/Integrate lineage UI (card-level idea origin, idea split / planner intake badges, plan links, rationale): the card detail `lineage` field (`idea`, `siblings`, `plan_cards`, `split`) feeds additive sibling rendering.
- **Provenance timeline (card drawer)**: the Origin stage additionally shows `Derived from idea #X - sibling cards (N)` with status pills and click-through links to each sibling derived card (e.g. the other tasks produced by an idea split); cards without siblings render unchanged.
- **Ready-to-integrate queue**: each integration card's lineage row adds a `+N sibling derived` pill (tooltip lists sibling titles) next to the idea lineage chips; integrations also carry `card_title`, `source_idea` and `origin_idea` from the API.
- **Playwright coverage**: `tests/test_ui_idea_provenance.py` (desktop + mobile) covers the Integrate lineage chips + sibling pill, the Provenance sibling derived-task list, and the Ideas modal derived-tasks list / Split-Plan actions.


Token accounting: UI shows **billed tokens** = prompt tokens (full context re-sent every step, parallel prefill) + completion tokens (generated), summed over all model calls, with the prompt/generated split on the Status page, card drawer Attempts/Cost, attempt metadata, and transcript viewer. Per-attempt generation is capped by `max_completion_tokens` (generated tokens only); there is no per-attempt billed/prompt-token budget. Project-level token_budget (optional, default 0 = unlimited) sums prompt+completion over attempts.

### Project result access (app preview links)

- **Board toolbar**: when the selected project has `preview_available` (its repo working tree contains `index.html`), the toolbar shows a prominent **Open app** link (`a[data-preview-link]`, `href=preview_url`, `target=_blank`, `rel=noopener`) next to Refresh / Plan / Pause; when the project has no preview nothing is rendered.
- **Board header**: a preview bar under the toolbar shows an "App preview" pill, the full absolute preview URL (`a[data-preview-url]`, opens in a new tab) and a **Copy link** button (`data-action="copy-preview-url"`, toast confirms the URL). The no-boards project state also shows the Open app link when available.
- **Admin -> Projects**: each previewable project row has an **Open app** link (`a[data-preview-link]`, same href/target/rel).
- **Mobile**: the link/bar wrap and never overflow horizontally; the preview app itself renders on mobile viewports.
- **Playwright coverage**: `tests/test_ui_preview.py` (desktop + mobile) verifies link visibility/href/target/rel, the copy-link toast, absence of links for non-previewable projects, `/preview/<id>/` + asset responses, clicking the link opens the app in a new tab, and no page errors/horizontal overflow.


Column ordering: epics first within each column; **Done/Cancelled/Promoted** sorted newest-finished first (`updated_at` desc, id desc) so the Done column reflects completion order; **Backlog/Pending/In Progress/Pending Review/Needs Improvement/Blocked** sorted by priority desc, then sort_key/id asc.


Markdown rendering: agent-authored prose is rendered with a safe, dependency-free Markdown renderer (`md()` in app.js: HTML is escaped first; supports headings, bold/italic/strikethrough, inline code, fenced code blocks, lists, blockquotes, hr, http(s)/mailto links only). Applied to card/idea descriptions, acceptance criteria, verification instructions, result summaries, attempt summaries, verification evidence, threaded comments (card + idea), and transcript message content.


Refresh persistence: the UI keeps its location in the URL hash (`#/<view>[/card/<id>/<tab>]`) and uses `history.replaceState`, so refreshing restores the current view (Board/Ideas/Integrate/Graph/Search/Status/Admin), any open card drawer and its selected tab (Overview/Provenance/Discussion/Attempts/Artifacts/Graph/Timeline), and the view underneath the drawer. Project/board selection persists in `localStorage` (`sb_project`, `sb_board`), as do Integrate filter (`sb_integration_filter`), Search query (`sb_search_query`) and Graph root (`sb_graph_root`).


Interaction graph view: shows the whole project as a layered dependency DAG (`GET /api/graph/project?project_id=`), columns by `needs` depth left→right, edges colored by kind (solid needs/blocks, dashed planned_by/derived_from, dotted parent), cards show status/priority and open the card drawer on click — replacing the radial card-neighborhood circle.

Transcript viewer: model thinking traces (`reasoning_content` / `reasoning` from the provider) are recorded as canonical `reasoning` transcript entries (redacted, never re-sent in model context) and rendered as an expandable "Thinking trace" block alongside assistant messages.
