(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = { me: null, data: null, detail: null, selected: null, busy: false,
    refreshing: false, older: [], historyMode: false, eventSnapshot: null, nextBefore: null, reviewKey: null, strategyKey: null, policyKey: null };
  let token = '';
  let tokenRequired = false;
  const node = (tag, text, className) => {
    const item = document.createElement(tag);
    if (text !== undefined && text !== null) item.textContent = String(text);
    if (className) item.className = className;
    return item;
  };
  const json = (value) => JSON.stringify(value, null, 2);
  const can = (permission) => Boolean(state.me && state.me.permissions.includes(permission) && !state.busy);
  const reason = (action) => $('control-reason').value.trim() || `Browser operator ${action} request`;
  const badge = (value) => node('span', value, 'pill ' +
    (['CLOSED', 'COMPLETED', 'VERIFIED', 'ACCEPTED', 'APPLIED'].includes(value) ? 'ok' :
      ['FAILED', 'REJECTED', 'REGRESSION', 'UNCERTAIN'].includes(value) ? 'bad' : 'warn'));
  function notice(message, error = false) {
    $('notice').textContent = message;
    $('notice').classList.toggle('hidden', !message);
    $('notice').classList.toggle('error', error);
  }
  function disconnect() {
    token = '';
    state.me = state.data = state.detail = state.selected = null;
    state.older = [];
    state.historyMode = false; state.eventSnapshot = null;
    state.reviewKey = state.strategyKey = state.policyKey = null;
    $('operator-token').value = '';
    $('identity').textContent = 'Disconnected';
    $('connection-dot').classList.remove('connected');
    $('console').classList.add('hidden');
    $('login-form').classList.toggle('hidden', !tokenRequired);
    $('disconnect').classList.add('hidden');
    for (const id of ['task-list', 'messages', 'sessions', 'reviews', 'events', 'goal-state', 'strategies', 'proposal-recovery']) $(id).replaceChildren();
  }
  async function api(path, body) {
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(path, { method: body === undefined ? 'GET' : 'POST',
        headers: { ...(token ? { Authorization: 'Bearer ' + token } : {}), 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store',
        credentials: 'omit', signal: controller.signal });
      const data = await response.json();
      if (!response.ok) {
        if (response.status === 401) disconnect();
        throw new Error(typeof data.detail === 'string' ? data.detail : json(data.detail || data));
      }
      return data;
    } finally { clearTimeout(deadline); }
  }
  async function mutate(work) {
    if (state.busy) return;
    state.busy = true;
    controls();
    try { await work(); notice('Action recorded.'); }
    catch (error) { notice(error.message, true); }
    finally { state.busy = false; controls(); await refresh(); }
  }
  function controls() {
    for (const button of document.querySelectorAll('[data-permission]')) button.disabled = !can(button.dataset.permission) || button.dataset.blocked === 'true';
    const queued = state.detail && ['OPEN', 'WAITING'].includes(state.detail.issue.status);
    for (const id of ['select-next', 'vote-up', 'vote-down']) $(id).disabled ||= !queued;
    $('send-message').disabled ||= !queued;
    const scheduler = state.data && state.data.scheduler;
    for (const id of ['scheduler-pause', 'scheduler-resume', 'scheduler-stop']) $(id).disabled ||= !scheduler || scheduler.mode === 'UNAVAILABLE';
    $('select-next').disabled ||= !scheduler || scheduler.mode === 'UNAVAILABLE';
    $('retry-issue').classList.toggle('hidden', !state.detail || state.detail.issue.status !== 'FAILED');
    $('retry-issue').disabled ||= Boolean(state.detail && state.detail.proposals.some((proposal) => ['APPLIED', 'PREPARED'].includes(proposal.status)));
    $('submit-task').disabled ||= $('task-kind').value === 'goal' && !$('goal-policy').value;
  }
  function renderPolicies() {
    const policies = state.data.goal_policies;
    const key = JSON.stringify(policies);
    if (state.policyKey !== key) {
      const selected = $('goal-policy').value;
      $('goal-policy').replaceChildren(...policies.map((policy) => {
        const option = node('option', `${policy.policy_id} · ${policy.kind}`);
        option.value = policy.policy_id;
        return option;
      }));
      if (policies.some((policy) => policy.policy_id === selected)) $('goal-policy').value = selected;
      state.policyKey = key;
    }
    const chosen = policies.find((policy) => policy.policy_id === $('goal-policy').value);
    $('policy-description').textContent = chosen ? Object.values(chosen.requirements).join(' ') : 'No host goal policy is configured.';
  }
  function renderQueue() {
    const issues = state.data.issues;
    $('task-count').textContent = issues.length;
    $('task-list').replaceChildren(...issues.map((issue) => {
      const button = node('button', null, 'task-card' + (issue.issue_id === state.selected ? ' selected' : ''));
      button.dataset.issueId = issue.issue_id;
      const heading = node('div', null, 'section-heading');
      heading.append(node('span', `Priority ${issue.priority_score}`, 'small'), badge(issue.status));
      button.append(heading, node('strong', issue.title), node('span', issue.issue_id.slice(0, 12), 'small mono'));
      button.addEventListener('click', () => selectTask(issue.issue_id));
      return button;
    }));
    if (!issues.length) $('task-list').append(node('p', 'No tasks yet. Add work above.', 'empty'));
  }
  function renderStrategies() {
    const strategies = state.data.strategies;
    const key = JSON.stringify(strategies);
    if (state.strategyKey === key) return;
    state.strategyKey = key;
    const grid = node('div', null, 'strategy-grid');
    for (const proposal of strategies.proposals) {
      const card = node('article', null, 'strategy-card');
      card.append(node('h3', `Proposal v${proposal.version_number}`), node('p', proposal.logic_description));
      const score = strategies.evaluations.find((evaluation) => evaluation.proposal_version === proposal.version_number);
      if (score) {
        card.append(badge(score.report.decision));
        card.append(node('p', `${(score.report.baseline_score * 100).toFixed(1)}% → ${(score.report.candidate_score * 100).toFixed(1)}%`, 'score'));
        card.append(node('p', `${score.report.delta_percentage_points.toFixed(2)} percentage points · diagnostic comparison`, 'small'));
        const details = node('details');
        details.append(node('summary', 'Per-case scores & provenance'), node('pre', json({ report: score.report, execution: score.execution })));
        card.append(details);
      } else card.append(node('p', 'Not evaluated; not activated.', 'small'));
      const values = node('details');
      values.append(node('summary', 'Proposed configuration'), node('pre', json(proposal.prompt_weights)));
      card.append(values);
      grid.append(card);
    }
    if (!strategies.proposals.length) grid.append(node('p', 'No strategy proposals have been recorded.', 'empty'));
    $('strategies').replaceChildren(grid);
  }
  function renderGlobal() {
    const data = state.data;
    $('mode').textContent = data.scheduler.mode;
    $('queued-count').textContent = (data.counts.OPEN || 0) + (data.counts.WAITING || 0);
    $('closed-count').textContent = data.counts.CLOSED || 0;
    $('strategy-version').textContent = data.strategies.accepted ? `v${data.strategies.accepted.version}` : 'Legacy';
    $('blockers').textContent = data.scheduler.blockers.length ? data.scheduler.blockers.join(' · ') : 'Admission enabled. Eligible queued tasks will run sequentially.';
    $('worker-status').textContent = data.worker.active_session_id ? 'Executing an admitted attempt' : data.worker.running ? 'Worker is observing the queue' : data.worker.configured ? 'Worker is stopped' : 'Worker adapter is not configured';
    $('updated-at').textContent = 'Updated ' + new Date().toLocaleTimeString();
    renderPolicies(); renderQueue(); renderStrategies(); controls();
  }
  function selectTask(identifier) {
    state.selected = identifier;
    state.detail = null;
    state.older = [];
    state.historyMode = false; state.eventSnapshot = null;
    state.reviewKey = null;
    renderQueue();
    controls();
    refreshSelection().catch((error) => notice(error.message, true));
  }
  function renderGoals() {
    const container = $('goal-state');
    const goals = state.detail.goals;
    container.classList.toggle('hidden', !goals.length);
    container.replaceChildren();
    for (const goal of goals) {
      const row = node('div');
      row.append(badge(goal.status), node('p', Object.values(goal.requirements).join(' ')));
      const iteration = goal.progress.iteration;
      row.append(node('p', `Goal ${goal.goal_id.slice(0, 12)} · version ${goal.version}${iteration ? ' · iteration ' + iteration : ''}`, 'small mono'));
      if (goal.progress.goal_stop && goal.progress.goal_stop !== 'verified') row.append(node('p', goal.progress.goal_stop));
      container.append(row);
    }
  }
  function renderSessions() {
    $('sessions').replaceChildren(...state.detail.sessions.map((session) => {
      const row = node('article', null, 'attempt');
      row.dataset.sessionId = session.session_id;
      const title = node('div', null, 'inline');
      title.append(node('span', session.session_id, 'mono small'), badge(session.status));
      row.append(title, node('p', session.execution_summary || 'Attempt has not recorded a terminal result.'));
      if (session.status === 'RUNNING') {
        const active = state.data.worker.active_session_id === session.session_id;
        row.append(node('p', active ? 'Current execution is active. Stop the worker before requesting recovery.' : 'Interrupted or unknown execution. Recovery will inspect the actual parent and children.', 'small'));
        const button = node('button', 'Recover stopped attempt', 'secondary recover-session');
        button.dataset.permission = 'recovery.session';
        button.dataset.sessionId = session.session_id;
        button.dataset.blocked = String(active);
        button.disabled = active || !can('recovery.session');
        button.addEventListener('click', () => mutate(() => api(`/api/sessions/${encodeURIComponent(session.session_id)}/recover`, { reason: reason('session recovery') })));
        row.append(button);
      }
      return row;
    }));
    if (!state.detail.sessions.length) $('sessions').append(node('p', 'No attempts yet.', 'empty'));
    $('proposal-recovery').replaceChildren(...state.detail.proposals.filter((proposal) => proposal.status === 'PREPARED').map((proposal) => {
      const row = node('article', null, 'attempt');
      row.append(node('h3', 'Unresolved Git proposal'), node('p', proposal.proposal_id, 'mono small'));
      const form = node('div', null, 'recovery-form');
      const commit = node('input');
      commit.placeholder = 'Full commit SHA if applied';
      commit.setAttribute('aria-label', 'Applied commit SHA');
      const unchanged = node('button', 'Reconcile unchanged', 'secondary');
      const applied = node('button', 'Reconcile applied', 'secondary');
      for (const button of [unchanged, applied]) { button.dataset.permission = 'recovery.proposal'; button.disabled = !can('recovery.proposal'); }
      unchanged.addEventListener('click', () => mutate(() => api(`/api/proposals/${encodeURIComponent(proposal.proposal_id)}/recover`, { reason: reason('unchanged proposal reconciliation') })));
      applied.addEventListener('click', () => mutate(() => api(`/api/proposals/${encodeURIComponent(proposal.proposal_id)}/recover`, { reason: reason('applied proposal reconciliation'), commit_sha: commit.value })));
      form.append(commit, unchanged, applied); row.append(form); return row;
    }));
  }
  function renderReviews() {
    const verifications = state.detail.verifications;
    const key = JSON.stringify(verifications);
    if (state.reviewKey === key) return;
    const opened = new Set(Array.from($('reviews').querySelectorAll('details[open][data-key]')).map((item) => item.dataset.key));
    state.reviewKey = key;
    $('reviews').replaceChildren(...verifications.map((verification) => {
      const details = node('details');
      details.dataset.key = verification.verification_id;
      details.dataset.verificationId = verification.verification_id;
      details.open = opened.has(verification.verification_id);
      const heading = node('summary', verification.snapshot.message);
      heading.append(badge(verification.decision)); details.append(heading);
      details.append(node('p', `Base ${verification.snapshot.before_sha} · verification ${verification.verification_id}`, 'mono small'));
      if (verification.commit_sha) details.append(node('p', `Committed ${verification.commit_sha}`, 'mono commit-result'));
      if (verification.proposal_status) details.append(badge(verification.proposal_status));
      for (const diff of verification.diffs) {
        details.append(node('h3', diff.filename), node('pre', diff.diff || '(No textual difference)'));
        if (diff.truncated) details.append(node('p', 'Diff display budget reached; the recorded manifest still binds the full contents.', 'small'));
        if (diff.base_unavailable) details.append(node('p', diff.base_unavailable, 'small'));
        if (diff.proposal_no_final_newline) details.append(node('p', 'Proposed file has no final newline.', 'small'));
      }
      if (verification.legacy_sources_unavailable) details.append(node('p', 'This older record retains content hashes without source replacements.', 'small'));
      for (const check of verification.checks) {
        const item = node('div', null, 'check' + (check.decision === 'ACCEPTED' ? '' : ' failed'));
        item.append(node('p', `${check.decision} · exit ${check.exit_code === null ? 'unknown' : check.exit_code} · ${check.argv.join(' ')}`), node('pre', check.output || check.failure || '(No output)'));
        item.append(node('p', `Cleanup ${check.cleanup ? 'confirmed' : 'uncertain'} · ${check.image_id || 'image unknown'}`, 'small mono'));
        details.append(item);
      }
      return details;
    }));
    if (!verifications.length) $('reviews').append(node('p', 'No source proposals have been verified for this task.', 'empty'));
  }
  function renderEvents() {
    const latest = state.historyMode ? state.eventSnapshot : state.detail.events.items;
    const seen = new Set();
    const events = [...latest, ...state.older].filter((event) => !seen.has(event.cursor) && seen.add(event.cursor)).sort((a, b) => b.cursor - a.cursor);
    $('events').replaceChildren(...events.map((event) => {
      const row = node('article', null, 'event');
      row.dataset.signalId = event.signal_id;
      const heading = node('header');
      heading.append(node('span', `${event.source_agent} · ${event.action_type}`, 'source'), node('time', new Date(event.timestamp * 1000).toLocaleTimeString(), 'small'));
      row.append(heading, node('p', event.preview + (event.truncated ? '…' : ''), 'preview'));
      return row;
    }));
    if (!events.length) $('events').append(node('p', 'No events yet.', 'empty'));
    if (!state.historyMode) state.nextBefore = state.detail.events.next_before;
    $('earlier-events').classList.toggle('hidden', !state.nextBefore);
    $('latest-events').classList.toggle('hidden', !state.historyMode);
    $('event-mode').textContent = state.historyMode ? 'Viewing retained history' : 'Refreshes every 1.5 seconds';
  }
  function renderDetail() {
    const detail = state.detail;
    $('detail-title').textContent = detail.issue.title;
    $('detail-status').replaceWith(Object.assign(badge(detail.issue.status), { id: 'detail-status' }));
    $('detail-id').textContent = detail.issue.issue_id;
    const content = detail.issue.content;
    $('detail-description').textContent = content.description || '';
    $('messages').replaceChildren(...detail.messages.map((message) => {
      const row = node('article', null, 'message');
      row.append(node('span', `${message.actor} · ${new Date(message.created_at * 1000).toLocaleString()}`, 'small'), node('p', message.body));
      return row;
    }));
    if (!detail.messages.length) $('messages').append(node('p', 'No additional messages.', 'empty'));
    renderGoals(); renderSessions(); renderReviews(); renderEvents(); controls();
  }
  async function refreshSelection() {
    const selected = state.selected;
    if (!selected || !state.me) return;
    const detail = await api(`/api/issues/${encodeURIComponent(selected)}`);
    if (state.selected !== selected) return;
    state.detail = detail;
    renderDetail();
  }
  async function refresh() {
    if (!state.me || state.refreshing) return;
    state.refreshing = true;
    try { state.data = await api('/api/state'); renderGlobal(); await refreshSelection(); }
    catch (error) { notice(error.message, true); }
    finally { state.refreshing = false; }
  }
  async function connect() {
    try {
      state.me = await api('/api/me');
      $('identity').textContent = state.me.actor + (state.me.permissions.includes('issue.submit') ? '' : ' · read only');
      $('connection-dot').classList.add('connected');
      $('login-form').classList.add('hidden'); $('console').classList.remove('hidden');
      $('disconnect').classList.toggle('hidden', !token);
      notice(''); await refresh();
    } catch (error) { disconnect(); notice(error.message, true); }
  }
  $('login-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    token = $('operator-token').value;
    $('operator-token').value = '';
    $('connect').disabled = true;
    try { await connect(); }
    finally { $('connect').disabled = false; }
  });
  $('disconnect').addEventListener('click', () => { disconnect(); notice('Disconnected.'); });
  $('task-kind').addEventListener('change', () => { $('policy-field').classList.toggle('hidden', $('task-kind').value !== 'goal'); controls(); });
  $('goal-policy').addEventListener('change', () => { renderPolicies(); controls(); });
  $('task-form').addEventListener('submit', (event) => {
    event.preventDefault();
    mutate(async () => {
      let description = $('task-description').value;
      let mode = $('task-kind').value;
      let policy = $('goal-policy').value;
      const command = description.match(/^\/goal\s+([A-Za-z0-9_-]+)\s+([\s\S]+)$/);
      if (command) { mode = 'goal'; policy = command[1]; description = command[2]; }
      const body = { title: $('task-title').value || description.slice(0, 80), description, priority: Number($('task-priority').value) };
      if (!Number.isFinite(body.priority)) throw new Error('Priority must be finite.');
      let result;
      if (mode === 'goal') result = await api('/api/goals', { ...body, policy_id: policy });
      else result = await api('/api/report-bug', { ...body, client_viewport: { width: window.innerWidth, height: window.innerHeight }, context_blob: { kind: mode, origin: 'browser' } });
      $('task-title').value = ''; $('task-description').value = '';
      state.selected = result.issue_id; state.older = []; state.reviewKey = null;
      state.historyMode = false; state.eventSnapshot = null;
    });
  });
  $('chat-form').addEventListener('submit', (event) => {
    event.preventDefault();
    mutate(async () => { if (!state.selected) throw new Error('Choose a queued task first.'); await api(`/api/issues/${encodeURIComponent(state.selected)}/messages`, { body: $('chat-message').value }); $('chat-message').value = ''; });
  });
  for (const [id, operation] of [['scheduler-pause', 'pause'], ['scheduler-resume', 'resume'], ['scheduler-stop', 'shutdown']]) $(id).addEventListener('click', () => mutate(() => api('/api/scheduler/control', { operation, ownership_version: state.data.scheduler.ownership_version, reason: reason(operation) })));
  $('select-next').addEventListener('click', () => mutate(() => api(`/api/issues/${encodeURIComponent(state.selected)}/select`, { ownership_version: state.data.scheduler.ownership_version, reason: reason('task selection') })));
  for (const [id, delta] of [['vote-up', 1], ['vote-down', -1]]) $(id).addEventListener('click', () => mutate(() => api(`/api/issues/${encodeURIComponent(state.selected)}/vote`, { delta })));
  $('retry-issue').addEventListener('click', () => mutate(() => api(`/api/issues/${encodeURIComponent(state.selected)}/retry`, { reason: reason('explicit retry') })));
  $('earlier-events').addEventListener('click', async () => {
    if (!state.nextBefore || !state.selected) return;
    try {
      if (!state.historyMode) { state.historyMode = true; state.eventSnapshot = state.detail.events.items; }
      const page = await api(`/api/issues/${encodeURIComponent(state.selected)}/events?before=${state.nextBefore}`);
      state.older.push(...page.items); state.nextBefore = page.next_before; renderEvents();
    }
    catch (error) { notice(error.message, true); }
  });
  $('latest-events').addEventListener('click', () => { state.historyMode = false; state.eventSnapshot = null; state.older = []; renderEvents(); });
  api('/api/access').then((access) => {
    tokenRequired = access.token_required;
    if (!tokenRequired) return connect();
    disconnect();
  }).catch((error) => { disconnect(); notice(error.message, true); });
  setInterval(refresh, 1500);
})();
