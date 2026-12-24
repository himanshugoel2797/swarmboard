/* swarmboard minimal UI (vanilla JS, no build step) */
(function () {
  'use strict';

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const state = {
    token: localStorage.getItem('swarmboard_token') || '',
    actorHandle: localStorage.getItem('swarmboard_actor') || '',
    actor: null,
    boards: [],
    stats: null,
    view: { type: 'board', boardId: null },
    currentBoard: null,
    currentCards: [],
    cardDetail: null,
    dashboard: null,
    dashboardTimer: null,
    claimTokens: JSON.parse(localStorage.getItem('swarmboard_claim_tokens') || '{}'),
  };

  function stopDashboardTimer() {
    if (state.dashboardTimer) { clearInterval(state.dashboardTimer); state.dashboardTimer = null; }
  }

  // ------------------------------------------------------------------ utils
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function fmtTime(ts) {
    if (!ts) return '-';
    try { return new Date(ts * 1000).toLocaleString(); } catch (e) { return String(ts); }
  }

  function fmtDuration(seconds) {
    if (seconds == null) return '-';
    var s = Math.max(0, Math.floor(Number(seconds) || 0));
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm';
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    return m ? h + 'h' + String(m).padStart(2, '0') + 'm' : h + 'h';
  }

  function fmtBytes(n) {
    n = Number(n || 0);
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KiB';
    return (n / (1024 * 1024)).toFixed(1) + ' MiB';
  }

  let toastTimer = null;
  function toast(message, isError) {
    const el = $('#toast');
    el.textContent = message;
    el.className = 'toast' + (isError ? ' error' : '');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = 'toast hidden'; }, 3500);
  }

  async function api(path, opts) {
    opts = opts || {};
    const headers = Object.assign({}, opts.headers || {});
    if (state.token) headers['Authorization'] = 'Bearer ' + state.token;
    if (state.actorHandle) headers['X-Swarmboard-Actor'] = state.actorHandle;
    let body = opts.body;
    if (opts.json !== undefined) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(opts.json);
    }
    const res = await fetch(path, { method: opts.method || 'GET', headers, body });
    const ct = res.headers.get('content-type') || '';
    let data = null;
    if (ct.indexOf('application/json') !== -1) data = await res.json();
    else data = await res.text();
    if (!res.ok) {
      const msg = (data && data.error && data.error.message) || res.statusText || ('HTTP ' + res.status);
      const err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function saveClaimTokens() {
    localStorage.setItem('swarmboard_claim_tokens', JSON.stringify(state.claimTokens));
  }

  function updateActorBadge() {
    $('#actor-badge').textContent = state.actor ? (state.actor.handle + ' (' + state.actor.kind + ')') : 'not signed in';
  }

  // ------------------------------------------------------------- modal/toast
  function openModal(html) {
    const root = $('#modal-root');
    root.innerHTML = '<div class="modal-backdrop"><div class="modal">' + html + '</div></div>';
    const backdrop = $('.modal-backdrop', root);
    backdrop.addEventListener('click', (e) => { if (e.target === backdrop) closeModal(); });
    return $('.modal', root);
  }

  function closeModal() { $('#modal-root').innerHTML = ''; }

  function openTokenModal() {
    openModal(
      '<h2>Actor / token</h2>' +
      '<p class="small muted">Local <span class="mono">--auth none</span> servers need no token (actor defaults to operator, or enter an actor handle for attribution). ' +
      '<span class="mono">--auth token</span> servers need a bearer token created with <span class="mono">python -m swarmboard actor create ...</span>. Stored in this browser\'s localStorage.</p>' +
      '<form id="token-form">' +
      '<div class="field"><label>Actor handle (no-auth mode; optional)</label><input id="actor-input" autocomplete="off" value="' + esc(state.actorHandle) + '" placeholder="operator"></div>' +
      '<div class="field"><label>Bearer token (token-auth mode; leave blank for local no-auth)</label><input id="token-input" type="password" autocomplete="off" value="' + esc(state.token) + '"></div>' +
      '<div class="modal-actions"><button type="button" id="token-cancel">Cancel</button><button class="primary" type="submit">Save</button></div>' +
      '</form>'
    );
    $('#token-cancel').onclick = closeModal;
    $('#token-form').onsubmit = async (e) => {
      e.preventDefault();
      state.actorHandle = $('#actor-input').value.trim();
      localStorage.setItem('swarmboard_actor', state.actorHandle);
      const val = $('#token-input').value.trim();
      state.token = val;
      if (val) localStorage.setItem('swarmboard_token', val);
      else localStorage.removeItem('swarmboard_token');
      closeModal();
      await boot();
    };
  }

  function openNewCardModal(boardId, status) {
    const board = state.currentBoard;
    const columns = board && board.columns ? board.columns : ['Backlog', 'Ready', 'In Progress', 'Review', 'Blocked', 'Done', 'Cancelled'];
    openModal(
      '<h2>New card</h2>' +
      '<form id="new-card-form">' +
      '<div class="field"><label>Title</label><input id="nc-title" required></div>' +
      '<div class="field"><label>Description (Markdown)</label><textarea id="nc-desc" rows="6"></textarea></div>' +
      '<div class="field"><label>Status</label><select id="nc-status">' + columns.map((c) => '<option' + (c === status ? ' selected' : '') + '>' + esc(c) + '</option>').join('') + '</select></div>' +
      '<div class="field"><label>Priority</label><input id="nc-priority" type="number" value="0"></div>' +
      '<div class="field"><label>Labels (comma separated)</label><input id="nc-labels"></div>' +
      '<div class="modal-actions"><button type="button" id="nc-cancel">Cancel</button><button class="primary" type="submit">Create</button></div>' +
      '</form>'
    );
    $('#nc-cancel').onclick = closeModal;
    $('#new-card-form').onsubmit = async (e) => {
      e.preventDefault();
      const payload = {
        title: $('#nc-title').value.trim(),
        description: $('#nc-desc').value,
        status: $('#nc-status').value,
        priority: parseInt($('#nc-priority').value || '0', 10) || 0,
        labels: $('#nc-labels').value.split(',').map((s) => s.trim()).filter(Boolean),
      };
      try {
        const card = await api('/api/boards/' + boardId + '/cards', { method: 'POST', json: payload });
        closeModal();
        toast('Created card #' + card.id);
        await renderBoard(boardId);
        refreshStats();
      } catch (err) {
        toast(err.message, true);
      }
    };
  }

  // --------------------------------------------------------------- sidebar
  function boardDepth(board) {
    let depth = 0;
    let parent = board.parent_board_id;
    const seen = new Set();
    while (parent && !seen.has(parent)) {
      seen.add(parent);
      const pb = state.boards.find((b) => b.id === parent);
      if (!pb) break;
      depth += 1;
      parent = pb.parent_board_id;
    }
    return depth;
  }

  function renderBoardList() {
    const el = $('#board-list');
    if (!state.boards.length) {
      el.innerHTML = '<div class="muted small">No boards yet.</div>';
      return;
    }
    el.innerHTML = state.boards.map((b) => {
      const active = state.view.type === 'board' && state.view.boardId === b.id;
      const depth = boardDepth(b);
      return '<button class="board-btn' + (active ? ' active' : '') + '" data-board-id="' + b.id + '" style="padding-left:' + (8 + depth * 14) + 'px">' +
        '<span>' + esc(b.name) + '</span><span class="count-pill">' + (b.card_count || 0) + '</span></button>';
    }).join('');
  }

  function renderSidebarStats(stats) {
    const el = $('#sidebar-stats');
    if (!stats) { el.innerHTML = ''; return; }
    const tokens = stats.tokens || {};
    el.innerHTML =
      '<div class="sidebar-title">System</div>' +
      '<div class="sidebar-stat"><span>Ready queue</span><b>' + stats.ready_queue + '</b></div>' +
      '<div class="sidebar-stat"><span>Active claims</span><b>' + stats.active_claims + '</b></div>' +
      '<div class="sidebar-stat"><span>Running attempts</span><b>' + stats.active_attempts + '</b></div>' +
      '<div class="sidebar-stat"><span>Cards</span><b>' + stats.cards_total + '</b></div>' +
      '<div class="sidebar-stat"><span>Tokens (p/c)</span><b>' + (tokens.prompt || 0) + '/' + (tokens.completion || 0) + '</b></div>';
  }

  async function refreshStats() {
    try {
      state.stats = await api('/api/stats');
      renderSidebarStats(state.stats);
    } catch (e) { /* ignore */ }
  }

  async function loadBoards() {
    const data = await api('/api/boards');
    state.boards = data.boards || [];
    renderBoardList();
  }

  // ------------------------------------------------------------- board view
  function cardHtml(c) {
    const labels = (c.labels || []).filter((l) => l.indexOf('seed:') !== 0);
    const badges = [];
    if (c.priority) badges.push('<span class="badge priority">P' + c.priority + '</span>');
    if (c.is_blocked) badges.push('<span class="badge blocked">blocked</span>');
    if (c.owner) badges.push('<span class="badge owner">' + esc(c.owner.handle) + (c.lease_active ? '' : ' (expired)') + '</span>');
    if (c.child_count) badges.push('<span class="badge">' + c.child_count + ' child' + (c.child_count === 1 ? '' : 'ren') + '</span>');
    const vr = c.verification && c.verification.result;
    if (vr) badges.push('<span class="badge ' + (vr === 'verified' ? 'verified' : 'blocked') + '">' + esc(vr) + '</span>');
    if (c.status === 'Review') {
      const ar = c.assigned_reviewer && c.assigned_reviewer.handle;
      badges.push('<span class="badge">in review' + (ar ? ' -> ' + esc(ar) : '') + '</span>');
    }
    return '<div class="card" draggable="true" data-card-id="' + c.id + '">' +
      '<div class="card-title">' + esc(c.title) + '</div>' +
      (labels.length ? '<div class="card-meta">' + labels.map((l) => '<span class="badge">' + esc(l) + '</span>').join('') + '</div>' : '') +
      (badges.length ? '<div class="card-meta">' + badges.join('') + '</div>' : '') +
      '</div>';
  }

  async function renderBoard(boardId) {
    const content = $('#content');
    content.innerHTML = '<div class="muted">Loading board…</div>';
    let board, cardsRes;
    try {
      const results = await Promise.all([
        api('/api/boards/' + boardId),
        api('/api/boards/' + boardId + '/cards?limit=1000'),
      ]);
      board = results[0];
      cardsRes = results[1];
    } catch (err) {
      content.innerHTML = '<div class="panel">' + esc(err.message) + '</div>';
      return;
    }
    state.currentBoard = board;
    state.currentCards = cardsRes.cards || [];
    const byStatus = {};
    board.columns.forEach((c) => { byStatus[c] = []; });
    state.currentCards.forEach((c) => {
      if (!byStatus[c.status]) byStatus[c.status] = [];
      byStatus[c.status].push(c);
    });
    const subBoards = (board.child_boards || []).length
      ? '<div class="small" style="margin-top:6px">Sub-boards: ' + board.child_boards.map((b) => '<button class="ghost small" data-subboard="' + b.id + '">' + esc(b.name) + '</button>').join(' ') + '</div>'
      : '';
    content.innerHTML =
      '<div class="view-header">' +
        '<div><h1>' + esc(board.name) + '</h1><div class="sub">' + esc(board.description || '') + '</div>' + subBoards + '</div>' +
        '<div class="spacer"></div>' +
        '<button class="primary" id="new-card-top">New card</button>' +
      '</div>' +
      '<div class="board-columns">' +
        board.columns.map((col) => {
          const list = byStatus[col] || [];
          return '<div class="column" data-status="' + esc(col) + '">' +
            '<div class="column-header"><span>' + esc(col) + '</span><span class="count-pill">' + list.length + '</span></div>' +
            '<div class="column-cards">' + list.map(cardHtml).join('') + '</div>' +
            '<button class="add-card-btn" data-add-status="' + esc(col) + '">+ Add card</button>' +
            '</div>';
        }).join('') +
      '</div>';

    $$('.card', content).forEach((cardEl) => {
      cardEl.addEventListener('dragstart', (e) => {
        e.dataTransfer.setData('text/plain', cardEl.dataset.cardId);
        e.dataTransfer.effectAllowed = 'move';
        cardEl.classList.add('dragging');
      });
      cardEl.addEventListener('dragend', () => cardEl.classList.remove('dragging'));
    });
    $$('.column', content).forEach((colEl) => {
      colEl.addEventListener('dragover', (e) => { e.preventDefault(); colEl.classList.add('drag-over'); });
      colEl.addEventListener('dragleave', () => colEl.classList.remove('drag-over'));
      colEl.addEventListener('drop', async (e) => {
        e.preventDefault();
        colEl.classList.remove('drag-over');
        const cardId = e.dataTransfer.getData('text/plain');
        if (!cardId) return;
        const card = state.currentCards.find((c) => String(c.id) === String(cardId));
        if (!card || card.status === colEl.dataset.status) return;
        await moveCard(cardId, colEl.dataset.status);
      });
    });
  }

  async function moveCard(cardId, status) {
    try {
      await api('/api/cards/' + cardId, { method: 'PATCH', json: { status } });
      toast('Moved card #' + cardId + ' to ' + status);
      await renderBoard(state.view.boardId);
      refreshStats();
    } catch (err) {
      toast(err.message, true);
    }
  }

  // -------------------------------------------------------------- card view
  function eventsHtml(events) {
    if (!events || !events.length) return '<div class="muted small">No events yet.</div>';
    return events.slice().reverse().map((ev) =>
      '<div class="event-row">' +
        '<span class="event-time">' + esc(fmtTime(ev.created_at)) + '</span>' +
        '<span class="event-type">' + esc(ev.type) + '</span>' +
        '<span class="muted small">' + esc(ev.actor ? ev.actor.handle : 'system') + '</span>' +
        '<span class="event-payload">' + esc(JSON.stringify(ev.payload)) + '</span>' +
      '</div>'
    ).join('');
  }

  function attemptsHtml(card) {
    if (!card.attempts || !card.attempts.length) return '<div class="muted small">No attempts yet.</div>';
    const allEvents = card.events || [];
    return card.attempts.map((a) => {
      const transcript = (card.artifacts || []).find((ar) => ar.attempt_id === a.id && ar.kind === 'transcript');
      const duration = a.ended_at ? Math.round(a.ended_at - a.started_at) + 's' : 'running';
      const evs = allEvents.filter((ev) => ev.attempt_id === a.id);
      const evHtml = evs.length
        ? evs.slice().reverse().map((ev) => '<div class="event-row"><span class="event-time">' + esc(fmtTime(ev.created_at)) + '</span><span class="event-type">' + esc(ev.type) + '</span><span class="event-payload">' + esc(JSON.stringify(ev.payload)) + '</span></div>').join('')
        : '<div class="muted small">No events recorded.</div>';
      const tokens = (a.prompt_tokens || 0) + '+' + (a.completion_tokens || 0);
      return '<div class="attempt">' +
        '<div class="attempt-head">' +
          '<b>#' + a.id + '</b>' +
          '<span class="badge">' + esc(a.status) + '</span>' +
          '<span class="muted small">' + esc(a.runner || 'runner') + (a.model ? ' / ' + esc(a.model) : '') + ' / ' + duration + '</span>' +
          '<span class="badge">' + tokens + ' tok</span>' +
          (a.cost_usd ? '<span class="badge">$' + Number(a.cost_usd).toFixed(4) + '</span>' : '') +
          (a.steps != null ? '<span class="badge">' + a.steps + ' steps</span>' : '') +
          (transcript ? '<button class="ghost small" data-download-artifact="' + transcript.id + '" data-filename="' + esc(transcript.filename) + '">transcript download</button>' : '') +
        '</div>' +
        '<div class="muted small">' +
          (a.session_id ? 'session: <span class="mono">' + esc(a.session_id) + '</span> / ' : '') +
          'started ' + esc(fmtTime(a.started_at)) + (a.ended_at ? ' / ended ' + esc(fmtTime(a.ended_at)) : '') +
          (a.budget_seconds != null ? ' / budget ' + esc(fmtDuration(a.budget_seconds)) : '') +
          (a.max_steps != null ? ' / max steps ' + a.max_steps : '') +
        '</div>' +
        (a.summary ? '<div class="attempt-summary">' + esc(a.summary) + '</div>' : '') +
        (a.transcript_summary ? '<div class="muted small">Transcript summary: ' + esc(a.transcript_summary) + '</div>' : '') +
        '<details class="attempt-logs" style="margin-top:6px"><summary class="small">Events (' + evs.length + ')' + (transcript ? ' + transcript preview' : '') + '</summary>' +
          '<div style="margin-top:6px">' + evHtml + '</div>' +
          (transcript ? '<div style="margin-top:6px"><button class="ghost small" data-transcript-preview="' + a.id + '">Load transcript preview</button><pre class="pre" id="transcript-preview-' + a.id + '" style="max-height:260px;overflow:auto;margin-top:6px"></pre></div>' : '') +
        '</details>' +
        '</div>';
    }).join('');
  }

  function artifactsHtml(card) {
    if (!card.artifacts || !card.artifacts.length) return '<div class="muted small">No artifacts yet.</div>';
    return card.artifacts.map((ar) =>
      '<div class="list-row">' +
        '<div class="grow">' +
          '<div><b>' + esc(ar.filename) + '</b> <span class="badge">' + esc(ar.kind) + '</span> <span class="muted small">' + fmtBytes(ar.size_bytes) + '</span>' + (ar.attempt_id ? ' <span class="muted small">attempt #' + ar.attempt_id + '</span>' : '') + '</div>' +
          '<div class="mono muted" title="' + esc(ar.sha256 || '') + '">sha256 ' + esc((ar.sha256 || '').slice(0, 32)) + (ar.sha256 && ar.sha256.length > 32 ? '...' : '') + '</div>' +
        '</div>' +
        '<button class="ghost small" data-download-artifact="' + ar.id + '" data-filename="' + esc(ar.filename) + '">download</button>' +
      '</div>'
    ).join('');
  }

  function linksHtml(card) {
    const out = (card.links.outgoing || []).map((l) =>
      '<div class="small" style="margin-bottom:4px"><span class="badge kind">' + esc(l.kind) + '</span> → ' +
      '<button class="ghost small" data-open-card="' + l.card_id + '">#' + l.card_id + ' ' + esc(l.title) + '</button> ' +
      '<span class="muted">(' + esc(l.status) + ')</span></div>'
    ).join('');
    const inc = (card.links.incoming || []).map((l) =>
      '<div class="small" style="margin-bottom:4px">' +
      '<button class="ghost small" data-open-card="' + l.card_id + '">#' + l.card_id + ' ' + esc(l.title) + '</button> ' +
      '<span class="badge kind">' + esc(l.kind) + '</span> → this</div>'
    ).join('');
    return (out || inc) ? (out + inc) : '<div class="muted small">No links.</div>';
  }

  function commentsHtml(comments) {
    if (!comments || !comments.length) return '<div class="muted small">No comments yet.</div>';
    return comments.map((c) =>
      '<div class="comment' + (c.reply_to ? ' reply' : '') + '">' +
        '<div class="comment-head"><span class="comment-author">' + esc(c.author && c.author.handle ? c.author.handle : 'unknown') + '</span>' +
        '<span class="muted small">' + esc(fmtTime(c.created_at)) + (c.reply_to ? ' · reply to #' + c.reply_to : '') + '</span></div>' +
        '<div class="comment-body">' + esc(c.body) + '</div>' +
      '</div>'
    ).join('');
  }

  async function openCard(cardId) {
    stopDashboardTimer();
    state.view = { type: 'card', cardId: Number(cardId) };
    renderBoardList();
    await renderCard(Number(cardId));
  }

  async function renderCard(cardId) {
    const content = $('#content');
    content.innerHTML = '<div class="muted">Loading card…</div>';
    let card;
    try {
      card = await api('/api/cards/' + cardId);
    } catch (err) {
      content.innerHTML = '<div class="panel">' + esc(err.message) + '</div>';
      return;
    }
    state.cardDetail = card;
    const hasToken = !!state.claimTokens[card.id];
    const isOwner = card.owner && state.actor && card.owner.id === state.actor.id;
    content.innerHTML =
      '<div class="view-header">' +
        '<button id="back-btn">← Board</button>' +
        '<div><h1>' + esc(card.title) + ' <span class="muted small">#' + card.id + '</span></h1>' +
        '<div class="sub">' + esc(card.board.name) + ' · ' + esc(card.status) +
        ' · owner: ' + (card.owner ? esc(card.owner.handle) + (card.lease_active ? ' (lease active)' : ' (lease expired)') : 'none') + '</div></div>' +
        '<div class="spacer"></div>' +
        '<button id="refresh-card">Refresh</button>' +
        '<button id="claim-btn" class="primary">' + (isOwner ? 'Re-claim' : 'Claim') + '</button>' +
        (hasToken ? '<button id="heartbeat-btn">Heartbeat</button><button id="release-btn" class="danger">Release</button>' : '') +
      '</div>' +
      '<div class="grid-2">' +
        '<div>' +
          '<div class="panel">' +
            '<div class="toolbar">' +
              '<label class="small muted" for="status-select">Status</label>' +
              '<select id="status-select">' + card.board.columns.map((col) => '<option' + (col === card.status ? ' selected' : '') + '>' + esc(col) + '</option>').join('') + '</select>' +
              '<span class="badge priority">P' + card.priority + '</span>' +
              (card.is_blocked ? '<span class="badge blocked">blocked</span>' : '') +
              (card.is_ready ? '<span class="badge verified">ready</span>' : '') +
              (card.labels || []).filter((l) => l.indexOf('seed:') !== 0).map((l) => '<span class="badge">' + esc(l) + '</span>').join('') +
            '</div>' +
            '<div class="pre" style="margin-top:10px">' + esc(card.description || '(no description)') + '</div>' +
            (card.result_summary ? '<h3>Result summary</h3><div class="pre">' + esc(card.result_summary) + '</div>' : '') +
            (card.verification && card.verification.result
              ? '<h3>Verification</h3><div class="pre">' + esc(card.verification.result) + ' by ' + esc((card.verification.by || {}).handle || '?') + ' at ' + esc(fmtTime(card.verification.at)) + (card.verification.note ? '\n' + esc(card.verification.note) : '') + '</div>'
              : '') +
          '</div>' +
          (card.status === 'Review'
            ? (function () {
                const actor = state.actor;
                const isAuthor = actor && ((card.creator && card.creator.id === actor.id) || (card.attempt_authors || []).some((a) => a.id === actor.id));
                const assigned = card.assigned_reviewer;
                const eligible = card.eligible_reviewers || [];
                const canVerify = actor && !isAuthor && (!assigned || actor.kind === 'human' || assigned.id === actor.id);
                const reviewerLine = assigned
                  ? 'Assigned reviewer: <b>@' + esc(assigned.handle) + '</b>'
                  : 'Unassigned. Eligible reviewers: ' + (eligible.length ? eligible.map((a) => '@' + esc(a.handle)).join(', ') : 'none');
                const timeLine = card.time_in_review_seconds != null ? ' &middot; in review ' + esc(fmtDuration(card.time_in_review_seconds)) : '';
                const disabled = canVerify ? '' : ' disabled';
                return '<div class="panel" id="verify-panel"><h2>Independent verification</h2>' +
                  '<p class="small muted">' + reviewerLine + timeLine + '. A different actor (not the creator or any attempt author) must verify. Evidence is recorded on the card; verified -&gt; Done, disputed -&gt; Ready (with a DISPUTED rework note).</p>' +
                  (canVerify ? '' : '<p class="small"><b>You are not an eligible reviewer for this card.</b></p>') +
                  '<textarea id="verify-evidence" rows="3" placeholder="Evidence: commands run, artifacts/checksums inspected, test output..."></textarea>' +
                  '<div class="modal-actions" style="justify-content:flex-start"><button class="primary" id="verify-yes"' + disabled + '>VERIFIED (Done)</button><button id="verify-no" class="danger"' + disabled + '>DISPUTED (Ready)</button></div>' +
                  '</div>';
              })()
            : '') +
          '<div class="panel">' +
            '<h2>Comments (' + card.comments.length + ')</h2>' +
            '<div id="comments">' + commentsHtml(card.comments) + '</div>' +
            '<form id="comment-form" style="margin-top:10px">' +
              '<textarea id="comment-body" rows="3" placeholder="Add a comment..."></textarea>' +
              '<div class="modal-actions" style="justify-content:flex-start"><button class="primary" type="submit">Comment</button></div>' +
            '</form>' +
          '</div>' +
          '<div class="panel"><h2>Attempts (' + card.attempts.length + ')</h2>' + attemptsHtml(card) + '</div>' +
          '<div class="panel"><h2>Artifact manifest (' + card.artifacts.length + ')</h2>' + artifactsHtml(card) + '</div>' +
        '</div>' +
        '<div>' +
          '<div class="panel"><h2>Details</h2>' +
            '<dl class="kv">' +
              '<dt>Board</dt><dd>' + esc(card.board.name) + '</dd>' +
              '<dt>Parent</dt><dd>' + (card.parent_card ? '<button class="ghost small" data-open-card="' + card.parent_card.id + '">#' + card.parent_card.id + ' ' + esc(card.parent_card.title) + '</button>' : '—') + '</dd>' +
              '<dt>Owner</dt><dd>' + (card.owner ? esc(card.owner.handle) : '—') + '</dd>' +
              '<dt>Lease</dt><dd>' + (card.lease_expires_at ? esc(fmtTime(card.lease_expires_at)) + (card.lease_active ? ' (active)' : ' (expired)') : '—') + '</dd>' +
              '<dt>Claim version</dt><dd>' + card.claim_version + '</dd>' +
              '<dt>Created</dt><dd>' + esc(fmtTime(card.created_at)) + '</dd>' +
              '<dt>Updated</dt><dd>' + esc(fmtTime(card.updated_at)) + '</dd>' +
            '</dl>' +
          '</div>' +
          '<div class="panel"><h2>Children (' + card.children.length + ')</h2>' +
            (card.children.length
              ? card.children.map((ch) => '<div class="list-row clickable" data-open-card="' + ch.id + '"><div class="grow"><b>#' + ch.id + '</b> ' + esc(ch.title) + '</div><span class="badge">' + esc(ch.status) + '</span></div>').join('')
              : '<div class="muted small">No child cards.</div>') +
          '</div>' +
          '<div class="panel"><h2>Links</h2>' + linksHtml(card) +
            '<form id="link-form" style="margin-top:10px"><div class="toolbar">' +
              '<input id="link-to" type="number" min="1" placeholder="card id" style="width:90px">' +
              '<select id="link-kind">' + ['needs', 'blocked_by', 'blocks', 'related', 'duplicate_of', 'review_of', 'parent_of'].map((k) => '<option>' + k + '</option>').join('') + '</select>' +
              '<button type="submit">Add link</button>' +
            '</div></form>' +
          '</div>' +
          '<div class="panel"><h2>Timeline (' + card.events.length + ')</h2><div class="timeline">' + eventsHtml(card.events) + '</div></div>' +
        '</div>' +
      '</div>';

    $('#status-select').onchange = async (e) => {
      try {
        await api('/api/cards/' + card.id, { method: 'PATCH', json: { status: e.target.value } });
        toast('Status changed to ' + e.target.value);
        await renderCard(card.id);
        refreshStats();
      } catch (err) { toast(err.message, true); e.target.value = card.status; }
    };
    $('#comment-form').onsubmit = async (e) => {
      e.preventDefault();
      const body = $('#comment-body').value.trim();
      if (!body) return;
      try {
        await api('/api/cards/' + card.id + '/comment', { method: 'POST', json: { body } });
        await renderCard(card.id);
        refreshStats();
      } catch (err) { toast(err.message, true); }
    };
    $('#link-form').onsubmit = async (e) => {
      e.preventDefault();
      const toId = parseInt($('#link-to').value || '0', 10);
      if (!toId) { toast('Enter a target card id', true); return; }
      try {
        await api('/api/cards/' + card.id + '/link', { method: 'POST', json: { to_card_id: toId, kind: $('#link-kind').value } });
        toast('Link added');
        await renderCard(card.id);
      } catch (err) { toast(err.message, true); }
    };
    const vy = $('#verify-yes');
    const vn = $('#verify-no');
    if (vy && vn) {
      const submitVerify = async (result) => {
        const evidence = $('#verify-evidence').value.trim();
        if (!evidence) { toast('Evidence is required for verification', true); return; }
        try {
          await api('/api/cards/' + card.id + '/verify', { method: 'POST', json: { result, evidence } });
          toast(result === 'verified' ? 'Card verified -> Done' : 'Card disputed -> Ready');
          await renderCard(card.id);
          refreshStats();
        } catch (err) { toast(err.message, true); }
      };
      vy.onclick = () => submitVerify('verified');
      vn.onclick = () => submitVerify('disputed');
    }
  }

  async function claimCard(cardId) {
    try {
      const res = await api('/api/cards/' + cardId + '/claim', { method: 'POST', json: { lease_seconds: 1800 } });
      state.claimTokens[cardId] = res.claim_token;
      saveClaimTokens();
      toast('Claimed until ' + fmtTime(res.lease_expires_at));
      await renderCard(cardId);
      refreshStats();
    } catch (err) { toast(err.message, true); }
  }

  async function heartbeatCard(cardId) {
    const token = state.claimTokens[cardId];
    if (!token) { toast('No claim token stored in this browser', true); return; }
    try {
      const res = await api('/api/cards/' + cardId + '/heartbeat', { method: 'POST', json: { claim_token: token, lease_seconds: 3600 } });
      toast('Lease extended until ' + fmtTime(res.lease_expires_at));
      await renderCard(cardId);
    } catch (err) { toast(err.message, true); }
  }

  async function releaseCard(cardId) {
    const token = state.claimTokens[cardId];
    if (!token) { toast('No claim token stored in this browser', true); return; }
    try {
      await api('/api/cards/' + cardId + '/release', { method: 'POST', json: { claim_token: token } });
      delete state.claimTokens[cardId];
      saveClaimTokens();
      toast('Released claim');
      await renderCard(cardId);
      refreshStats();
    } catch (err) { toast(err.message, true); }
  }

  async function downloadArtifact(artifactId, filename) {
    try {
      const dlHeaders = {};
      if (state.token) dlHeaders.Authorization = 'Bearer ' + state.token;
      if (state.actorHandle) dlHeaders['X-Swarmboard-Actor'] = state.actorHandle;
      const res = await fetch('/api/artifacts/' + artifactId + '/download', { headers: dlHeaders });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename || ('artifact-' + artifactId);
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) { toast('Download failed: ' + err.message, true); }
  }

  // ------------------------------------------------------------ other views
  async function openBoard(boardId) {
    stopDashboardTimer();
    state.view = { type: 'board', boardId: Number(boardId) };
    state.cardDetail = null;
    renderBoardList();
    await renderBoard(Number(boardId));
  }

  async function openReady() {
    stopDashboardTimer();
    state.view = { type: 'ready' };
    renderBoardList();
    const content = $('#content');
    content.innerHTML = '<div class="muted">Loading ready queue…</div>';
    try {
      const data = await api('/api/cards?ready=1&limit=200');
      const cards = data.cards || [];
      content.innerHTML =
        '<div class="view-header"><div><h1>Ready queue</h1><div class="sub">Unclaimed Ready cards (and expired In Progress leases) whose dependencies are all Done.</div></div></div>' +
        (cards.length
          ? '<div class="list">' + cards.map((c) => {
              const b = state.boards.find((x) => x.id === c.board_id);
              return '<div class="list-row clickable" data-open-card="' + c.id + '">' +
                '<div class="grow"><div><b>#' + c.id + '</b> ' + esc(c.title) + '</div>' +
                '<div class="muted small">' + esc(b ? b.name : 'board ' + c.board_id) + ' · ' + esc(c.status) + (c.owner ? ' · owner ' + esc(c.owner.handle) : '') + '</div></div>' +
                (c.priority ? '<span class="badge priority">P' + c.priority + '</span>' : '') +
                '</div>';
            }).join('') + '</div>'
          : '<div class="panel muted">Nothing ready right now.</div>');
    } catch (err) {
      content.innerHTML = '<div class="panel">' + esc(err.message) + '</div>';
    }
  }

  async function openReview() {
    stopDashboardTimer();
    state.view = { type: 'review' };
    renderBoardList();
    const content = $('#content');
    content.innerHTML = '<div class="muted">Loading review queue.</div>';
    try {
      const data = await api('/api/review?limit=200');
      const cards = data.cards || [];
      content.innerHTML =
        '<div class="view-header"><div><h1>Review queue</h1><div class="sub">Cards awaiting independent verification, oldest first. Shows creator/attempt authors, artifacts/transcripts, reviewer assignment and time in review.</div></div></div>' +
        (cards.length
          ? '<div class="list">' + cards.map((c) => {
              const b = state.boards.find((x) => x.id === c.board_id);
              const creator = (c.creator || {}).handle || '?';
              const authors = (c.attempt_authors || []).map((a) => '@' + a.handle).join(', ') || 'none';
              const assigned = (c.assigned_reviewer || {}).handle;
              const eligible = (c.eligible_reviewers || []).map((a) => '@' + a.handle).join(', ') || 'none';
              const artifacts = c.artifacts || [];
              const links = artifacts.map((a) =>
                '<a href="#" data-download-artifact="' + a.id + '" data-filename="' + esc(a.filename) + '">' + esc(a.filename) + '</a>'
              ).join(', ');
              return '<div class="list-row clickable" data-open-card="' + c.id + '">' +
                '<div class="grow"><div><b>#' + c.id + '</b> ' + esc(c.title) + '</div>' +
                '<div class="muted small">' + esc(b ? b.name : 'board ' + c.board_id) + ' &middot; in review ' + esc(fmtDuration(c.time_in_review_seconds)) +
                ' &middot; creator @' + esc(creator) + ' &middot; attempts ' + esc(authors) +
                ' &middot; reviewer ' + (assigned ? '@' + esc(assigned) : 'unassigned') + ' (eligible: ' + esc(eligible) + ')</div>' +
                (c.result_summary ? '<div class="small" style="margin-top:4px">' + esc(c.result_summary.slice(0, 220)) + '</div>' : '') +
                (links ? '<div class="small" style="margin-top:4px">artifacts: ' + links + '</div>' : '') +
                '</div>' +
                (c.priority ? '<span class="badge priority">P' + c.priority + '</span>' : '') +
                '<span class="badge">review</span>' +
                '</div>';
            }).join('') + '</div>'
          : '<div class="panel muted">Review queue is empty.</div>');
    } catch (err) {
      content.innerHTML = '<div class="panel">' + esc(err.message) + '</div>';
    }
  }

  function dashCardLink(id, title) {
    return '<a href="#" data-open-card="' + id + '">#' + id + ' ' + esc(title || '') + '</a>';
  }

  function renderDashboard(d) {
    state.dashboard = d;
    const slots = d.slots || {};
    const tok = d.tokens || {};
    const fail = d.failures || {};
    const ver = d.verification || {};
    const alerts = d.alerts || [];
    const pct = (v) => (v == null ? '-' : (100 * Number(v)).toFixed(1) + '%');
    const kpi = (label, value, sub) => '<div class="panel" style="margin:0"><div class="muted small">' + esc(label) + '</div><div style="font-size:22px;font-weight:600">' + value + '</div>' + (sub ? '<div class="muted small">' + sub + '</div>' : '') + '</div>';
    const alertHtml = alerts.length
      ? alerts.map((a) => '<div class="list-row"><div class="grow"><span class="badge" style="background:' + (a.severity === 'critical' ? '#b42318' : '#b54708') + ';color:#fff">' + esc(a.severity) + '</span> <b>' + esc(a.rule) + '</b> ' + (a.card_id ? dashCardLink(a.card_id, a.title || '') : '') + (a.attempt_id ? ' <span class="muted small">attempt #' + a.attempt_id + '</span>' : '') + '<div class="small">' + esc(a.message) + '</div></div></div>').join('')
      : '<div class="muted small">No active alerts.</div>';
    const leaseRows = ((d.claims && d.claims.active_leases) || []).map((l) => '<tr><td>' + dashCardLink(l.card_id, l.title) + '</td><td>' + esc(l.status) + '</td><td>' + esc(l.owner || '-') + '</td><td>' + esc(fmtDuration(l.seconds_remaining)) + (l.expiring_soon ? ' <span class="badge">expiring</span>' : '') + '</td></tr>').join('');
    const runRows = ((d.attempts && d.attempts.running_attempts) || []).map((a) => '<tr><td>#' + a.attempt_id + '</td><td>' + dashCardLink(a.card_id, a.card_title) + '</td><td>' + esc(a.runner || '-') + (a.model ? ' / ' + esc(a.model) : '') + '</td><td>' + esc(fmtDuration(a.elapsed_seconds)) + (a.budget_seconds != null ? ' / ' + esc(fmtDuration(a.budget_seconds)) : '') + '</td><td>' + (a.prompt_tokens || 0) + '+' + (a.completion_tokens || 0) + '</td><td>$' + Number(a.cost_usd || 0).toFixed(4) + '</td></tr>').join('');
    const hourlyRows = ((d.throughput && d.throughput.hourly) || []).slice().reverse().map((b) => '<tr><td>' + esc(b.bucket) + '</td><td>' + b.attempts + '</td><td>' + (b.prompt_tokens || 0) + '+' + (b.completion_tokens || 0) + '</td><td>$' + Number(b.cost_usd || 0).toFixed(4) + '</td></tr>').join('');
    const dailyRows = ((d.throughput && d.throughput.daily) || []).slice().reverse().map((b) => '<tr><td>' + esc(b.bucket) + '</td><td>' + b.attempts + '</td><td>' + (b.prompt_tokens || 0) + '+' + (b.completion_tokens || 0) + '</td><td>$' + Number(b.cost_usd || 0).toFixed(4) + '</td></tr>').join('');
    const breakdown = (title, rows) => '<div class="panel"><h2>' + title + '</h2><table class="kv"><thead><tr><th>name</th><th>attempts</th><th>ok/fail</th><th>tokens</th><th>cost</th></tr></thead><tbody>' + (Object.keys(rows || {}).length ? Object.keys(rows).sort().map((k) => { const b = rows[k]; return '<tr><td>' + esc(k) + '</td><td>' + b.attempts + '</td><td>' + (b.succeeded || 0) + '/' + ((b.failed || 0) + (b.preempted || 0)) + '</td><td>' + (b.prompt_tokens || 0) + '+' + (b.completion_tokens || 0) + '</td><td>$' + Number(b.cost_usd || 0).toFixed(4) + '</td></tr>'; }).join('') : '<tr><td class="muted" colspan="5">No attempts</td></tr>') + '</tbody></table></div>';
    const failRows = (fail.recent || []).map((f) => '<tr><td>' + dashCardLink(f.card_id, f.card_title) + '</td><td>#' + f.attempt_id + '</td><td>' + esc(f.status) + '</td><td>' + esc(f.runner || '-') + (f.model ? ' / ' + esc(f.model) : '') + '</td><td class="small">' + esc(f.summary || '') + '</td><td>' + esc(fmtTime(f.ended_at)) + '</td></tr>').join('');
    const wipRows = ((d.cards && d.cards.wip_cards) || []).map((c) => '<tr><td>' + dashCardLink(c.card_id, c.title) + '</td><td>' + esc(fmtTime(c.lease_expires_at)) + '</td><td>' + esc(fmtTime(c.updated_at)) + '</td></tr>').join('');
    const boardRows = ((d.cards && d.cards.by_board) || []).map((b) => '<tr><td>' + esc(b.name) + '</td><td>' + b.total + '</td><td>' + b.wip + '</td><td>' + b.in_review + '</td><td class="small">' + esc(Object.keys(b.by_status || {}).map((k) => k + ':' + b.by_status[k]).join(', ')) + '</td></tr>').join('');
    const utilPct = slots.utilization == null ? 0 : Math.min(100, 100 * slots.utilization);
    $('#content').innerHTML =
      '<div class="view-header"><div><h1>Monitoring dashboard</h1><div class="sub">Auto-refresh every 15s — generated ' + esc(fmtTime(d.generated_at)) + ' · Prometheus: <span class="mono">GET /api/metrics/prometheus</span> (Bearer auth)</div></div><div><button class="ghost" id="dashboard-refresh">Refresh now</button></div></div>' +
      '<div class="panel"><h2>Alerts (' + alerts.length + ')</h2>' + alertHtml + '</div>' +
      '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px">' +
        kpi('WIP (In Progress)', d.cards.wip, 'review ' + d.cards.in_review + ' / total ' + d.cards.total) +
        kpi('Ready queue', d.queue.ready, 'backlog ' + d.queue.backlog) +
        kpi('Active claims', d.claims.active, 'expiring ' + d.claims.expiring_soon + ' / expired ' + d.claims.expired) +
        kpi('Running attempts', d.attempts.running, 'total ' + d.attempts.total + ' / avg ' + esc(fmtDuration((d.attempts.duration_seconds || {}).avg))) +
        kpi('Slot utilization', pct(slots.utilization), slots.active_slots + ' / ' + slots.swarm_budget + ' (max ' + slots.max_slots + ', reserve ' + slots.human_reserve + ')') +
        kpi('Tokens', String(tok.total || 0), (tok.prompt || 0) + '+' + (tok.completion || 0)) +
        kpi('Cost (USD)', '$' + Number(tok.cost_usd || 0).toFixed(4), 'all attempts') +
        kpi('Failure rate', pct(fail.failure_rate), (fail.failed || 0) + ' failed / ' + (fail.preempted || 0) + ' preempted / ' + (fail.retry_attempts || 0) + ' retries') +
        kpi('Verification pass', pct(ver.pass_rate), (ver.verified || 0) + ' verified / ' + (ver.disputed || 0) + ' disputed / ' + (ver.in_review || 0) + ' in review') +
        kpi('Human preemptions', d.preemption.human_preemption_events, (d.preemption.preempted_attempts || 0) + ' preempted attempts') +
      '</div>' +
      '<div class="panel"><h2>Slots</h2><div style="background:#eee;height:14px;border-radius:7px;overflow:hidden;margin-bottom:6px"><div style="width:' + utilPct.toFixed(1) + '%;height:14px;background:#2563eb"></div></div><div class="muted small">' + (slots.active_slots || 0) + ' active / ' + (slots.swarm_budget || 0) + ' swarm budget (' + (slots.free_slots || 0) + ' free)</div></div>' +
      '<div class="grid-2"><div>' +
        '<div class="panel"><h2>Active leases (' + (d.claims.active || 0) + ')</h2>' + (leaseRows ? '<table class="kv"><thead><tr><th>card</th><th>status</th><th>owner</th><th>expires in</th></tr></thead><tbody>' + leaseRows + '</tbody></table>' : '<div class="muted small">No active claims.</div>') + '</div>' +
        '<div class="panel"><h2>Running attempts (' + (d.attempts.running || 0) + ')</h2>' + (runRows ? '<table class="kv"><thead><tr><th>attempt</th><th>card</th><th>runner/model</th><th>elapsed/budget</th><th>tokens</th><th>cost</th></tr></thead><tbody>' + runRows + '</tbody></table>' : '<div class="muted small">No running attempts.</div>') + '</div>' +
        '<div class="panel"><h2>Recent failures (' + ((fail.recent || []).length) + ')</h2>' + (failRows ? '<table class="kv"><thead><tr><th>card</th><th>attempt</th><th>status</th><th>runner/model</th><th>summary</th><th>ended</th></tr></thead><tbody>' + failRows + '</tbody></table>' : '<div class="muted small">No failed/preempted/cancelled attempts.</div>') + '</div>' +
        '<div class="panel"><h2>WIP cards (' + ((d.cards.wip_cards || []).length) + ')</h2>' + (wipRows ? '<table class="kv"><thead><tr><th>card</th><th>lease expires</th><th>updated</th></tr></thead><tbody>' + wipRows + '</tbody></table>' : '<div class="muted small">No cards In Progress.</div>') + '</div>' +
      '</div><div>' +
        '<div class="panel"><h2>Tokens/cost per hour (last 24h)</h2><table class="kv"><thead><tr><th>hour (UTC)</th><th>attempts</th><th>tokens</th><th>cost</th></tr></thead><tbody>' + hourlyRows + '</tbody></table></div>' +
        '<div class="panel"><h2>Tokens/cost per day (last 7d)</h2><table class="kv"><thead><tr><th>day (UTC)</th><th>attempts</th><th>tokens</th><th>cost</th></tr></thead><tbody>' + dailyRows + '</tbody></table></div>' +
        breakdown('By runner', d.by_runner) + breakdown('By model', d.by_model) + breakdown('By role', d.by_role) +
        '<div class="panel"><h2>Cards by board</h2><table class="kv"><thead><tr><th>board</th><th>total</th><th>wip</th><th>review</th><th>by status</th></tr></thead><tbody>' + (boardRows || '<tr><td class="muted" colspan="5">No boards</td></tr>') + '</tbody></table></div>' +
      '</div></div>';
    const refreshBtn = $('#dashboard-refresh');
    if (refreshBtn) refreshBtn.onclick = () => openDashboard(false);
  }

  async function openDashboard(startTimer) {
    if (startTimer !== false) {
      stopDashboardTimer();
      state.dashboardTimer = setInterval(() => {
        if (state.view.type === 'dashboard') openDashboard(false);
      }, 15000);
    }
    state.view = { type: 'dashboard' };
    renderBoardList();
    const content = $('#content');
    if (!state.dashboard) content.innerHTML = '<div class="muted">Loading dashboard.</div>';
    try {
      const data = await api('/api/dashboard');
      if (state.view.type !== 'dashboard') return;
      renderDashboard(data);
    } catch (err) {
      content.innerHTML = '<div class="panel">' + esc(err.message) + '</div>';
    }
  }

  async function openStats() {
    stopDashboardTimer();
    state.view = { type: 'stats' };
    renderBoardList();
    const content = $('#content');
    content.innerHTML = '<div class="muted">Loading stats.</div>';
    try {
      const s = await api('/api/stats');
      state.stats = s;
      renderSidebarStats(s);
      const statusRows = Object.keys(s.cards_by_status || {}).map((k) => '<tr><td>' + esc(k) + '</td><td>' + s.cards_by_status[k] + '</td></tr>').join('');
      const attemptRows = Object.keys(s.attempts_by_status || {}).map((k) => '<tr><td>' + esc(k) + '</td><td>' + s.attempts_by_status[k] + '</td></tr>').join('');
      const m = s.metrics || {};
      const metricTable = (title, rows) => '<div class="panel"><h2>' + title + '</h2><table class="kv"><thead><tr><th>name</th><th>attempts</th><th>ok/fail</th><th>tokens</th><th>cost</th><th>avg dur</th></tr></thead><tbody>' +
        (Object.keys(rows || {}).length
          ? Object.keys(rows).sort().map((k) => {
              const b = rows[k];
              const ok = (b.by_status || {}).succeeded || 0;
              const fail = b.attempts - ok;
              return '<tr><td>' + esc(k) + '</td><td>' + b.attempts + '</td><td>' + ok + '/' + fail + '</td><td>' + (b.prompt_tokens || 0) + '+' + (b.completion_tokens || 0) + '</td><td>$' + Number(b.cost_usd || 0).toFixed(4) + '</td><td>' + esc(fmtDuration(b.avg_seconds)) + '</td></tr>';
            }).join('')
          : '<tr><td class="muted" colspan="6">No attempts</td></tr>') + '</tbody></table></div>';
      const lat = m.latency_seconds || {};
      content.innerHTML =
        '<div class="view-header"><div><h1>Stats</h1><div class="sub">Derived from the ledger (cards, claims, attempts, events, artifacts).</div></div></div>' +
        '<div class="grid-2"><div>' +
          '<div class="panel"><h2>Cards by status</h2><table class="kv"><tbody>' + (statusRows || '<tr><td class="muted">No cards</td></tr>') + '</tbody></table></div>' +
          '<div class="panel"><h2>Attempts by status</h2><table class="kv"><tbody>' + (attemptRows || '<tr><td class="muted">No attempts</td></tr>') + '</tbody></table></div>' +
          metricTable('Metrics by runner', m.by_runner) +
          metricTable('Metrics by model', m.by_model) +
        '</div><div>' +
          '<div class="panel"><h2>Overview</h2><dl class="kv">' +
            '<dt>Boards</dt><dd>' + s.boards + '</dd>' +
            '<dt>Cards total</dt><dd>' + s.cards_total + '</dd>' +
            '<dt>Ready queue</dt><dd>' + s.ready_queue + '</dd>' +
            '<dt>Active claims</dt><dd>' + s.active_claims + '</dd>' +
            '<dt>Running attempts</dt><dd>' + s.active_attempts + '</dd>' +
            '<dt>Attempts total</dt><dd>' + s.attempts_total + '</dd>' +
            '<dt>Prompt tokens</dt><dd>' + (s.tokens.prompt || 0) + '</dd>' +
            '<dt>Completion tokens</dt><dd>' + (s.tokens.completion || 0) + '</dd>' +
            '<dt>Cost (USD)</dt><dd>$' + Number(s.tokens.cost_usd || 0).toFixed(4) + '</dd>' +
            '<dt>Avg attempt duration</dt><dd>' + esc(fmtDuration(lat.avg)) + '</dd>' +
            '<dt>Max attempt duration</dt><dd>' + esc(fmtDuration(lat.max)) + '</dd>' +
            '<dt>Comments</dt><dd>' + s.comments + '</dd>' +
            '<dt>Events</dt><dd>' + s.events + '</dd>' +
            '<dt>Artifacts</dt><dd>' + s.artifacts + '</dd>' +
          '</dl></div>' +
          '<div class="panel"><h2>Verification</h2><dl class="kv">' +
            '<dt>In review</dt><dd>' + ((s.verification || {}).in_review || 0) + '</dd>' +
            '<dt>Verified</dt><dd>' + ((s.verification || {}).verified || 0) + '</dd>' +
            '<dt>Disputed</dt><dd>' + ((s.verification || {}).disputed || 0) + '</dd>' +
            '<dt>Pass rate</dt><dd>' + ((s.verification || {}).pass_rate == null ? '-' : (100 * s.verification.pass_rate).toFixed(1) + '%') + '</dd>' +
            '<dt>Dispute rate</dt><dd>' + ((s.verification || {}).dispute_rate == null ? '-' : (100 * s.verification.dispute_rate).toFixed(1) + '%') + '</dd>' +
            '<dt>Avg current review age</dt><dd>' + esc(fmtDuration((s.verification || {}).avg_time_in_review_seconds)) + '</dd>' +
          '</dl></div>' +
        '</div></div>';
    } catch (err) {
      content.innerHTML = '<div class="panel">' + esc(err.message) + '</div>';
    }
  }

  function highlightSnippet(snippet) {
    const escaped = esc(snippet || '');
    return escaped.replace(/\[([^\]]*)\]/g, '<mark>$1</mark>');
  }

  async function openSearch(query, filters) {
    filters = filters || {};
    stopDashboardTimer();
    state.view = { type: 'search', query, filters };
    renderBoardList();
    const content = $('#content');
    content.innerHTML = '<div class="muted">Searching…</div>';
    const params = new URLSearchParams({ q: query, limit: '100' });
    if (filters.status) params.set('status', filters.status);
    if (filters.label) params.set('label', filters.label);
    if (filters.card) params.set('card', filters.card);
    try {
      const data = await api('/api/search?' + params.toString());
      const hits = data.hits || [];
      const statuses = ['', 'Backlog', 'Ready', 'In Progress', 'Review', 'Blocked', 'Done', 'Cancelled'];
      content.innerHTML =
        '<div class="view-header"><div><h1>Search: ' + esc(query) + '</h1><div class="sub">' +
          hits.length + ' hit(s)' + (data.total != null ? ' of ' + data.total : '') +
          ' (mode=' + esc(data.mode || '-') + ') across cards, comments, attempts, and artifacts.</div></div></div>' +
        '<form id="search-filters" class="panel toolbar">' +
          '<label class="small muted">Status</label><select id="sf-status">' + statuses.map((s) => '<option value="' + esc(s) + '"' + ((filters.status || '') === s ? ' selected' : '') + '>' + esc(s || 'any') + '</option>').join('') + '</select>' +
          '<label class="small muted">Label</label><input id="sf-label" value="' + esc(filters.label || '') + '" placeholder="label" style="width:130px">' +
          '<label class="small muted">Card</label><input id="sf-card" type="number" min="1" value="' + esc(filters.card || '') + '" placeholder="id" style="width:80px">' +
          '<button type="submit">Apply filters</button>' +
        '</form>' +
        (hits.length ? hits.map((h) =>
          '<div class="search-hit">' +
            '<div><span class="badge kind">' + esc(h.kind) + '</span> ' +
            '<span class="hit-title" data-open-card="' + h.card_id + '">' + esc(h.title) + '</span></div>' +
            '<div class="muted small">' + esc(h.board_name || '') + (h.status ? ' · ' + esc(h.status) : '') + (h.author ? ' · ' + esc(h.author) : '') + (h.labels && h.labels.length ? ' · ' + h.labels.map(esc).join(', ') : '') + '</div>' +
            '<div class="small" style="margin-top:4px">' + highlightSnippet(h.snippet) + '</div>' +
          '</div>'
        ).join('') : '<div class="panel muted">No results.</div>');
      const form = $('#search-filters');
      if (form) {
        form.onsubmit = (e) => {
          e.preventDefault();
          openSearch(query, {
            status: $('#sf-status').value,
            label: $('#sf-label').value.trim(),
            card: $('#sf-card').value.trim(),
          });
        };
      }
    } catch (err) {
      content.innerHTML = '<div class="panel">' + esc(err.message) + '</div>';
    }
  }

  // ------------------------------------------------------------------- boot
  function renderSignedOut() {
    $('#content').innerHTML =
      '<div class="panel" style="max-width:620px">' +
        '<h2>Welcome to swarmboard</h2>' +
        '<p>Local <span class="mono">--auth none</span> servers work without a token (actor defaults to operator). ' +
        '<span class="mono">--auth token</span> servers need a bearer token created on the server host:</p>' +
        '<pre class="mono pre">python -m swarmboard actor create --db data/swarmboard.db --handle my-name --kind human</pre>' +
        '<button class="primary" id="signed-out-token-btn">Set actor / token</button>' +
      '</div>';
    const btn = $('#signed-out-token-btn');
    if (btn) btn.onclick = openTokenModal;
  }

  async function renderCurrent() {
    if (!state.actor) { renderSignedOut(); return; }
    if (state.view.type === 'board') {
      if (!state.view.boardId) {
        if (state.boards.length) state.view.boardId = state.boards[0].id;
        else {
          $('#content').innerHTML = '<div class="panel muted">No boards yet. Create one via the API (<span class="mono">POST /api/boards</span>) or bootstrap the seed.</div>';
          return;
        }
      }
      await renderBoard(state.view.boardId);
    } else if (state.view.type === 'card') {
      await renderCard(state.view.cardId);
    } else if (state.view.type === 'search') {
      await openSearch(state.view.query, state.view.filters);
    } else if (state.view.type === 'ready') {
      await openReady();
    } else if (state.view.type === 'review') {
      await openReview();
    } else if (state.view.type === 'stats') {
      await openStats();
    } else if (state.view.type === 'dashboard') {
      await openDashboard(true);
    }
  }

  async function boot() {
    try {
      state.actor = await api('/api/me');
    } catch (err) {
      if (err.status === 401) {
        state.actor = null;
        updateActorBadge();
        renderSignedOut();
        openTokenModal();
        return;
      }
      toast(err.message, true);
      return;
    }
    updateActorBadge();
    try {
      await loadBoards();
      await refreshStats();
    } catch (err) {
      toast(err.message, true);
    }
    await renderCurrent();
  }

  // ----------------------------------------------------------- global wiring
  function bind() {
    $('#token-btn').addEventListener('click', openTokenModal);
    $('#refresh-btn').addEventListener('click', async () => {
      try { await loadBoards(); await refreshStats(); await renderCurrent(); }
      catch (err) { toast(err.message, true); }
    });
    $('#search-form').addEventListener('submit', (e) => {
      e.preventDefault();
      const q = $('#search-input').value.trim();
      if (q) openSearch(q);
    });
    $('#board-list').addEventListener('click', (e) => {
      const btn = e.target.closest('.board-btn');
      if (btn) openBoard(Number(btn.dataset.boardId));
    });
    $$('.nav-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (btn.dataset.view === 'ready') openReady();
        else if (btn.dataset.view === 'review') openReview();
        else if (btn.dataset.view === 'dashboard') openDashboard();
        else if (btn.dataset.view === 'stats') openStats();
      });
    });
    $('#content').addEventListener('click', async (e) => {
      const dlBtn = e.target.closest('[data-download-artifact]');
      if (dlBtn) { e.preventDefault(); downloadArtifact(Number(dlBtn.dataset.downloadArtifact), dlBtn.dataset.filename); return; }
      const tpBtn = e.target.closest('[data-transcript-preview]');
      if (tpBtn) {
        e.preventDefault();
        const aid = Number(tpBtn.dataset.transcriptPreview);
        const pre = document.getElementById('transcript-preview-' + aid);
        if (!pre) return;
        pre.textContent = 'Loading transcript...';
        try {
          const data = await api('/api/attempts/' + aid + '/transcript/preview?limit=200');
          const lines = (data.lines || []).map((entry) => {
            if (entry.line !== undefined) return '[' + (entry.type || 'log') + '] ' + entry.line;
            if (entry.type === 'exit') return '[exit] code=' + entry.code;
            if (entry.type === 'result') return '[result] ' + JSON.stringify(entry.result || {});
            return JSON.stringify(entry);
          });
          pre.textContent = (data.summary ? 'Summary: ' + data.summary + '\n' : '') + (lines.length ? lines.join('\n') : '(empty transcript)');
        } catch (err) {
          pre.textContent = 'error: ' + err.message;
        }
        return;
      }
      const openCardBtn = e.target.closest('[data-open-card]');
      if (openCardBtn) { e.preventDefault(); openCard(Number(openCardBtn.dataset.openCard)); return; }
      const addBtn = e.target.closest('[data-add-status]');
      if (addBtn) { e.preventDefault(); openNewCardModal(state.currentBoard.id, addBtn.dataset.addStatus); return; }
      if (e.target.closest('#new-card-top')) { openNewCardModal(state.currentBoard.id, state.currentBoard.columns[0] || 'Backlog'); return; }
      const subBtn = e.target.closest('[data-subboard]');
      if (subBtn) { openBoard(Number(subBtn.dataset.subboard)); return; }
      if (e.target.closest('#back-btn')) {
        const boardId = (state.cardDetail && state.cardDetail.board && state.cardDetail.board.id) || state.view.boardId;
        if (boardId) openBoard(boardId);
        return;
      }
      if (e.target.closest('#refresh-card')) { renderCard(state.view.cardId); return; }
      if (e.target.closest('#claim-btn')) { claimCard(state.view.cardId); return; }
      if (e.target.closest('#heartbeat-btn')) { heartbeatCard(state.view.cardId); return; }
      if (e.target.closest('#release-btn')) { releaseCard(state.view.cardId); return; }
      const cardEl = e.target.closest('.card[data-card-id]');
      if (cardEl) { openCard(Number(cardEl.dataset.cardId)); return; }
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    bind();
    boot();
  });
})();
