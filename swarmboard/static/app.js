/* swarmboard v7 responsive UI (vanilla JS, no build step) */
(function () {
  "use strict";

  const state = {
    meta: null,
    token: localStorage.getItem("sb_token") || "",
    whoami: null,
    projects: [],
    projectId: Number(localStorage.getItem("sb_project")) || null,
    boards: [],
    boardId: Number(localStorage.getItem("sb_board")) || null,
    cards: [],
    view: "board",
    cardId: null,
    cardDetail: null,
    drawerTab: "overview",
    transcript: null,
    transcriptAttemptId: null,
    graphRoot: null,
    graphData: null,
    searchQuery: "",
    proxyStatus: null,
    events: [],
    integrations: [],
    integrationFilter: localStorage.getItem("sb_integration_filter") || "pending",
    searchQuery: localStorage.getItem("sb_search_query") || "",
    graphRoot: (() => { try { return JSON.parse(localStorage.getItem("sb_graph_root") || "null"); } catch (_) { return null; } })(),
  };

  const STATUSES = ["Backlog", "Pending", "In Progress", "Pending Review", "Needs Improvement", "Done", "Promoted", "Blocked", "Cancelled"];
  const COLUMN_ORDER = ["Backlog", "Pending", "In Progress", "Pending Review", "Needs Improvement", "Done", "Blocked", "Cancelled"];

  // ------------------------------------------------------------------ utils
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  // Safe, dependency-free Markdown renderer for agent-authored prose (comments, summaries, evidence,
  // descriptions, transcripts). Escapes all HTML first; only http(s)/mailto links are linkified.
  function md(src) {
    let text = String(src == null ? "" : src).replace(/\r\n?/g, "\n");
    if (!text.trim()) return "";
    const blocks = [];
    let s = text.replace(/```([^\n`]*)\n([\s\S]*?)```/g, (m, _lang, code) => {
      blocks.push(`<pre><code>${esc(code.replace(/\n$/, ""))}</code></pre>`);
      return `\u0000CODE${blocks.length - 1}\u0000`;
    });
    s = esc(s);
    const inlines = [];
    s = s.replace(/`([^`\n]+)`/g, (m, code) => {
      inlines.push(`<code>${code}</code>`);
      return `\u0000INL${inlines.length - 1}\u0000`;
    });
    s = s.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (m, label, url) => {
      if (!/^(https?:\/\/|mailto:)/i.test(url)) return label;
      return `<a href="${url}" target="_blank" rel="noopener">${label}</a>`;
    });
    s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/__([^_\n]+)__/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    s = s.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
    const out = [];
    let para = [];
    let list = null;
    let quote = [];
    const flushPara = () => { if (para.length) { out.push(`<p>${para.join("<br>")}</p>`); para = []; } };
    const closeList = () => { if (list) { out.push(`</${list}>`); list = null; } };
    const flushQuote = () => { if (quote.length) { out.push(`<blockquote>${quote.join("<br>")}</blockquote>`); quote = []; } };
    for (const rawLine of s.split("\n")) {
      const codeM = /^\u0000CODE(\d+)\u0000$/.exec(rawLine.trim());
      if (codeM) { flushPara(); closeList(); flushQuote(); out.push(blocks[Number(codeM[1])] || ""); continue; }
      if (!rawLine.trim()) { flushPara(); closeList(); flushQuote(); continue; }
      const h = /^(#{1,6})\s+(.*)$/.exec(rawLine);
      if (h) { flushPara(); closeList(); flushQuote(); const n = h[1].length; out.push(`<h${n}>${h[2]}</h${n}>`); continue; }
      if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(rawLine)) { flushPara(); closeList(); flushQuote(); out.push("<hr>"); continue; }
      const q = /^\s*>\s?(.*)$/.exec(rawLine);
      if (q) { flushPara(); closeList(); quote.push(q[1]); continue; }
      const ul = /^\s*[-*+]\s+(.*)$/.exec(rawLine);
      const ol = /^\s*\d+[.)]\s+(.*)$/.exec(rawLine);
      if (ul || ol) {
        flushPara(); flushQuote();
        const type = ul ? "ul" : "ol";
        if (list !== type) { closeList(); out.push(`<${type}>`); list = type; }
        out.push(`<li>${ul ? ul[1] : ol[1]}</li>`);
        continue;
      }
      closeList(); flushQuote();
      para.push(rawLine);
    }
    flushPara(); closeList(); flushQuote();
    let html = out.join("");
    html = html.replace(/\u0000INL(\d+)\u0000/g, (m, i) => inlines[Number(i)] || "");
    html = html.replace(/\u0000CODE(\d+)\u0000/g, (m, i) => blocks[Number(i)] || "");
    return html;
  }
  function $(sel, root) { return (root || document).querySelector(sel); }
  function $all(sel, root) { return Array.from((root || document).querySelectorAll(sel)); }
  function timeAgo(ts) {
    if (!ts) return "";
    const d = typeof ts === "number" ? ts * 1000 : Date.parse(ts);
    if (!d) return "";
    const diff = Math.max(0, Date.now() - d) / 1000;
    if (diff < 60) return Math.floor(diff) + "s ago";
    if (diff < 3600) return Math.floor(diff / 60) + "m ago";
    if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
    return new Date(d).toLocaleDateString();
  }
  function fmtTime(ts) { return ts ? new Date(ts * 1000).toLocaleString() : ""; }
  function fmtBytes(n) {
    n = Number(n || 0);
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KiB";
    return (n / 1048576).toFixed(1) + " MiB";
  }
  function fmtNum(n) { return Number(n || 0).toLocaleString(); }
  function statusClass(s) { return "status-" + String(s || "").replace(/\s+/g, ""); }
  function toast(msg, kind) {
    const el = document.createElement("div");
    el.className = "toast " + (kind || "");
    el.textContent = msg;
    $("#toast-root").appendChild(el);
    setTimeout(() => el.remove(), 3200);
  }
  function isHuman() { return state.whoami && state.whoami.kind === "human"; }
  function isAgent() { return state.whoami && state.whoami.kind !== "human"; }

  // ------------------------------------------------------------------ api
  async function api(method, path, body, opts) {
    opts = opts || {};
    const headers = {};
    if (state.token) headers["Authorization"] = "Bearer " + state.token;
    if (state.meta && state.meta.auth_mode === "none" && state.whoami) headers["X-Swarmboard-Actor"] = state.whoami.handle;
    let payload = null;
    if (body !== undefined && body !== null) {
      if (opts.raw) {
        payload = body;
        headers["Content-Type"] = opts.contentType || "application/octet-stream";
        if (opts.filename) headers["X-Filename"] = opts.filename;
        if (opts.kind) headers["X-Artifact-Kind"] = opts.kind;
      } else {
        payload = JSON.stringify(body);
        headers["Content-Type"] = "application/json";
      }
    }
    const res = await fetch(path, { method, headers, body: payload });
    let data = null;
    const ct = res.headers.get("Content-Type") || "";
    if (ct.includes("json")) { try { data = await res.json(); } catch (_) { data = null; } }
    if (!res.ok) {
      const msg = data && data.error ? data.error.message : `HTTP ${res.status}`;
      const err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  // ------------------------------------------------------------------ boot
  async function boot() {
    try {
      state.meta = await api("GET", "/api/meta");
    } catch (e) {
      $("#main").innerHTML = `<div class="empty">Cannot reach swarmboard API: ${esc(e.message)}</div>`;
      return;
    }
    await refreshIdentity();
    await loadProjects();
    window.addEventListener("hashchange", route);
    await route();
  }

  async function refreshIdentity() {
    try {
      state.whoami = await api("GET", "/api/whoami");
    } catch (e) {
      state.whoami = null;
      if (state.meta && state.meta.auth_mode === "none") {
        // try default actor header
        try {
          const res = await fetch("/api/whoami", { headers: { "X-Swarmboard-Actor": "operator" } });
          if (res.ok) { state.whoami = await res.json(); }
        } catch (_) {}
      }
    }
    renderIdentity();
  }

  function renderIdentity() {
    const el = $("#whoami");
    const btn = $("#login-btn");
    if (state.whoami) {
      el.textContent = `${state.whoami.handle} (${state.whoami.kind})`;
      btn.textContent = "Sign out";
      btn.classList.toggle("hidden", state.meta && state.meta.auth_mode === "none");
    } else {
      el.textContent = "not signed in";
      btn.textContent = "Sign in";
      btn.classList.remove("hidden");
    }
  }

  async function loadProjects() {
    try {
      const data = await api("GET", "/api/projects");
      state.projects = data.projects || [];
    } catch (e) { state.projects = []; }
    if (state.projects.length) {
      if (!state.projectId || !state.projects.some((p) => p.id === state.projectId)) {
        state.projectId = state.projects[0].id;
      }
      localStorage.setItem("sb_project", String(state.projectId));
    } else {
      state.projectId = null;
    }
    renderProjectSwitcher();
    await loadBoards();
  }

  function renderProjectSwitcher() {
    const el = $("#project-switcher");
    if (!state.projects.length) {
      el.innerHTML = `<span class="faint" style="font-size:12px">no projects</span>`;
      return;
    }
    const canCreate = isHuman();
    el.innerHTML = `<select id="project-select" aria-label="Project">${state.projects
      .map((p) => `<option value="${p.id}" ${p.id === state.projectId ? "selected" : ""}>${esc(p.name)}</option>`)
      .join("")}${canCreate ? `<option value="__new__">+ New project…</option>` : ""}</select>${canCreate ? `<button id="new-project-btn" class="btn btn-sm btn-ghost" title="New project" aria-label="New project">+</button>` : ""}`;
    $("#project-select").addEventListener("change", async (ev) => {
      if (ev.target.value === "__new__") {
        ev.target.value = String(state.projectId);
        openProjectForm();
        return;
      }
      state.projectId = Number(ev.target.value);
      localStorage.setItem("sb_project", String(state.projectId));
      state.boardId = null;
      await loadBoards();
      navigate("board");
    });
    const newBtn = $("#new-project-btn");
    if (newBtn) newBtn.addEventListener("click", () => openProjectForm());
  }

  async function loadBoards() {
    if (!state.projectId) { state.boards = []; state.boardId = null; renderBoardTabs(); return; }
    try {
      const data = await api("GET", `/api/boards?project_id=${state.projectId}`);
      state.boards = data.boards || [];
    } catch (e) { state.boards = []; }
    if (state.boards.length) {
      if (!state.boardId || !state.boards.some((b) => b.id === state.boardId)) state.boardId = state.boards[0].id;
      localStorage.setItem("sb_board", String(state.boardId));
    } else {
      state.boardId = null;
    }
    renderBoardTabs();
  }

  function renderBoardTabs() {
    const el = $("#board-tabs");
    if (!state.boards.length) { el.innerHTML = ""; el.classList.add("hidden"); return; }
    el.classList.remove("hidden");
    el.innerHTML = state.boards
      .map((b) => `<button class="board-tab ${b.id === state.boardId ? "active" : ""}" data-board-id="${b.id}">${esc(b.name)}</button>`)
      .join("");
    $all(".board-tab", el).forEach((btn) =>
      btn.addEventListener("click", async () => {
        state.boardId = Number(btn.dataset.boardId);
        localStorage.setItem("sb_board", String(state.boardId));
        renderBoardTabs();
        if (state.view === "board") await renderBoard();
        else navigate("board");
      })
    );
  }

  // ------------------------------------------------------------------ router
  const VIEWS = ["board", "ideas", "integrate", "graph", "search", "status", "admin"];

  // Persist the current UI location in the URL hash: #/<view>[/card/<id>/<tab>].
  // Refresh restores view + open card + drawer tab (project/board come from localStorage).
  function syncHash() {
    let h = "#/" + (state.view || "board");
    if (state.cardId) h += "/card/" + state.cardId + "/" + (state.drawerTab || "overview");
    if (location.hash !== h) {
      try { history.replaceState(null, "", h); } catch (_) { location.hash = h; }
    }
  }

  function parseHash() {
    const raw = location.hash.replace(/^#\/?/, "");
    const parts = raw.split("/").filter(Boolean).map((p) => { try { return decodeURIComponent(p); } catch (_) { return p; } });
    let view = parts[0] || "board";
    if (!VIEWS.includes(view)) view = "board";
    let cardId = null, tab = null;
    const ci = parts.indexOf("card");
    if (ci >= 0 && parts[ci + 1]) {
      const n = Number(parts[ci + 1]);
      if (Number.isFinite(n) && n > 0) { cardId = n; tab = parts[ci + 2] || null; }
    }
    return { view, cardId, tab };
  }

  function navigate(view) {
    if (!VIEWS.includes(view)) view = "board";
    const target = "#/" + view;
    if (location.hash === target) { route(); return; }
    location.hash = target;
  }

  async function route() {
    const { view, cardId, tab } = parseHash();
    state.view = view;
    $all("#main-nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
    if (view === "board") await renderBoard();
    else if (view === "ideas") await renderIdeas();
    else if (view === "integrate") await renderIntegrate();
    else if (view === "graph") await renderGraph();
    else if (view === "search") await renderSearch();
    else if (view === "status") await renderStatus();
    else if (view === "admin") await renderAdmin();
    if (cardId) {
      if (tab) state.drawerTab = tab;
      else if (state.cardId !== cardId) state.drawerTab = "overview";
      await openCard(cardId, { keepTab: true });
    } else if (state.cardId) {
      closeCard(true);
    }
    syncHash();
  }

  // ------------------------------------------------------------------ board view
  async function renderBoard() {
    const main = $("#main");
    if (!state.projectId) {
      main.innerHTML = `<div class="empty"><p>No projects yet.</p>${isHuman() || !state.whoami ? `<button class="btn" data-action="new-project">Create a project</button>` : `<p class="muted">A maintainer must create a project first.</p>`}</div>`;
      bindActions(main);
      return;
    }
    if (!state.boardId) {
      let pdNoBoard = null;
      try { pdNoBoard = await api("GET", `/api/projects/${state.projectId}`).catch(() => null); } catch (_) { pdNoBoard = null; }
      const pvNoBoard = pdNoBoard && pdNoBoard.preview_available && pdNoBoard.preview_url ? String(pdNoBoard.preview_url) : "";
      main.innerHTML = `<div class="empty"><p>This project has no boards yet.</p>${pvNoBoard ? `<p><a class="btn btn-sm btn-ok preview-link" data-preview-link href="${esc(pvNoBoard)}" target="_blank" rel="noopener">Open app &#8599;</a></p>` : ""}${isHuman() ? `<button class="btn" data-action="new-board">Create a board</button>` : ""}</div>`;
      bindActions(main);
      return;
    }
    let board, cardsData, projectDetail = null;
    try {
      [board, cardsData, projectDetail] = await Promise.all([
        api("GET", `/api/boards/${state.boardId}`),
        api("GET", `/api/boards/${state.boardId}/cards?limit=1000`),
        api("GET", `/api/projects/${state.projectId}`).catch(() => null),
      ]);
    } catch (e) {
      main.innerHTML = `<div class="empty">Failed to load board: ${esc(e.message)}</div>`;
      return;
    }
    state.projectDetail = projectDetail;
    const previewUrl = projectDetail && projectDetail.preview_available && projectDetail.preview_url ? String(projectDetail.preview_url) : "";
    const previewAbs = previewUrl ? (previewUrl.startsWith("http") ? previewUrl : (window.location.origin + (previewUrl.startsWith("/") ? previewUrl : "/" + previewUrl))) : "";
    state.cards = cardsData.cards || [];
    const columns = (board.columns || COLUMN_ORDER).filter((c) => c !== "Promoted");
    const leafCards = state.cards.filter((c) => c.kind !== "idea" && c.kind !== "question");
    const byStatus = {};
    columns.forEach((c) => (byStatus[c] = []));
    leafCards.forEach((c) => { if (!byStatus[c.status]) byStatus[c.status] = []; byStatus[c.status].push(c); });
    // Column ordering: epics first; Done/Cancelled/Promoted newest-completed first (updated_at desc);
    // active/queued columns by priority desc, sort_key asc, id asc.
    const finishedStatuses = new Set(["Done", "Cancelled", "Promoted"]);
    function cardOrder(status) {
      return (a, b) => {
        const epic = (a.kind === "epic" ? 0 : 1) - (b.kind === "epic" ? 0 : 1);
        if (epic) return epic;
        if (finishedStatuses.has(status)) {
          return (Number(b.updated_at || 0) - Number(a.updated_at || 0)) || (Number(b.id || 0) - Number(a.id || 0));
        }
        return (Number(b.priority || 0) - Number(a.priority || 0)) || (Number(a.sort_key || 0) - Number(b.sort_key || 0)) || (Number(a.id || 0) - Number(b.id || 0));
      };
    }
    Object.entries(byStatus).forEach(([status, arr]) => arr.sort(cardOrder(status)));

    const wip = board.wip_limits || {};
    main.innerHTML = `
      <div class="board-toolbar">
        <h2>${esc(board.name)}</h2>
        <span class="muted" style="font-size:12.5px">${esc(board.project ? board.project.name : "")}</span>
        <span class="spacer"></span>
        ${projectDetail && projectDetail.plan_status && projectDetail.plan_status !== "unplanned" ? `<span class="pill kind-plan">plan: ${esc(projectDetail.plan_status)}</span>` : ""}
        ${projectDetail && projectDetail.paused ? `<span class="pill status-Blocked">paused</span>` : ""}
        ${previewUrl ? `<a class="btn btn-sm btn-ok preview-link" data-preview-link href="${esc(previewUrl)}" target="_blank" rel="noopener">Open app &#8599;</a>` : ""}
        <button class="btn btn-sm btn-ghost" data-action="refresh-board">Refresh</button>
        ${(isHuman() || (state.whoami && state.whoami.role === "planner")) ? `<button class="btn btn-sm btn-ghost" data-action="plan-project">Plan project</button>` : ""}
        ${(isHuman() || (state.whoami && state.whoami.role === "planner")) ? `<button class="btn btn-sm btn-ghost" data-action="${projectDetail && projectDetail.paused ? "resume-project" : "pause-project"}">${projectDetail && projectDetail.paused ? "Resume project" : "Pause project"}</button>` : ""}
        <button class="btn btn-sm" data-action="new-card">New card</button>
      </div>
      ${previewUrl ? `<div class="preview-bar" data-preview-bar><span class="pill preview-pill">App preview</span><a class="preview-url mono" data-preview-url href="${esc(previewUrl)}" target="_blank" rel="noopener">${esc(previewAbs)}</a><button class="btn btn-xs btn-ghost" data-action="copy-preview-url" data-url="${esc(previewAbs)}">Copy link</button></div>` : ""}
      <div class="board-columns">
        ${columns.map((col) => {
          const cards = byStatus[col] || [];
          const lim = wip[col];
          return `<section class="column" data-status="${esc(col)}">
            <div class="column-head">
              <span class="dot" style="background:${statusColor(col)}"></span>
              <span>${esc(col)}</span>
              <span class="count">${cards.length}${lim ? ` / ${lim}` : ""}</span>
              ${lim ? `<span class="wip">WIP</span>` : ""}
            </div>
            <div class="column-cards">
              ${cards.length ? cards.map(cardTile).join("") : `<div class="column-empty">No cards</div>`}
            </div>
          </section>`;
        }).join("")}
      </div>`;
    bindActions(main);
  }

  function statusColor(s) {
    return ({ "Backlog": "#6d7a8d", "Pending": "#4bb8e8", "In Progress": "#f0b03f", "Pending Review": "#8b7bff", "Needs Improvement": "#ff9f6e", "Done": "#35c48a", "Blocked": "#f0645f", "Cancelled": "#4b5563", "Promoted": "#8b7bff" })[s] || "#6d7a8d";
  }

  function cardTile(c) {
    const badges = [];
    if (c.kind !== "task") badges.push(`<span class="pill kind-${esc(c.kind)}">${esc(c.kind)}</span>`);
    if (c.review_lease_active) badges.push(`<span class="pill inreview">in review · ${esc(c.review_owner ? c.review_owner.handle : "")}</span>`);
    else if (c.lease_active && c.owner) badges.push(`<span class="pill claimed">claimed · ${esc(c.owner.handle)}</span>`);
    if (c.is_blocked) { const waiting = (c.blockers || []).filter((b) => !b.done).map((b) => "#" + b.id).join(", "); badges.push(`<span class="pill status-Pending" title="Dependency not Done yet">waiting on ${esc(waiting || "dependency")}</span>`); }
    (c.labels || []).slice(0, 3).forEach((l) => badges.push(`<span class="pill label">${esc(l)}</span>`));
    const sub = [];
    if (c.kind === "epic") {
      const pct = c.child_count ? Math.round((c.children_done / c.child_count) * 100) : 0;
      sub.push(`<span>${c.children_done}/${c.child_count} children</span><span class="progress"><i style="width:${pct}%"></i></span>`);
    }
    if (c.priority) sub.push(`<span>P${c.priority}</span>`);
    if (c.verification && c.verification.result === "verified") sub.push(`<span class="pill status-Done">✓ verified</span>`);
    else if (c.verification && c.verification.result === "override") sub.push(`<span class="pill status-Promoted">✓ human override</span>`);
    return `<article class="card-tile ${c.kind === "epic" ? "epic" : ""}" data-action="open-card" data-id="${c.id}" tabindex="0" role="button">
      <div class="tile-title">#${c.id} ${esc(c.title)}</div>
      <div class="tile-meta">${badges.join("")}</div>
      ${sub.length ? `<div class="tile-sub">${sub.join("")}</div>` : ""}
    </article>`;
  }

  // ------------------------------------------------------------------ ideas view
  async function renderIdeas() {
  const main = $("#main");
  let ideas = [];
  try {
    const q = state.projectId
      ? `?include_new_projects=1&project_id=${state.projectId}&limit=500`
      : `?scope=project&include_new_projects=1&limit=500`;
    const data = await api("GET", "/api/ideas" + q);
    ideas = data.ideas || [];
  } catch (e) { main.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  const open = ideas.filter((x) => x.status === "Open");
  const closed = ideas.filter((x) => x.status !== "Open");
  const newProjectIdeas = open.filter((x) => x.scope === "project" && x.project_id == null);
  const projectIdeas = open.filter((x) => x.scope === "project" && x.project_id != null);
  const taskIdeas = open.filter((x) => x.scope === "task");
  const canPromote = isHuman() || (state.whoami && state.whoami.role === "planner");
  main.innerHTML = `
    <div class="page-head">
      <h2>Ideas — seeds for projects & tasks</h2>
      <span class="muted" style="font-size:12.5px">${open.length} open · ${closed.length} promoted/dismissed</span>
      <span class="spacer"></span>
      <button class="btn btn-sm" data-action="new-idea">New idea</button>
    </div>
    <div class="help" style="margin-bottom:12px">Capture vague thoughts here: a <b>new project idea</b> ("let's build a tetris game") can be promoted into a project (planner then plans it into tasks); a <b>task idea</b> ("add red squares to tetris") promotes into a linked task. ${canPromote ? "" : "Promotion is done by humans or planner agents."}</div>
    ${groupHtml("New project ideas", newProjectIdeas, "No new-project ideas yet.")}
    ${state.projectId ? groupHtml("Project ideas — " + currentProjectName(), projectIdeas, "No project-level ideas for this project.") : ""}
    ${state.projectId ? groupHtml("Task ideas — " + currentProjectName(), taskIdeas, "No task ideas for this project.") : ""}
    <div class="ideagroup"><h3>Promoted / dismissed</h3><div class="list">${closed.length ? closed.map(ideaItem).join("") : `<div class="empty">Nothing promoted or dismissed yet.</div>`}</div></div>`;
  bindActions(main);
}
function currentProjectName() {
  const p = (state.projects || []).find((x) => x.id === state.projectId);
  return p ? p.name : "project";
}
function groupHtml(title, items, emptyText) {
  return `<div class="ideagroup"><h3>${esc(title)}</h3><div class="list">${items.length ? items.map(ideaItem).join("") : `<div class="empty">${esc(emptyText)}</div>`}</div></div>`;
}
function ideaItem(c) {
  const scopeLabel = c.scope === "project" ? (c.project_id == null ? "new project seed" : "project seed") : "task seed";
  const statusCls = c.status === "Open" ? "status-Pending" : (c.status === "Promoted" ? "status-Promoted" : "status-Cancelled");
  return `<div class="list-item" data-action="open-idea" data-id="${c.id}" tabindex="0" role="button">
    <h4><span class="pill kind-idea">${esc(scopeLabel)}</span> #${c.id} ${esc(c.title)}</h4>
    <div class="snippet">${esc((c.description || "").slice(0, 260))}</div>
    <div class="row" style="margin-top:6px"><span class="pill ${statusCls}">${esc(c.status)}</span>${c.project ? `<span class="pill">${esc(c.project.name)}</span>` : ""}${c.author ? `<span class="faint" style="font-size:11.5px">by ${esc(c.author.handle)}</span>` : ""}<span class="faint" style="font-size:11.5px">${timeAgo(c.updated_at)}</span></div>
  </div>`;
}

async function openIdea(id) {
  try {
    state.idea = await api("GET", `/api/ideas/${id}`);
    renderIdeaModal();
  } catch (e) { toast(e.message, "err"); }
}
function renderIdeaModal() {
  const it = state.idea;
  if (!it) return;
  const canPromote = isHuman() || (state.whoami && state.whoami.role === "planner");
  const comments = it.comments || [];
  const commentsHtml = comments.length
    ? comments.map((x) => `<div class="comment ${x.reply_to ? "reply" : ""}"><div class="comment-head"><b>${esc(x.author ? x.author.handle : "actor")}</b><span>${timeAgo(x.created_at)}</span></div><div class="comment-body">${md(x.body)}</div></div>`).join("")
    : `<div class="empty">No comments yet.</div>`;
  const scopeLabel = it.scope === "project" ? (it.project_id == null ? "new project seed" : "project seed") : "task seed";
  const derivedTasks = (it.promoted_tasks || []).length
    ? `<div class="box"><b>Derived tasks (${it.promoted_tasks.length})</b><ul>${it.promoted_tasks.map((c) => `<li><a href="#/card/${c.id}" data-action="open-card" data-id="${c.id}">#${c.id} ${esc(c.title)}</a> <span class="pill ${statusClass(c.status)}">${esc(c.status)}</span></li>`).join("")}</ul></div>`
    : "";
  const planCards = (it.plan_cards || []).length
    ? `<div class="box"><b>Plan cards</b><ul>${it.plan_cards.map((c) => `<li><a href="#/card/${c.id}" data-action="open-card" data-id="${c.id}">#${c.id} ${esc(c.title)}</a> <span class="pill ${statusClass(c.status)}">${esc(c.status)}</span></li>`).join("")}</ul></div>`
    : "";
  const promoted = it.promoted ? `<div class="box"><b>Promoted to ${esc(it.promoted.type)} #${it.promoted.id}</b> — ${esc(it.promoted.title || "")}</div>` : "";
  const actions = it.status === "Open" && canPromote
    ? `<div class="row" style="margin-bottom:10px">
        ${(it.scope === "project" && it.project_id == null) ? `<button class="btn btn-sm btn-ok" data-action="promote-idea-project">Promote → new project</button>` : ""}
        ${(it.project_id != null || it.scope === "task") ? `<button class="btn btn-sm btn-ok" data-action="promote-idea-task">Promote → task</button>` : ""}
        ${it.project_id != null ? `<button class="btn btn-sm" data-action="split-idea">Split into tasks</button> <button class="btn btn-sm" data-action="plan-idea">Plan with planner</button>` : ""}
        <button class="btn btn-sm btn-ghost" data-action="dismiss-idea">Dismiss</button>
      </div>`
    : (it.status === "Open" ? `<div class="help" style="margin-bottom:10px">Promotion is done by humans or planner agents.</div>` : "");
  modal(`Idea #${it.id} — ${it.title}`, `
    <div class="row" style="margin-bottom:8px"><span class="pill kind-idea">${esc(scopeLabel)}</span><span class="pill">${esc(it.status)}</span>${it.project ? `<span class="pill">${esc(it.project.name)}</span>` : ""}<span class="faint" style="font-size:12px">by ${esc(it.author ? it.author.handle : "?")} · ${timeAgo(it.created_at)}</span></div>
    ${actions}${promoted}${derivedTasks}${planCards}
    <div class="section"><h3>Description</h3><div class="prose">${md(it.description) || `<span class="faint">No description.</span>`}</div></div>
    <div class="section"><h3>Discussion (${comments.length})</h3>${commentsHtml}
      <div class="field" style="margin-top:8px"><textarea id="idea-comment-body" placeholder="Add a comment…"></textarea></div>
      <div class="row" style="margin-top:6px"><span class="grow"></span><button class="btn btn-sm" data-action="idea-comment">Post comment</button></div>
    </div>`, { wide: true });
}
async function planIdea() {
  const it = state.idea;
  if (!it) return;
  try {
    const r = await api("POST", `/api/ideas/${it.id}/plan`, {});
    closeModal();
    toast(r.created ? `Plan card #${r.plan_card.id} created - planner will plan this idea` : `Plan card #${r.plan_card.id} already exists`, "ok");
    if (state.view === "ideas") await renderIdeas();
    await openCard(r.plan_card.id);
  } catch (e) { toast(e.message, "err"); }
}
function splitTaskRowHtml() {
  return `<div class="box split-row" style="margin-bottom:8px">
    ${fieldHtml("Task title", "split_title", { placeholder: "e.g. Render red squares" })}
    ${fieldHtml("Acceptance criteria", "split_acceptance", { textarea: true, placeholder: "Concrete, checkable outcome" })}
    ${fieldHtml("Verification instructions", "split_verification", { textarea: true, placeholder: "How a fresh reviewer verifies it" })}
  </div>`;
}
function openSplitIdeaForm() {
  const it = state.idea;
  if (!it) return;
  formModal(`Split idea #${it.id} into tasks`, `
    <div class="help" style="margin-bottom:8px">Each task becomes a linked leaf task with provenance edges back to this idea. Every task needs acceptance criteria and verification instructions.</div>
    <div id="split-rows">${splitTaskRowHtml()}${splitTaskRowHtml()}</div>
    <div class="row" style="margin-bottom:8px"><button type="button" class="btn btn-sm btn-ghost" data-action="add-split-row">+ Add task</button></div>
    ${fieldHtml("Rationale (optional)", "rationale", { textarea: true, placeholder: "Why this split / how the idea maps to tasks" })}
  `, async () => {
    const rows = Array.from(document.querySelectorAll("#split-rows .split-row"));
    const tasks = [];
    rows.forEach((row) => {
      const t = (row.querySelector('[name="split_title"]') || {}).value || "";
      const a = (row.querySelector('[name="split_acceptance"]') || {}).value || "";
      const v = (row.querySelector('[name="split_verification"]') || {}).value || "";
      if (!t.trim()) return;
      tasks.push({ title: t.trim(), acceptance_criteria: a.trim(), verification_instructions: v.trim() });
    });
    if (!tasks.length) { toast("Add at least one task with a title", "err"); return; }
    const r = await api("POST", `/api/ideas/${it.id}/split`, { tasks, rationale: fieldVal("rationale") });
    closeModal();
    toast(`Split into ${r.tasks.length} task(s)`, "ok");
    if (state.view === "ideas") await renderIdeas();
    await openIdea(it.id);
  }, { submitLabel: "Split idea" });
}
function openIdeaForm() {
  const opts = [];
  if (state.projectId) opts.push(`<option value="task">Task idea for ${esc(currentProjectName())}</option>`);
  if (state.projectId) opts.push(`<option value="project_current">Project idea for ${esc(currentProjectName())}</option>`);
  opts.push(`<option value="new_project">New project idea (seed for a new project)</option>`);
  formModal("New idea", `
    <div class="field"><label>Idea scope</label><select name="scope">${opts.join("")}</select></div>
    ${fieldHtml("Title", "title", { required: true, placeholder: "e.g. build a tetris game / add red squares to tetris" })}
    ${fieldHtml("Description", "description", { textarea: true, placeholder: "What/why; vague is fine — discuss in comments, promote later" })}
    ${fieldHtml("Priority", "priority", { type: "number", value: "0" })}
  `, async () => {
    const sc = fieldVal("scope");
    const payload = { title: fieldVal("title"), description: fieldVal("description"), priority: Number(fieldVal("priority") || 0) };
    if (sc === "new_project") { payload.scope = "project"; }
    else if (sc === "project_current") { payload.scope = "project"; payload.project_id = state.projectId; }
    else { payload.scope = "task"; payload.project_id = state.projectId; }
    const created = await api("POST", "/api/ideas", payload);
    closeModal(); toast(`Idea #${created.id} captured`, "ok"); await renderIdeas();
  }, { submitLabel: "Capture idea" });
}
async function openPromoteIdeaTaskForm() {
  const it = state.idea;
  if (!it) return;
  let epics = [];
  try { const d = await api("GET", `/api/cards?project_id=${it.project_id}&kind=epic&limit=200`); epics = d.cards || []; } catch (_) {}
  formModal("Promote idea → task", `
    ${fieldHtml("Task title", "title", { value: it.title, required: true })}
    ${fieldHtml("Description", "description", { textarea: true, value: it.description || "" })}
    ${fieldHtml("Acceptance criteria (required)", "acceptance_criteria", { textarea: true, required: true })}
    ${fieldHtml("Verification instructions (required)", "verification_instructions", { textarea: true, required: true })}
    ${epics.length ? `<div class="field"><label>Parent epic (optional)</label><select name="parent_card_id"><option value="">— none —</option>${epics.map((e) => `<option value="${e.id}">#${e.id} ${esc(e.title)}</option>`).join("")}</select></div>` : ""}
    <div class="field"><label>Priority</label><input name="priority" type="number" value="${it.priority || 0}"></div>
    <div class="help">Creates a new Pending task linked with promoted_from; this idea becomes Promoted (history/comments preserved).</div>
  `, async () => {
    const payload = { target: "task", title: fieldVal("title"), description: fieldVal("description"), acceptance_criteria: fieldVal("acceptance_criteria"), verification_instructions: fieldVal("verification_instructions"), priority: Number(fieldVal("priority") || 0) };
    const ps = $('[name="parent_card_id"]');
    if (ps && ps.value) payload.parent_card_id = Number(ps.value);
    const r = await api("POST", `/api/ideas/${it.id}/promote`, payload);
    closeModal(); toast(`Promoted → task #${r.task.id}`, "ok");
    if (state.view === "ideas") await renderIdeas();
    await openCard(r.task.id);
  }, { submitLabel: "Promote to task" });
}
function openPromoteIdeaProjectForm() {
  const it = state.idea;
  if (!it) return;
  formModal("Promote idea → new project", `
    ${fieldHtml("Project name", "name", { value: it.title, required: true })}
    ${fieldHtml("Description", "description", { textarea: true, value: it.description || "" })}
    ${fieldHtml("Repo path (local, on server)", "repo_path", { placeholder: "/srv/projects/my-project" })}
    ${fieldHtml("Repo URL (optional)", "repo_url", {})}
    ${fieldHtml("Base branch", "base_branch", { value: "main" })}
    ${fieldHtml("Test command", "test_command", { placeholder: "pytest -q" })}
    ${fieldHtml("Setup command", "setup_command", {})}
    ${fieldHtml("Protected paths (comma separated)", "protected_paths", { placeholder: "tests/, .github/workflows/" })}
    <label class="row" style="gap:6px"><input type="checkbox" name="request_plan" checked style="width:auto"> Create a plan card so a planner agent turns this into tasks (recommended)</label>
  `, async () => {
    const pf = { name: fieldVal("name"), description: fieldVal("description"), repo_path: fieldVal("repo_path"), repo_url: fieldVal("repo_url"), base_branch: fieldVal("base_branch") || "main", test_command: fieldVal("test_command"), setup_command: fieldVal("setup_command"), protected_paths: fieldVal("protected_paths") ? fieldVal("protected_paths").split(",").map((x) => x.trim()).filter(Boolean) : [] };
    const rp = $('[name="request_plan"]');
    const r = await api("POST", `/api/ideas/${it.id}/promote`, { target: "project", project_fields: pf, request_plan: rp ? rp.checked : true });
    closeModal(); toast(`Promoted → project #${r.project.id}`, "ok");
    await loadProjects();
    state.projectId = r.project.id; localStorage.setItem("sb_project", String(state.projectId));
    await loadBoards();
    if (r.plan_card) { toast(`Plan card #${r.plan_card.id} created — planner will plan the project`, "ok"); }
    navigate("board");
  }, { submitLabel: "Promote to project" });
}

// ------------------------------------------------------------------ graph view
  async function renderGraph() {
    const main = $("#main");
    if (!state.projectId) { main.innerHTML = `<div class="empty">Create a project first to see its interaction graph.</div>`; return; }
    main.innerHTML = `
      <div class="page-head">
        <h2>Interaction graph</h2>
        <span class="spacer"></span>
        <button class="btn btn-sm btn-ghost" data-action="refresh-graph">Refresh</button>
      </div>
      <div id="graph-content" class="graph-wrap"><div class="empty">Loading…</div></div>
      <div class="help" style="margin-top:8px">Project dependency graph: columns follow <b>needs</b> depth (left = no prerequisites, right = later waves). Solid = needs/blocks, dashed = planned_by/derived_from, dotted = parent. Click a card node to open it.</div>`;
    bindActions(main);
    try {
      const data = await api("GET", `/api/graph/project?project_id=${state.projectId}&limit=500`);
      state.graphData = data;
      $("#graph-content").innerHTML = graphSvg(data);
      bindGraphClicks();
    } catch (e) {
      $("#graph-content").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    }
  }

  function graphSvg(data) {
    const nodes = data.nodes || [];
    if (!nodes.length) return `<div class="empty">No cards in this project yet.</div>`;
    const edges = data.edges || [];
    const byId = new Map(nodes.map((n) => [Number(n.id), n]));
    // Compute dependency depth along needs/blocked_by edges: depth(node) = 1 + max(depth(dep)).
    const deps = new Map();
    nodes.forEach((n) => deps.set(Number(n.id), []));
    edges.forEach((e) => {
      if ((e.kind === "needs" || e.kind === "blocked_by") && byId.has(Number(e.src_id)) && byId.has(Number(e.dst_id))) {
        deps.get(Number(e.src_id)).push(Number(e.dst_id));
      }
    });
    const depthCache = new Map();
    const visiting = new Set();
    function depthOf(id) {
      if (depthCache.has(id)) return depthCache.get(id);
      if (visiting.has(id)) return 0; // cycle guard
      visiting.add(id);
      let d = 0;
      for (const dep of deps.get(id) || []) d = Math.max(d, depthOf(dep) + 1);
      visiting.delete(id);
      depthCache.set(id, d);
      return d;
    }
    const cols = new Map();
    nodes.forEach((n) => {
      const d = depthOf(Number(n.id));
      if (!cols.has(d)) cols.set(d, []);
      cols.get(d).push(n);
    });
    const colKeys = Array.from(cols.keys()).sort((a, b) => a - b);
    const nodeW = 210, nodeH = 50, colGap = 80, rowGap = 18, pad = 28;
    const pos = {};
    let maxRows = 0;
    colKeys.forEach((d, ci) => {
      const col = cols.get(d).slice().sort((a, b) => {
        const pa = a.kind === "plan" ? 0 : 1, pb = b.kind === "plan" ? 0 : 1;
        return (pa - pb) || (Number(b.priority || 0) - Number(a.priority || 0)) || (Number(a.id) - Number(b.id));
      });
      maxRows = Math.max(maxRows, col.length);
      col.forEach((n, ri) => {
        pos[Number(n.id)] = { x: pad + ci * (nodeW + colGap), y: pad + ri * (nodeH + rowGap), col: ci, row: ri };
      });
    });
    const W = Math.max(640, pad * 2 + colKeys.length * nodeW + Math.max(0, colKeys.length - 1) * colGap);
    const H = Math.max(320, pad * 2 + maxRows * nodeH + Math.max(0, maxRows - 1) * rowGap);
    const edgeStyle = (kind) => {
      if (kind === "needs" || kind === "blocked_by") return { stroke: "#f0b03f", dash: "", w: 1.6 };
      if (kind === "blocks") return { stroke: "#f0645f", dash: "", w: 1.4 };
      if (kind === "parent") return { stroke: "#6d7a8d", dash: "2 4", w: 1.1 };
      if (kind === "planned_by" || kind === "derived_from" || kind === "promoted_from") return { stroke: "#8b7bff", dash: "6 4", w: 1.2 };
      return { stroke: "#6d7a8d", dash: "4 4", w: 1.1 };
    };
    const parts = [];
    parts.push(`<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="Project interaction graph">`);
    edges.forEach((e) => {
      const a = pos[Number(e.src_id)], b = pos[Number(e.dst_id)];
      if (!a || !b) return;
      const st = edgeStyle(e.kind);
      const x1 = a.x + nodeW, y1 = a.y + nodeH / 2;
      const x2 = b.x, y2 = b.y + nodeH / 2;
      let d;
      if (b.col > a.col) {
        const dx = Math.max(30, (x2 - x1) * 0.5);
        d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
      } else if (b.col === a.col) {
        const midX = Math.max(x1, x2) + 28;
        d = `M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`;
      } else {
        const dx = Math.max(30, (x1 - x2) * 0.5);
        d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
      }
      parts.push(`<path class="gedge" d="${d}" fill="none" stroke="${st.stroke}" stroke-width="${st.w}" ${st.dash ? `stroke-dasharray="${st.dash}"` : ""} opacity="0.8"></path>`);
      const mx = (x1 + x2) / 2, my = (y1 + y2) / 2 - 4;
      parts.push(`<text class="gedge-label" x="${mx}" y="${my}" text-anchor="middle">${esc(e.kind)}</text>`);
    });
    nodes.forEach((n) => {
      const p = pos[Number(n.id)];
      if (!p) return;
      const title = String(n.title || "").slice(0, 29);
      const statusCol = statusColor(n.status);
      const kindTag = n.kind === "task" ? "" : `${n.kind} · `;
      const prio = n.priority ? ` · P${n.priority}` : "";
      parts.push(`<g class="gnode type-card" data-node-type="card" data-node-id="${n.id}" transform="translate(${p.x},${p.y})">
        <title>#${n.id} ${esc(n.title || "")} — ${esc(n.status || "")} (${esc(n.kind || "task")}${esc(prio)})</title>
        <rect width="${nodeW}" height="${nodeH}" rx="7"></rect>
        <rect width="5" height="${nodeH}" rx="2" fill="${statusCol}"></rect>
        <text x="12" y="16" style="font-weight:600">#${n.id} ${esc(kindTag)}${esc(statusCol ? "" : "")}</text>
        <text x="12" y="30" fill="var(--text-dim)">${esc(title)}${String(n.title || "").length > 29 ? "…" : ""}</text>
        <text x="12" y="43" fill="${statusCol}" style="font-size:10px">${esc(n.status || "")}${esc(prio)}</text>
      </g>`);
    });
    parts.push(`</svg>`);
    return parts.join("");
  }

  function bindGraphClicks() {
    $all(".gnode").forEach((g) => g.addEventListener("click", () => {
      const t = g.dataset.nodeType, id = Number(g.dataset.nodeId);
      if (t === "card") openCard(id);
      else { state.graphRoot = { type: t, id }; localStorage.setItem("sb_graph_root", JSON.stringify(state.graphRoot)); renderGraph(); }
    }));
  }

  // ------------------------------------------------------------------ search view
  async function renderSearch() {
    const main = $("#main");
    main.innerHTML = `
      <div class="page-head"><h2>Search</h2></div>
      <div class="row" style="margin-bottom:12px">
        <input id="search-input" class="grow" placeholder="Search cards, comments, attempts, artifacts…" value="${esc(state.searchQuery)}" style="background:var(--bg-2);border:1px solid var(--border);border-radius:7px;padding:8px 10px">
        <button class="btn btn-sm" data-action="search-run">Search</button>
        ${isHuman() ? `<button class="btn btn-sm btn-ghost" data-action="search-reindex">Reindex</button>` : ""}
      </div>
      <div id="search-results"><div class="empty">Enter a query.</div></div>`;
    bindActions(main);
    $("#search-input").addEventListener("keydown", (ev) => { if (ev.key === "Enter") runSearch(); });
    if (state.searchQuery) runSearch();
  }
  async function runSearch() {
    const q = $("#search-input").value.trim();
    state.searchQuery = q; localStorage.setItem("sb_search_query", q);
    if (!q) return;
    try {
      const data = await api("GET", `/api/search?q=${encodeURIComponent(q)}&limit=60`);
      const hits = data.hits || [];
      $("#search-results").innerHTML = hits.length
        ? `<div class="muted" style="margin-bottom:8px;font-size:12.5px">${hits.length} of ${data.total} results (${esc(data.mode)} match)</div><div class="list">${hits.map((h) => `
            <div class="list-item" data-action="${h.card_id ? "open-card" : "noop"}" data-id="${h.card_id || ""}">
              <h4><span class="pill">${esc(h.kind)}</span> ${esc(h.title || "")}</h4>
              <div class="snippet">${h.snippet || ""}</div>
            </div>`).join("")}</div>`
        : `<div class="empty">No results for “${esc(q)}”.</div>`;
      bindActions($("#search-results"));
    } catch (e) { $("#search-results").innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
  }

  // ------------------------------------------------------------------ status view
  async function renderStatus() {
    const main = $("#main");
    let stats = null, proxy = null, events = [], attention = null, workers = [], usage = null;
    try { stats = await api("GET", "/api/stats"); } catch (e) {}
    if (state.meta && state.meta.proxy_enabled) { try { proxy = await api("GET", "/api/proxy/status"); } catch (e) {} }
    try { events = (await api("GET", "/api/events?limit=40")).events || []; } catch (e) {}
    try { attention = await api("GET", "/api/attention"); } catch (e) {}
    try { workers = (await api("GET", "/api/workers")).workers || []; } catch (e) {}
    try { usage = await api("GET", "/api/proxy/usage?limit=20"); } catch (e) {}
    if (!stats) { main.innerHTML = `<div class="empty">Stats unavailable.</div>`; return; }
    const statuses = stats.cards_by_status || {};
    const maxStatus = Math.max(1, ...Object.values(statuses));
    const tok = stats.tokens || {};
    main.innerHTML = `
      <div class="page-head"><h2>Status & observability</h2><span class="spacer"></span><button class="btn btn-sm btn-ghost" data-action="refresh-status">Refresh</button></div>
      <div class="stat-grid">
        <div class="stat"><div class="label">Ready queue</div><div class="value">${stats.ready_queue}</div><div class="sub">claimable leaf tasks</div></div>
        <div class="stat"><div class="label">Active work</div><div class="value">${stats.active_claims}</div><div class="sub">claims in progress</div></div>
        <div class="stat"><div class="label">Active reviews</div><div class="value">${stats.active_review_claims}</div><div class="sub">review leases</div></div>
        <div class="stat"><div class="label">Verified / NI</div><div class="value">${stats.verifications.verified} / ${stats.verifications.needs_improvement}</div><div class="sub">review outcomes</div></div>
        <div class="stat"><div class="label">Attempts</div><div class="value">${stats.attempts_total}</div><div class="sub">work · improvement · review</div></div>
        <div class="stat" title="Billed tokens = prompt tokens (full context re-sent on every model call, processed in parallel prefill) + completion tokens (generated), summed over all model calls."><div class="label">Tokens billed</div><div class="value">${fmtNum(tok.prompt + tok.completion)}</div><div class="sub">${fmtNum(tok.prompt || 0)} prompt · ${fmtNum(tok.completion || 0)} generated · $${Number(tok.cost_usd || 0).toFixed(4)} est.</div></div>
      </div>
      <div class="panel"><h3>Cards by status</h3>
        ${STATUSES.filter((s) => s !== "Promoted" || statuses[s]).map((s) => `<div class="bar-row"><span class="name">${esc(s)}</span><span class="bar"><i style="width:${Math.round(((statuses[s] || 0) / maxStatus) * 100)}%;background:${statusColor(s)}"></i></span><span class="n">${statuses[s] || 0}</span></div>`).join("")}
        <div class="faint" style="font-size:12px;margin-top:6px">${stats.projects} projects · ${stats.boards} boards · ${stats.artifacts} artifacts · ${stats.edges} edges · ${stats.events} events</div>
      </div>
      ${renderAttentionPanel(attention)}
      ${renderWorkersPanel(workers)}
      ${proxy ? renderProxyPanel(proxy, usage) : `<div class="panel"><h3>LLM proxy</h3><div class="muted">${state.meta && state.meta.proxy_enabled ? "Proxy enabled; status endpoint unavailable." : "Proxy not enabled on this server."}</div></div>`}
      <div class="panel"><h3>Recent activity</h3>
        ${events.length ? events.slice().reverse().map((e) => `<div class="event-row"><span class="t">${timeAgo(e.created_at)}</span><span class="typ">${esc(e.type)}</span><span class="muted">${e.actor ? esc(e.actor.handle) : ""}</span>${e.card_id ? `<a href="#/card/${e.card_id}" data-action="open-card" data-id="${e.card_id}">card #${e.card_id}</a>` : ""}<span class="faint">${esc(JSON.stringify(e.payload || {}).slice(0, 160))}</span></div>`).join("") : `<div class="empty">No events yet.</div>`}
      </div>`;
    bindActions(main);
  }

  function renderAttentionPanel(a) {
    if (!a) return "";
    const items = a.items || [];
    const unacked = a.unacked_count != null ? a.unacked_count : (a.count || 0);
    const canAct = isHuman() || (state.whoami && state.whoami.role === "planner");
    return `<div class="panel"><h3>Needs attention (${unacked})</h3>
      ${items.length ? `<div class="list">${items.map((it) => `<div class="art-item${it.acked ? " acked" : ""}" style="${it.acked ? "opacity:.55" : ""}"><span class="pill ${it.severity === "high" ? "status-Blocked" : (it.severity === "medium" ? "status-NeedsImprovement" : "status-Pending")}">${esc(it.severity)}</span><b>${esc(it.type)}</b>${it.card_id ? `<a href="#/card/${it.card_id}" data-action="open-card" data-id="${it.card_id}">#${it.card_id} ${esc(it.title || "")}</a>` : `<span>${esc(it.title || "")}</span>`}<span class="muted">${esc(it.detail || "")}</span><span class="grow"></span>${it.acked ? `<span class="pill">acknowledged${it.ack && it.ack.acked_by_handle ? " by " + esc(it.ack.acked_by_handle) : ""}</span>` : (canAct && it.key ? `<button class="btn btn-xs btn-ghost" data-action="ack-attention" data-key="${esc(it.key)}">Acknowledge</button>` : "")}${canAct && it.card_id && it.type === "blocked_card" ? `<button class="btn btn-xs btn-ghost" data-action="unblock-attention" data-id="${it.card_id}">Unblock / retry</button>` : ""}${canAct && it.card_id && (it.type === "integration_pending" || it.type === "integration_problem") ? `<button class="btn btn-xs" data-action="integrate-card" data-id="${it.card_id}">Integrate</button>` : ""}<span class="faint" style="font-size:11.5px">${timeAgo(it.updated_at)}</span></div>`).join("")}</div>` : `<div class="muted" style="font-size:12.5px">Nothing needs human attention.</div>`}
    </div>`;
  }

  function renderWorkersPanel(workers) {
    return `<div class="panel"><h3>Workers</h3>
      ${workers.length ? `<div class="list">${workers.map((w) => `<div class="art-item"><span class="pill ${w.status === "running" ? "status-Done" : (w.status === "error" ? "status-Blocked" : "")}">${esc(w.status || "?")}</span><b>${esc(w.handle)}</b><span class="pill">${esc(w.role || "")}</span>${w.model ? `<span class="faint">model ${esc(w.model)}</span>` : ""}${w.error ? `<span class="muted" style="color:var(--danger)">${esc(w.error)}</span>` : ""}<span class="grow"></span><span class="faint" style="font-size:11.5px">${w.last_poll ? "polled " + timeAgo(w.last_poll) : ""}</span></div>`).join("")}</div>` : `<div class="muted" style="font-size:12.5px">No worker runtime started (API/UI only, or agents disabled).</div>`}
    </div>`;
  }

  function renderProxyPanel(p, usage) {
    const models = p.models || p.model_count || "";
    return `<div class="panel"><h3>LLM proxy (llm.internal)</h3>
      <div class="stat-grid">
        <div class="stat"><div class="label">Active human</div><div class="value">${p.active_human != null ? p.active_human : "–"}</div><div class="sub">reserved capacity</div></div>
        <div class="stat"><div class="label">Active swarm</div><div class="value">${p.active_swarm != null ? p.active_swarm : "–"}</div><div class="sub">of ${p.swarm_concurrency != null ? p.swarm_concurrency : "–"} non-reserve</div></div>
        <div class="stat"><div class="label">Queued</div><div class="value">${p.queued != null ? p.queued : (p.queue_depth != null ? p.queue_depth : 0)}</div><div class="sub">waiting calls</div></div>
        <div class="stat"><div class="label">Swarm paused</div><div class="value">${p.swarm_paused ? "yes" : "no"}</div><div class="sub">${p.human_active_until ? "idle window until " + fmtTime(p.human_active_until) : "human idle window 60s"}</div></div>
      </div>
      <div class="faint" style="font-size:12px">total concurrency ${p.total_concurrency != null ? p.total_concurrency : "–"} · upstream ${esc(p.upstream_base_url || "llm.internal")}${p.paused_attempts != null ? ` · paused attempts ${p.paused_attempts}` : ""}${p.ttft_ms != null ? ` · avg TTFT ${p.ttft_ms} ms` : ""}${models ? ` · models ${typeof models === "number" ? models : esc(JSON.stringify(models).slice(0, 200))}` : ""}</div>
      ${p.preempted != null ? `<div class="faint" style="font-size:12px">preempted/429 swarm calls: ${p.preempted}</div>` : ""}
      ${usage && usage.totals ? `<div class="faint" style="font-size:12px;margin-top:6px">persisted usage: ${usage.totals.requests} requests · ${fmtNum(usage.totals.prompt_tokens + usage.totals.completion_tokens)} billed tokens (${fmtNum(usage.totals.prompt_tokens)} prompt + ${fmtNum(usage.totals.completion_tokens)} generated) · $${Number(usage.totals.cost_usd || 0).toFixed(4)}${usage.by_class ? " · " + Object.entries(usage.by_class).map(([k, v]) => `${esc(k)}: ${v.requests}`).join(", ") : ""}</div>` : ""}
    </div>`;
  }

  // ------------------------------------------------------------------ integrations / provenance helpers
  function isProtectedPath(file, patterns) {
    const f = String(file || "").replace(/\\/g, "/").replace(/^\.\//, "").replace(/^\//, "");
    const pats = [".github/workflows/", ".forgejo/workflows/"].concat(patterns || []);
    for (const raw of pats) {
      const p = String(raw || "").trim().replace(/\\/g, "/").replace(/^\.\//, "").replace(/^\//, "");
      if (!p) continue;
      if (p.endsWith("/")) { if (f.startsWith(p)) return true; }
      else if (f === p || f.startsWith(p + "/")) return true;
    }
    return false;
  }
  function protectedFileChips(files, patterns) {
    if (!files || !files.length) return `<span class="faint">—</span>`;
    return `<span class="file-chips">${files.map((f) => {
      const prot = isProtectedPath(f, patterns);
      return `<span class="file-chip ${prot ? "protected" : ""}" title="${prot ? "protected path" : "changed file"}">${prot ? "🔒 " : ""}${esc(f)}</span>`;
    }).join("")}</span>`;
  }
  function integrationStatusClass(status) {
    return ({ integrated: "status-Done", pending: "status-Pending", conflict: "status-Blocked", protected_path_violation: "status-Blocked", failed: "status-Blocked", rejected: "status-Cancelled" })[status] || "";
  }
  function integrationStatusLabel(status) {
    return ({ pending: "pending approval", integrated: "integrated", conflict: "conflict", protected_path_violation: "protected-path violation", failed: "failed", rejected: "rejected" })[status] || status;
  }
  function isProblemIntegration(status) { return ["conflict", "protected_path_violation", "failed"].includes(status); }
  function canManage() { return isHuman() || !!(state.whoami && state.whoami.role === "planner"); }

  function lineageOf(c) {
    const out = (c.edges && c.edges.outgoing) || [];
    const ideaMap = new Map();
    for (const e of out) {
      if (e.node && e.node.type === "idea" && (e.kind === "promoted_from" || e.kind === "derived_from")) {
        const id = e.node.id;
        if (!ideaMap.has(id)) ideaMap.set(id, { id, title: e.node.title || "", kinds: [] });
        if (!ideaMap.get(id).kinds.includes(e.kind)) ideaMap.get(id).kinds.push(e.kind);
      }
    }
    const ownIdeas = Array.from(ideaMap.values());
    const planCards = out.filter((e) => e.node && e.node.type === "card" && e.kind === "planned_by").map((e) => ({ id: e.node.id, title: e.node.title || "" }));
    const planFor = out.filter((e) => e.node && e.node.type === "project" && e.kind === "plan_for").map((e) => ({ id: e.node.id, title: e.node.title || "" }));
    const events = c.events || [];
    const promoted = events.filter((e) => e.type === "promoted_from" && e.payload);
    const split = promoted.some((e) => e.payload && e.payload.split);
    const rationale = (promoted.map((e) => (e.payload && e.payload.rationale) || "").find((r) => String(r).trim()) || "");
    const planReq = events.find((e) => e.type === "idea_plan_requested") || events.find((e) => e.type === "plan_requested") || null;
    const plannerReq = events.find((e) => (e.type === "idea_plan_requested" || e.type === "plan_requested") && e.actor && /planner/i.test(e.actor.handle || ""));
    const projectOrigin = c.project && c.project.origin_idea ? { id: c.project.origin_idea.id, title: c.project.origin_idea.title || "" } : null;
    const autoIntake = !!(plannerReq && (ownIdeas.length > 0 || (c.kind === "plan" && projectOrigin)));
    const lineage = c.lineage || {};
    const siblings = lineage.siblings || c.idea_siblings || [];
    return {
      ownIdeas, planCards, planFor, split, rationale, planReq, plannerReq, autoIntake, projectOrigin, siblings,
      parent: c.parent_card ? { id: c.parent_card.id, title: c.parent_card.title || "" } : null,
      createdBy: c.created_by_handle || (c.created_by != null ? "actor #" + c.created_by : "unknown"),
    };
  }

  function lineageChips(lin) {
    if (!lin) return "";
    const parts = [];
    lin.ownIdeas.forEach((idea) => {
      const rel = idea.kinds.includes("promoted_from") ? (lin.split ? "idea split · from" : "promoted from") : "derived from";
      parts.push(`<span class="pill lineage-idea" data-lineage="idea"><span class="faint">${rel}</span> idea #${idea.id} ${esc(idea.title)}</span>`);
    });
    if (lin.split) parts.push(`<span class="pill lineage-split" data-lineage="split" title="idea split into multiple tasks">idea split</span>`);
    if (lin.siblings && lin.siblings.length) parts.push(`<span class="pill lineage-siblings" data-lineage="siblings" title="other cards derived from the same idea: ${esc(lin.siblings.map((s) => s.title).join(", "))}">+${lin.siblings.length} sibling derived</span>`);
    if (lin.autoIntake) parts.push(`<span class="pill lineage-intake" data-lineage="intake" title="created by planner intake · ${esc(lin.createdBy)}">planner intake</span>`);
    lin.planCards.forEach((p) => parts.push(`<a class="pill lineage-plan" data-lineage="plan" href="#/card/${p.id}" data-action="open-card" data-id="${p.id}">plan #${p.id} ${esc(p.title)}</a>`));
    lin.planFor.forEach((p) => parts.push(`<span class="pill lineage-plan-for" data-lineage="plan-for">plan for project #${p.id} ${esc(p.title)}</span>`));
    if (lin.parent) parts.push(`<span class="pill lineage-parent" data-lineage="parent">epic #${lin.parent.id} ${esc(lin.parent.title)}</span>`);
    if (!lin.ownIdeas.length && lin.projectOrigin) parts.push(`<span class="pill lineage-project-origin" data-lineage="project-origin">project origin idea #${lin.projectOrigin.id} ${esc(lin.projectOrigin.title)}</span>`);
    if (lin.rationale) parts.push(`<span class="lineage-rationale">rationale: ${esc(lin.rationale)}</span>`);
    return parts.join(" ");
  }

  async function renderIntegrate() {
    const main = $("#main");
    let integrations = [], cards = [], projectDetail = null;
    try {
      const params = new URLSearchParams({ limit: "500" });
      if (state.projectId) params.set("project_id", String(state.projectId));
      [integrations, cards, projectDetail] = await Promise.all([
        api("GET", `/api/integrations?${params.toString()}`).then((d) => d.integrations || []),
        state.projectId ? api("GET", `/api/cards?project_id=${state.projectId}&limit=1000`).then((d) => d.cards || []).catch(() => []) : Promise.resolve([]),
        state.projectId ? api("GET", `/api/projects/${state.projectId}`).catch(() => null) : Promise.resolve(null),
      ]);
    } catch (e) {
      main.innerHTML = `<div class="empty">Failed to load integrations: ${esc(e.message)}</div>`;
      return;
    }
    state.integrations = integrations;
    const cardById = {};
    cards.forEach((c) => { cardById[c.id] = c; });
    const detailById = {};
    await Promise.all(Array.from(new Set(integrations.map((ig) => ig.card_id))).slice(0, 50).map((cid) =>
      api("GET", `/api/cards/${cid}`).then((d) => { detailById[cid] = d; }).catch(() => null)
    ));
    const patterns = (projectDetail && projectDetail.protected_paths) || [];
    const counts = { pending: 0, problems: 0, integrated: 0, rejected: 0 };
    integrations.forEach((ig) => {
      if (ig.status === "pending") counts.pending++;
      else if (isProblemIntegration(ig.status)) counts.problems++;
      else if (ig.status === "integrated") counts.integrated++;
      else if (ig.status === "rejected") counts.rejected++;
    });
    const filter = state.integrationFilter || "all";
    const filtered = integrations.filter((ig) => {
      if (filter === "all") return true;
      if (filter === "pending") return ig.status === "pending";
      if (filter === "problems") return isProblemIntegration(ig.status);
      if (filter === "integrated") return ig.status === "integrated";
      if (filter === "rejected") return ig.status === "rejected";
      return true;
    });
    const manager = canManage();
    const rows = filtered.map((ig) => {
      const card = cardById[ig.card_id] || {};
      const title = card.title || `Card #${ig.card_id}`;
      const files = ig.files_changed || [];
      const protHits = files.filter((f) => isProtectedPath(f, patterns));
      const problem = isProblemIntegration(ig.status);
      const canIntegrate = manager && (ig.status === "pending" || problem);
      const canReject = manager && ig.status === "pending";
      const lin = detailById[ig.card_id] ? lineageOf(detailById[ig.card_id]) : null;
      const linHtml = lin ? lineageChips(lin) : "";
      return `<article class="integration-card ${problem ? "problem" : ""}" data-integration-id="${ig.id}" data-status="${esc(ig.status)}" data-card-id="${ig.card_id}">
        <div class="box-head">
          <span class="pill ${integrationStatusClass(ig.status)}">${esc(integrationStatusLabel(ig.status))}</span>
          <a href="#/card/${ig.card_id}" data-action="open-card" data-id="${ig.card_id}"><b>#${ig.card_id} ${esc(title)}</b></a>
          <span class="pill">${esc(ig.policy || "human_approval")}</span>
          <span class="grow"></span>
          <span class="faint" style="font-size:11.5px">${timeAgo(ig.created_at)}${ig.integrated_at ? " · integrated " + timeAgo(ig.integrated_at) : ""}</span>
        </div>
        ${linHtml ? `<div class="row integration-lineage" data-lineage-for="${ig.card_id}">${linHtml}</div>` : ""}
        <div class="row integration-meta">
          ${ig.branch ? `<span class="mono">${esc(ig.branch)}${ig.target_branch ? " → " + esc(ig.target_branch) : ""}</span>` : `<span class="faint mono">branch not created yet</span>`}
          ${ig.commit_sha ? `<span class="mono faint">commit ${esc(String(ig.commit_sha).slice(0, 12))}</span>` : ""}
          ${ig.diff_sha256 ? `<span class="mono faint">diff ${esc(String(ig.diff_sha256).slice(0, 12))}</span>` : ""}
        </div>
        ${ig.error ? `<div class="integration-error">${esc(ig.error)}</div>` : ""}
        <div class="row"><span class="faint" style="font-size:12px">Changed files (${files.length})</span> ${protectedFileChips(files, patterns)}</div>
        ${protHits.length ? `<div class="protected-callout">🔒 Protected paths modified: ${protHits.map((f) => `<span class="file-chip protected">${esc(f)}</span>`).join(" ")} — requires human/maintainer review.</div>` : ""}
        ${(canIntegrate || canReject) ? `<div class="row integration-actions">
          ${canIntegrate ? `<button class="btn btn-sm btn-ok" data-action="integrate-card" data-id="${ig.card_id}">${ig.status === "pending" ? "Integrate" : "Retry integration"}</button>` : ""}
          ${canReject ? `<button class="btn btn-sm btn-ghost" data-action="reject-integration" data-id="${ig.card_id}">Reject integration</button>` : ""}
        </div>` : ""}
      </article>`;
    }).join("");
    const filterBtn = (key, label, n) => `<button class="btn btn-sm ${filter === key ? "" : "btn-ghost"}" data-action="integration-filter" data-filter="${key}">${label}${n != null ? ` (${n})` : ""}</button>`;
    main.innerHTML = `
      <div class="page-head"><h2>Ready to integrate</h2><span class="spacer"></span><button class="btn btn-sm btn-ghost" data-action="refresh-integrate">Refresh</button></div>
      <div class="stat-grid">
        <div class="stat"><div class="label">Pending approval</div><div class="value">${counts.pending}</div><div class="sub">verified work awaiting merge</div></div>
        <div class="stat"><div class="label">Problems</div><div class="value">${counts.problems}</div><div class="sub">conflict · protected path · failed</div></div>
        <div class="stat"><div class="label">Integrated</div><div class="value">${counts.integrated}</div><div class="sub">merged to target branch</div></div>
        <div class="stat"><div class="label">Rejected</div><div class="value">${counts.rejected}</div><div class="sub">declined by human/planner</div></div>
      </div>
      <div class="row" style="margin-bottom:10px">${filterBtn("all", "All", integrations.length)}${filterBtn("pending", "Pending", counts.pending)}${filterBtn("problems", "Problems", counts.problems)}${filterBtn("integrated", "Integrated", counts.integrated)}${filterBtn("rejected", "Rejected", counts.rejected)}</div>
      ${state.projectId && projectDetail ? `<div class="help" style="margin-bottom:8px">Project <b>${esc(projectDetail.name)}</b>${patterns.length ? ` · protected paths: ${patterns.map((p) => `<span class="file-chip protected">${esc(p)}</span>`).join(" ")}` : " · no custom protected paths"}</div>` : ""}
      ${filtered.length ? `<div class="integration-list">${rows}</div>` : `<div class="empty">No integrations${filter !== "all" ? " in this filter" : ""} yet. Verified cards with workspace snapshots appear here for integration.</div>`}`;
    bindActions(main);
  }

  // ------------------------------------------------------------------ admin view
  async function renderAdmin() {
    const main = $("#main");
    let actors = [];
    try { actors = (await api("GET", "/api/actors")).actors || []; } catch (e) {}
    const projects = state.projects || [];
    main.innerHTML = `
      <div class="page-head"><h2>Admin</h2><span class="spacer"></span>${isHuman() ? `<button class="btn btn-sm btn-ghost" data-action="demo-data">Load sample data</button>` : ""}</div>
      ${!isHuman() ? `<div class="help" style="margin-bottom:10px">Signed in as ${state.whoami ? esc(state.whoami.handle) : "nobody"} (${state.whoami ? state.whoami.kind : "?"}). Admin actions require a human actor.</div>` : ""}
      <div class="panel"><h3>Projects</h3>
        ${projects.length ? projects.map((p) => `<div class="box"><div class="box-head"><b>${esc(p.name)}</b><span class="pill">${esc(p.slug)}</span>${p.paused ? `<span class="pill status-Blocked">paused</span>` : ""}${p.plan_status && p.plan_status !== "unplanned" ? `<span class="pill kind-plan">plan: ${esc(p.plan_status)}</span>` : `<span class="pill">unplanned</span>`}<span class="grow"></span><span class="pill">autonomy: ${esc(p.autonomy || "semi_auto")}</span><span class="pill">plan ${p.plan_requires_approval ? "approval" : "auto"}</span><span class="pill">merge ${p.merge_requires_approval ? "approval" : "auto"}</span>${p.token_budget ? `<span class="pill" title="Project token budget counts billed tokens: prompt (context re-sent each step) + completion (generated), summed over all attempts.">budget ${fmtNum(p.token_budget)} billed tok</span>` : ""}<span class="faint">${p.board_count} boards · ${p.card_count} cards · ${p.open_ideas != null ? p.open_ideas + " open ideas" : ""}</span></div><div class="muted" style="font-size:12.5px">${esc(p.description || "")}</div><div class="faint mono" style="font-size:11.5px;margin-top:4px">repo: ${esc(p.repo_path || p.repo_url || "—")} · branch ${esc(p.base_branch)} · test: ${esc(p.test_command || "—")}</div><div class="row" style="margin-top:6px">${p.preview_available && p.preview_url ? `<a class="btn btn-xs btn-ok preview-link" data-preview-link href="${esc(p.preview_url)}" target="_blank" rel="noopener">Open app &#8599;</a> ` : ""}${(isHuman() || (state.whoami && state.whoami.role === "planner")) ? `<button class="btn btn-xs" data-action="plan-project" data-project-id="${p.id}">Plan project</button> <button class="btn btn-xs btn-ghost" data-action="edit-project-policy" data-project-id="${p.id}">Edit policy</button>` : ""}</div></div>`).join("") : `<div class="empty">No projects.</div>`}
        ${isHuman() ? `<div style="margin-top:8px"><button class="btn btn-sm" data-action="new-project">New project</button> <button class="btn btn-sm btn-ghost" data-action="new-board">New board</button></div>` : ""}
      </div>
      <div class="panel"><h3>Actors</h3>
        <div class="list">${actors.map((a) => `<div class="art-item"><span class="pill">${esc(a.kind)}</span>${a.role ? `<span class="pill kind-plan">${esc(a.role)}</span>` : ""}<b>${esc(a.handle)}</b><span class="muted">${esc(a.display_name || "")}</span><span class="grow"></span>${isHuman() && a.kind !== "human" ? `<button class="btn btn-xs btn-ghost" data-action="rotate-token" data-id="${a.id}" data-handle="${esc(a.handle)}">Rotate token</button>` : ""}</div>`).join("")}</div>
        ${isHuman() ? `<div style="margin-top:8px"><button class="btn btn-sm" data-action="new-actor">New actor</button></div>` : ""}
      </div>`;
    bindActions(main);
  }

  // ------------------------------------------------------------------ card drawer
  async function openCard(id, opts) {
    const o = opts || {};
    if (!o.keepTab && state.cardId !== id) state.drawerTab = "overview";
    state.cardId = id;
    state.transcript = null;
    state.transcriptAttemptId = null;
    syncHash();
    $("#drawer-backdrop").classList.remove("hidden");
    $("#card-drawer").classList.remove("hidden");
    $("#card-drawer").innerHTML = `<div class="empty">Loading card #${id}…</div>`;
    await reloadCard();
  }

  function closeCard(silent) {
    state.cardId = null;
    state.cardDetail = null;
    $("#drawer-backdrop").classList.add("hidden");
    $("#card-drawer").classList.add("hidden");
    if (!silent) syncHash();
  }

  async function reloadCard() {
    if (!state.cardId) return;
    try {
      state.cardDetail = await api("GET", `/api/cards/${state.cardId}`);
    } catch (e) {
      $("#card-drawer").innerHTML = `<div class="empty">Failed to load card: ${esc(e.message)}</div>`;
      return;
    }
    renderCardDrawer();
  }

  function renderCardDrawer() {
    const c = state.cardDetail;
    if (!c) return;
    const drawer = $("#card-drawer");
    const badges = [
      `<span class="pill ${statusClass(c.status)}">${esc(c.status)}</span>`,
      `<span class="pill kind-${esc(c.kind)}">${esc(c.kind)}</span>`,
      c.review_lease_active ? `<span class="pill inreview">in review · ${esc(c.review_owner ? c.review_owner.handle : "")}</span>` : "",
      c.lease_active && c.owner ? `<span class="pill claimed">claimed · ${esc(c.owner.handle)}</span>` : "",
      c.is_blocked ? `<span class="pill status-Blocked">blocked by dep</span>` : "",
      (c.labels || []).map((l) => `<span class="pill label">${esc(l)}</span>`).join(""),
    ].filter(Boolean).join("");

    const tabs = [
      ["overview", "Overview", ""],
      ["provenance", "Provenance", ""],
      ["discussion", "Discussion", c.comments ? c.comments.length : 0],
      ["attempts", "Attempts", c.attempts ? c.attempts.length : 0],
      ["artifacts", "Artifacts", c.artifacts ? c.artifacts.length : 0],
      ["graph", "Graph", ""],
      ["timeline", "Timeline", c.events ? c.events.length : 0],
    ];

    drawer.innerHTML = `
      <div class="drawer-head">
        <div class="title-wrap">
          <h2>#${c.id} ${esc(c.title)}</h2>
          <div class="meta-row">${badges}<span class="faint" style="font-size:11.5px">updated ${timeAgo(c.updated_at)}</span></div>
        </div>
        <button class="icon-btn" data-action="close-card" aria-label="Close">✕</button>
      </div>
      <div class="drawer-actions" id="card-actions">${cardActions(c)}</div>
      <div class="drawer-body">
        <div class="tabs">${tabs.map(([k, label, n]) => `<button class="tab ${state.drawerTab === k ? "active" : ""}" data-action="drawer-tab" data-tab="${k}">${label}${n ? `<span class="n">${n}</span>` : ""}</button>`).join("")}</div>
        <div id="drawer-tab-content">${renderDrawerTab(c)}</div>
      </div>`;
    bindActions(drawer);
    if (state.drawerTab === "graph") loadCardGraph(c.id);
  }

  function cardActions(c) {
    const btns = [];
    const human = isHuman();
    const mine = state.whoami && c.owner_id === state.whoami.id && c.lease_active;
    const myReview = state.whoami && c.review_owner_id === state.whoami.id && c.review_lease_active;
    if (human) {
      if (c.status === "Backlog" && (c.kind === "task" || c.kind === "bug")) btns.push(`<button class="btn btn-sm btn-ok" data-action="approve-card">Approve → Pending</button>`);
      if ((c.kind === "idea" || c.kind === "question") && c.status !== "Promoted") btns.push(`<button class="btn btn-sm" data-action="promote-idea">Promote to task</button>`);
    }
    if (c.status === "Pending" && c.is_claimable) btns.push(`<button class="btn btn-sm" data-action="claim-work">Claim (start work)</button>`);
    if (c.status === "Pending Review" && !c.review_lease_active) btns.push(`<button class="btn btn-sm" data-action="claim-review">Claim review</button>`);
    if (c.status === "Needs Improvement" && state.whoami && c.builder_actor_id === state.whoami.id) btns.push(`<button class="btn btn-sm" data-action="claim-improvement">Resume improvement</button>`);
    if (mine) {
      btns.push(`<button class="btn btn-sm btn-ok" data-action="finish-work" data-status="succeeded">Finish: succeeded</button>`);
      btns.push(`<button class="btn btn-sm btn-danger" data-action="finish-work" data-status="failed">Finish: failed</button>`);
      btns.push(`<button class="btn btn-sm btn-ghost" data-action="release-claim">Release</button>`);
    }
    if (myReview) {
      btns.push(`<button class="btn btn-sm btn-ok" data-action="finish-review" data-status="verified">Verify → Done</button>`);
      btns.push(`<button class="btn btn-sm btn-warn" data-action="finish-review" data-status="needs_improvement">Needs improvement</button>`);
      btns.push(`<button class="btn btn-sm btn-ghost" data-action="release-claim">Release review</button>`);
    }
    if (human || mine) {
      btns.push(`<button class="btn btn-sm btn-ghost" data-action="edit-card">Edit</button>`);
      if (!["Done", "Cancelled", "Promoted"].includes(c.status)) btns.push(`<button class="btn btn-sm btn-ghost" data-action="block-card">Block</button>`);
      if (!["Done", "Cancelled"].includes(c.status)) btns.push(`<button class="btn btn-sm btn-ghost" data-action="cancel-card">Cancel</button>`);
    }
    const manager = human || (state.whoami && state.whoami.role === "planner");
    if (manager && c.status === "Done" && c.integration) {
      const st = c.integration.status;
      if (st === "pending") {
        btns.push(`<button class="btn btn-sm btn-ok" data-action="integrate-card">Integrate (${esc(c.integration.branch || "branch")} → ${esc(c.integration.target_branch || "target")})</button>`);
        btns.push(`<button class="btn btn-sm btn-ghost" data-action="reject-integration">Reject integration</button>`);
      } else if (["failed", "conflict", "protected_path_violation"].includes(st)) {
        btns.push(`<button class="btn btn-sm btn-warn" data-action="integrate-card">Retry integration</button>`);
      }
    }
    if (human) {
      if (c.status === "Blocked") btns.push(`<button class="btn btn-sm btn-ghost" data-action="unblock-card">Unblock</button>`);
      btns.push(`<button class="btn btn-sm btn-ghost" data-action="override-card">Override status…</button>`);
    }
    if (!btns.length) return `<span class="faint" style="font-size:12px">No actions available for your actor (${state.whoami ? esc(state.whoami.handle) : "not signed in"}).</span>`;
    return btns.join("");
  }

  function renderDrawerTab(c) {
    if (state.drawerTab === "provenance") return renderProvenanceTab(c);
    if (state.drawerTab === "discussion") return renderDiscussion(c);
    if (state.drawerTab === "attempts") return renderAttempts(c);
    if (state.drawerTab === "artifacts") return renderArtifacts(c);
    if (state.drawerTab === "graph") return `<div id="card-graph-box" class="graph-wrap"><div class="empty">Loading graph…</div></div>`;
    if (state.drawerTab === "timeline") return renderTimeline(c);
    return renderOverview(c);
  }

  function renderOverview(c) {
    const parent = c.parent_card ? `<a href="#/card/${c.parent_card.id}" data-action="open-card" data-id="${c.parent_card.id}">#${c.parent_card.id} ${esc(c.parent_card.title)}</a>` : `<span class="faint">—</span>`;
    const children = (c.children || []).length
      ? `<div class="list">${c.children.map((ch) => `<div class="list-item" data-action="open-card" data-id="${ch.id}"><div class="row"><b>#${ch.id} ${esc(ch.title)}</b><span class="grow"></span><span class="pill ${statusClass(ch.status)}">${esc(ch.status)}</span></div></div>`).join("")}</div>`
      : `<span class="faint">None</span>`;
    const blockers = (c.blockers || []).length
      ? c.blockers.map((b) => `<span class="pill ${b.done ? "status-Done" : "status-Blocked"}">${b.done ? "✓" : "⛔"} #${b.id} ${esc(b.title)}</span>`).join(" ")
      : `<span class="faint">None</span>`;
    const links = [];
    ((c.edges || {}).outgoing || []).concat((c.edges || {}).incoming || []).forEach((e) => {
      if (["needs", "blocks", "blocked_by", "related", "duplicate_of", "derived_from", "promoted_from", "promoted_to", "supersedes", "planned_by", "integrated_as"].includes(e.kind) && e.node) {
        links.push(`<span class="pill">${esc(e.kind)} → ${esc(e.node.type)} #${e.node.id} ${esc(e.node.title || "")}</span>`);
      }
    });
    const lin = lineageOf(c);
    const v = c.verification || {};
    const vBox = (c.verifications || []).length
      ? `<div class="list">${c.verifications.slice().reverse().map((x) => `<div class="box"><div class="box-head"><span class="pill ${x.result === "verified" ? "status-Done" : (x.result === "override" ? "status-Promoted" : "status-NeedsImprovement")}">${esc(x.result)}</span><b>${esc(x.reviewer ? x.reviewer.handle : "reviewer")}</b><span class="grow"></span><span class="faint" style="font-size:11.5px">${timeAgo(x.created_at)}</span></div><div class="prose">${md(x.evidence)}</div></div>`).join("")}</div>`
      : `<span class="faint">No verification outcomes yet.</span>`;
    return `
      <div class="section"><h3>Description</h3><div class="prose">${md(c.description) || `<span class="faint">No description.</span>`}</div></div>
      <div class="section"><h3>Acceptance criteria</h3><div class="prose">${md(c.acceptance_criteria) || `<span class="faint">Missing (required before Pending).</span>`}</div></div>
      <div class="section"><h3>Verification instructions</h3><div class="prose">${md(c.verification_instructions) || `<span class="faint">Missing (required before Pending).</span>`}</div></div>
      ${c.result_summary ? `<div class="section"><h3>Result summary</h3><div class="prose">${md(c.result_summary)}</div></div>` : ""}
      <div class="section"><h3>Provenance</h3>
        <dl class="kv">
          <dt>Card origin</dt><dd>${lineageChips(lin) || `<span class="faint">created directly</span>`}</dd>
          <dt>Project origin</dt><dd>${c.project && c.project.origin_idea ? `<span class="pill">idea #${c.project.origin_idea.id}</span> ${esc(c.project.origin_idea.title || "")}` : `<span class="faint">created directly</span>`}</dd>
          <dt>Planned by</dt><dd>${(((c.edges || {}).outgoing || []).filter((e) => e.kind === "planned_by").map((e) => `<a href="#/card/${e.node.id}" data-action="open-card" data-id="${e.node.id}">plan card #${e.node.id} ${esc(e.node.title || "")}</a>`).join(" ")) || `<span class="faint">—</span>`}</dd>
          <dt>Attempts</dt><dd>${(c.attempts || []).length ? c.attempts.map((a) => `<span class="pill">${esc(a.kind)} #${a.id} ${esc(a.status)} · ${esc(a.actor ? a.actor.handle : "?")}${a.model ? " · " + esc(a.model) : ""} · ${fmtNum((a.prompt_tokens || 0) + (a.completion_tokens || 0))} billed tok (${fmtNum(a.completion_tokens || 0)} generated)</span>`).join(" ") : `<span class="faint">none</span>`}</dd>
          <dt>Changes</dt><dd>${(c.artifacts || []).filter((a) => a.kind === "diff" || a.kind === "workspace").map((a) => `<a href="/api/artifacts/${a.id}/download" target="_blank" rel="noopener">${esc(a.filename)}</a> <span class="faint">${fmtBytes(a.size_bytes)}</span>`).join(" · ") || `<span class="faint">no workspace artifacts yet</span>`}</dd>
          <dt>Verification</dt><dd>${(c.verifications || []).length ? c.verifications.slice().reverse().map((v) => `<span class="pill ${v.result === "verified" ? "status-Done" : (v.result === "override" ? "status-Promoted" : "status-NeedsImprovement")}">${esc(v.result)} · ${esc(v.reviewer ? v.reviewer.handle : "?")}</span>`).join(" ") : `<span class="faint">not verified yet</span>`}</dd>
          <dt>Cost</dt><dd>${fmtNum((c.attempts || []).reduce((n, a) => n + (a.prompt_tokens || 0) + (a.completion_tokens || 0), 0))} billed tokens (${fmtNum((c.attempts || []).reduce((n, a) => n + (a.completion_tokens || 0), 0))} generated) · $${((c.attempts || []).reduce((n, a) => n + Number(a.cost_usd || 0), 0)).toFixed(4)}</dd>
          <dt>Integration</dt><dd>${c.integration ? `<span class="pill ${integrationStatusClass(c.integration.status)}">${esc(integrationStatusLabel(c.integration.status))}</span> <span class="faint mono" style="font-size:11.5px">${c.integration.branch ? esc(c.integration.branch) + " → " + esc(c.integration.target_branch || "target") : ""}${c.integration.commit_sha ? " · " + esc(String(c.integration.commit_sha).slice(0, 12)) : ""}${c.integration.error ? " · " + esc(c.integration.error) : ""}</span>${(c.integration.files_changed || []).length ? `<div style="margin-top:4px">${protectedFileChips(c.integration.files_changed, (c.project && c.project.protected_paths) || [])}</div>` : ""}` : `<span class="faint">—</span>`}</dd>
        </dl>
        <div class="row" style="margin-top:8px"><button class="btn btn-xs btn-ghost" data-action="drawer-tab" data-tab="provenance">Open provenance timeline →</button></div>
      </div>
      <div class="section"><h3>Details</h3>
        <dl class="kv">
          <dt>Board</dt><dd>${esc(c.board ? c.board.name : "")} · ${esc(c.project ? c.project.name : "")}</dd>
          <dt>Parent</dt><dd>${parent}</dd>
          <dt>Created by</dt><dd>${esc(c.created_by_handle || (c.created_by != null ? "actor #" + c.created_by : "—"))} · ${timeAgo(c.created_at)}</dd>
          <dt>Builder</dt><dd>${c.builder ? esc(c.builder.handle) : `<span class="faint">—</span>`}${c.builder_session_id ? ` <span class="mono faint">session ${esc(c.builder_session_id)}</span>` : ""}</dd>
          <dt>Owner</dt><dd>${c.owner ? esc(c.owner.handle) : "—"}${c.lease_active ? ` <span class="faint">lease until ${fmtTime(c.lease_expires_at)}</span>` : ""}</dd>
          <dt>Reviewer</dt><dd>${c.review_owner ? esc(c.review_owner.handle) : "—"}${c.review_lease_active ? ` <span class="faint">lease until ${fmtTime(c.review_lease_expires_at)}</span>` : ""}</dd>
          <dt>Priority</dt><dd>${c.priority}</dd>
          <dt>Dependencies</dt><dd>${blockers}</dd>
          <dt>Links</dt><dd>${links.length ? links.join(" ") : `<span class="faint">None</span>`}</dd>
        </dl>
      </div>
      <div class="section"><h3>Add link / dependency</h3>
        <div class="row">
          <select id="link-kind" style="background:var(--bg);border:1px solid var(--border);border-radius:7px;padding:6px 8px">
            <option value="needs">needs (blocked by)</option><option value="blocks">blocks</option><option value="related">related</option><option value="duplicate_of">duplicate of</option><option value="derived_from">derived from</option>
          </select>
          <input id="link-target" type="number" min="1" placeholder="target card id" style="background:var(--bg);border:1px solid var(--border);border-radius:7px;padding:6px 8px;width:130px">
          <button class="btn btn-sm" data-action="add-link">Add link</button>
        </div>
      </div>
      ${(c.children || []).length ? `<div class="section"><h3>Children (${c.children.length})</h3>${children}</div>` : ""}
      <div class="section"><h3>Verification history</h3>${vBox}</div>`;
  }

  function renderProvenanceTab(c) {
    const patterns = (c.project && c.project.protected_paths) || [];
    const lin = lineageOf(c);
    const plannedBy = (((c.edges || {}).outgoing || []).filter((e) => e.kind === "planned_by" && e.node));
    const workAttempts = (c.attempts || []).filter((a) => a.kind === "work" || a.kind === "improvement").slice().sort((a, b) => a.id - b.id);
    const reviewAttempts = (c.attempts || []).filter((a) => a.kind === "review").slice().sort((a, b) => a.id - b.id);
    const verifications = (c.verifications || []).slice().sort((a, b) => a.id - b.id);
    const integrations = ((c.integrations && c.integrations.length) ? c.integrations : (c.integration ? [c.integration] : [])).slice().sort((a, b) => a.id - b.id);
    const totalTokens = (c.attempts || []).reduce((n, a) => n + (a.prompt_tokens || 0) + (a.completion_tokens || 0), 0);
    const totalPrompt = (c.attempts || []).reduce((n, a) => n + (a.prompt_tokens || 0), 0);
    const totalCompletion = (c.attempts || []).reduce((n, a) => n + (a.completion_tokens || 0), 0);
    const totalCost = (c.attempts || []).reduce((n, a) => n + Number(a.cost_usd || 0), 0);
    const stage = (key, title, icon, body, extraClass) => `<li class="prov-stage ${extraClass || ""}" data-stage="${key}"><div class="prov-rail"><span class="prov-dot">${icon}</span></div><div class="prov-card"><div class="prov-stage-head"><b>${esc(title)}</b></div>${body}</div></li>`;

    const ownIdeasHtml = lin.ownIdeas.length
      ? `<div class="list">${lin.ownIdeas.map((idea) => {
          const rel = idea.kinds.includes("promoted_from") ? (lin.split ? "split from idea" : "promoted from idea") : "derived from idea (planning request)";
          return `<div class="row"><span class="pill lineage-idea" data-lineage="idea">idea #${idea.id}</span><b>${esc(idea.title)}</b><span class="faint" style="font-size:12px">${rel}</span></div>`;
        }).join("")}</div>`
      : `<div>Created directly (no card-level idea origin).</div>`;
    const originBadges = [
      lin.split ? `<span class="pill lineage-split" data-lineage="split">idea split</span>` : "",
      lin.autoIntake ? `<span class="pill lineage-intake" data-lineage="intake">planner intake</span>` : "",
    ].filter(Boolean).join(" ");
    const siblingIdeaId = lin.ownIdeas.length ? lin.ownIdeas[0].id : (lin.siblings.length && c.lineage && c.lineage.idea ? c.lineage.idea.id : null);
    const siblingsHtml = lin.siblings && lin.siblings.length
      ? `<div class="prov-meta" data-lineage="siblings" style="margin-top:5px">Derived from idea${siblingIdeaId != null ? ` #${siblingIdeaId}` : ""} - sibling cards (${lin.siblings.length}):</div><div class="list">${lin.siblings.map((s) => `<div class="row"><span class="pill ${statusClass(s.status)}">${esc(s.status)}</span><a href="#/card/${s.id}" data-action="open-card" data-id="${s.id}">#${s.id} ${esc(s.title)}</a><span class="pill">${esc(s.kind)}</span></div>`).join("")}</div>`
      : "";
    const originBody = `
      ${ownIdeasHtml}
      ${siblingsHtml}
      ${originBadges ? `<div class="row" style="margin-top:5px">${originBadges}</div>` : ""}
      ${lin.rationale ? `<div class="prov-meta">rationale: ${esc(lin.rationale)}</div>` : ""}
      ${lin.projectOrigin ? `<div class="prov-meta">Project origin: <span class="pill lineage-project-origin" data-lineage="project-origin">idea #${lin.projectOrigin.id}</span> ${esc(lin.projectOrigin.title)}</div>` : ""}
      <div class="prov-meta">created by <b>${esc(lin.createdBy)}</b> · ${fmtTime(c.created_at)}</div>`;

    const planBits = [];
    if (plannedBy.length) {
      planBits.push(`<div class="list">${plannedBy.map((e) => `<div class="row"><span class="pill kind-plan">plan</span><a href="#/card/${e.node.id}" data-action="open-card" data-id="${e.node.id}" data-lineage="plan">#${e.node.id} ${esc(e.node.title || "")}</a></div>`).join("")}</div><div class="faint" style="font-size:12px;margin-top:4px">Planned by a planner agent; plan review is tracked on the plan card.</div>`);
    }
    if (lin.planFor.length) {
      planBits.push(`<div class="prov-meta">Plan card for project ${lin.planFor.map((p) => `#${p.id} ${esc(p.title)}`).join(", ")}</div>`);
    }
    if (lin.planReq) {
      const reqLabel = lin.planReq.type === "idea_plan_requested" ? "Idea planning request" : "Plan requested";
      planBits.push(`<div class="prov-meta" data-lineage="plan-request">${reqLabel}${lin.planReq.actor ? ` by <b>${esc(lin.planReq.actor.handle)}</b>` : ""} · ${fmtTime(lin.planReq.created_at)}</div>`);
    }
    if (lin.autoIntake) {
      planBits.push(`<div class="prov-meta" data-lineage="intake-detail">Planner auto-intake: planner picked this up from the Ideas inbox${lin.plannerReq && lin.plannerReq.actor ? ` (${esc(lin.plannerReq.actor.handle)})` : ""}.</div>`);
    }
    const planningBody = planBits.length
      ? planBits.join("")
      : `<span class="faint">No plan-card provenance (created manually or via idea promotion).</span>`;

    const workBody = workAttempts.length
      ? `<div class="list">${workAttempts.map((a) => {
          const tr = (a.transcript_artifacts || [])[0];
          const changes = (a.artifacts || []).filter((x) => x.kind === "diff" || x.kind === "workspace");
          return `<div class="box prov-attempt">
            <div class="box-head"><span class="pill">${esc(a.kind)}</span><b>Attempt #${a.id}</b><span class="pill ${a.status === "succeeded" ? "status-Done" : (a.status === "failed" ? "status-Blocked" : "")}">${esc(a.status)}</span><span class="muted" style="font-size:12px">${esc(a.actor ? a.actor.handle : "actor #" + a.actor_id)}</span><span class="grow"></span><span class="faint" style="font-size:11.5px">${fmtTime(a.started_at)}${a.ended_at ? " → " + fmtTime(a.ended_at) : ""}</span></div>
            <div class="prov-meta">${a.model ? `model <b>${esc(a.model)}</b> · ` : ""}${a.session_id ? `session <span class="mono">${esc(a.session_id)}</span> · ` : ""}<span title="prompt tokens are the full context re-sent every step (parallel prefill); completion tokens are generated">${fmtNum((a.prompt_tokens || 0) + (a.completion_tokens || 0))} billed tokens (${fmtNum(a.prompt_tokens || 0)} prompt + ${fmtNum(a.completion_tokens || 0)} generated)</span> · $${Number(a.cost_usd || 0).toFixed(4)}${a.steps ? ` · ${a.steps} steps` : ""}${a.parent_attempt_id ? ` · resumed from #${a.parent_attempt_id}` : ""}</div>
            ${a.summary ? `<div class="prose" style="margin-top:4px">${md(a.summary)}</div>` : ""}
            ${a.error ? `<div style="color:var(--danger);font-size:12px;margin-top:4px">error: ${esc(a.error)}</div>` : ""}
            <div class="row" style="margin-top:6px">
              ${tr ? `<button class="btn btn-xs" data-action="view-transcript" data-attempt-id="${a.id}">View transcript</button>` : `<span class="faint" style="font-size:12px">no transcript uploaded</span>`}
              ${changes.map((art) => `<a class="btn btn-xs btn-ghost" href="/api/artifacts/${art.id}/download" target="_blank" rel="noopener">${esc(art.filename)} · ${fmtBytes(art.size_bytes)}</a>`).join("")}
            </div>
          </div>`;
        }).join("")}</div>`
      : `<span class="faint">No work attempts yet.</span>`;

    const reviewBody = (verifications.length || reviewAttempts.length)
      ? `<div class="list">
          ${verifications.map((v) => `<div class="box prov-verify"><div class="box-head"><span class="pill ${v.result === "verified" ? "status-Done" : (v.result === "override" ? "status-Promoted" : "status-NeedsImprovement")}">${esc(v.result)}</span><b>${esc(v.reviewer ? v.reviewer.handle : "reviewer")}</b><span class="grow"></span><span class="faint" style="font-size:11.5px">${fmtTime(v.created_at)}</span></div><div class="prose">${md(v.evidence || "")}</div></div>`).join("")}
          ${reviewAttempts.map((a) => `<div class="box"><div class="box-head"><span class="pill">review</span><b>Attempt #${a.id}</b><span class="pill ${a.status === "verified" ? "status-Done" : (a.status === "needs_improvement" ? "status-NeedsImprovement" : "")}">${esc(a.status)}</span><span class="muted" style="font-size:12px">${esc(a.actor ? a.actor.handle : "actor #" + a.actor_id)}</span><span class="grow"></span><span class="faint" style="font-size:11.5px">${fmtNum((a.prompt_tokens || 0) + (a.completion_tokens || 0))} billed tok (${fmtNum(a.completion_tokens || 0)} generated)${a.steps ? " · " + a.steps + " steps" : ""}</span></div>${a.summary ? `<div class="prose">${md(a.summary)}</div>` : ""}${(a.transcript_artifacts || [])[0] ? `<div class="row" style="margin-top:5px"><button class="btn btn-xs" data-action="view-transcript" data-attempt-id="${a.id}">View transcript</button></div>` : ""}</div>`).join("")}
        </div>`
      : `<span class="faint">Not reviewed yet.</span>`;

    const integrationBody = integrations.length
      ? `<div class="list">${integrations.slice().reverse().map((ig) => {
          const files = ig.files_changed || [];
          const protHits = files.filter((f) => isProtectedPath(f, patterns));
          return `<div class="box prov-integration ${isProblemIntegration(ig.status) ? "problem" : ""}">
            <div class="box-head"><span class="pill ${integrationStatusClass(ig.status)}">${esc(integrationStatusLabel(ig.status))}</span><span class="pill">${esc(ig.policy || "human_approval")}</span><span class="grow"></span><span class="faint" style="font-size:11.5px">${timeAgo(ig.created_at)}${ig.integrated_at ? " · integrated " + timeAgo(ig.integrated_at) : ""}</span></div>
            <div class="prov-meta">${ig.branch ? `<span class="mono">${esc(ig.branch)}${ig.target_branch ? " → " + esc(ig.target_branch) : ""}</span>` : "branch not created yet"}${ig.commit_sha ? ` · commit <span class="mono">${esc(String(ig.commit_sha).slice(0, 12))}</span>` : ""}${ig.diff_sha256 ? ` · diff <span class="mono">${esc(String(ig.diff_sha256).slice(0, 12))}</span>` : ""}</div>
            ${ig.error ? `<div class="integration-error">${esc(ig.error)}</div>` : ""}
            <div class="row" style="margin-top:4px"><span class="faint" style="font-size:12px">Files (${files.length})</span> ${protectedFileChips(files, patterns)}</div>
            ${protHits.length ? `<div class="protected-callout">🔒 Protected paths modified: ${protHits.map((f) => `<span class="file-chip protected">${esc(f)}</span>`).join(" ")}</div>` : ""}
          </div>`;
        }).join("")}</div>`
      : `<span class="faint">No integration record yet (created when a fresh review verifies the card).</span>`;

    const costBody = `
      <div class="prov-meta"><b>${fmtNum(totalTokens)}</b> billed tokens (${fmtNum(totalPrompt)} prompt re-sent + ${fmtNum(totalCompletion)} generated) · <b>$${totalCost.toFixed(4)}</b> estimated cost across ${(c.attempts || []).length} attempt(s)</div>
      ${(c.attempts || []).length ? `<div class="list" style="margin-top:6px">${(c.attempts || []).slice().sort((a, b) => a.id - b.id).map((a) => `<div class="row prov-meta"><span class="pill">${esc(a.kind)} #${a.id}</span><span>${esc(a.actor ? a.actor.handle : "actor")}</span><span>${fmtNum((a.prompt_tokens || 0) + (a.completion_tokens || 0))} billed tok (${fmtNum(a.prompt_tokens || 0)}p + ${fmtNum(a.completion_tokens || 0)}g)</span><span>$${Number(a.cost_usd || 0).toFixed(4)}</span>${a.model ? `<span class="faint">${esc(a.model)}</span>` : ""}</div>`).join("")}</div>` : ""}`;

    return `<div class="prov-summary"><span class="faint">Origin → Plan → Work → Review → Integration → Cost</span></div>
      <ol class="prov-timeline">
        ${stage("origin", "Origin", "◉", originBody)}
        ${stage("planning", "Planning", "◇", planningBody)}
        ${stage("work", "Work", "⚙", workBody)}
        ${stage("review", "Review", "✓", reviewBody)}
        ${stage("integration", "Integration", "⇄", integrationBody, integrations.some((ig) => isProblemIntegration(ig.status)) ? "problem" : "")}
        ${stage("cost", "Cost", "$", costBody)}
      </ol>`;
  }

  function renderDiscussion(c) {
    const comments = c.comments || [];
    const roots = comments.filter((x) => !x.reply_to);
    const childrenOf = (id) => comments.filter((x) => x.reply_to === id);
    const renderOne = (x, depth) => `
      <div class="comment ${depth ? "reply" : ""}">
        <div class="comment-head"><b>${esc(x.author ? x.author.handle : "actor")}</b><span>${timeAgo(x.created_at)}</span><span class="grow"></span><button class="btn btn-xs btn-ghost" data-action="reply-comment" data-id="${x.id}">Reply</button></div>
        <div class="comment-body">${md(x.body)}</div>
        ${childrenOf(x.id).map((ch) => renderOne(ch, depth + 1)).join("")}
      </div>`;
    return `
      <div class="section">
        <h3>Threaded discussion (${comments.length})</h3>
        ${roots.length ? roots.map((r) => renderOne(r, 0)).join("") : `<div class="empty">No comments yet. Discuss ideas, questions, or review findings here.</div>`}
      </div>
      <div class="section box">
        <div class="field"><label id="comment-label">Add comment</label><textarea id="comment-body" placeholder="Write a comment…"></textarea></div>
        <div class="row" style="margin-top:8px"><span id="reply-indicator" class="faint" style="font-size:12px"></span><span class="grow"></span><button class="btn btn-sm" data-action="post-comment">Post comment</button></div>
      </div>`;
  }

  function renderAttempts(c) {
    const attempts = c.attempts || [];
    if (!attempts.length) return `<div class="empty">No attempts yet. Work, improvement, and review attempts appear here with transcripts and artifacts.</div>`;
    return `<div class="list">${attempts.slice().reverse().map((a) => {
      const statusCls = a.status === "succeeded" || a.status === "verified" ? "status-Done" : (a.status === "failed" ? "status-Blocked" : (a.status === "needs_improvement" ? "status-NeedsImprovement" : (a.status === "running" ? "status-InProgress" : "")));
      const tr = (a.transcript_artifacts || [])[0];
      return `<div class="box">
        <div class="box-head">
          <span class="pill">${esc(a.kind)}</span>
          <b>Attempt #${a.id}</b>
          <span class="pill ${statusCls}">${esc(a.status)}</span>
          <span class="muted" style="font-size:12px">${esc(a.actor ? a.actor.handle : "actor #" + a.actor_id)}</span>
          <span class="grow"></span>
          <span class="faint" style="font-size:11.5px">${timeAgo(a.started_at)}${a.ended_at ? " → " + timeAgo(a.ended_at) : ""}</span>
        </div>
        <div class="row" style="font-size:12px;color:var(--text-dim);margin-bottom:6px">
          ${a.model ? `<span>model ${esc(a.model)}</span>` : ""}
          ${a.session_id ? `<span class="mono">session ${esc(a.session_id)}</span>` : ""}
          <span>tokens: ${fmtNum(a.prompt_tokens)} prompt (billed, re-sent each step) + ${fmtNum(a.completion_tokens)} completion (generated)</span>
          ${a.cost_usd ? `<span>$${Number(a.cost_usd).toFixed(4)}</span>` : ""}
          ${a.steps ? `<span>${a.steps} steps</span>` : ""}
          ${a.parent_attempt_id ? `<span>resumed from #${a.parent_attempt_id}</span>` : ""}
        </div>
        ${a.summary ? `<div class="prose" style="margin-bottom:6px">${md(a.summary)}</div>` : ""}
        ${a.error ? `<div class="faint" style="color:var(--danger);font-size:12.5px;margin-bottom:6px">error: ${esc(a.error)}</div>` : ""}
        <div class="row">
          ${tr ? `<button class="btn btn-xs" data-action="view-transcript" data-attempt-id="${a.id}">View transcript</button> <a class="btn btn-xs btn-ghost" href="/api/artifacts/${tr.id}/download" target="_blank" rel="noopener">Download JSONL</a>` : `<span class="faint" style="font-size:12px">no transcript uploaded</span>`}
          ${(a.artifacts || []).length ? `<span class="faint" style="font-size:12px">${a.artifacts.length} artifact(s)</span>` : ""}
        </div>
      </div>`;
    }).join("")}</div>`;
  }

  function renderArtifacts(c) {
    const arts = c.artifacts || [];
    if (!arts.length) return `<div class="empty">No artifacts yet.</div>`;
    return `<div class="art-list">${arts.map((a) => `<div class="art-item">
      <span class="pill">${esc(a.kind)}</span>
      <span class="grow"><b>${esc(a.filename)}</b> <span class="faint">${fmtBytes(a.size_bytes)}${a.sha256 ? " · sha256 " + esc(a.sha256.slice(0, 12)) + "…" : ""}</span></span>
      <a class="btn btn-xs btn-ghost" href="/api/artifacts/${a.id}/download" target="_blank" rel="noopener">Open</a>
    </div>`).join("")}</div>`;
  }

  function renderTimeline(c) {
    const events = c.events || [];
    if (!events.length) return `<div class="empty">No events.</div>`;
    return `<div>${events.slice().reverse().map((e) => `<div class="event-row"><span class="t">${fmtTime(e.created_at)}</span><span class="typ">${esc(e.type)}</span><span class="muted">${e.actor ? esc(e.actor.handle) : ""}</span><span class="faint" style="word-break:break-word">${esc(JSON.stringify(e.payload || {}).slice(0, 220))}</span></div>`).join("")}</div>`;
  }

  async function loadCardGraph(cardId) {
    const box = $("#card-graph-box");
    if (!box) return;
    try {
      const data = await api("GET", `/api/graph/neighborhood?root_type=card&root_id=${cardId}&depth=1&limit=80`);
      box.innerHTML = graphSvg(data);
      bindGraphClicks();
    } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
  }

  async function openTranscript(attemptId) {
    state.transcriptAttemptId = attemptId;
    state.transcript = null;
    modal(`Transcript — attempt #${attemptId}`, `<div class="empty">Loading transcript…</div>`, { wide: true });
    try {
      const data = await api("GET", `/api/attempts/${attemptId}/transcript`);
      state.transcript = data;
      renderTranscriptModal();
    } catch (e) {
      modal(`Transcript — attempt #${attemptId}`, `<div class="empty">${esc(e.message)}</div>`, { wide: true });
    }
  }

  function renderTranscriptModal() {
    const d = state.transcript;
    if (!d) return;
    const entries = d.entries || [];
    const meta = d.meta || {};
    const html = `
      <div class="row" style="margin-bottom:8px;font-size:12px;color:var(--text-dim);flex-wrap:wrap">
        <span class="pill">schema v${d.schema_version}</span>
        <span>${esc(d.summary || "")}</span>
        <span class="grow"></span>
        <a class="btn btn-xs btn-ghost" href="/api/artifacts/${d.artifact_id}/download" target="_blank" rel="noopener">Download JSONL</a>
      </div>
      <div class="faint mono" style="font-size:11px;margin-bottom:8px">model ${esc(meta.model || "?")} · harness ${esc(meta.harness || "?")} · session ${esc(meta.session_id || "?")} · sha256 ${esc((d.sha256 || "").slice(0, 16))}…</div>
      ${entries.map(renderTranscriptEntry).join("")}`;
    modal(`Transcript — attempt #${d.attempt_id}`, html, { wide: true });
  }

  function renderTranscriptEntry(e) {
    const t = e.type;
    if (t === "meta") {
      return `<div class="transcript-entry type-meta"><div class="te-head"><span class="te-role tool">meta</span><span class="faint">schema v${e.schema_version}</span></div><div class="te-body">${esc(JSON.stringify(e, null, 1))}</div></div>`;
    }
    if (t === "message") {
      return `<div class="transcript-entry type-message"><div class="te-head"><span class="te-role ${esc(e.role)}">${esc(e.role)}</span></div><div class="te-body md">${md(e.content || "")}</div></div>`;
    }
    if (t === "reasoning") {
      return `<div class="transcript-entry type-reasoning"><div class="te-head"><span class="te-role reasoning">thinking</span><span class="faint" style="font-size:11px">model reasoning trace</span></div><details class="te-body md" open><summary style="cursor:pointer;color:var(--text-dim);font-size:11.5px;margin-bottom:4px">Thinking trace</summary>${md(e.content || "")}</details></div>`;
    }
    if (t === "tool_call") {
      return `<div class="transcript-entry type-tool_call"><div class="te-head"><span class="te-role tool">tool call</span><b>${esc(e.name || "")}</b><span class="faint mono">${esc(e.id || "")}</span></div><div class="te-body">${esc(JSON.stringify(e.arguments || {}, null, 1))}</div></div>`;
    }
    if (t === "tool_result") {
      const head = `<span class="te-role tool">tool result</span><span class="pill ${e.ok ? "status-Done" : "status-Blocked"}">${e.ok ? "ok" : "error"}</span>${e.name ? `<b>${esc(e.name)}</b>` : ""}<span class="faint mono">${esc(e.tool_call_id || "")}</span>${e.truncated ? `<span class="truncated-note">truncated</span>` : ""}${e.output_artifact ? `<a class="btn btn-xs btn-ghost" href="/api/artifacts?ref=${encodeURIComponent(e.output_artifact)}" target="_blank" rel="noopener">artifact: ${esc(e.output_artifact)}</a>` : ""}`;
      return `<div class="transcript-entry type-tool_result"><div class="te-head">${head}</div><div class="te-body">${esc(e.error || e.output || "")}</div></div>`;
    }
    if (t === "result") {
      return `<div class="transcript-entry type-result"><div class="te-head"><span class="te-role assistant">result</span></div><div class="te-body">${esc(JSON.stringify(e.result || {}, null, 1))}</div></div>`;
    }
    if (t === "error") {
      return `<div class="transcript-entry type-error"><div class="te-head"><span class="te-role tool" style="color:var(--danger)">error</span></div><div class="te-body">${esc(e.message || "")}</div></div>`;
    }
    if (t === "compaction") {
      const metaBits = [];
      if (e.tokens_before != null) metaBits.push(`tokens ${fmtNum(e.tokens_before)} → ${fmtNum(e.tokens_after)}`);
      if (e.model) metaBits.push(`model ${esc(e.model)}`);
      if (e.fallback) metaBits.push("deterministic fallback");
      if (e.preserved_recent_turns != null) metaBits.push(`kept ${e.preserved_recent_turns} recent turns`);
      return `<div class="transcript-entry type-compaction"><div class="te-head"><span class="te-role tool" style="color:var(--accent-2)">compaction</span><span class="faint">${metaBits.join(" · ")}</span></div><div class="te-body">${esc(e.summary || "")}</div></div>`;
    }
    return `<div class="transcript-entry type-event"><div class="te-head"><span class="te-role tool">event</span><b>${esc(e.name || "")}</b></div><div class="te-body">${esc(JSON.stringify(e, null, 1))}</div></div>`;
  }

  // ------------------------------------------------------------------ modals
  function modal(title, bodyHtml, opts) {
    opts = opts || {};
    const root = $("#modal-root");
    root.innerHTML = `<div class="modal-backdrop" data-modal-backdrop><div class="modal ${opts.wide ? "wide" : ""}" role="dialog" aria-modal="true">
      <div class="modal-head"><h3>${esc(title)}</h3><button class="icon-btn" data-action="close-modal" aria-label="Close">✕</button></div>
      <div class="modal-body">${bodyHtml}</div>
      ${opts.foot ? `<div class="modal-foot">${opts.foot}</div>` : ""}
    </div></div>`;
    bindActions(root);
    const backdrop = $("[data-modal-backdrop]", root);
    if (backdrop) backdrop.addEventListener("mousedown", (ev) => { if (ev.target === backdrop) closeModal(); });
  }
  function closeModal() { $("#modal-root").innerHTML = ""; }

  function formModal(title, fieldsHtml, onSubmit, opts) {
    opts = opts || {};
    modal(title, `<form id="modal-form" class="form-grid">${fieldsHtml}</form>`, {
      foot: `<button class="btn btn-ghost" data-action="close-modal">Cancel</button><button class="btn" id="modal-submit">${esc(opts.submitLabel || "Save")}</button>`,
    });
    const submit = async (ev) => {
      if (ev) ev.preventDefault();
      const btn = $("#modal-submit");
      if (btn) btn.disabled = true;
      try {
        await onSubmit();
      } catch (e) {
        toast(e.message, "err");
        if (btn) btn.disabled = false;
      }
    };
    $("#modal-form").addEventListener("submit", submit);
    $("#modal-submit").addEventListener("click", submit);
  }
  function fieldVal(name) { const el = $(`[name="${name}"]`); return el ? el.value.trim() : ""; }
  function fieldHtml(label, name, opts) {
    opts = opts || {};
    const input = opts.textarea
      ? `<textarea name="${name}" placeholder="${esc(opts.placeholder || "")}">${esc(opts.value || "")}</textarea>`
      : `<input name="${name}" type="${opts.type || "text"}" value="${esc(opts.value || "")}" placeholder="${esc(opts.placeholder || "")}" ${opts.required ? "required" : ""}>`;
    return `<div class="field"><label>${esc(label)}</label>${input}${opts.hint ? `<span class="hint">${esc(opts.hint)}</span>` : ""}</div>`;
  }

  // ------------------------------------------------------------------ actions
  function bindActions(root) {
    $all("[data-action]", root).forEach((el) => {
      if (el.dataset.bound) return;
      el.dataset.bound = "1";
      const handler = (ev) => {
        const action = el.dataset.action;
        if (action === "noop") return;
        if (action === "open-card") {
          if (ev.target.closest && ev.target.closest("a")) { /* let link work */ }
          ev.preventDefault();
          openCard(Number(el.dataset.id));
          return;
        }
        ev.preventDefault();
        handleAction(action, el, ev);
      };
      el.addEventListener("click", handler);
      if (el.getAttribute("role") === "button") el.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") handler(ev); });
    });
  }

  async function handleAction(action, el, ev) {
    try {
      switch (action) {
        case "close-card": closeCard(); return;
        case "close-modal": closeModal(); return;
        case "refresh-board": await renderBoard(); return;
        case "refresh-graph": await renderGraph(); return;
        case "copy-preview-url": {
          const url = el.dataset.url || "";
          try { await navigator.clipboard.writeText(url); } catch (_) { /* clipboard may be unavailable; still confirm the URL below */ }
          toast("Preview link copied: " + url, "ok");
          return;
        }
        case "refresh-status": await renderStatus(); return;
        case "refresh-integrate": await renderIntegrate(); return;
        case "integration-filter": state.integrationFilter = el.dataset.filter || "all"; localStorage.setItem("sb_integration_filter", state.integrationFilter); await renderIntegrate(); return;
        case "new-project": return openProjectForm();
        case "new-board": return openBoardForm();
        case "new-card": return openCardForm();
        case "new-idea": return openIdeaForm();
        case "new-actor": return openActorForm();
        case "demo-data": await api("POST", "/api/demo", {}); toast("Sample data loaded", "ok"); await loadProjects(); await route(); return;
        case "drawer-tab": state.drawerTab = el.dataset.tab; syncHash(); renderCardDrawer(); return;
        case "approve-card": await api("POST", `/api/cards/${state.cardId}/approve`, {}); toast("Approved → Pending", "ok"); await reloadCard(); await refreshUnderlying(); return;
        case "claim-work": { const r = await api("POST", `/api/cards/${state.cardId}/claim`, { lease_seconds: 1800, session_id: "ui-" + Date.now() }); localStorage.setItem("sb_claim_" + state.cardId, r.claim_token); toast("Claimed (claim token saved in this browser)", "ok"); await reloadCard(); await refreshUnderlying(); return; }
        case "claim-review": { const r = await api("POST", `/api/cards/${state.cardId}/claim-review`, { lease_seconds: 1800, session_id: "ui-review-" + Date.now() }); localStorage.setItem("sb_claim_" + state.cardId, r.claim_token); toast("Review claimed (token saved in this browser)", "ok"); await reloadCard(); await refreshUnderlying(); return; }
        case "claim-improvement": { const r = await api("POST", `/api/cards/${state.cardId}/claim-improvement`, { lease_seconds: 1800 }); localStorage.setItem("sb_claim_" + state.cardId, r.claim_token); toast("Resumed improvement (token saved in this browser)", "ok"); await reloadCard(); await refreshUnderlying(); return; }
        case "release-claim": return openReleaseForm();
        case "finish-work": return openFinishWorkForm(el.dataset.status);
        case "finish-review": return openFinishReviewForm(el.dataset.status);
        case "block-card": return openSimpleReason("Block card", "Reason", async (reason) => { await api("POST", `/api/cards/${state.cardId}/block`, { reason }); closeModal(); toast("Blocked", "ok"); await reloadCard(); await refreshUnderlying(); });
        case "unblock-card": await api("POST", `/api/cards/${state.cardId}/unblock`, {}); toast("Unblocked", "ok"); await reloadCard(); await refreshUnderlying(); return;
        case "cancel-card": return openSimpleReason("Cancel card", "Reason", async (reason) => { await api("POST", `/api/cards/${state.cardId}/cancel`, { reason }); closeModal(); toast("Cancelled", "ok"); await reloadCard(); await refreshUnderlying(); });
        case "override-card": return openOverrideForm();
        case "edit-card": return openEditCardForm();
        case "promote-idea": return openPromoteForm();
        case "post-comment": return postComment();
        case "reply-comment": return startReply(Number(el.dataset.id));
        case "add-link": return addLink();
        case "view-transcript": return openTranscript(Number(el.dataset.attemptId));
        case "graph-load": return loadGraphFromInput();
        case "search-run": return runSearch();
        case "search-reindex": { const r = await api("POST", "/api/search/reindex", {}); toast(`Reindexed: ${JSON.stringify(r)}`, "ok"); return; }
        case "rotate-token": return rotateToken(el);
        case "open-idea": return openIdea(Number(el.dataset.id));
        case "plan-project": return planProject(el.dataset.projectId ? Number(el.dataset.projectId) : state.projectId);
        case "edit-project-policy": return openEditProjectPolicy(Number(el.dataset.projectId || state.projectId));
        case "integrate-card": {
          const cid = Number(el.dataset.id || state.cardId);
          const r = await api("POST", `/api/cards/${cid}/integrate`, {});
          const ig = r.integration || {};
          toast(`Integration: ${ig.status}${ig.branch ? " · " + ig.branch : ""}${ig.error ? " · " + ig.error : ""}`, ig.status === "integrated" ? "ok" : "err");
          if (state.cardId === cid) await reloadCard();
          if (state.view === "integrate") await renderIntegrate();
          else if (state.view === "status") await renderStatus(); else if (state.view === "board") await renderBoard();
          return;
        }
        case "reject-integration": {
          const cid = Number(el.dataset.id || state.cardId);
          return openSimpleReason("Reject integration", "Reason", async (reason) => {
            await api("POST", `/api/cards/${cid}/reject-integration`, { reason });
            closeModal(); toast("Integration rejected", "ok");
            if (state.cardId === cid) await reloadCard();
            if (state.view === "integrate") await renderIntegrate();
            else if (state.view === "status") await renderStatus();
          });
        }
        case "ack-attention": {
          const key = el.dataset.key || "";
          if (!key) return;
          await api("POST", "/api/attention/ack", { key });
          toast("Attention item acknowledged", "ok");
          await renderStatus();
          return;
        }
        case "unblock-attention": {
          const cid = Number(el.dataset.id);
          await api("POST", `/api/cards/${cid}/unblock`, { reason: "unblocked from attention inbox" });
          toast(`Card #${cid} unblocked → Pending`, "ok");
          await renderStatus();
          return;
        }
        case "pause-project": return setProjectPaused(el.dataset.projectId ? Number(el.dataset.projectId) : state.projectId, true);
        case "resume-project": return setProjectPaused(el.dataset.projectId ? Number(el.dataset.projectId) : state.projectId, false);
        case "promote-idea-project": return openPromoteIdeaProjectForm();
        case "promote-idea-task": return openPromoteIdeaTaskForm();
        case "plan-idea": return planIdea();
        case "split-idea": return openSplitIdeaForm();
        case "add-split-row": { const rows = $("#split-rows"); if (rows) rows.insertAdjacentHTML("beforeend", splitTaskRowHtml()); return; }
        case "dismiss-idea": { await api("POST", `/api/ideas/${state.idea.id}/dismiss`, { reason: "dismissed from UI" }); closeModal(); toast("Idea dismissed", "ok"); if (state.view === "ideas") await renderIdeas(); return; }
        case "idea-comment": { const b = ($("#idea-comment-body") || {}).value || ""; if (!b.trim()) return; await api("POST", `/api/ideas/${state.idea.id}/comments`, { body: b }); await openIdea(state.idea.id); return; }
        default: toast("Unknown action: " + action, "err");
      }
    } catch (e) {
      toast(e.message || String(e), "err");
    }
  }

  async function openEditProjectPolicy(projectId) {
    let p;
    try { p = await api("GET", `/api/projects/${projectId}`); } catch (e) { toast(e.message, "err"); return; }
    formModal(`Project policy — ${p.name}`, `
      <div class="field"><label>Autonomy</label><select name="autonomy">
        ${["supervised", "semi_auto", "auto"].map((a) => `<option value="${a}" ${p.autonomy === a ? "selected" : ""}>${a}</option>`).join("")}
      </select></div>
      <div class="row">
        <label class="row" style="gap:6px"><input type="checkbox" name="plan_requires_approval" ${p.plan_requires_approval ? "checked" : ""} style="width:auto"> plan requires approval</label>
        <label class="row" style="gap:6px"><input type="checkbox" name="merge_requires_approval" ${p.merge_requires_approval ? "checked" : ""} style="width:auto"> merge requires approval</label>
      </div>
      ${fieldHtml("Max work attempts before quarantine", "max_work_attempts", { type: "number", value: String(p.max_work_attempts || 5) })}
      ${fieldHtml("Token budget — billed tokens: prompt (context re-sent each step) + completion (generated), summed over attempts; 0 = unlimited", "token_budget", { type: "number", value: String(p.token_budget || 0) })}
      <div class="field"><label>Notifications</label><select name="notify"><option value="none" ${p.notify !== "ntfy" ? "selected" : ""}>none</option><option value="ntfy" ${p.notify === "ntfy" ? "selected" : ""}>ntfy (high-severity attention only)</option></select></div>
      ${fieldHtml("Protected paths (comma separated)", "protected_paths", { value: (p.protected_paths || []).join(", ") })}
      ${fieldHtml("Test command", "test_command", { value: p.test_command || "" })}
      ${fieldHtml("Lint command", "lint_command", { value: p.lint_command || "" })}
      ${fieldHtml("Setup command", "setup_command", { value: p.setup_command || "" })}
    `, async () => {
      const payload = {
        autonomy: fieldVal("autonomy"),
        plan_requires_approval: $('[name="plan_requires_approval"]').checked,
        merge_requires_approval: $('[name="merge_requires_approval"]').checked,
        max_work_attempts: Number(fieldVal("max_work_attempts") || 5),
        token_budget: Number(fieldVal("token_budget") || 0),
        notify: fieldVal("notify"),
        protected_paths: fieldVal("protected_paths") ? fieldVal("protected_paths").split(",").map((s) => s.trim()).filter(Boolean) : [],
        test_command: fieldVal("test_command"), lint_command: fieldVal("lint_command"), setup_command: fieldVal("setup_command"),
      };
      await api("PATCH", `/api/projects/${projectId}`, payload);
      closeModal(); toast("Project policy updated", "ok"); await loadProjects(); if (state.view === "admin") await renderAdmin(); else if (state.view === "board") await renderBoard();
    }, { submitLabel: "Save policy" });
  }

  async function setProjectPaused(projectId, paused) {
    if (!projectId) { toast("Select a project first", "err"); return; }
    await api("POST", `/api/projects/${projectId}/${paused ? "pause" : "resume"}`, {});
    toast(paused ? "Project paused — workers will not claim its tasks" : "Project resumed", "ok");
    if (state.view === "board") await renderBoard();
    else if (state.view === "admin") await renderAdmin();
    else if (state.view === "status") await renderStatus();
  }

  async function planProject(projectId) {
    if (!projectId) { toast("Select a project first", "err"); return; }
    const r = await api("POST", `/api/projects/${projectId}/plan`, {});
    const card = r.plan_card;
    toast(r.created ? `Plan card #${card.id} created — planner agents will pick it up` : `Plan already requested: card #${card.id} (${card.status})`, "ok");
    if (state.view === "board") await renderBoard();
    else if (state.view === "admin") await renderAdmin();
    else if (state.view === "status") await renderStatus();
  }

  async function refreshUnderlying() {
    if (state.view === "board") await renderBoard();
    else if (state.view === "ideas") await renderIdeas();
  }

  // -- forms --
  function openLoginForm() {
    formModal("Sign in", `
      ${fieldHtml("Actor token", "token", { type: "password", placeholder: "sb_…", required: true, hint: "Tokens are issued by a maintainer; stored locally in this browser only." })}
      ${state.meta && state.meta.auth_mode === "none" ? `<div class="help">This server runs in local no-auth mode; leave empty to use the default actor.</div>` : ""}
    `, async () => {
      const token = fieldVal("token");
      state.token = token;
      localStorage.setItem("sb_token", token);
      const res = await fetch("/api/whoami", { headers: token ? { Authorization: "Bearer " + token } : { "X-Swarmboard-Actor": "operator" } });
      if (!res.ok) throw new Error("Invalid token");
      state.whoami = await res.json();
      closeModal(); renderIdentity(); await loadProjects(); await route(); toast("Signed in as " + state.whoami.handle, "ok");
    }, { submitLabel: "Sign in" });
  }

  function openProjectForm() {
    formModal("New project", `
      ${fieldHtml("Name", "name", { required: true, placeholder: "My Project" })}
      ${fieldHtml("Description", "description", { textarea: true })}
      ${fieldHtml("Repo path (local, on server)", "repo_path", { placeholder: "/srv/projects/my-project" })}
      ${fieldHtml("Repo URL (optional)", "repo_url", { placeholder: "https://github.com/me/my-project" })}
      ${fieldHtml("Base branch", "base_branch", { value: "main" })}
      ${fieldHtml("Setup command", "setup_command", { placeholder: "npm ci" })}
      ${fieldHtml("Test command", "test_command", { placeholder: "pytest -q" })}
      ${fieldHtml("Lint command", "lint_command", { placeholder: "" })}
      ${fieldHtml("Protected paths (comma separated)", "protected_paths", { placeholder: "tests/, .github/workflows/" })}
      ${fieldHtml("Default model (optional)", "default_model", { placeholder: "default" })}
      <div class="field"><label>Autonomy policy</label><select name="autonomy">
        <option value="semi_auto" selected>semi_auto — planner auto-plans tasks; human approves merges</option>
        <option value="supervised">supervised — planner tasks go Backlog for human approval; human approves merges</option>
        <option value="auto">auto — planner auto-plans; verified work may integrate automatically (policy)</option>
      </select></div>
      ${fieldHtml("Token budget — billed tokens: prompt (context re-sent each step) + completion (generated), summed over attempts; 0 = unlimited", "token_budget", { type: "number", value: "0" })}
    `, async () => {
      const created = await api("POST", "/api/projects", {
        name: fieldVal("name"), description: fieldVal("description"), repo_path: fieldVal("repo_path"), repo_url: fieldVal("repo_url"),
        base_branch: fieldVal("base_branch") || "main", setup_command: fieldVal("setup_command"), test_command: fieldVal("test_command"), lint_command: fieldVal("lint_command"),
        protected_paths: fieldVal("protected_paths") ? fieldVal("protected_paths").split(",").map((s) => s.trim()).filter(Boolean) : [],
        default_model: fieldVal("default_model"),
        autonomy: fieldVal("autonomy") || "semi_auto",
        token_budget: Number(fieldVal("token_budget") || 0),
      });
      closeModal(); toast("Project created", "ok");
      state.projectId = created.id; localStorage.setItem("sb_project", String(created.id));
      await loadProjects(); await loadBoards(); navigate("board");
    }, { submitLabel: "Create project" });
  }

  function openBoardForm() {
    if (!state.projectId) { toast("Create a project first", "err"); return; }
    formModal("New board", `
      ${fieldHtml("Name", "name", { required: true, placeholder: "Main board" })}
      ${fieldHtml("Description", "description", { textarea: true })}
      ${fieldHtml("WIP limits (JSON, optional)", "wip_limits", { placeholder: '{"In Progress": 4}' })}
    `, async () => {
      let wip = {};
      if (fieldVal("wip_limits")) { try { wip = JSON.parse(fieldVal("wip_limits")); } catch (_) { throw new Error("WIP limits must be valid JSON"); } }
      const created = await api("POST", `/api/projects/${state.projectId}/boards`, { name: fieldVal("name"), description: fieldVal("description"), wip_limits: wip });
      closeModal(); toast("Board created", "ok");
      await loadBoards(); state.boardId = created.id; localStorage.setItem("sb_board", String(created.id)); renderBoardTabs(); navigate("board");
    }, { submitLabel: "Create board" });
  }

  function openCardForm(kindDefault) {
    if (!state.boardId) { toast("Select a board first", "err"); return; }
    const epics = state.cards.filter((c) => c.kind === "epic");
    const kind = kindDefault || "task";
    const human = isHuman();
    formModal(kindDefault === "idea" ? "New idea / question" : "New card", `
      <div class="row">
        <div class="field grow"><label>Kind</label><select name="kind">
          ${["task", "bug"].map((k) => `<option value="${k}" ${k === kind ? "selected" : ""}>${k}</option>`).join("")}
          ${human ? `<option value="epic">epic (container)</option>` : ""}
        </select></div>
        <div class="field grow"><label>Status</label><select name="status">
          <option value="Backlog">Backlog</option>
          ${human ? `<option value="Pending">Pending (needs acceptance + verification)</option>` : ""}
        </select></div>
      </div>
      ${fieldHtml("Title", "title", { required: true, placeholder: "Short, specific title" })}
      ${fieldHtml("Description", "description", { textarea: true, placeholder: "What/why; context, links, constraints" })}
      ${fieldHtml("Acceptance criteria", "acceptance_criteria", { textarea: true, placeholder: "Required before Pending / for tasks" })}
      ${fieldHtml("Verification instructions", "verification_instructions", { textarea: true, placeholder: "How an independent reviewer verifies this (tests/checks to run)" })}
      ${epics.length ? `<div class="field"><label>Parent epic (optional)</label><select name="parent_card_id"><option value="">— none —</option>${epics.map((e) => `<option value="${e.id}">#${e.id} ${esc(e.title)}</option>`).join("")}</select></div>` : ""}
      <div class="row">
        <div class="field grow"><label>Priority</label><input name="priority" type="number" value="0"></div>
        <div class="field grow"><label>Labels (comma separated)</label><input name="labels" placeholder="ui, backend"></div>
      </div>
    `, async () => {
      const payload = {
        kind: fieldVal("kind"), title: fieldVal("title"), description: fieldVal("description"),
        acceptance_criteria: fieldVal("acceptance_criteria"), verification_instructions: fieldVal("verification_instructions"),
        status: fieldVal("status"), priority: Number(fieldVal("priority") || 0),
        labels: fieldVal("labels") ? fieldVal("labels").split(",").map((s) => s.trim()).filter(Boolean) : [],
      };
      const parentSel = $('[name="parent_card_id"]');
      if (parentSel && parentSel.value) payload.parent_card_id = Number(parentSel.value);
      const created = await api("POST", `/api/boards/${state.boardId}/cards`, payload);
      closeModal(); toast(`Created #${created.id}`, "ok");
      if (state.view === "board") await renderBoard(); else if (state.view === "ideas") await renderIdeas();
      openCard(created.id);
    }, { submitLabel: "Create" });
  }

  function openActorForm() {
    formModal("New actor", `
      ${fieldHtml("Handle", "handle", { required: true, placeholder: "builder-1", hint: "lowercase letters, digits, . _ -" })}
      <div class="field"><label>Kind</label><select name="kind"><option value="agent">agent</option><option value="runner">runner</option><option value="human">human</option></select></div>
      <div class="field"><label>Role</label><select name="role"><option value="">builder/reviewer (default)</option><option value="planner">planner (plan projects into tasks)</option></select></div>
      ${fieldHtml("Display name", "display_name", { placeholder: "Builder 1" })}
    `, async () => {
      const created = await api("POST", "/api/actors", { handle: fieldVal("handle"), kind: fieldVal("kind"), role: fieldVal("role") || null, display_name: fieldVal("display_name") });
      closeModal();
      modal("Actor created — copy token now", `<p>Token for <b>${esc(created.handle)}</b> (${esc(created.kind)}):</p><pre class="code">${esc(created.token)}</pre><p class="help">This token is shown once; store it securely.</p>`, { foot: `<button class="btn" data-action="close-modal">Done</button>` });
      if (state.view === "admin") renderAdmin();
    }, { submitLabel: "Create actor" });
  }

  async function rotateToken(el) {
    if (!confirm(`Rotate token for ${el.dataset.handle}? The old token stops working immediately.`)) return;
    const r = await api("POST", `/api/actors/${el.dataset.id}/rotate-token`, {});
    modal("Token rotated — copy now", `<p>New token for <b>${esc(r.handle)}</b>:</p><pre class="code">${esc(r.token)}</pre>`, { foot: `<button class="btn" data-action="close-modal">Done</button>` });
  }

  function openSimpleReason(title, label, onSubmit, opts) {
    opts = opts || {};
    formModal(title, fieldHtml(label, "reason", { textarea: true, required: true }), async () => { await onSubmit(fieldVal("reason")); }, { submitLabel: opts.submitLabel || "Confirm" });
  }

  function openOverrideForm() {
    const c = state.cardDetail;
    formModal("Human override status", `
      <div class="field"><label>New status</label><select name="status">${STATUSES.map((s) => `<option value="${s}" ${s === c.status ? "selected" : ""}>${s}</option>`).join("")}</select></div>
      ${fieldHtml("Reason (required, audited)", "reason", { textarea: true, required: true })}
    `, async () => {
      await api("POST", `/api/cards/${c.id}/override`, { status: fieldVal("status"), reason: fieldVal("reason") });
      closeModal(); toast("Status overridden (audited)", "ok"); await reloadCard(); await refreshUnderlying();
    }, { submitLabel: "Override" });
  }

  function openEditCardForm() {
    const c = state.cardDetail;
    formModal(`Edit card #${c.id}`, `
      ${fieldHtml("Title", "title", { value: c.title, required: true })}
      ${fieldHtml("Description", "description", { textarea: true, value: c.description })}
      ${isHuman() ? fieldHtml("Acceptance criteria", "acceptance_criteria", { textarea: true, value: c.acceptance_criteria }) : ""}
      ${isHuman() ? fieldHtml("Verification instructions", "verification_instructions", { textarea: true, value: c.verification_instructions }) : ""}
      ${fieldHtml("Result summary", "result_summary", { textarea: true, value: c.result_summary || "" })}
      <div class="row">
        <div class="field grow"><label>Priority</label><input name="priority" type="number" value="${c.priority}"></div>
        <div class="field grow"><label>Labels (comma separated)</label><input name="labels" value="${esc((c.labels || []).join(", "))}"></div>
      </div>
    `, async () => {
      const payload = { title: fieldVal("title"), description: fieldVal("description"), result_summary: fieldVal("result_summary"), priority: Number(fieldVal("priority") || 0), labels: fieldVal("labels") ? fieldVal("labels").split(",").map((s) => s.trim()).filter(Boolean) : [] };
      if (isHuman()) { payload.acceptance_criteria = fieldVal("acceptance_criteria"); payload.verification_instructions = fieldVal("verification_instructions"); }
      await api("PATCH", `/api/cards/${c.id}`, payload);
      closeModal(); toast("Saved", "ok"); await reloadCard(); await refreshUnderlying();
    }, { submitLabel: "Save" });
  }

  function openPromoteForm() {
    const c = state.cardDetail;
    formModal("Promote idea → linked task", `
      ${fieldHtml("Task title", "title", { value: c.title, required: true })}
      ${fieldHtml("Description", "description", { textarea: true, value: c.description })}
      ${fieldHtml("Acceptance criteria (required)", "acceptance_criteria", { textarea: true, required: true })}
      ${fieldHtml("Verification instructions (required)", "verification_instructions", { textarea: true, required: true })}
      <div class="row"><div class="field grow"><label>Priority</label><input name="priority" type="number" value="0"></div></div>
      <div class="help">Creates a new Pending task linked with promoted_from; this idea is marked Promoted (history preserved).</div>
    `, async () => {
      const r = await api("POST", `/api/cards/${c.id}/promote`, { title: fieldVal("title"), description: fieldVal("description"), acceptance_criteria: fieldVal("acceptance_criteria"), verification_instructions: fieldVal("verification_instructions"), priority: Number(fieldVal("priority") || 0) });
      closeModal(); toast(`Promoted → task #${r.task.id}`, "ok"); await reloadCard(); await refreshUnderlying();
      openCard(r.task.id);
    }, { submitLabel: "Promote" });
  }

  function currentClaimToken() {
    // Claim tokens are not stored server-side in plaintext; UI users paste the token returned at claim time.
    return localStorage.getItem("sb_claim_" + state.cardId) || "";
  }

  function openReleaseForm() {
    formModal("Release claim", `
      ${fieldHtml("Claim token (returned when you claimed)", "claim_token", { value: currentClaimToken(), required: true })}
    `, async () => {
      await api("POST", `/api/cards/${state.cardId}/release`, { claim_token: fieldVal("claim_token") });
      closeModal(); toast("Released", "ok"); await reloadCard(); await refreshUnderlying();
    }, { submitLabel: "Release" });
  }

  function openFinishWorkForm(status) {
    formModal(`Finish work — ${status}`, `
      ${fieldHtml("Summary", "summary", { textarea: true, required: status === "succeeded", placeholder: "What changed / what was tried" })}
      ${status !== "succeeded" ? fieldHtml("Error", "error", { placeholder: "Failure reason (optional)" }) : ""}
      ${fieldHtml("Claim token", "claim_token", { value: currentClaimToken(), required: true })}
      <div class="help">${status === "succeeded" ? "Card moves to Pending Review for a fresh reviewer." : "Card returns to Pending with this failed attempt logged."}</div>
    `, async () => {
      const c = state.cardDetail;
      const running = (c.attempts || []).filter((a) => a.kind !== "review" && a.status === "running").sort((a, b) => b.id - a.id)[0];
      if (!running) throw new Error("No running attempt found for this card");
      const r = await api("POST", `/api/attempts/${running.id}/finish`, { status, summary: fieldVal("summary"), error: fieldVal("error") || null });
      closeModal(); toast(`Attempt finished → ${r.card.status}`, "ok"); await reloadCard(); await refreshUnderlying();
    }, { submitLabel: "Finish" });
  }

  function openFinishReviewForm(status) {
    formModal(status === "verified" ? "Verify → Done" : "Request improvements", `
      ${fieldHtml("Evidence (required: tests/checks run, artifacts/transcript inspected)", "evidence", { textarea: true, required: true })}
      ${fieldHtml("Summary", "summary", { textarea: true, placeholder: status === "needs_improvement" ? "Specific actionable findings for the builder" : "Verification summary" })}
      ${fieldHtml("Claim token", "claim_token", { value: currentClaimToken(), required: true })}
      <div class="help">${status === "verified" ? "Marks the card Done and records an append-only verification." : "Moves the card to Needs Improvement; the original builder resumes with your findings."}</div>
    `, async () => {
      const c = state.cardDetail;
      const running = (c.attempts || []).filter((a) => a.kind === "review" && a.status === "running").sort((a, b) => b.id - a.id)[0];
      if (!running) throw new Error("No running review attempt found");
      const r = await api("POST", `/api/attempts/${running.id}/finish`, { status, evidence: fieldVal("evidence"), summary: fieldVal("summary") || fieldVal("evidence") });
      closeModal(); toast(`Review → ${r.card.status}`, "ok"); await reloadCard(); await refreshUnderlying();
    }, { submitLabel: status === "verified" ? "Verify" : "Send back" });
  }

  async function postComment() {
    const body = ($("#comment-body") || {}).value || "";
    if (!body.trim()) return;
    const replyTo = state._replyTo || null;
    await api("POST", `/api/cards/${state.cardId}/comments`, { body, reply_to: replyTo });
    state._replyTo = null;
    await reloadCard();
  }
  function startReply(commentId) {
    state._replyTo = commentId;
    const ind = $("#reply-indicator");
    if (ind) ind.textContent = `Replying to comment #${commentId} — `;
    const ta = $("#comment-body");
    if (ta) { ta.focus(); ta.placeholder = "Write a reply…"; }
  }
  async function addLink() {
    const kind = $("#link-kind").value;
    const target = Number($("#link-target").value);
    if (!target) { toast("Enter a target card id", "err"); return; }
    await api("POST", `/api/cards/${state.cardId}/links`, { to_card_id: target, kind });
    toast("Link added", "ok");
    await reloadCard();
  }
  async function loadGraphFromInput() {
    const raw = ($("#graph-root-input").value || "").trim();
    const m = raw.match(/^([a-z]+):(\d+)$/);
    if (!m) { toast("Use format type:id, e.g. card:5", "err"); return; }
    state.graphRoot = { type: m[1], id: Number(m[2]) }; localStorage.setItem("sb_graph_root", JSON.stringify(state.graphRoot));
    await renderGraph();
  }

  // ------------------------------------------------------------------ global listeners
  document.addEventListener("click", (ev) => {
    const t = ev.target;
    if (t && t.id === "nav-toggle") { $("#main-nav").classList.toggle("open-mobile"); }
    if (t && t.id === "login-btn") {
      if (state.whoami && state.token) {
        state.token = ""; localStorage.removeItem("sb_token");
        refreshIdentity().then(() => loadProjects().then(route));
      } else openLoginForm();
    }
  });
  $("#drawer-backdrop").addEventListener("click", () => closeCard());
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") { if ($("#modal-root").innerHTML) closeModal(); else if (state.cardId) closeCard(); } });

  boot();
})();
