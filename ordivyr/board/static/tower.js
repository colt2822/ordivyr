'use strict';
function mountTower(root, token, notify) {
  const $ = selector => root.querySelector(selector);
  const lifetime = new AbortController();
  const auth = token === null ? { 'X-CSRF-Token': S.csrf } : { Authorization: 'Bearer ' + token, 'X-Board-Tower': '1' };
  const svgNS = 'http://www.w3.org/2000/svg';
  function h(tag, attrs = {}, ...kids) {
    const node = tag === 'svg' ? document.createElementNS(svgNS, tag) : document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null || value === false) continue;
      if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else if (key === 'text') node.textContent = value;
      else if (key === 'style') Object.assign(node.style, value);
      else node.setAttribute(key, value === true ? '' : value);
    }
    for (const child of kids.flat()) if (child != null && child !== false) node.append(child);
    return node;
  }
  const T = { data: null, room: null, board: null, saveT: null, drawing: null, tool: 'pen', view: localStorage.getItem('cr-tower-view') || 'today', review: null };
  async function tapi(method, path, body, { signal, key } = {}) {
    if (lifetime.signal.aborted) throw new DOMException('Closed', 'AbortError');
    const r = await fetch(path, { method, headers: { 'Content-Type': 'application/json', ...auth, ...(key && { 'Idempotency-Key': key }) }, signal: signal || lifetime.signal, body: body === undefined ? undefined : JSON.stringify(body) });
    const j = await r.json().catch(() => ({ error: 'bad response' }));
    if (!r.ok) throw new Error(j.error || r.statusText);
    return j;
  }
  const flowPath = '/api/v1/tower';
  const flowHash = '#room=floor-automation/flows';
  const terminal = state => ['SUCCEEDED', 'FAILED', 'NEEDS_REVIEW'].includes(state);
  let flowSession, roomRequest;
  const say = (m, k) => notify(m, k === 'err' ? 'bad' : 'ok');
  const skeleton = (c) => Object.fromEntries(Object.entries(c.schema || {}).map(([k, t]) => [k, t === 'string' ? c.id : t === 'boolean' ? false : t === 'array' ? [] : t === 'object' ? {} : 0]));

  async function refresh() {
    T.data = await tapi('GET', '/api/tower');
    T.review = await tapi('GET', '/api/tower/review').catch(() => null);
    renderSpine();
    const m = !T.room && /^#room=([^/]+)\/(.+)$/.exec(location.hash);     // deep link: #room=<floor>/<room>
    if (m) { const f = T.data.floors.find(x => x.id === m[1]), r = f && f.rooms.find(x => x.id === m[2]); if (r) await openRoom(f, r); }
  }

  function chuteEl(floor, c, outbound) {
    const arrow = c.direction === 'down' ? '↓' : '↑';
    const el = h('div', { class: 'ch' + (outbound ? ' go' : ''), title: `${outbound ? 'Route' : 'Arrivals on'} ${c.id}${c.target ? ' → ' + c.target : ''}` },
      h('b', { text: arrow }), h('i', { text: c.id }), h('em', { class: c.count ? '' : 'z', text: String(c.count) }));
    if (outbound) el.addEventListener('click', async () => {
      try { const r = await tapi('POST', `/api/chutes/${c.id}/route`, { floor_id: floor.id, payload: skeleton(c) }); say(`${c.id} → ${r.target} (inbox ${r.inbox})`, 'ok'); await refresh(); }
      catch (e) { say(e.message, 'err'); }
    });
    return el;
  }

  function renderSpine() {
    const sp = $('#spine'); if (!sp) return;
    sp.replaceChildren(h('div', { class: 'sp-head' }, h('span', { text: 'Tower' }),
      h('button', { title: 'Collapse / expand tower', onclick: () => { sp.classList.toggle('collapsed');  } }, sp.classList.contains('collapsed') ? '»' : '«')));
    if (!T.data || !T.data.floors.length) { sp.append(h('div', { class: 'empty', text: 'No floors.' })); return; }
    sp.append(controlBar(), viewTabs());
    const view = (T.data.views || []).find(v => v.id === T.view);
    const shown = new Set([...(view?.rooms || []), ...(T.data.utility_rooms || [])]);
    const inView = (f, r) => !view || !view.rooms.length || shown.has(`${f.id}/${r.id}`);
    if (view?.filters?.length) for (const flt of view.filters)
      sp.append(h('div', { class: 'vfilter' }, h('button', { text: flt.name + ' →', title: 'Review drafts of kind ' + flt.kind.join(', '), onclick: () => openReview(flt) })));
    for (const f of T.data.floors) {
      if (!f.rooms.some(r => inView(f, r))) continue;
      const rails = { down: [], up: [] };
      for (const c of f.inbound) rails[c.direction].push(chuteEl(f, c, false));
      for (const c of f.outbound) rails[c.direction].push(chuteEl(f, c, true));
      const pills = f.rooms.filter(r => inView(f, r)).map(r => h('button', { class: 'rpill' + (T.room && T.room.f === f.id && T.room.r === r.id ? ' on' : ''), title: r.purpose, onclick: () => openRoom(f, r) },
        r.name, h('span', { class: 'tb', text: r.tier.toUpperCase() }), r.inbox ? h('span', { class: 'ib', text: String(r.inbox) }) : null));
      sp.append(h('div', { class: 'slab' }, h('div', { class: 'rail l' }, rails.down), h('div', { class: 'mid' },
        h('div', { class: 'ttl' }, h('span', { class: 'lvl', text: 'F' + f.level }), h('span', { class: 'nm', text: f.name })), h('div', { class: 'pillrow' }, pills)), h('div', { class: 'rail r' }, rails.up)));
    }
  }

  // ---- one-stop controls: workspace identity, Pause, five work views (switching views is client-only: zero writes)
  function controlBar() {
    const ws = T.data.workspace || {}, paused = !!T.review?.paused;
    const build = ws.build?.commit ? ws.build.commit.slice(0, 8) : 'unknown build';
    const status = !ws.ok ? 'BLOCKED' : ws.edits_enabled ? 'PINNED' : 'UNPINNED';
    const bar = h('div', { class: 'ctl' },
      h('div', { class: 'ws ' + status.toLowerCase(), title: `${ws.root || ''}\nregistry ${ws.registry_sha256 || 'missing'}\n${(ws.problems || []).join('\n')}` },
        h('span', { text: status }), h('span', { class: 'mut', text: `${(ws.root || '').split('/').slice(-2).join('/')} · ${build}` })),
      h('div', { class: 'ctlrow' },
        ws.ok && !ws.edits_enabled ? h('button', { text: 'Pin workspace', onclick: pinWorkspace }) : null,
        h('button', { class: 'pause' + (paused ? ' on' : ''), 'aria-pressed': String(paused), text: paused ? 'PAUSED · Resume' : 'Pause',
          title: 'Pause blocks new staging and dispatch and revokes unused approvals', onclick: () => setPaused(!paused) })));
    return bar;
  }
  function viewTabs() {
    return h('div', { class: 'views', role: 'tablist' }, (T.data.views || []).map(v => h('button', {
      role: 'tab', 'aria-selected': String(T.view === v.id), class: T.view === v.id ? 'on' : '', text: v.name,
      onclick: () => { T.view = v.id; localStorage.setItem('cr-tower-view', v.id); renderSpine(); if (v.id === 'today') openReview(); else {
        closeReview();
        const floor = T.data.floors.find(f => f.rooms.some(r => f.id + '/' + r.id === v.rooms[0]));
        if (floor) openRoom(floor, floor.rooms.find(r => floor.id + '/' + r.id === v.rooms[0]));
      } } })));
  }
  async function pinWorkspace() {
    const ws = T.data.workspace;
    if (!confirm(`Pin this tower root?\n\n${ws.root}\nregistry ${ws.registry_sha256}\n\nReview staging stays off until the served registry matches this pin.`)) return;
    try { await tapi('POST', '/api/tower/workspace/pin', { registry_sha256: ws.registry_sha256 }); say('Workspace pinned', 'ok'); await refresh(); }
    catch (e) { say(e.message, 'err'); }
  }
  async function setPaused(on) {
    try { const r = await tapi('POST', '/api/tower/review/pause', { paused: on }); say(on ? `Paused · ${r.revoked_consents} approval(s) revoked` : 'Resumed', on ? 'err' : 'ok'); }
    catch (e) { say(e.message, 'err'); }
    await refresh(); if (!$('#reviewView')?.hidden) renderReview();
  }

  // ---- Today: one priority draft, its evidence, exact before/after, destination, cost, one decision. Hold is the default.
  function buildReview() {
    if ($('#reviewView')) return;
    $('#towerStage').append(h('section', { id: 'reviewView', hidden: true, 'aria-label': 'Today review' }));
  }
  function closeReview() { const v = $('#reviewView'); if (v) v.hidden = true; }
  async function openReview(filter) {
    buildReview();
    if (T.room) $('#rvClose')?.click();
    T.filter = filter || null;
    $('#reviewView').hidden = false;
    await renderReview();
  }
  const fmtT = t => t ? new Date(t * 1000).toLocaleString() : '—';
  const val = v => v === null || v === undefined ? '—' : typeof v === 'object' ? JSON.stringify(v) : String(v);
  async function renderReview() {
    const box = $('#reviewView'); if (!box) return;
    let today;
    try { today = T.review = await tapi('GET', '/api/tower/review'); } catch (e) { box.replaceChildren(h('p', { class: 'err', text: e.message })); return; }
    const p = today.priority, ws = today.workspace;
    const head = h('header', { class: 'rhead' },
      h('h2', { text: T.filter ? T.filter.name : 'Today' }),
      h('span', { class: 'mut', text: `Decisions ${today.limits.decisions_today}/${today.limits.max_decisions} · paid calls ${today.limits.paid_calls} · provider writes ${today.provider_writes ? 'ON' : 'off'}` }),
      h('span', { class: 'sp' }),
      h('button', { text: 'Refresh reads', title: 'One read pass: rig, Vault, RouterHub, Foundry, Upwork account', onclick: refreshReads }),
      h('button', { class: 'stage-once', text: today.stage_once.ran_today ? 'Staged today' : `Stage once (${today.stage_once.queued})`,
        disabled: today.stage_once.ran_today || today.paused || !ws.ok || !today.stage_once.queued,
        title: `Close of day: one local pass over review/queue, at most ${today.stage_once.cap} cards and 15 minutes, then it stops. Nothing runs overnight.`, onclick: stageOnce }),
      h('button', { class: 'pause' + (today.paused ? ' on' : ''), text: today.paused ? 'PAUSED · Resume' : 'Pause', onclick: () => setPaused(!today.paused) }),
      h('button', { text: '✕', title: 'Close', onclick: closeReview }));
    const banner = !ws.ok ? h('p', { class: 'warn', text: 'Staging blocked: ' + ws.why }) : today.paused ? h('p', { class: 'warn', text: 'Paused: staging and dispatch are blocked.' }) : null;
    const cards = h('div', { class: 'cards' }, today.evidence.cards.length ? today.evidence.cards.map(c => h('div', { class: 'ecard ' + c.status, title: JSON.stringify(c.fields, null, 2) },
      h('b', { text: c.consumer }), h('span', { text: c.status === 'ok' ? 'ok' : `${c.status}${c.reason ? ' · ' + c.reason : ''}` }),
      h('span', { class: 'mut', text: `${c.source || 'no source'} · ${fmtT(c.sampled_at)}` }),
      c.unavailable_fields.length ? h('span', { class: 'mut', text: 'missing: ' + c.unavailable_fields.join(', ') }) : null))
      : h('p', { class: 'mut', text: 'No reads yet today. Click Refresh reads once.' }));
    const main = p ? priorityCard(p) : h('section', { class: 'prio empty' }, h('h3', { text: 'No safe action today.' }),
      h('p', { text: 'Nothing is eligible. Review held items below, file receipts, then close Board.' }));
    const held = h('section', { class: 'held' }, h('h3', { text: `Held (${today.held.length})` }),
      today.held.length ? h('ul', {}, today.held.map(x => h('li', {}, h('b', { text: x.title || x.draft_id }), h('span', { class: 'mut', text: ` r${x.revision} · ` }), h('span', { text: x.reason }))))
        : h('p', { class: 'mut', text: 'Nothing held.' }));
    const recon = today.pending_reconciliation.length ? h('section', { class: 'held' }, h('h3', { text: 'Waiting on you (manual provider step / Unknown)' }),
      h('ul', {}, today.pending_reconciliation.map(x => h('li', {}, h('code', { text: x.effect_key }), ' · ', h('span', { text: x.state }), receiptForm(x.draft_id, x.effect_key), x.state === 'provider_draft_saved' ? readbackBtn(x.draft_id, x.effect_key) : null)))) : null;
    box.replaceChildren(...[head, banner, cards, main, recon, held].filter(Boolean));
  }
  function priorityCard(p) {
    const checks = h('ul', { class: 'checks' }, p.checks.map(c => h('li', { class: c.ok ? 'ok' : 'bad', text: `${c.ok ? '✓' : '✕'} ${c.name}${c.detail ? ' — ' + c.detail : ''}` })));
    const diff = h('table', { class: 'diff' }, h('thead', {}, h('tr', {}, ['Field', 'Change', 'Before', 'After'].map(t => h('th', { text: t })))),
      h('tbody', {}, p.diff.map(r => h('tr', { class: r.op }, h('td', { text: r.field }), h('td', { text: r.op }), h('td', { text: val(r.before) }), h('td', { text: val(r.after) })))));
    const hold = h('button', { class: 'hold', text: 'Hold', onclick: () => decide(p, 'hold') });
    const card = h('section', { class: 'prio' },
      h('h3', { text: p.title }),
      h('p', { class: 'mut', text: `${p.kind} · local ${p.draft_id} · r${p.revision} · digest ${p.digest.slice(0, 12)}… · provider draft ${p.provider_draft_id || 'none'}` }),
      h('div', { class: 'grid2' },
        h('div', {}, h('h4', { text: 'Destination' }), h('p', { text: `${p.target.provider} / ${p.target.surface} · account ${p.target.account_alias}` }),
          h('h4', { text: 'Action' }), h('p', { text: 'Approve package → unlocks copy/export only. You enter it in Upwork yourself. Nothing is uploaded.' }),
          h('h4', { text: 'Cost' }), h('p', { text: `${p.cost.paid_calls || 0} paid calls · $${p.cost.usd || 0}` })),
        h('div', {}, h('h4', { text: 'Source' }), h('p', { text: `${p.source.state}${p.source.verified ? ' (verified)' : ' (UNVERIFIED)'} · sampled ${fmtT(p.source.sampled_at)}` }),
          h('h4', { text: 'Evidence' }), h('ul', {}, p.evidence.map(e => h('li', { text: `${e.source}: ${e.ref}` }))),
          h('h4', { text: 'Checks' }), checks)),
      h('h4', { text: 'Exact before / after' }), diff,
      h('div', { class: 'decide' }, hold,
        h('button', { text: 'Reject', onclick: () => confirm('Reject this draft? It cannot be approved later.') && decide(p, 'reject') }),
        h('button', { class: 'approve', text: 'Approve package', disabled: !p.eligible, onclick: () => approvePackage(p) })),
      h('div', { id: 'rvResult' }));
    setTimeout(() => hold.focus({ preventScroll: true }));
    return card;
  }
  async function decide(p, decision) {
    try { await tapi('POST', `/api/tower/review/${p.draft_id}/decide`, { decision, revision: p.revision, reason: decision === 'hold' ? (prompt('Hold reason', 'held by owner') || 'held by owner') : undefined }); say(decision === 'hold' ? 'Held' : 'Rejected', 'ok'); }
    catch (e) { say(e.message, 'err'); }
    await renderReview();
  }
  async function approvePackage(p) {
    const btn = $('#reviewView .approve'); if (btn) btn.disabled = true;      // a double click never reaches the server twice; the server also refuses a reused consent
    try {
      const c = await tapi('POST', `/api/tower/review/${p.draft_id}/consent`, { revision: p.revision, digest: p.digest });
      if (!confirm(`Approve package r${p.revision}?\n\ndigest ${p.digest}\n\nThis unlocks copy/export only. Consent expires in ${Math.round(p.consent_ttl_s / 60)} min.`)) { if (btn) btn.disabled = false; return; }
      const r = await tapi('POST', `/api/tower/review/${p.draft_id}/decide`, { decision: 'approve_package', revision: p.revision, digest: p.digest, nonce: c.nonce });
      await renderReview();
      const text = JSON.stringify(r.package, null, 2);
      $('#reviewView').append(h('section', { class: 'prio' }, h('h3', { text: 'Package unlocked (local only)' }),
        h('p', { text: r.next }), h('pre', { text: text }),
        h('button', { text: 'Copy package', onclick: () => navigator.clipboard.writeText(text).then(() => say('Copied', 'ok')) }),
        h('p', { class: 'mut', text: `effect ${r.effect_key} · sha256 ${r.package_sha256}` })));
    } catch (e) { say(e.message, 'err'); await renderReview(); }
  }
  function receiptForm(draftId, key) {
    const sel = h('select', { 'aria-label': 'Outcome' }, ['provider_draft_saved', 'submitted', 'unknown'].map(o => h('option', { value: o, text: o.replace(/_/g, ' ') })));
    const ref = h('input', { placeholder: 'Upwork draft ID or link', maxlength: '200' });
    return h('span', { class: 'rform' }, sel, ref, h('button', { text: 'Record', onclick: async () => {
      try { const r = await tapi('POST', `/api/tower/review/${draftId}/receipt`, { effect_key: key, outcome: sel.value, provider_ref: ref.value }); say('Recorded: ' + r.state, 'ok'); }
      catch (e) { say(e.message, 'err'); }
      await renderReview();
    } }));
  }
  function readbackBtn(draftId, key) {
    return h('button', { text: 'Read back', title: 'Read the saved Upwork draft (read only) and compare it with the approved package', onclick: async () => {
      try { const r = await tapi('POST', `/api/tower/review/${draftId}/readback`, { effect_key: key });
        say(r.match === true ? 'Read-back matches the approved package' : r.match === false ? `Read-back differs: ${r.differences.length} field(s)` : r.why, r.match ? 'ok' : 'err'); }
      catch (e) { say(e.message, 'err'); }
    } });
  }
  async function stageOnce(ev) {
    const b = ev?.target; if (b) b.disabled = true;
    try {
      const r = await tapi('POST', '/api/tower/review/stage-once', {});
      const n = s => r.results.filter(x => x.state === s).length;
      say(`Stage once: ${n('eligible')} eligible, ${n('held')} held, ${n('failed')} failed${r.stopped ? ' · stopped: ' + r.stopped : ''} · ${r.left_in_queue} left for tomorrow`, n('failed') ? 'err' : 'ok');
    } catch (e) { say(e.message, 'err'); }
    await renderReview();
  }
  async function refreshReads(ev) {
    const b = ev?.target; if (b) b.disabled = true;
    try { await tapi('POST', '/api/tower/review/refresh', {}); } catch (e) { say(e.message, 'err'); }
    await renderReview();
  }

  // ---- room view
  function buildRoomView() {
    if ($('#roomView')) return;
    const rv = h('section', { id: 'roomView', hidden: true },
      h('div', { id: 'rvBar' },
        h('span', { class: 'crumb' }, h('a', { id: 'rvBack', title: 'Back to Board', text: 'Board' }), ' / ', h('span', { id: 'rvCrumb' })),
        h('span', { class: 'cb', id: 'rvTier' }),
        h('button', { id: 'rvRouteBtn', text: 'Route Chute' }),
        h('span', { class: 'sp' }),
        h('input', { id: 'agyIn', placeholder: 'agy -p "task"', maxlength: '4000' }),
        h('button', { id: 'agyRun', text: 'Run AGY' }),
        h('button', { id: 'rvClose', title: 'Close room', text: '✕' })),
      h('div', { id: 'rvRoute', hidden: true }, h('select', { id: 'rvChute' }), h('input', { id: 'rvPayload', spellcheck: 'false' }), h('button', { id: 'rvSend', text: 'Send' })),
      h('div', { id: 'rvWrap' }, h('svg', { id: 'rvInk', 'aria-label': 'Room drawing' }), h('div', { id: 'rvNotes' })),
      h('div', { id: 'rvFlow', hidden: true }),
      h('pre', { id: 'rvOut', hidden: true }));
    $('#towerStage').append(rv);
    const close = () => {
      roomRequest?.abort();
      stopFlow();
      saveNow();
      T.room = T.board = null;
      rv.hidden = true;
      renderSpine();
    };
    $('#rvClose').onclick = close; $('#rvBack').onclick = close;
    $('#rvRouteBtn').onclick = () => { $('#rvRoute').hidden = !$('#rvRoute').hidden; fillChutes(); };
    $('#rvChute').onchange = fillPayload;
    $('#rvSend').onclick = sendChute;
    $('#agyRun').onclick = runAgy; $('#agyIn').addEventListener('keydown', e => { if (e.key === 'Enter') runAgy(); });
    const cv = $('#rvInk');
    cv.addEventListener('pointerdown', e => { cv.setPointerCapture(e.pointerId); T.drawing = { c: '#e8e8e8', w: 2.5, pts: [pt(e)] }; T.board.strokes.push(T.drawing); drawStroke(T.drawing); });
    cv.addEventListener('pointermove', e => { if (T.drawing) { const point = pt(e); T.drawing.pts.push(point); appendPoint(cv.lastElementChild, point); } });
    const up = () => { if (T.drawing) { T.drawing = null; queueSave(); } };
    cv.addEventListener('pointerup', up); cv.addEventListener('pointercancel', up);
    cv.addEventListener('dblclick', e => { const p = pt(e); T.board.notes.push({ x: p[0], y: p[1], text: '' }); renderNotes(true); queueSave(); });
    document.addEventListener('keydown', e => { if ((e.ctrlKey || e.metaKey) && e.key === 'z' && T.board && !$('#roomView').hidden && document.activeElement.tagName !== 'INPUT' && !document.activeElement.classList.contains('rvnote')) { T.board.strokes.pop(); paint(); queueSave(); e.preventDefault(); } }, {signal: lifetime.signal});
  }
  const pt = e => { const r = $('#rvInk').getBoundingClientRect(); return [Math.round(e.clientX - r.left), Math.round(e.clientY - r.top)]; };
  function appendPoint(line, [x, y]) {
    const point = line.ownerSVGElement.createSVGPoint();
    point.x = x;
    point.y = y;
    line.points.appendItem(point);
  }
  function drawStroke(stroke) {
    if (!Array.isArray(stroke?.pts) || !stroke.pts.length) return;
    const line = document.createElementNS(svgNS, 'polyline');
    line.setAttribute('fill', 'none');
    line.setAttribute('stroke', /^#[0-9a-f]{3,8}$/i.test(stroke.c) ? stroke.c : '#e8e8e8');
    line.setAttribute('stroke-width', Number(stroke.w) || 2.5);
    line.setAttribute('stroke-linecap', 'round');
    line.setAttribute('stroke-linejoin', 'round');
    line.setAttribute('pointer-events', 'none');
    $('#rvInk').append(line);
    for (const point of stroke.pts) {
      if (Array.isArray(point) && Number.isFinite(point[0]) && Number.isFinite(point[1])) appendPoint(line, point);
    }
    // A tap needs a segment for the round cap to render.
    if (line.points.length === 1) {
      const first = line.points.getItem(0);
      appendPoint(line, [first.x + 0.1, first.y]);
    }
  }
  function paint() {
    $('#rvInk').replaceChildren();
    T.board?.strokes.forEach(drawStroke);
  }
  function renderNotes(focusLast) {
    const box = $('#rvNotes'); box.replaceChildren();
    T.board.notes.forEach((n, i) => {
      const el = h('div', { class: 'rvnote', contenteditable: 'plaintext-only', style: { left: n.x + 'px', top: n.y + 'px' }, text: n.text });
      el.addEventListener('input', () => { n.text = el.textContent; queueSave(); });
      el.addEventListener('blur', () => { if (!el.textContent.trim()) { T.board.notes.splice(T.board.notes.indexOf(n), 1); renderNotes(); queueSave(); } });
      box.append(el); if (focusLast && i === T.board.notes.length - 1) setTimeout(() => el.focus());
    });
  }
  function queueSave() { clearTimeout(T.saveT); T.saveT = setTimeout(saveNow, 600); }
  function saveNow() {
    clearTimeout(T.saveT); T.saveT = null; if (!T.room || !T.board) return Promise.resolve();
    return tapi('PUT', `/api/rooms/${T.room.f}/${T.room.r}/board`, T.board).catch(e => say('Board not saved: ' + e.message, 'err'));
  }
  async function openRoom(f, r) {
    buildRoomView(); closeReview();
    roomRequest?.abort();
    const request = roomRequest = new AbortController();
    stopFlow();
    const saving = saveNow();
    T.room = T.board = T.drawing = null;
    $('#roomView').hidden = true;
    await saving;
    if (request.signal.aborted) return;

    const automation = f.id === 'floor-automation' && r.id === 'flows';
    if (!automation) {
      try {
        const board = await tapi('GET', `/api/rooms/${f.id}/${r.id}/board`, undefined, request);
        if (request.signal.aborted) return;
        T.board = board;
        T.board.strokes ||= [];
        T.board.notes ||= [];
      } catch (error) {
        if (!request.signal.aborted) say(error.message, 'err');
        return;
      }
    }
    T.room = { f: f.id, r: r.id, floor: f, room: r };
    for (const id of ['rvWrap', 'rvRouteBtn', 'agyIn', 'agyRun']) $('#' + id).hidden = automation;
    $('#rvFlow').hidden = !automation;
    $('#roomView').hidden = false;
    $('#rvOut').hidden = $('#rvRoute').hidden = true;
    $('#rvCrumb').textContent = `${f.name} / ${r.name}`;
    $('#rvTier').textContent = r.tier.toUpperCase();
    if (automation) {
      history.replaceState(null, '', flowHash);
      startFlow();
    } else {
      paint();
      renderNotes();
    }
    renderSpine();
  }

  function stopFlow() {
    if (!flowSession) return;
    flowSession.controller.abort();
    flowSession.runRequest?.abort();
    flowSession.observer.disconnect();
    flowSession = null;
    if (location.hash === flowHash) history.replaceState(null, '', location.pathname + location.search);
  }

  function startFlow() {
    const fv = $('#rvFlow');
    const status = h('p', { role: 'status' });
    const workflows = h('select', { 'aria-label': 'Workflow', onchange: () => loadWorkflow(view) });
    const refreshButton = h('button', { text: 'Refresh', onclick: () => loadFlowRail(view) });
    const triggers = h('div');
    const runs = h('div');
    const bus = h('div');
    const templates = h('div');
    const graph = h('div', { class: 'flow-graph' });
    const inspector = h('div');
    const view = flowSession = {
      controller: new AbortController(), status, workflows, triggers, runs, bus, templates, graph, inspector,
      observer: new ResizeObserver(() => drawFlowEdges(view)), pending: new Map()
    };
    fv.replaceChildren(h('div', { class: 'flow-panes' },
      h('section', { class: 'flow-panel' }, h('h2', { text: 'Trigger / Bus Rail' }), refreshButton, status,
        h('h3', { text: 'Workflows' }), workflows, triggers, h('h3', { text: 'Recent runs' }), runs,
        h('h3', { text: 'Floor bus' }), bus, h('h3', { text: 'Starter templates' }), templates),
      h('section', { class: 'flow-panel' }, h('h2', { text: 'Vertical Step DAG Spine' }), graph),
      h('section', { class: 'flow-panel' }, h('h2', { text: 'Forensic I/O Inspector' }), inspector)
    ));
    view.observer.observe(graph);
    renderFlowRun(view);
    loadFlowRail(view);
  }

  async function loadFlowRail(view) {
    const { signal } = view.controller;
    const results = await Promise.allSettled([
      tapi('GET', flowPath + '/flows', undefined, { signal }),
      tapi('GET', flowPath + '/bus/events?floor_id=floor-automation', undefined, { signal }),
      tapi('GET', flowPath + '/templates', undefined, { signal })
    ]);
    if (signal.aborted) return;
    const [flows, events, templates] = results;
    view.status.textContent = results.find(result => result.status === 'rejected')?.reason.message || '';
    if (events.status === 'fulfilled') {
      view.bus.replaceChildren(...events.value.items.map(event => h('details', {},
        h('summary', { text: `#${event.seq} ${event.source_floor_id === 'floor-automation' ? 'OUT' : 'IN'} · ${event.topic} · ${event.delivered_at_ms == null ? 'Pending' : 'Delivered'}` }),
        h('pre', { text: JSON.stringify(event, null, 2) }))));
      if (!events.value.items.length) view.bus.textContent = 'No bus events.';
    }
    if (templates.status === 'fulfilled') {
      view.templates.replaceChildren(...templates.value.items.map(template => h('details', {},
        h('summary', { text: template.definition.name + ' · Disabled' }),
        h('p', { text: template.setup }), h('pre', { text: JSON.stringify(template.definition, null, 2) }))));
    }
    if (flows.status === 'fulfilled') {
      const selected = view.workflows.value;
      view.flows = flows.value.items;
      view.workflows.replaceChildren(...view.flows.map(flow => h('option', {
        value: flow.id, text: `${flow.definition.name} · r${flow.revision}`
      })));
      if (view.flows.some(flow => flow.id === selected)) view.workflows.value = selected;
      view.workflows.hidden = !view.flows.length;
      await loadWorkflow(view);
    }
  }

  async function loadWorkflow(view) {
    const flow = view.flows.find(item => item.id === view.workflows.value);
    view.triggers.replaceChildren();
    view.runs.replaceChildren();
    if (!flow) {
      view.triggers.textContent = 'No workflows configured.';
      return;
    }
    const manual = flow.definition.triggers.filter(trigger => ['manual', 'webhook'].includes(trigger.type));
    for (const trigger of flow.definition.triggers) {
      view.triggers.append(h('details', {}, h('summary', { text: `${trigger.id} · ${trigger.type}` }),
        h('pre', { text: JSON.stringify(trigger, null, 2) })));
    }
    if (manual.length) {
      const select = h('select', { 'aria-label': 'Trigger' }, manual.map(trigger => h('option', { value: trigger.id, text: trigger.id })));
      const input = h('textarea', { 'aria-label': 'Trigger payload JSON', spellcheck: 'false' }, '{}');
      const button = h('button', { text: 'Run trigger', onclick: async () => {
        try {
          const payload = JSON.parse(input.value);
          if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error('Payload must be a JSON object.');
          await mutateFlow(view, button, `/flows/${flow.id}/trigger`, { trigger_id: select.value, payload });
        } catch (error) {
          view.status.textContent = error.message;
        }
      } });
      view.triggers.append(select, input, button);
    }
    await loadFlowHistory(view);
  }

  async function loadFlowHistory(view) {
    const id = view.workflows.value;
    if (!id) return;
    const { signal } = view.controller;
    try {
      const { items } = await tapi('GET', `${flowPath}/runs?flow_id=${id}`, undefined, { signal });
      if (signal.aborted || view.workflows.value !== id) return;
      view.runs.replaceChildren(...items.map(run => h('button', {
        text: `${run.id.slice(0, 8)} · ${run.state} · r${run.workflow_revision}`,
        title: run.id, 'aria-pressed': String(view.snapshot?.run.id === run.id),
        onclick: () => openFlowRun(view, run.id)
      })));
      if (!items.length) view.runs.textContent = 'No runs yet.';
    } catch (error) {
      if (!signal.aborted) view.status.textContent = error.message;
    }
  }

  async function mutateFlow(view, button, path, body) {
    const fingerprint = JSON.stringify([path, body]);
    const key = view.pending.get(fingerprint) || crypto.randomUUID();
    view.pending.set(fingerprint, key);
    button.disabled = true;
    view.status.textContent = '';
    try {
      const receipt = await tapi('POST', flowPath + path, body, { signal: view.controller.signal, key });
      view.pending.delete(fingerprint);
      if (!view.controller.signal.aborted) await openFlowRun(view, receipt.run_id);
    } finally {
      button.disabled = false;
    }
  }

  async function openFlowRun(view, id) {
    view.runRequest?.abort();
    const request = view.runRequest = new AbortController();
    view.snapshot = view.node = view.attempt = null;
    renderFlowRun(view);
    try {
      const snapshot = await tapi('GET', `${flowPath}/runs/${id}`, undefined, request);
      if (request.signal.aborted) return;
      view.snapshot = snapshot;
      renderFlowRun(view);
      loadFlowHistory(view);
      if (!terminal(snapshot.run.state)) followFlowRun(view, request.signal);
    } catch (error) {
      if (!request.signal.aborted) view.status.textContent = error.message;
    }
  }

  async function followFlowRun(view, signal) {
    const snapshot = view.snapshot;
    let delay = 1000;
    while (!signal.aborted && !terminal(snapshot.run.state)) {
      try {
        const response = await fetch(`${flowPath}/runs/${snapshot.run.id}/stream`, {
          signal, headers: { ...auth, 'Last-Event-ID': String(snapshot.cursor) }
        });
        if (!response.ok) throw new Error(`Run stream returned HTTP ${response.status}.`);
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = '';
        try {
          while (!signal.aborted) {
            const { done, value } = await reader.read();
            if (done || signal.aborted) break;
            buffer += value;
            let end;
            let changed = false;
            while ((end = buffer.indexOf('\n\n')) >= 0) {
              const frame = buffer.slice(0, end);
              buffer = buffer.slice(end + 2);
              const fields = Object.fromEntries(frame.split('\n').filter(line => line.includes(': ')).map(line => {
                const colon = line.indexOf(': ');
                return [line.slice(0, colon), line.slice(colon + 2)];
              }));
              if (!fields.id || !['run', 'step'].includes(fields.event)) continue;
              const item = JSON.parse(fields.data);
              if (fields.event === 'run') snapshot.run = item;
              else {
                const index = snapshot.steps.findIndex(step => step.node_id === item.node_id && step.attempt === item.attempt);
                if (index < 0) snapshot.steps.push(item);
                else snapshot.steps[index] = item;
              }
              snapshot.cursor = fields.id;
              changed = true;
            }
            if (changed) {
              delay = 1000;
              view.status.textContent = '';
              renderFlowRun(view);
            }
          }
        } finally {
          await reader.cancel().catch(() => {});
        }
      } catch (error) {
        if (!signal.aborted) view.status.textContent = error.message + ' Reconnecting…';
      }
      if (signal.aborted || terminal(snapshot.run.state)) break;
      await new Promise(resolve => {
        const finish = () => {
          clearTimeout(timer);
          signal.removeEventListener('abort', finish);
          resolve();
        };
        const timer = setTimeout(finish, delay);
        signal.addEventListener('abort', finish, { once: true });
      });
      delay = Math.min(delay * 2, 8000);
    }
    if (!signal.aborted) loadFlowRail(view);
  }

  function renderFlowRun(view) {
    const { snapshot, graph } = view;
    if (!snapshot) {
      graph.textContent = 'Select a run to inspect its steps.';
      view.inspector.textContent = 'Select a step to inspect its attempts.';
      return;
    }
    const { run, definition } = snapshot;
    const depths = new Map();
    const depth = id => {
      if (!depths.has(id)) depths.set(id, Math.max(0, ...definition.edges.filter(edge => edge.to === id).map(edge => depth(edge.from) + 1)));
      return depths.get(id);
    };
    const rows = [];
    const focused = graph.contains(document.activeElement) && document.activeElement.dataset.node;
    view.cards = new Map();
    for (const node of [...definition.nodes].sort((a, b) => a.id.localeCompare(b.id))) {
      const level = depth(node.id);
      const step = flowAttempts(snapshot, node.id)[0];
      rows[level] ||= h('div', { class: 'flow-row' });
      const card = h('button', {
        class: 'flow-card', 'data-node': node.id, 'aria-pressed': String(view.node === node.id),
        onclick: () => { view.node = node.id; view.attempt = null; renderFlowRun(view); }
      }, h('strong', { text: node.id }), h('span', { text: `${node.type} · ${step?.state || 'PENDING'}` }),
        step && h('span', { text: `Attempt ${step.attempt + 1} · ${step.max_retries - step.retries_used} retries left` }));
      rows[level].append(card);
      view.cards.set(node.id, card);
    }
    graph.replaceChildren(h('p', { class: 'flow-run', text: `${definition.name} · r${run.workflow_revision} · ${run.state}` }),
      h('div', { class: 'flow-layout' }, h('div', { class: 'flow-wires', 'aria-hidden': 'true' }), rows));
    drawFlowEdges(view);
    if (focused) view.cards.get(focused)?.focus({ preventScroll: true });
    renderFlowInspector(view);
  }

  function drawFlowEdges(view) {
    const layer = view.graph.querySelector('.flow-wires');
    if (!layer) return;
    const origin = layer.getBoundingClientRect();
    const segment = (x, y, width, height) => h('span', { class: 'flow-wire', style: { left: x + 'px', top: y + 'px', width: width + 'px', height: height + 'px' } });
    const wires = [];
    for (const edge of view.snapshot.definition.edges) {
      const from = view.cards.get(edge.from).getBoundingClientRect();
      const to = view.cards.get(edge.to).getBoundingClientRect();
      const x = Math.round(from.left + from.width / 2 - origin.left);
      const y = Math.round(from.bottom - origin.top);
      const endX = Math.round(to.left + to.width / 2 - origin.left);
      const endY = Math.round(to.top - origin.top);
      const elbow = y + 20;
      const longEdge = endY - y > 64;
      const lane = longEdge ? 6 : endX;
      wires.push(segment(x, y, 1, elbow - y), segment(Math.min(x, lane), elbow, Math.abs(lane - x) + 1, 1));
      if (longEdge) {
        wires.push(segment(lane, elbow, 1, endY - elbow - 12), segment(lane, endY - 12, endX - lane + 1, 1),
          segment(endX, endY - 12, 1, 12));
      } else {
        wires.push(segment(endX, elbow, 1, endY - elbow));
      }
      if (edge.on === 'true' || edge.on === 'false') {
        wires.push(h('span', { class: 'flow-port', style: { left: (x + 4) + 'px', top: (y + 2) + 'px' }, text: edge.on }));
      }
    }
    layer.replaceChildren(...wires);
  }

  const flowAttempts = (snapshot, node) => snapshot.steps.filter(step => step.node_id === node).sort((a, b) => b.attempt - a.attempt);

  function renderFlowInspector(view) {
    const { inspector, snapshot, node } = view;
    const { run, definition } = snapshot;
    const data = (label, value) => h('div', {}, h('h3', { text: label }), h('pre', { text: JSON.stringify(value, null, 2) }));
    inspector.replaceChildren(h('p', { text: `Run ${run.id}` }));
    if (run.replay_of_run_id) inspector.append(h('p', { text: `Replayed from ${run.replay_from_node_id}` }),
      h('button', { text: `Open source run ${run.replay_of_run_id.slice(0, 8)}`, onclick: () => openFlowRun(view, run.replay_of_run_id) }));
    const attempts = flowAttempts(snapshot, node);
    if (!attempts.length) {
      inspector.append(h('p', { text: 'Select a step to inspect its attempts.' }), data('Trigger input', run.trigger));
      return;
    }
    const latest = attempts[0];
    const step = attempts.find(item => item.attempt === view.attempt) || latest;
    inspector.append(h('h3', { text: node }), h('select', { 'aria-label': 'Step attempt', onchange: event => {
      view.attempt = Number(event.target.value);
      renderFlowInspector(view);
      inspector.querySelector('select').focus();
    } }, attempts.map(item => h('option', { value: item.attempt, selected: item === step, text: `Attempt ${item.attempt + 1} · ${item.state}` }))),
    data('Resolved input', step.input), data('Output', step.output), data('Error', step.error),
    data('Timing', { ready_at_ms: step.ready_at_ms, started_at_ms: step.started_at_ms, finished_at_ms: step.finished_at_ms }));
    if (step.reused_from_run_id) inspector.append(h('p', { text: `Reused from run ${step.reused_from_run_id}` }));
    if (!terminal(run.state) || !['SUCCEEDED', 'FAILED'].includes(latest.state)) return;
    const boundary = new Set([node]);
    for (const id of boundary) {
      for (const edge of definition.edges) if (edge.from === id) boundary.add(edge.to);
    }
    const affected = [...boundary].map(id => flowAttempts(snapshot, id)[0]);
    if (affected.some(item => item?.state === 'NEEDS_REVIEW')) {
      inspector.append(h('p', { text: 'Replay is blocked by a step that needs review.' }));
      return;
    }
    const effects = affected.some(item => item && item.effect !== 'PURE');
    const dialog = h('dialog', { class: 'flow-dialog', 'aria-label': 'Replay from node' });
    const accept = h('button', { text: effects ? 'Confirm external effects and replay' : 'Confirm replay', onclick: async () => {
      try {
        await mutateFlow(view, accept, `/runs/${run.id}/replay/${node}`, { confirm_effects: effects });
      } catch (error) {
        dialog.querySelector('[role="alert"]').textContent = error.message;
      }
    } });
    dialog.append(h('h3', { text: 'Replay from ' + node }), h('p', { text: `Re-execute: ${[...boundary].join(', ')}` }),
      effects ? h('p', { text: 'Replay can apply external effects again with fresh effect keys.' }) : null,
      h('p', { role: 'alert' }), accept, h('button', { text: 'Cancel', onclick: () => dialog.close() }));
    inspector.append(h('button', { text: 'REPLAY FROM NODE', onclick: () => dialog.showModal() }), dialog);
  }
  function fillChutes() {
    const f = T.data.floors.find(x => x.id === T.room.f), sel = $('#rvChute'); sel.replaceChildren();
    for (const c of f.outbound) sel.append(h('option', { value: c.id, text: `${c.direction === 'down' ? '↓' : '↑'} ${c.id} → ${c.target}` }));
    if (!f.outbound.length) sel.append(h('option', { text: 'no outbound chutes' }));
    fillPayload();
  }
  function fillPayload() {
    const f = T.data.floors.find(x => x.id === T.room.f), c = f.outbound.find(x => x.id === $('#rvChute').value);
    $('#rvPayload').value = c ? JSON.stringify(skeleton(c)) : '';
  }
  async function sendChute() {
    const id = $('#rvChute').value; let payload;
    try { payload = JSON.parse($('#rvPayload').value); } catch { return say('Payload must be JSON', 'err'); }
    try { const r = await tapi('POST', `/api/chutes/${id}/route`, { floor_id: T.room.f, payload }); say(`${id} → ${r.target} (inbox ${r.inbox}, out ${r.out})`, 'ok'); await refresh(); }
    catch (e) { say(e.message, 'err'); }
  }
  async function runAgy() {
    const task = $('#agyIn').value.trim(); if (!task) return;
    const out = $('#rvOut'); out.hidden = false; out.textContent = 'agy -p … running'; $('#agyRun').disabled = true;
    try { const r = await tapi('POST', `/api/rooms/${T.room.f}/${T.room.r}/run-agy`, { task }); out.textContent = `exit ${r.returncode}\n${r.stdout}${r.stderr ? '\n[stderr]\n' + r.stderr : ''}`; }
    catch (e) { out.textContent = 'error: ' + e.message; }
    $('#agyRun').disabled = false;
  }

  const spine = h('nav', { id: 'spine', 'aria-label': 'Tower rooms' });
  root.append(spine, h('div', { id: 'towerStage' }, h('p', {class: 'muted', text: 'Choose a room or open Today.'})));
  const flush = () => {
    if (!T.saveT || !T.room || !T.board) return;
    clearTimeout(T.saveT);
    T.saveT = null;
    fetch(`/api/rooms/${T.room.f}/${T.room.r}/board`, {
      method: 'PUT', keepalive: true, headers: { ...auth, 'Content-Type': 'application/json' },
      body: JSON.stringify(T.board)
    }).then(r => { if (!r.ok) say('Board not saved', 'err'); }).catch(e => say(e.message, 'err'));
  };
  window.addEventListener('pagehide', flush, {signal: lifetime.signal});
  refresh().then(() => {
    if (T.room || lifetime.signal.aborted) return;
    const tab = [...spine.querySelectorAll('[role=tab]')].find(b => b.getAttribute('aria-selected') === 'true');
    if (tab) tab.click(); else openReview();
  }).catch(e => { spine.append(h('p', {text: e.message})); });
  return () => {
    flush();
    roomRequest?.abort();
    stopFlow();
    lifetime.abort();
  };
}
