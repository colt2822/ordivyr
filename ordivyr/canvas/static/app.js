'use strict';
const $ = s => document.querySelector(s);
const NS = 'http://www.w3.org/2000/svg';
function h(tag, attrs = {}, ...kids) {
  const e = tag.startsWith('s:') ? document.createElementNS(NS, tag.slice(2)) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else if (k === 'text') e.textContent = v; else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null) e.append(c.nodeType ? c : document.createTextNode(c));
  return e;
}
const W = 176, H = 66;
const PENS = ['ink', 'blue', 'red', 'green', 'purple', 'orange'];
const S = { csrf: '', workers: {}, templates: [], boards: [], bid: null, board: null, sel: new Set(), edge: null, dept: null,
  live: null, theme: localStorage.getItem('cr-theme') || 'chalk', pen: localStorage.getItem('cr-pen') || 'ink', tab: 'Identity', view: { x: 40, y: 20, k: 1 }, dirty: false, saveT: null, drag: null, panelKey: '', tool: 'select', drawing: {}, stamp: '', selDeco: null };

async function api(path, body) {
  const r = await fetch(path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': S.csrf }, body: JSON.stringify(body) } : {});
  const j = await r.json().catch(() => ({ error: 'bad response' }));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
const act = (action, extra = {}) => api('/api/action', { action, board_id: S.bid, ...extra });
function toast(msg, kind = '') { const t = h('div', { class: 't ' + kind, text: msg }); $('#toast').append(t); setTimeout(() => t.remove(), kind === 'err' ? 7000 : 3200); }
const guard = fn => async (...a) => { try { return await fn(...a); } catch (e) { toast(e.message, 'err'); } };
const uid = p => p + '-' + Math.random().toString(16).slice(2, 10);

// ------------------------------------------------------------ board model helpers
const agent = id => S.board.agents.find(a => a.id === id);
function executionModelLabel(a) {
  if (running() || !a.gateway_agent) return a.model;
  const step = ['running', 'interrupted'].includes(S.drawingRun?.state) && S.drawingRun.steps?.[a.id];
  if (step?.endpoint && step?.model) return step.endpoint + '/' + step.model;
  const configured = S.gatewayAgents?.[a.gateway_agent];
  return configured ? configured.endpoint + '/' + configured.model : 'configured execution agent';
}
const deptOf = a => S.board.departments.find(d => d.id === a.dept);
const hidden = a => { const d = deptOf(a); return d && d.collapsed; };
function changesBox(a, LL) {
  const key = LL.task_id + ':' + LL.column, box = h('div', { class: 'chg' });
  const draw = d => {
    box.replaceChildren(); const fs = d.files || [];
    if (!fs.length) return;
    const sel = (S.chgSel = S.chgSel || {})[LL.task_id] = (S.chgSel[LL.task_id] || new Set(fs.filter(f => !(d.applied || []).includes(f.path)).map(f => f.path)));
    box.append(h('b', { text: `Changes to ${d.project_dir.split('/').pop()} (${fs.length})` }));
    for (const f of fs) { const done = (d.applied || []).includes(f.path);
      box.append(h('div', { class: 'cf' }, h('input', { type: 'checkbox', disabled: done, checked: sel.has(f.path), onchange: ev => { ev.target.checked ? sel.add(f.path) : sel.delete(f.path); } }),
        h('span', { class: 'st ' + f.status, text: { added: '+', modified: '~', deleted: '−' }[f.status] }), h('span', { class: 'fp', text: f.path + (done ? ' ✓ applied' : ''), onclick: () => { const pre = box.querySelector('pre'); pre && (pre.textContent = f.diff || (f.status === 'deleted' ? '(file deleted)' : ''), pre.hidden = false); } }))); }
    box.append(h('pre', { class: 'diff', hidden: true }), h('button', { class: 'primary', style: 'width:100%', text: 'Apply selected to my project', onclick: guard(async () => {
      const r = await act('project_apply', { agent_id: a.id, paths: [...sel] }); S.chg[key] = null; toast(`Applied ${r.applied.length}` + (r.conflicts.length ? ` · ${r.conflicts.length} skipped: changed on disk since the agent started` : ''), r.conflicts.length ? 'err' : 'ok'); load(); }) }),
      h('small', { text: 'Click a file to see what changed. Nothing touches your folder until you apply.' }));
  };
  const load = async () => { try { const d = await act('project_changes', { agent_id: a.id }); (S.chg = S.chg || {})[key] = d; draw(d); } catch (e) {} };
  (S.chg = S.chg || {})[key] ? draw(S.chg[key]) : load();
  return box;
}
function mcpPick(a) {
  const reg = (S.settings && S.settings.mcp) || [];
  if (!reg.length) return field('Connected tools', h('small', { text: 'None yet - add GitHub, files, web search and more in ⚙ Settings → Tools.' }));
  return field('Connected tools (tick what this agent may use)', h('div', { class: 'chips' }, ...reg.map(m => { const on = a.mcp.includes(m.id);
    return h('button', { class: 'chipb' + (on ? ' on' : ''), title: m.about + (m.enabled ? '' : ' (switched off in Settings)'), onclick: () => { a.mcp = on ? a.mcp.filter(x => x !== m.id) : [...a.mcp, m.id]; markDirty(); renderPanel(true); } }, (on ? '✓ ' : '') + m.label); })));
}
function newAgent(x, y) {
  return { id: uid('a'), name: 'Agent ' + (S.board.agents.length + 1), x, y, model: S.workers[S.settings.default_model] ? S.settings.default_model : Object.keys(S.workers).includes('det.01') ? 'det.01' : Object.keys(S.workers)[0],
    soul: '', instructions: '', tools: [], mcp: [], permissions: 'read-only', limits: { ...S.settings.new_agent_limits },
    subagents: { enabled: false, max: 0, limits: { token_budget: 10000, spend_cap_usd: 0, max_seconds: 120, concurrency: 1 } }, memory: { private: true, shared: [], mode: 'read' }, dept: null, paused: false, look: {} };
}
function markDirty() {
  S.dirty = true; $('#save').textContent = 'Save •';
  clearTimeout(S.saveT); if (!running()) S.saveT = setTimeout(guard(save), 900);
}
const running = () => S.live && S.live.run && S.live.run.status === 'RUNNING';
const save = async () => {
  if (!S.board || !S.dirty || running()) return;
  const r = await act('save_board', { board: S.board, version: S.board.version }); S.board.version = r.version; S.dirty = false; $('#save').textContent = 'Save';
};

// ------------------------------------------------------------ geometry
function nodeRect(a) { return { x: a.x, y: a.y, w: W, h: H }; }
function anchor(a) {  // collapsed-department members attach to the department box
  if (hidden(a)) { const d = deptOf(a); return { x: d.x, y: d.y, w: d.w, h: 40 }; }
  return nodeRect(a);
}
function edgePath(e) {
  const A = anchor(agent(e.from)), B = anchor(agent(e.to));
  const ax = A.x + A.w / 2, ay = A.y + A.h / 2, bx = B.x + B.w / 2, by = B.y + B.h / 2;
  const clip = (R, tx, ty, fx, fy) => { const dx = tx - fx, dy = ty - fy; const s = Math.min(dx ? (R.w / 2) / Math.abs(dx) : 1e9, dy ? (R.h / 2) / Math.abs(dy) : 1e9, 1e9); return [fx + dx * Math.min(s, 1), fy + dy * Math.min(s, 1)]; };
  const [x1, y1] = clip(A, bx, by, ax, ay), [x2, y2] = clip(B, ax, ay, bx, by);
  if (e.pts && e.pts.length) {
    const wp = relToWorld(e.pts, ax, ay, bx, by), f = wp[0], l = wp[wp.length - 1];
    const [sx, sy] = clip(A, f.x, f.y, ax, ay), [ex, ey] = clip(B, l.x, l.y, bx, by), mid = wp[wp.length >> 1];
    return { d: Draw.smoothPath([{ x: sx, y: sy }, ...wp, { x: ex, y: ey }]), mx: mid.x, my: mid.y };
  }
  return { d: `M${x1},${y1} L${x2},${y2}`, mx: (x1 + x2) / 2, my: (y1 + y2) / 2 };
}
// Waypoints are stored as [u,v]*1000 in the frame of the A->B chord (u along it, v across it, both as a fraction of its length).
function chord(ax, ay, bx, by) { const L = Math.hypot(bx - ax, by - ay) || 1, ux = (bx - ax) / L, uy = (by - ay) / L; return { L, ux, uy, px: -uy, py: ux }; }
function relToWorld(pts, ax, ay, bx, by) { const c = chord(ax, ay, bx, by); return pts.map(([u, v]) => ({ x: ax + c.ux * c.L * u / 1000 + c.px * c.L * v / 1000, y: ay + c.uy * c.L * u / 1000 + c.py * c.L * v / 1000 })); }
function worldToRel(pts, ax, ay, bx, by) { const c = chord(ax, ay, bx, by); return pts.map(p => { const dx = p.x - ax, dy = p.y - ay; return [Math.round((dx * c.ux + dy * c.uy) / c.L * 1000), Math.round((dx * c.px + dy * c.py) / c.L * 1000)]; }); }
const inRect = (p, a) => p.x >= a.x - 6 && p.x <= a.x + W + 6 && p.y >= a.y - 6 && p.y <= a.y + H + 6;
// The line the user drew between two agents, kept: waypoints between the two boxes, thinned out; nothing is stored if it was basically straight.
function drawnEdgePts(trail, A, B) {
  const mid = trail.filter(p => !inRect(p, A) && !inRect(p, B)); if (mid.length < 2) return [];
  const ax = A.x + W / 2, ay = A.y + H / 2, bx = B.x + W / 2, by = B.y + H / 2, rel = worldToRel(Draw.simplify(mid, 14), ax, ay, bx, by);
  return Math.max(...rel.map(r => Math.abs(r[1]))) < 45 ? [] : rel.slice(0, 40);
}
function addEdge(from, to, trail, at) {
  if (S.board.edges.some(e => e.from === from && e.to === to)) return toast('Already connected', 'err');
  const e = { id: uid('e'), from, to, kind: 'delegate', handoff: true, report: false, memory: 'none', approval: false, two_way: false, max_messages: 20, note: '', color: S.pen === 'ink' ? '' : S.pen, look: { style: 'solid', width: 4, anim: 'none' }, pts: trail ? drawnEdgePts(trail, agent(from), agent(to)) : [] };
  S.board.edges.push(e); S.drawing[e.id] = performance.now(); setTimeout(render, 950);
  S.edge = e.id; S.edgeAt = at || { x: 300, y: 200 }; S.sel.clear(); markDirty(); render(); renderPanel(true);
}
const toWorld = (cx, cy) => { const r = $('#svg').getBoundingClientRect(); return { x: (cx - r.left - S.view.x) / S.view.k, y: (cy - r.top - S.view.y) / S.view.k }; };

// ------------------------------------------------------------ render
const STATUS_TXT = { idle: 'idle', working: 'working', waiting: 'waiting', error: 'error', done: 'done', paused: 'paused', skipped: 'not started' };
function render() {
  $('#world').setAttribute('transform', `translate(${S.view.x},${S.view.y}) scale(${S.view.k})`);
  if (!S.board) return;
  const depts = $('#depts'), edges = $('#edges'), nodes = $('#nodes'); depts.replaceChildren(); edges.replaceChildren(); nodes.replaceChildren();
  for (const d of S.board.departments) {
    const dl = S.live && S.live.departments && S.live.departments[d.id]; const members = S.board.agents.filter(a => a.dept === d.id);
    const hh = d.collapsed ? 40 : d.h;
    const g = h('s:g', { class: 'dept', 'data-id': d.id },
      h('s:rect', { class: 'box', x: d.x, y: d.y, width: d.w, height: hh, stroke: S.dept === d.id ? '#4c8dff' : null, 'stroke-width': S.dept === d.id ? 3 : null }),
      h('s:text', { x: d.x + 12, y: d.y + 24, text: `${d.collapsed ? '▸' : '▾'} ${d.name} (${members.length})` + (dl ? '  ' + Object.entries(dl.counts).map(([k, v]) => `${v} ${k}`).join(' · ') : '') }));
    g.addEventListener('mousedown', ev => startDeptDrag(ev, d));
    g.addEventListener('dblclick', () => { d.collapsed = !d.collapsed; markDirty(); render(); });
    depts.append(g);
  }
  for (const e of S.board.edges) {
    if (!agent(e.from) || !agent(e.to)) continue;
    const p = edgePath(e); const L = S.live && S.live.edges && S.live.edges[e.id]; const act_ = L && L.active;
    const open = ev => { ev.stopPropagation(); const r = $('#stage').getBoundingClientRect(); S.edge = e.id; S.edgeAt = { x: ev.clientX - r.left, y: ev.clientY - r.top }; S.sel.clear(); S.dept = null; render(); renderPanel(true); };
    const lk = e.look || {}, t0 = S.drawing[e.id], el = t0 ? performance.now() - t0 : 1e9, anim = el < 900, cls = (e.color ? ' pen-' + e.color : '') + (act_ ? ' active' : '') + (S.edge === e.id ? ' sel' : '') + ' ls-' + (lk.style || 'solid') + (lk.anim === 'flow' ? ' flow' : '');
    const g = h('s:g', {},
      lk.style === 'sketchy' ? h('s:path', { class: 'edge ghost' + cls, d: p.d, transform: 'translate(3,-2.5)', style: `stroke-width:${Math.max(1.5, (lk.width || 4) - 1.5)}` }) : null,
      h('s:path', { class: 'edge' + cls + (anim ? ' drawin' : ''), d: p.d, pathLength: anim ? 1 : null, style: (lk.width && lk.width !== 4 ? `stroke-width:${lk.width};` : '') + (anim ? `animation-delay:-${Math.round(el)}ms` : ''), 'marker-end': anim ? null : act_ ? 'url(#arrA)' : 'url(#arr)', 'data-edge': e.id }),
      h('s:path', { d: p.d, stroke: 'transparent', 'stroke-width': 22, fill: 'none', 'data-edge': e.id, style: 'cursor:pointer', onmousedown: ev => { if (S.tool === 'select') ev.stopPropagation(); }, onclick: open, ondblclick: open }));
    if (e.approval) g.append(h('s:text', { class: 'edge-label', x: p.mx, y: p.my - 8, 'text-anchor': 'middle', 'font-size': 15, text: '✋' }));
    if (L && L.messages) g.append(h('s:text', { class: 'edge-label', x: p.mx, y: p.my + 16, 'text-anchor': 'middle', text: `${L.messages} msg` }));
    edges.append(g);
  }
  for (const a of S.board.agents) {
    if (hidden(a)) continue;
    const L = S.live && S.live.agents && S.live.agents[a.id]; const st = a.paused && !(L && L.status === 'done') ? 'paused' : (L ? L.status : 'idle');
    const lk = a.look || {}, shape = lk.shape || 'box', dy = shape === 'terminal' ? 8 : 0, nm = a.name.length > (lk.emoji ? 16 : 20) ? a.name.slice(0, lk.emoji ? 15 : 19) + '…' : a.name;
    const g = h('s:g', { class: `node st-${st}` + (S.sel.has(a.id) ? ' sel' : '') + (lk.color ? ' has-look' : '') + ' shape-' + shape, transform: `translate(${a.x},${a.y})`, 'data-id': a.id, style: lk.color ? `--look:var(--pen-${lk.color})` : null },
      h('s:rect', { class: 'body', width: W, height: H, rx: shape === 'round' ? H / 2 : null }),
      shape === 'terminal' ? h('s:g', { class: 'tdeco' }, h('s:line', { x1: 0, y1: 16, x2: W, y2: 16 }), h('s:circle', { cx: 11, cy: 8, r: 3 }), h('s:circle', { cx: 23, cy: 8, r: 3 }), h('s:circle', { cx: 35, cy: 8, r: 3 }), h('s:text', { class: 'sub', x: W - 10, y: 12, 'text-anchor': 'end', text: '>_' })) : null,
      h('s:text', { x: shape === 'round' ? 22 : 12, y: 24 + dy, text: nm, 'font-weight': 600 }),
      h('s:text', { class: 'sub', x: shape === 'round' ? 22 : 12, y: 42 + dy, text: shape === 'terminal' && S.settings.mode === 'devops' && !(a.tools || []).length ? 'real terminal · click to open' : executionModelLabel(a) + (a.subagents && a.subagents.enabled ? ` · +${a.subagents.max} sub` : '') }),
      h('s:text', { class: 'sub', x: shape === 'round' ? 22 : 12, y: 58 + dy - (dy ? 4 : 0), text: shape === 'terminal' && S.settings.mode === 'devops' && !(a.tools || []).length ? (S.terms && S.terms[a.id] ? '● ' + S.terms[a.id] : '○ not opened') : S.live && S.live.run ? (STATUS_TXT[st] || st) + (L && L.tokens ? ` · ${L.tokens} tok` : '') : STATUS_TXT[st] }),
      lk.emoji ? h('s:text', { class: 'avatar', x: W - 34, y: 44 + dy, 'text-anchor': 'middle', 'font-size': 24, text: lk.emoji }) : null,
      ...(lk.stickers || []).slice(0, 4).map((e, i) => h('s:text', { class: 'abadge', x: 10 + i * 22, y: -3, 'font-size': 18, transform: `rotate(${(i % 2 ? 7 : -8)} ${10 + i * 22} -3)`, text: e })),
      (a.gambits || []).some(r => r.enabled) ? h('s:text', { class: 'sub badgeG', x: W - 12, y: 58, 'text-anchor': 'end', text: '⚡' + a.gambits.filter(r => r.enabled).length }) : null,
      L && L.question ? h('s:text', { class: 'badgeQ', x: W - 10, y: 22, 'text-anchor': 'end', text: '?', title: 'Asked you a question' }) : st === 'error' ? h('s:text', { class: 'badgeR', x: W - 10, y: 22, 'text-anchor': 'end', text: '↻' }) : null,
      h('s:circle', { class: 'dot', cx: W, cy: H / 2, r: 7, 'data-dot': a.id }));
    g.addEventListener('mousedown', ev => { if (shape === 'terminal' && !ev.button && !(ev.target.getAttribute && ev.target.getAttribute('data-dot'))) S.dockTap = { id: a.id, x: ev.clientX, y: ev.clientY }; startNodeDrag(ev, a); });   // render() on mousedown replaces this element, so a per-node 'click' would never fire: the tap is resolved on window mouseup
    g.addEventListener('dblclick', ev => { ev.stopPropagation(); if (shape === 'terminal' && S.settings.mode === 'devops' && !(a.tools || []).length) return openTerminal(a); S.sel = new Set([a.id]); S.edge = null; S.dept = null; S.tab = 'Identity'; render(); renderPanel(true); });
    nodes.append(g);
  }
  const n = S.sel.size; $('#selbar').hidden = n < 1; $('#selCount').textContent = `${n} selected`;
  $('#ungroup').hidden = ![...S.sel].some(id => agent(id) && agent(id).dept);
  if (typeof renderDeco === 'function') renderDeco();
}

// ------------------------------------------------------------ interactions
const stage = $('#stage');
function startNodeDrag(ev, a) {
  if (ev.button) return; ev.stopPropagation();
  const dot = ev.target.getAttribute && ev.target.getAttribute('data-dot');
  const w = toWorld(ev.clientX, ev.clientY);
  if (dot) { S.drag = { type: 'connect', from: a.id, x: w.x, y: w.y, trail: [w] }; return; }
  if (ev.shiftKey) { S.sel.has(a.id) ? S.sel.delete(a.id) : S.sel.add(a.id); } else if (!S.sel.has(a.id)) { S.sel = new Set([a.id]); }
  S.edge = null; S.dept = null;
  S.drag = { type: 'move', ids: [...S.sel], start: w, orig: [...S.sel].map(id => ({ id, x: agent(id).x, y: agent(id).y })), moved: false };
  render(); renderPanel();
}
function startDeptDrag(ev, d) {
  if (ev.button) return; ev.stopPropagation();
  const w = toWorld(ev.clientX, ev.clientY); S.dept = d.id; S.sel.clear(); S.edge = null;
  const members = S.board.agents.filter(a => a.dept === d.id);
  S.drag = { type: 'dept', d, start: w, ox: d.x, oy: d.y, mem: members.map(a => ({ a, x: a.x, y: a.y })), moved: false };
  render(); renderPanel();
}
$('#svg').addEventListener('mousedown', ev => {
  if (ev.button !== 0 && ev.button !== 1) return;
  S.drag = { type: 'pan', sx: ev.clientX, sy: ev.clientY, ox: S.view.x, oy: S.view.y, moved: false, button: ev.button, shift: ev.shiftKey };
});
window.addEventListener('mousemove', ev => {
  const d = S.drag; if (!d) return;
  if (d.type === 'pan') { const dx = ev.clientX - d.sx, dy = ev.clientY - d.sy; if (Math.abs(dx) + Math.abs(dy) > 4) d.moved = true; if (d.moved) { S.view.x = d.ox + dx; S.view.y = d.oy + dy; render(); } return; }
  const w = toWorld(ev.clientX, ev.clientY);
  if (d.type === 'move') { const dx = w.x - d.start.x, dy = w.y - d.start.y; if (Math.abs(dx) + Math.abs(dy) > 3) d.moved = true; if (d.moved) { for (const o of d.orig) { const a = agent(o.id); a.x = Math.round((o.x + dx) / 8) * 8; a.y = Math.round((o.y + dy) / 8) * 8; } render(); } }
  if (d.type === 'dept') { const dx = w.x - d.start.x, dy = w.y - d.start.y; d.moved = true; d.d.x = d.ox + dx; d.d.y = d.oy + dy; for (const m of d.mem) { m.a.x = m.x + dx; m.a.y = m.y + dy; } render(); }
  if (d.type === 'connect') { d.x = w.x; d.y = w.y; d.trail.push(w); drawTemp(); }
});
window.addEventListener('mouseup', ev => {
  const d = S.drag; S.drag = null; if (!d) return; $('#tmp').replaceChildren();
  if (d.type === 'pan' && !d.moved && d.button === 0) {
    if (!S.board) return;
    if (!ev.target.closest || !(ev.target.closest('#svg'))) return;
    if (d.shift) return;
    if (ev.target.closest('.node,.dept,.edge,[data-edge]')) return;
    const w = toWorld(ev.clientX, ev.clientY); const a = newAgent(Math.round((w.x - W / 2) / 8) * 8, Math.round((w.y - H / 2) / 8) * 8);
    S.board.agents.push(a); S.sel = new Set([a.id]); S.edge = null; S.dept = null; S.tab = 'Identity'; markDirty(); render(); renderPanel(true);
    return;
  }
  if (d.type === 'pan' && !d.moved) { S.sel.clear(); S.edge = null; S.dept = null; render(); renderPanel(); }
  if (d.type === 'move' && d.moved) { dropIntoDepartments(d.ids); markDirty(); render(); renderPanel(); }
  if (d.type === 'dept' && d.moved) markDirty();
  if (d.type === 'connect') {
    const t = document.elementFromPoint(ev.clientX, ev.clientY); const g = t && t.closest && t.closest('.node');
    if (g && g.dataset.id !== d.from) {
      const r = $('#stage').getBoundingClientRect(); addEdge(d.from, g.dataset.id, d.trail, { x: ev.clientX - r.left, y: ev.clientY - r.top });
    }
  }
});
function dropIntoDepartments(ids) {
  for (const id of ids) {
    const a = agent(id); const cx = a.x + W / 2, cy = a.y + H / 2;
    const d = S.board.departments.find(d => !d.collapsed && cx >= d.x && cx <= d.x + d.w && cy >= d.y && cy <= d.y + d.h);
    a.dept = d ? d.id : null;
  }
}
function drawTemp() {
  const d = S.drag, a = agent(d.from); const g = $('#tmp'); g.replaceChildren();
  g.append(h('s:path', { d: Draw.smoothPath(Draw.simplify([{ x: a.x + W, y: a.y + H / 2 }, ...d.trail], 40)), class: 'edge pen-' + S.pen, 'stroke-dasharray': '2 9', 'stroke-width': 4 }));
}
$('#svg').addEventListener('wheel', ev => {
  ev.preventDefault(); const k0 = S.view.k, k = Math.min(2, Math.max(.3, k0 * (ev.deltaY < 0 ? 1.1 : .9)));
  const r = $('#svg').getBoundingClientRect(), mx = ev.clientX - r.left, my = ev.clientY - r.top;
  S.view.x = mx - (mx - S.view.x) * (k / k0); S.view.y = my - (my - S.view.y) * (k / k0); S.view.k = k; render();
}, { passive: false });
window.addEventListener('keydown', ev => {
  if (ev.target.closest && ev.target.closest('#termdock')) return;      // keystrokes inside the terminal belong to the terminal
  if (ev.key === 'Escape' && !$('#dlg').open) { if (/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) document.activeElement.blur(); if (S.sel.size || S.edge || S.dept) { ev.preventDefault(); closePanels(); } return; }
  if (/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) return;
  if ((ev.key === 'Delete' || ev.key === 'Backspace') && S.board) { ev.preventDefault(); deleteSelection(); }
});
// Delete a department. members: 'keep' (agents stay on the board, ungrouped) | 'delete' (agents and their bridges go too). Running agents block the delete.
function removeDepartment(d, members) {
  const ids = S.board.agents.filter(a => a.dept === d.id).map(a => a.id);
  if (members === 'delete' && running() && ids.some(id => S.live && S.live.agents && S.live.agents[id] && S.live.agents[id].task_id)) return toast('A running agent is in this department; pause or stop it first.', 'err');
  if (members === 'delete') { const gone = new Set(ids); S.board.agents = S.board.agents.filter(a => !gone.has(a.id)); S.board.edges = S.board.edges.filter(e => !gone.has(e.from) && !gone.has(e.to)); }
  else for (const a of S.board.agents) if (a.dept === d.id) a.dept = null;
  S.board.departments = S.board.departments.filter(x => x.id !== d.id); S.dept = null; S.sel.clear(); markDirty(); render(); renderPanel(true);
  toast(members === 'delete' ? `Deleted ${d.name} and ${ids.length} agent${ids.length === 1 ? '' : 's'}` : `Deleted ${d.name}; its ${ids.length} agent${ids.length === 1 ? ' is' : 's are'} still on the board`, 'ok');
}
function confirmDeleteDepartment(d) {
  const n = S.board.agents.filter(a => a.dept === d.id).length;
  if (!n) return removeDepartment(d, 'keep');
  dialog(h('div', {}, h('h3', { text: `Delete department "${d.name}"?` }), h('p', { text: `It contains ${n} agent${n === 1 ? '' : 's'}. What should happen to ${n === 1 ? 'it' : 'them'}?` }),
    h('div', { class: 'row', style: 'margin-top:12px;flex-wrap:wrap' }, h('button', { text: 'Cancel', onclick: () => $('#dlg').close() }),
      h('button', { text: 'Delete department, keep agents', onclick: () => { $('#dlg').close(); removeDepartment(d, 'keep'); } }),
      h('button', { class: 'danger', text: `Delete department and its ${n} agent${n === 1 ? '' : 's'}`, onclick: () => { $('#dlg').close(); removeDepartment(d, 'delete'); } }))));
}
function deleteSelection() {
  if (S.dept && !S.sel.size && !S.edge) { const d = S.board.departments.find(x => x.id === S.dept); if (d) return confirmDeleteDepartment(d); }
  if (running() && [...S.sel].some(id => S.live.agents[id] && S.live.agents[id].task_id)) return toast('Running agents cannot be deleted; pause or stop them first.', 'err');
  if (S.edge) { const id = S.edge; S.board.edges = S.board.edges.filter(e => e.id !== id); S.edge = null; if (running()) guard(async () => { const r = await act('disconnect', { edge_id: id }); S.board.version = r.version; })(); else markDirty(); }
  for (const id of S.sel) { S.board.agents = S.board.agents.filter(a => a.id !== id); S.board.edges = S.board.edges.filter(e => e.from !== id && e.to !== id); }
  S.sel.clear(); markDirty(); render(); renderPanel();
}
$('#delSel').onclick = deleteSelection;
$('#group').onclick = () => {
  const ags = [...S.sel].map(agent).filter(Boolean); if (!ags.length) return;
  const x0 = Math.min(...ags.map(a => a.x)) - 24, y0 = Math.min(...ags.map(a => a.y)) - 48, x1 = Math.max(...ags.map(a => a.x + W)) + 24, y1 = Math.max(...ags.map(a => a.y + H)) + 24;
  const d = { id: uid('d'), name: 'Department ' + (S.board.departments.length + 1), x: x0, y: y0, w: x1 - x0, h: y1 - y0, collapsed: false, limits: { token_budget: 0, spend_cap_usd: 0, max_seconds: 0, concurrency: 0 } };
  S.board.departments.push(d); for (const a of ags) a.dept = d.id; S.sel.clear(); S.dept = d.id; markDirty(); render(); renderPanel(true);
};
$('#ungroup').onclick = () => { for (const id of S.sel) agent(id).dept = null; markDirty(); render(); renderPanel(); };

// ------------------------------------------------------------ side panel
const field = (label, input) => h('div', {}, h('label', { text: label }), input);
function bind(obj, key, el, conv = v => v) { el.addEventListener('input', () => { obj[key] = conv(el.value); markDirty(); render(); }); return el; }
const inp = (obj, key, type = 'text', conv) => bind(obj, key, h('input', { type, value: obj[key] ?? '' }), conv || (type === 'number' ? Number : undefined));
const txt = (obj, key, ph = '') => bind(obj, key, (() => { const t = h('textarea', { placeholder: ph }); t.value = obj[key] || ''; return t; })());
const lines = (obj, key, ph) => { const t = h('textarea', { placeholder: ph }); t.value = (obj[key] || []).join('\n'); t.addEventListener('input', () => { obj[key] = t.value.split('\n').map(s => s.trim()).filter(Boolean); markDirty(); }); return t; };
const chk = (label, obj, key, after) => { const c = h('input', { type: 'checkbox' }); c.checked = !!obj[key]; c.addEventListener('change', () => { obj[key] = c.checked; markDirty(); render(); after && after(); }); return h('label', { class: 'chk', style: 'text-transform:none;font-size:14px;color:inherit' }, c, label); };
const limitsForm = (lim, zeroNote) => h('div', {}, h('div', { class: 'row' }, field('Token budget', inp(lim, 'token_budget', 'number')), field('Spend cap (USD)', inp(lim, 'spend_cap_usd', 'number'))),
  h('div', { class: 'row' }, field('Max seconds', inp(lim, 'max_seconds', 'number')), field('Concurrency', inp(lim, 'concurrency', 'number'))), zeroNote ? h('small', { text: zeroNote }) : null);

function closePanels() { S.sel.clear(); S.edge = null; S.dept = null; render(); renderPanel(true); }
const xBtn = () => h('button', { class: 'xbtn', title: 'Close (Esc)', text: '✕', onclick: closePanels });
function renderPanel(force) {
  const p = $('#panel'), pop = $('#edgepop'); const key = [S.bid, [...S.sel].join(), S.edge, S.dept, S.tab].join('|');
  if (!force && key === S.panelKey) return; S.panelKey = key; p.replaceChildren(); pop.replaceChildren();
  p.classList.remove('wide'); p.hidden = true; pop.hidden = true;
  if (!S.board) return;
  if (S.sel.size === 1) return agentPanel(p, agent([...S.sel][0]));
  if (S.edge) { const e = S.board.edges.find(e => e.id === S.edge); if (e && agent(e.from) && agent(e.to)) { edgePanel(pop, e); placePop(pop, e); } return; }
  if (S.dept) return deptPanel(p, S.board.departments.find(d => d.id === S.dept));
}
function placePop(pop, e) {   // float the editor next to where the line was clicked, inside the board
  const st = $('#stage').getBoundingClientRect(), at = S.edgeAt || { x: st.width / 2, y: st.height / 2 };
  pop.hidden = false; const w = pop.offsetWidth || 330, hh = Math.min(pop.offsetHeight || 420, st.height - 20);
  pop.style.left = Math.max(8, Math.min(at.x + 14, st.width - w - 8)) + 'px'; pop.style.top = Math.max(8, Math.min(at.y - 20, st.height - hh - 8)) + 'px';
}
function agentPanel(p, a) {
  if (!a) { p.hidden = true; return; } p.hidden = false;
  const tabs = ['Identity', 'Execution', 'Soul', 'Instructions', 'Tools', 'Limits', 'Subagents', 'Memory', 'License', 'Gambits', 'Live'];
  p.classList.toggle('wide', S.tab === 'License' || S.tab === 'Gambits');
  p.append(h('div', { class: 'phead' }, h('h3', { text: a.name }), xBtn()), h('div', { class: 'tabs' }, tabs.map(t => h('button', { class: t === S.tab ? 'on' : '', text: t, onclick: () => { S.tab = t; renderPanel(true); } }))));
  const c = h('div');
  if (S.tab === 'Identity') {
    const sel = h('select'); for (const w of Object.values(S.workers)) sel.append(h('option', { value: w.id, text: w.label, selected: w.id === a.model }));
    sel.addEventListener('change', () => { a.model = sel.value; markDirty(); render(); renderPanel(true); });
    c.append(field('Name / role', inp(a, 'name')), field('Floor worker (Play)', sel));
    const binding = h('select', { 'aria-label': 'Execution agent' }, h('option', { value: '', text: 'Choose in Model & Agent Hub…' }));
    api('/api/selfhost/agents').then(data => {
      S.gatewayAgents = Object.fromEntries((data.agents || []).map(g => [g.id, g]));
      for (const g of data.agents || []) binding.append(h('option', { value: g.id, text: `${g.name} · ${g.endpoint}/${g.model}`, selected: a.gateway_agent === g.id }));
      render();
    }).catch(() => { binding.disabled = true; });
    binding.addEventListener('change', () => { a.gateway_agent = binding.value; markDirty(); render(); });
    c.append(field('Execution agent (Run drawing)', binding), h('button', { text: 'Choose model & tools for this node', onclick: () => { S.tab = 'Execution'; renderPanel(true); } }));
    if (S.workers[a.model] && S.workers[a.model].paid) c.append(h('p', { class: 'warn-l', text: 'Paid worker: Play creates the task, but an operator must approve each run on the Floor. Cloud Room never approves spend.' }));
    c.append(lookPanel(a));
  } else if (S.tab === 'Execution') {
    c.append(h('p', { text: 'Loading model connections…' }));
    Promise.all([api('/api/selfhost/endpoints'), api('/api/selfhost/agents')]).then(([endpoints, agents]) => {
      c.replaceChildren();
      S.gatewayAgents = Object.fromEntries((agents.agents || []).map(g => [g.id, g]));
      const current = S.gatewayAgents[a.gateway_agent];
      if (!(endpoints.endpoints || []).length) {
        c.append(h('p', { text: 'Connect a provider or load a local model in Model & Agent Hub first.' }), h('button', { text: 'Open Model & Agent Hub', onclick: () => $('#selfhost-open').click() })); return;
      }
      const endpoint = h('select', { 'aria-label': 'Drawing provider' }, ...(endpoints.endpoints || []).map(e => h('option', { value: e.id, text: `${e.id} · ${e.paid ? 'cloud' : 'local'}${e.paid && !e.authorized ? ' · spending not authorized' : ''}`, selected: e.id === current?.endpoint })));
      const model = h('input', { value: current?.model || '', placeholder: 'Model id', 'aria-label': 'Drawing model' });
      const tools = h('textarea', { 'aria-label': 'Drawing tools' });
      const supported = ['list_files', 'read_file', 'grep', 'find_files', 'write_file', 'edit_file', 'fetch_url'];
      tools.value = (current ? (current.tools ?? supported) : supported.slice(0, 4)).join('\n');
      const write = h('input', { type: 'checkbox', 'aria-label': 'Drawing may write' }); write.checked = !!current?.permissions?.write;
      const web = h('input', { type: 'checkbox', 'aria-label': 'Drawing may fetch URLs' }); web.checked = !!current?.permissions?.web;
      const paid = h('input', { type: 'checkbox', 'aria-label': 'Drawing may use paid models' }); paid.checked = !!a.license?.paid_allowed;
      const gpu = h('input', { type: 'checkbox', 'aria-label': 'Drawing may use managed GPU' }); gpu.checked = !!a.license?.gpu;
      const turns = h('input', { type: 'number', min: 1, value: current?.max_steps || 8, 'aria-label': 'Drawing maximum steps' });
      const budget = h('input', { type: 'number', min: 0, step: '0.01', value: current?.budget_usd ?? '', 'aria-label': 'Drawing agent budget' });
      c.append(field('Provider / local endpoint', endpoint), field('Model', model), field('Tools (one per line)', tools),
        h('label', { class: 'chk' }, write, 'May write workspace files'), h('label', { class: 'chk' }, web, 'May fetch URLs'),
        h('label', { class: 'chk' }, paid, 'Allow paid execution for this node (endpoint caps still apply)'),
        h('label', { class: 'chk' }, gpu, 'Allow managed GPU use for this node (device policy still applies)'),
        field('Maximum model steps', turns), field('Additional per-agent budget (USD, optional)', budget),
        h('small', { text: 'Soul, Instructions and node Limits apply. Saving updates this node’s grants and creates a profile. Active runs keep their saved setup; shared profiles on other nodes are unchanged.' }),
        h('button', { class: 'primary', text: 'Save model & tools', onclick: guard(async () => {
          const chosen = tools.value.split(/\n|,/).map(x => x.trim()).filter(Boolean);
          if (!model.value.trim()) throw Error('Enter the model id.');
          if (chosen.some(t => !supported.includes(t))) throw Error('Choose supported file/web tools; use Floor for terminal or MCP tools.');
          if (!Number.isInteger(Number(turns.value)) || Number(turns.value) < 1) throw Error('Maximum steps must be a positive integer.');
          if (budget.value && !(Number.isFinite(Number(budget.value)) && Number(budget.value) > 0)) throw Error('The optional agent budget must be finite and positive.');
          const boardId = S.bid;
          const configured = await act('selfhost_agent_create', { name: a.name, endpoint: endpoint.value, model: model.value.trim(),
            system: current?.system || 'You are a careful assistant. Use tools when they help.', tools: [...new Set(chosen)],
            permissions: { write: write.checked, web: web.checked, terminal: 'none' }, max_steps: Number(turns.value),
            budget_usd: budget.value ? Number(budget.value) : undefined });
          if (S.bid !== boardId || !S.board.agents.includes(a)) return toast('Profile saved. Reopen the original drawing to bind it.');
          S.gatewayAgents[configured.id] = configured; a.gateway_agent = configured.id;
          a.tools = [...new Set(chosen)]; a.permissions = web.checked ? 'network' : write.checked ? 'workspace-write' : 'read-only';
          a.license = { ...a.license, paid_allowed: paid.checked, gpu: gpu.checked };
          markDirty(); await save(); render(); toast('Model and tools saved for ' + a.name, 'ok');
        }) }));
    }).catch(e => c.replaceChildren(h('p', { text: 'Could not load execution settings: ' + e.message })));
  } else if (S.tab === 'Soul') c.append(field('Personality, behavior and identity', txt(a, 'soul', 'Calm, precise, never speculates…')));
  else if (S.tab === 'Instructions') c.append(field('Responsibilities, objectives and operating rules', txt(a, 'instructions', 'You own… Always… Never…')),
    S.workers[a.model] && S.workers[a.model].kind === 'deterministic' ? h('small', { text: 'Verified and accepted automatically (zero-cost worker).' }) : field('Acceptance check (Floor verifier, e.g. file:report.md; pytest:tests). A human accepts the result.', inp(a, 'verification')));
  else if (S.tab === 'Tools') {
    const perm = h('select', {}, ['read-only', 'workspace-write', 'network'].map(v => h('option', { value: v, text: v, selected: a.permissions === v }))); perm.addEventListener('change', () => { a.permissions = perm.value; markDirty(); });
    c.append(field('Tools (one per line)', lines(a, 'tools', 'shell\nbrowser')), mcpPick(a), field('Permissions', perm));
  } else if (S.tab === 'Limits') c.append(limitsForm(a.limits, a.gateway_agent ? 'Run drawing applies time and token limits and stops after an agent budget is reached. Token reservations use a byte estimate plus reported usage. Collective department caps require Floor.' : 'Enforced: max seconds (Floor task timeout) and department token caps from provider-reported usage (stops agents that have not finished). Recorded for the agent but not enforced by the Floor: spend cap, concurrency, per-agent token budget while running.'));
  else if (S.tab === 'Subagents') {
    a.subagents = a.subagents || { enabled: false, max: 0, limits: { token_budget: 10000, spend_cap_usd: 0, max_seconds: 120, concurrency: 1 } };
    c.append(chk('Allow this agent to create and manage specialised workers', a.subagents, 'enabled', () => renderPanel(true)));
    if (a.subagents.enabled) {
      const sm = h('select'); sm.append(h('option', { value: '', text: `Same as parent (${a.model})`, selected: !a.subagents.model }));
      for (const w of Object.values(S.workers)) if (w.id !== 'drex') sm.append(h('option', { value: w.id, text: w.label, selected: w.id === a.subagents.model }));
      sm.addEventListener('change', () => { a.subagents.model = sm.value; markDirty(); renderPanel(true); });
      c.append(field('Subagent model (what the helpers run on)', sm));
      if (a.subagents.model && S.workers[a.subagents.model] && S.workers[a.subagents.model].paid) c.append(h('p', { class: 'warn-l', text: 'Paid model: needs “paid execution” on this agent’s License, and each run still needs operator approval.' }));
    }
    if (a.subagents.enabled) c.append(field('Max subagents', inp(a.subagents, 'max', 'number')), h('label', { text: 'Per-subagent limits' }), limitsForm(a.subagents.limits));
  } else if (S.tab === 'Memory') {
    a.memory = a.memory || { private: true, shared: [], mode: 'read' };
    const mode = h('select', {}, ['none', 'read', 'readwrite'].map(v => h('option', { value: v, text: v, selected: a.memory.mode === v }))); mode.addEventListener('change', () => { a.memory.mode = mode.value; markDirty(); });
    c.append(chk('Private memory', a.memory, 'private'), field('Shared memory namespaces (one per line)', lines(a.memory, 'shared', 'company-facts\ncustomer-notes')), field('Shared access', mode));
  } else if (S.tab === 'License') licenseTab(c, a);
  else if (S.tab === 'Gambits') gambitsTab(c, a);
  else liveTab(c, a);
  p.append(c);
  const LL = S.live && S.live.agents && S.live.agents[a.id];
  if (LL && LL.column === 'BACKLOG') p.append(h('button', { class: 'primary', style: 'width:100%;margin-top:12px', text: '✋ Approve hand-off', onclick: guard(async () => { await act('approve_handoff', { agent_id: a.id }); toast('Hand-off approved', 'ok'); poll(); }) }));
  if (LL && LL.task_id && S.workers[a.model] && S.workers[a.model].kind && S.workers[a.model].kind.startsWith('account') && (LL.column === 'REVIEW' || LL.status === 'done' || LL.status === 'error')) p.append(changesBox(a, LL));
  if (LL && LL.question) { const ans = h('textarea', { rows: 2, placeholder: 'Your answer…' });
    p.append(h('div', { class: 'qbox' }, h('b', { text: a.name + ' asks:' }), h('div', { text: LL.question }), ans, h('button', { class: 'primary', text: 'Send answer', onclick: guard(async () => { await act('retry', { agent_id: a.id, answer: ans.value }); toast('Answer sent', 'ok'); poll(); }) }))); }
  if (LL && LL.status === 'error') p.append(h('button', { class: 'primary', style: 'width:100%;margin-top:12px', text: '↻ Retry', onclick: guard(async () => { await act('retry', { agent_id: a.id }); toast('Retrying', 'ok'); poll(); }) }));
  if (LL && LL.column === 'REVIEW' && !LL.question) p.append(h('button', { class: 'primary', style: 'width:100%;margin-top:12px', text: '✓ Accept result', onclick: guard(async () => { await act('accept', { agent_id: a.id }); toast('Result accepted', 'ok'); poll(); }) }));
  p.append(h('div', { class: 'row', style: 'margin-top:14px' }, h('button', { text: a.paused ? 'Resume agent' : 'Pause agent', onclick: guard(() => pauseToggle(a)) }), h('button', { class: 'danger', text: 'Delete', onclick: deleteSelection })));
}
async function pauseToggle(a) {
  if (S.live && S.live.run && S.live.agents[a.id] && S.live.agents[a.id].task_id) { const r = await act(a.paused ? 'resume_agent' : 'pause_agent', { agent_id: a.id }); S.board.version = r.version; a.paused = !a.paused; }
  else { a.paused = !a.paused; markDirty(); }
  render(); renderPanel(true);
}
function liveTab(c, a) {
  if (!S.live || !S.live.run) { c.append(h('p', { text: 'Press Play to see this agent working.' })); return; }
  const L = S.live.agents[a.id]; if (!L) return;
  const box = h('div', { class: 'live' }, h('p', { text: 'loading…' })); c.append(box);
  api(`/api/agent/${S.bid}/${a.id}`).then(d => {
    box.replaceChildren(h('div', { class: 'kv' }, h('span', { text: 'Status' }), h('span', { text: L.status + (L.gate ? ` — ${L.gate}` : '') }), h('span', { text: 'Task' }), h('span', { text: (d.task && d.task.task_id) || '—' }),
      h('span', { text: 'Column' }), h('span', { text: L.column || '—' }), h('span', { text: 'Tokens' }), h('span', { text: L.has_usage ? String(L.tokens) : 'not reported by provider' }),
      h('span', { text: 'Cost' }), h('span', { text: L.cost_usd != null ? '$' + L.cost_usd : 'not reported' })),
      h('label', { text: 'Messages' }), h('div', { class: 'log', text: d.messages.map(m => `${m.type} ${m.from_id}→${m.to_id}: ${m.request}`).join('\n') || 'none' }),
      h('label', { text: 'History / logs' }), h('div', { class: 'log', text: d.events.map(e => `${new Date(e.at * 1000).toLocaleTimeString()} ${e.event} ${e.detail === '{}' ? '' : e.detail}`).join('\n') || 'none' }),
      h('label', { text: 'Result' }), h('div', { class: 'log', text: d.result || '(no result yet)' }));
  }).catch(e => box.replaceChildren(h('p', { class: 'err-l', text: e.message })));
}
function penRow(e) {
  const row = h('div', { class: 'penrow' });
  for (const k of PENS) row.append(h('button', { class: `pen pen-${k}` + ((e.color || 'ink') === k ? ' on' : ''), title: k, onclick: ev => { e.color = k === 'ink' ? '' : k; markDirty(); render(); [...row.children].forEach(c => c.classList.toggle('on', c === ev.currentTarget)); } }));
  return row;
}
function edgePanel(p, e) {
  if (!e) { p.hidden = true; return; } p.hidden = false;
  const A = agent(e.from), B = agent(e.to);
  const kind = h('select', {}, [['delegate', 'Delegation: sender hands tasks to receiver'], ['report', 'Reporting: sender reports to receiver'], ['both', 'Delegation + reporting']].map(([v, t]) => h('option', { value: v, text: t, selected: e.kind === v })));
  kind.addEventListener('change', () => { e.kind = kind.value; markDirty(); });
  const mem = h('select', {}, [['none', 'No shared memory'], ['read', 'Receiver may read sender memory'], ['readwrite', 'Both may read and write']].map(([v, t]) => h('option', { value: v, text: t, selected: e.memory === v }))); mem.addEventListener('change', () => { e.memory = mem.value; markDirty(); });
  p.append(h('div', { class: 'phead' }, h('h3', { text: `${A.name} → ${B.name}` }), xBtn()), field('Line colour', penRow(e)), edgeLook(e), field('How they interact', kind), chk('Handoff: receiver waits for sender to finish', e, 'handoff'), chk('Two-way communication', e, 'two_way'),
    field('Shared memory permission', mem), chk('Require human approval for this hand-off', e, 'approval'), field('Max messages on this route', inp(e, 'max_messages', 'number')), field('Notes', txt(e, 'note')),
    h('div', { class: 'row', style: 'margin-top:12px' }, h('button', { text: '⇄ Reverse direction', onclick: () => { [e.from, e.to] = [e.to, e.from]; markDirty(); render(); renderPanel(true); } }),
      h('button', { class: 'danger', text: 'Disconnect', onclick: deleteSelection })));
}
function deptPanel(p, d) {
  if (!d) { p.hidden = true; return; } p.hidden = false;
  const members = S.board.agents.filter(a => a.dept === d.id);
  p.append(h('div', { class: 'phead' }, h('h3', { text: 'Department: ' + d.name }), xBtn()), field('Name', inp(d, 'name')),
    chk('Collapsed', d, 'collapsed', () => renderPanel(true)),
    h('label', { text: 'Collective limits (0 = no department cap)' }), limitsForm(d.limits),
    h('label', { text: 'Shared policy (inherited by every member; stricter individual limits win)' }), policyForm(d),
    h('p', { text: `${members.length} agents` }),
    h('div', { class: 'row' }, h('button', { text: 'Duplicate', onclick: guard(async () => { await save(); const r = await act('duplicate_department', { dept_id: d.id }); await openBoard(S.bid, true); toast(`Duplicated ${r.added} agents`, 'ok'); }) }),
      h('button', { text: 'Save as template', onclick: guard(async () => { await save(); await act('save_template', { agent_ids: members.map(a => a.id), title: d.name }); await boot(true); toast('Template saved', 'ok'); }) })),
    h('div', { class: 'row', style: 'margin-top:8px' }, h('button', { class: 'danger', text: '■ Stop department', onclick: guard(async () => { if (!running()) return toast('Not running', 'err'); const r = await act('stop_department', { dept_id: d.id }); S.board.version = r.version; for (const a of members) a.paused = true; toast(`Paused ${r.affected.length} agents`, 'ok'); render(); }) }),
      h('button', { text: '▶ Resume department', onclick: guard(async () => { const r = await act('resume_department', { dept_id: d.id }); S.board.version = r.version; for (const a of members) a.paused = false; render(); }) })),
    h('button', { class: 'danger', style: 'margin-top:8px', text: 'Delete department…', onclick: () => confirmDeleteDepartment(d) }),
    h('button', { style: 'margin-top:8px', text: 'Dissolve department (keep agents)', onclick: () => { members.forEach(a => a.dept = null); S.board.departments = S.board.departments.filter(x => x.id !== d.id); S.dept = null; markDirty(); render(); renderPanel(true); } }));
}

function policyForm(d) {
  d.policy = d.policy || { paid_allowed: null, tools_deny: [], mcp_deny: [], max_autonomy: null, shared_memory: null, agent_limits: { token_budget: 0, spend_cap_usd: 0, max_seconds: 0, concurrency: 0 } };
  const P = d.policy; P.agent_limits = P.agent_limits || {};
  const tri = (key, labels) => { const x = h('select', {}, [['', labels[0]], ['true', labels[1]], ['false', labels[2]]].map(([v, t]) => h('option', { value: v, text: t, selected: String(P[key] ?? '') === v }))); x.addEventListener('change', () => { P[key] = x.value === '' ? null : x.value === 'true'; markDirty(); render(); }); return x; };
  const al = h('select', {}, [['', 'no cap'], ['manual', 'manual'], ['supervised', 'supervised'], ['autonomous', 'autonomous']].map(([v, t]) => h('option', { value: v, text: t, selected: (P.max_autonomy || '') === v })));
  al.addEventListener('change', () => { P.max_autonomy = al.value || null; markDirty(); });
  return h('div', {}, h('div', { class: 'row' }, field('Paid execution', tri('paid_allowed', ['agents decide', 'allowed', 'FORBIDDEN'])), field('Shared memory', tri('shared_memory', ['agents decide', 'allowed', 'FORBIDDEN']))),
    field('Max autonomy', al), field('Denied tools (one per line)', lines(P, 'tools_deny', 'shell')), field('Denied MCP (one per line)', lines(P, 'mcp_deny', 'slack')),
    h('label', { text: 'Per-agent ceilings (0 = none)' }), limitsForm(P.agent_limits));
}

// ------------------------------------------------------------ top bar actions
function dialog(content) { const d = $('#dlg'); d.replaceChildren(content); d.showModal(); return d; }
const closeBtn = () => h('button', { text: 'Close', onclick: () => $('#dlg').close() });
// window.prompt() throws in Electron ("prompt() is not supported"), which broke "+ Room" and "Add a tool" in the desktop app.
// askText resolves to the entered string, or null when cancelled (button, Esc, or backdrop close) - the same contract as prompt().
function askText(message, preset = '') {
  return new Promise(resolve => {
    let done = false; const inp = h('input', { type: 'text', value: preset, 'aria-label': message, style: 'width:100%' });
    const fin = v => { if (done) return; done = true; d.removeEventListener('close', onClose); if (d.open) d.close(); resolve(v); };
    const onClose = () => fin(null);
    const d = dialog(h('form', { onsubmit: ev => { ev.preventDefault(); fin(inp.value); } },
      h('h3', { text: message }), inp,
      h('div', { class: 'row', style: 'margin-top:12px' }, h('button', { type: 'button', text: 'Cancel', onclick: () => fin(null) }), h('button', { type: 'submit', class: 'primary', text: 'OK' }))));
    d.addEventListener('close', onClose); inp.focus(); inp.select();
  });
}
$('#validate').onclick = guard(async () => {
  const v = await api('/api/action', { action: 'validate', board: S.board });
  dialog(h('div', {}, h('h3', { text: v.errors.length ? 'Cannot play yet' : 'Ready to play' }), ...v.errors.map(e => h('div', { class: 'err-l', text: '✖ ' + e })), ...v.warnings.map(w => h('div', { class: 'warn-l', text: '⚠ ' + w })),
    !v.errors.length && !v.warnings.length ? h('p', { text: 'No problems found.' }) : null, closeBtn()));
});
$('#play').onclick = guard(async () => {
  await save(); const v = await api('/api/action', { action: 'validate', board: S.board });
  if (v.errors.length) return dialog(h('div', {}, h('h3', { text: 'Fix these first' }), ...v.errors.map(e => h('div', { class: 'err-l', text: '✖ ' + e })), closeBtn()));
  const m = h('textarea', { placeholder: 'What should this team accomplish?' }); m.value = localStorage.getItem('cr-mission-' + S.bid) || '';
  dialog(h('div', {}, h('h3', { text: 'Press Play' }), h('label', { text: 'Mission' }), m, ...v.warnings.map(w => h('div', { class: 'warn-l', text: '⚠ ' + w })),
    h('div', { class: 'row', style: 'margin-top:12px' }, h('button', { text: 'Cancel', onclick: () => $('#dlg').close() }), h('button', { class: 'primary', text: '▶ Activate', onclick: guard(async () => {
      localStorage.setItem('cr-mission-' + S.bid, m.value); const r = await act('play', { mission: m.value }); $('#dlg').close(); toast(`Running: ${Object.keys(r.tasks).length} agents activated on the Floor`, 'ok'); await poll();
    }) }))));
});
$('#stop').onclick = guard(async () => { if (!confirm('Stop the whole room? Unfinished tasks are cancelled on the Floor.')) return; const r = await act('stop_run'); toast(`Stopped (${r.cancelled} tasks cancelled)`, 'ok'); await poll(); });
$('#apply').onclick = guard(async () => {
  const r = await act('apply_changes', { board: S.board, version: S.board.version }); S.board.version = r.version; S.dirty = false; $('#apply').hidden = true;
  toast(`Applied to ${r.applied.length} queued agents` + (r.deferred.length ? `; ${r.deferred.length} deferred (${r.deferred.map(d => d.agent).join(', ')} busy or finished)` : ''), r.deferred.length ? '' : 'ok');
});
$('#save').onclick = guard(save);
$('#newBoard').onclick = guard(async () => { const n = prompt('Room name', 'New room'); if (!n) return; const r = await act('create_board', { name: n }); await boot(true); await openBoard(r.board_id); });
$('#boardSel').onchange = guard(async () => { await save(); await openBoard($('#boardSel').value); });
$('#export').onclick = guard(async () => { await save(); const j = await api('/api/export/' + S.bid); const a = h('a', { href: URL.createObjectURL(new Blob([JSON.stringify(j, null, 2)], { type: 'application/json' })), download: (S.board.name || 'room').replace(/\W+/g, '-') + '.cloudroom.json' }); a.click(); });
$('#import').onclick = () => { const f = h('input', { type: 'file', accept: '.json,application/json' }); f.onchange = guard(async () => { const doc = JSON.parse(await f.files[0].text()); const r = await act('import', { document: doc }); await boot(true); await openBoard(r.board_id); toast('Imported', 'ok'); }); f.click(); };
$('#tplBtn').onclick = () => {
  const list = h('div'); for (const t of S.templates) list.append(h('div', { class: 'card' }, h('b', { text: t.title + (t.user ? '  (yours)' : '') }), h('div', { text: `${t.description} · ${t.agents} agents` }),
    h('div', { class: 'row', style: 'margin-top:6px' }, h('button', { text: 'New room from this', onclick: guard(async () => { const r = await act('from_template', { key: t.key }); $('#dlg').close(); await boot(true); await openBoard(r.board_id); }) }),
      S.bid ? h('button', { text: 'Add to this room', onclick: guard(async () => { await save(); await act('insert_template', { key: t.key, x: 80, y: 360 }); $('#dlg').close(); await openBoard(S.bid, true); }) }) : null,
      t.user ? h('button', { class: 'danger', text: 'Delete', onclick: guard(async () => { await act('delete_template', { key: t.key }); $('#dlg').close(); await boot(true); }) }) : null)));
  dialog(h('div', {}, h('h3', { text: 'Templates' }), list, S.bid ? h('button', { text: 'Save this whole room as a template', onclick: guard(async () => { await save(); await act('save_template', {}); $('#dlg').close(); await boot(true); toast('Template saved', 'ok'); }) }) : null, closeBtn()));
};

// ------------------------------------------------------------ live polling
async function drawingResults(runId, stepId, boardId, stepName) {
  // Capture the board identity so changing boards cannot redirect a download.
  const request = (action, extra = {}) => act(action, { board_id: boardId, run_id: runId, step_id: stepId, ...extra });
  const panel = h('div'), logs = h('div'), files = h('div'), status = h('p');
  let after = 0;
  const more = h('button', { text: 'More tool activity', hidden: true });
  const show = async (refresh = false) => {
    if (refresh) { after = 0; logs.replaceChildren(); }
    const result = await request('canvas_results', { after });
    status.textContent = `Step: ${result.state}` + (result.error ? ` · ${result.error}` : '');
    for (const row of result.logs) logs.append(h('details', {},
      h('summary', { text: `${row.tool} · ${new Date(row.ts * 1000).toLocaleString()}` }),
      h('pre', { text: (row.args_truncated ? 'Arguments are too large to display.' : JSON.stringify(row.args, null, 2)) + '\n' + row.output + (row.output_truncated ? '\n[Output display limit reached]' : ''), style: 'white-space:pre-wrap;max-height:240px;overflow:auto' })));
    after = result.next_after; more.hidden = !result.has_more;
    files.replaceChildren(...result.files.map(file => h('div', { class: 'row' },
      h('span', { text: `${file.path} · ${file.bytes} bytes` }),
      h('button', { text: file.downloadable ? 'Download' : 'Too large to download', disabled: !file.downloadable,
        'data-result-file': file.path, onclick: guard(async () => {
          const downloaded = await request('canvas_file', { path: file.path, identity: file.identity });
          const bytes = Uint8Array.from(atob(downloaded.base64), c => c.charCodeAt(0));
          const url = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }));
          const link = h('a', { href: url, download: file.path.split('/').pop() }); link.click();
          setTimeout(() => URL.revokeObjectURL(url), 30000);
        }) }))));
    if (!result.files.length) files.append(h('p', { text: result.state === 'completed' ? 'No downloadable files were retained for this step.' : 'Files appear after this step completes.' }));
    if (result.truncated) files.append(h('p', { text: 'The file listing reached its limit. Some files are not shown.' }));
    if (!result.logs.length && !logs.children.length) logs.textContent = 'No tool activity recorded.';
  };
  more.onclick = guard(() => show());
  panel.append(h('h3', { text: 'Drawing results · ' + stepName }), status,
    h('h4', { text: 'Files' }), files, h('h4', { text: 'Tool activity' }), logs, more,
    h('button', { text: 'Refresh results', onclick: guard(() => show(true)) }), closeBtn());
  dialog(panel); await show(true);
}

const drawingButton = h('button', { id: 'runDrawing', text: '▶ Run drawing', onclick: guard(async () => {
  if (!S.board) return;
  await save();
  const mode = h('select', { 'aria-label': 'Execution mode' }, ...[['cloud', 'Cloud'], ['hybrid', 'Hybrid'], ['local', 'Local only']].map(([value, text]) => h('option', { value, text, selected: value === (S.board.execution || {}).mode })));
  const mission = h('textarea', { placeholder: 'What should this drawing accomplish?', 'aria-label': 'Drawing mission' });
  mission.value = (S.board.execution || {}).mission || '';
  const cap = h('input', { type: 'number', min: '0.001', step: '0.01', value: (S.board.execution || {}).budget_usd || 1 });
  const details = h('div'), run = h('button', { class: 'primary', text: 'Run this setup', disabled: true });
  let reviewed = null;
  const invalidate = () => { reviewed = null; run.disabled = true; details.replaceChildren(); };
  [mode, mission, cap].forEach(el => el.addEventListener('input', invalidate));
  const preview = h('button', { text: 'Check setup', onclick: guard(async () => {
    S.board.execution = { mode: mode.value, mission: mission.value, budget_usd: Number(cap.value) }; markDirty(); await save();
    const args = { ...S.board.execution, version: S.board.version };
    const plan = await act('canvas_preview', args);
    S.gatewayAgents = S.gatewayAgents || {};
    for (const p of plan.placement) S.gatewayAgents[p.agent] = { ...S.gatewayAgents[p.agent], endpoint: p.endpoint, model: p.model };
    render();
    reviewed = { ...args, identity: plan.identity };
    details.replaceChildren(...plan.placement.map(p => {
      const r = p.resource;
      const where = r?.kind === 'gpu' ? ` · ${r.gpu_name} · one queued step at a time` : r?.kind === 'cpu' ? ' · CPU' : r ? ' · GPU association unknown; endpoint queued' : '';
      const reservation = p.placement === 'cloud' && p.initial_reservation_usd != null ? ` · initial request reservation $${p.initial_reservation_usd.toFixed(6)}` : '';
      return h('p', { text: `${p.name} → ${p.placement} · ${p.endpoint}/${p.model}${where}${reservation}` });
    }), h('p', { text: plan.notice }), h('small', { text: 'Local models must already be loaded. Steps on a managed GPU queue one at a time; other applications can still use that GPU.' }));
    run.disabled = false;
  }) });
  run.onclick = guard(async () => {
    if (!reviewed) return;
    const r = await act('canvas_run', { ...reviewed, run_id: 'drawing-' + crypto.randomUUID() });
    $('#dlg').close(); toast('Drawing started: ' + r.run_id, 'ok'); await poll();
  });
  const latest = (await act('canvas_status')).run;
  dialog(h('div', {}, h('h3', { text: 'Run your drawing' }), field('Mode', mode), field('Mission', mission), field('Run budget (USD)', cap), details,
    latest ? h('p', { text: `Last run: ${latest.state}` }) : null,
    latest?.spending ? h('p', { text: `Recorded model cost: $${latest.spending.recorded_usd.toFixed(6)} · unsettled requests: ${latest.spending.unsettled_requests} · reserved/uncertain: $${latest.spending.reserved_or_uncertain_usd.toFixed(6)}` }) : null,
    latest ? h('pre', { text: latest.error || JSON.stringify(latest.steps, null, 2), style: 'max-height:240px;overflow:auto;white-space:pre-wrap' }) : null,
    latest ? h('div', { class: 'row' }, ...Object.entries(latest.steps || {}).map(([id]) => h('button', {
      text: `Files & activity · ${agent(id)?.name || id}`, 'data-step-results': id,
      onclick: guard(() => drawingResults(latest.run_id, id, S.bid, agent(id)?.name || id)) }))) : null,
    latest && latest.state === 'interrupted' ? h('button', { text: 'Resume interrupted run', onclick: guard(async () => { await act('canvas_resume', { run_id: latest.run_id }); $('#dlg').close(); await poll(); }) }) : null,
    latest && ['running', 'interrupted'].includes(latest.state) ? h('button', { text: 'Cancel drawing run', onclick: guard(async () => { await act('canvas_cancel', { run_id: latest.run_id }); $('#dlg').close(); await poll(); }) }) : null,
    h('div', { class: 'row' }, preview, run, closeBtn())));
}) });
$('#play').after(drawingButton);

async function poll() {
  if (!S.bid) return;
  try {
    S.live = await api('/api/live/' + S.bid);
    try { S.drawingRun = (await act('canvas_status')).run; } catch (e) { S.drawingRun = null; }
    const r = S.live.run, el = $('#runInfo');
    if (r) { const t = S.live.totals; el.textContent = `${r.status} · ${t.working} working · ${t.done} done · ${t.error} error · ${t.tokens} tok`; el.className = 'pill ' + (r.status === 'RUNNING' ? 'run' : r.status === 'ATTENTION' ? 'bad' : ''); } else { el.textContent = 'not running'; el.className = 'pill'; }
    (S.live.limit_trips || []).forEach(t => toast('Limit hit: ' + t, 'err'));
    const live_ = !!(S.live && S.live.run && S.live.run.status !== 'STOPPED'); $('#stop').hidden = !live_; $('#play').hidden = running();
    $('#apply').hidden = !(running() && S.dirty);
    const pend = S.board ? S.board.agents.filter(x => { const l = S.live.agents && S.live.agents[x.id]; return l && l.column === 'HUMAN_APPROVAL' && S.workers[x.model] && S.workers[x.model].paid; }) : [];
    const ab = $('#approve'); ab.hidden = !pend.length; ab.textContent = `✓ Approve ${pend.length} paid run${pend.length > 1 ? 's' : ''}`; ab.title = 'Runs on: ' + pend.map(x => x.name + ' → ' + (S.workers[x.model].label || x.model)).join(', ') + '. Nothing is billed until you click.';
    render(); if (S.tab === 'Live' && S.sel.size === 1) renderPanel(true);
    if (S.drawingRun) {
      $('#runInfo').textContent = 'Drawing: ' + S.drawingRun.state;
      for (const [id, step] of Object.entries(S.drawingRun.steps || {})) {
        const label = document.querySelector(`[data-id="${CSS.escape(id)}"] text.sub:last-of-type`);
        if (label) label.textContent = step.state === 'queued' && step.waiting_for ? 'Waiting for ' + step.waiting_for : ({ pending: 'Waiting for upstream', submitted: 'Queued', queued: 'Queued for a worker', claimed: 'Starting', running: 'Working', validating: 'Checking result', completed: 'Finished', needs_approval: 'Needs owner attention', held: 'Needs owner attention', blocked: 'Blocked by upstream', failed: 'Failed — inspect run', timeout: 'Timed out — inspect run' })[step.state] || step.state;
      }
    }
  } catch (e) { $('#runInfo').textContent = 'offline: ' + e.message; $('#runInfo').className = 'pill bad'; }
}
$('#approve').onclick = guard(async () => { const r = await act('approve_run'); toast(`Approved ${r.approved} run${r.approved > 1 ? 's' : ''}`); poll(); });
setInterval(poll, 1500);
async function openBoard(id, keepView) {
  S.bid = id; S.board = await api('/api/board/' + id); S.sel.clear(); S.edge = null; S.dept = null; S.live = null; S.dirty = false; S.panelKey = '';
  if (!keepView) S.view = { x: 40, y: 20, k: 1 };
  $('#boardSel').value = id; render(); renderPanel(true); await poll();
}
async function boot(keep) {
  const b = await api('/api/bootstrap'); S.csrf = b.csrf; window.CloudRoomCustomer?.setCsrf(b.csrf); S.settings = b.settings; S.services = b.services; S.workers = b.workers; S.templates = b.templates; S.teams = b.teams || []; S.boards = b.boards;
  try { S.gatewayAgents = Object.fromEntries(((await api('/api/selfhost/agents')).agents || []).map(a => [a.id, a])); } catch (e) { S.gatewayAgents = {}; }
  const sel = $('#boardSel'); sel.replaceChildren(...b.boards.map(x => h('option', { value: x.board_id, text: x.name })));
  if (keep) { if (S.bid) sel.value = S.bid; return; }
  if (!b.boards.length) { const r = await act('create_board', { name: 'My first room' }); return boot(); }
  await openBoard(b.boards[0].board_id);
}
function applyTheme() {
  document.body.dataset.theme = S.theme; localStorage.setItem('cr-theme', S.theme);
  $('#themeBtn').textContent = S.theme === 'chalk' ? '☀ Whiteboard' : '🌙 Chalkboard';
  drawPens();
}
function drawPens() {
  const box = $('#pens'); box.replaceChildren(h('span', { class: 'plabel', text: S.theme === 'chalk' ? 'chalk' : 'markers' }));
  for (const k of PENS) box.append(h('button', { class: `pen pen-${k}` + (S.pen === k ? ' on' : ''), title: `${k} ${S.theme === 'chalk' ? 'chalk' : 'marker'}`, onclick: () => {
    S.pen = k; localStorage.setItem('cr-pen', k);
    const e = S.edge && S.board.edges.find(x => x.id === S.edge); if (e) { e.color = k === 'ink' ? '' : k; markDirty(); render(); renderPanel(true); }
    drawPens(); } }));
}
$('#themeBtn').onclick = () => { S.theme = S.theme === 'chalk' ? 'white' : 'chalk'; applyTheme(); };
applyTheme();
boot().catch(e => toast(e.message, 'err'));
window.addEventListener('beforeunload', () => { if (S.dirty && !running()) navigator.sendBeacon && 0; });

// ------------------------------------------------------------ Terminal nodes: a real OS terminal (tmux-backed) that agents can drive over a connection
S.terms = {};
async function openTerminal(a) {
  try {
    const r = await act('terminal_open', { agent_id: a.id, title: a.name });
    S.terms[a.id] = r.opened ? 'open' : 'ready'; render();
    toast(r.opened ? 'Terminal opened' : (r.note || 'Terminal session ready') + ' — ' + r.attach);
  } catch (e) { toast('Terminal: ' + e.message); }
}
setInterval(async () => {
  if (!S.board) return; const ts = S.board.agents.filter(a => (a.look || {}).shape === 'terminal'); let changed = false;
  for (const a of ts) { try { const r = await act('terminal_status', { agent_id: a.id }); const v = r.state === 'missing' ? '' : r.state; if ((S.terms[a.id] || '') !== v) { S.terms[a.id] = v; changed = true; } } catch (e) {} }
  if (changed) render();
}, 4000);


// ------------------------------------------------------------ In-board terminal dock: click a Terminal node -> a real interactive terminal (xterm.js on a PTY WebSocket)
// The PTY runs a tmux client on the node's session, so vim/less/top, colours, resize, Ctrl-C/D, Tab and arrows all work, and agents driving the same session stay visible.
// Auth: a single-use ticket from the owner-only terminal_ticket action, sent as the first WebSocket message (never in the URL). No auto-retry loop: reconnect is a button.
const DOCK = { a: null, term: null, fit: null, ws: null, ro: null, rt: null };
let _xtermP = null;
function loadXterm() {
  if (window.Terminal && window.FitAddon) return Promise.resolve();
  return _xtermP || (_xtermP = new Promise((ok, bad) => {
    document.head.append(h('link', { rel: 'stylesheet', href: '/static/vendor/xterm/xterm.css' }));
    const load = src => new Promise((res, rej) => { const s = h('script', { src }); s.onload = res; s.onerror = () => rej(new Error('could not load ' + src)); document.head.append(s); });
    load('/static/vendor/xterm/xterm.js').then(() => load('/static/vendor/xterm/addon-fit.js')).then(ok, e => { _xtermP = null; bad(e); });
  }));
}
function dockState(t) { const e = $('#termdock .tstate'); if (e) e.textContent = t; }
function closeDock() {
  const d = DOCK; if (d.ro) d.ro.disconnect(); clearTimeout(d.rt);
  if (d.ws) { d.ws.onclose = null; try { d.ws.close(1000); } catch (e) {} }
  if (d.term) d.term.dispose();
  Object.assign(d, { a: null, term: null, fit: null, ws: null, ro: null, rt: null }); const el = $('#termdock'); if (el) el.remove();
}
const _enc = new TextEncoder();
function dockSendResize() { const d = DOCK; if (d.ws && d.ws.readyState === 1 && d.term) d.ws.send(JSON.stringify({ type: 'resize', cols: d.term.cols, rows: d.term.rows })); }
async function dockConnect() {
  const d = DOCK, a = d.a; if (!a) return; if (d.ws) { d.ws.onclose = null; try { d.ws.close(1000); } catch (e) {} d.ws = null; }
  $('#termdock .reconnect').hidden = true; dockState('… connecting');
  let tk; try { tk = await act('terminal_ticket', { agent_id: a.id }); } catch (e) { dockState('○ ' + e.message); $('#termdock .reconnect').hidden = false; return; }
  if (DOCK.a !== a) return;
  const ws = new WebSocket(`ws://${location.host}/ws/terminal`); ws.binaryType = 'arraybuffer'; d.ws = ws;
  ws.onopen = () => { d.fit.fit(); ws.send(JSON.stringify({ type: 'auth', ticket: tk.ticket, cols: d.term.cols, rows: d.term.rows })); };
  ws.onmessage = ev => {
    if (typeof ev.data === 'string') { try { if (JSON.parse(ev.data).type === 'ready') { dockState('● live'); d.term.focus(); dockSendResize(); } } catch (e) {} return; }
    d.term.write(new Uint8Array(ev.data));
  };
  ws.onclose = ev => { if (d.ws !== ws) return; const why = { 4401: 'unauthorized', 4404: 'session not open', 4408: 'idle timeout', 4429: 'too many sessions', 1009: 'message too big' }[ev.code]; dockState('○ disconnected' + (why ? ' — ' + why : '')); $('#termdock .reconnect').hidden = false; };
}
async function openDock(a) {
  closeDock();
  if ((a.tools || []).length) { toast(`'${a.name}' is a terminal AGENT (an AI agent with shell tools), not a live shell. Double-click to configure it. A live shell is created by drawing a square in Dev-Ops mode.`); return; }
  if (S.settings.mode !== 'devops') { toast('Terminals need Dev-Ops mode (Settings > Mode). Switch it on to use this terminal.', 'err'); return; }
  DOCK.a = a;
  const body = h('div', { class: 'tbody' });
  const dock = h('div', { id: 'termdock' },
    h('div', { class: 'thead' }, h('b', { text: '>_ ' + a.name }), h('span', { class: 'tstate', text: '… starting' }), h('span', { class: 'sp' }),
      h('button', { type: 'button', class: 'reconnect', hidden: true, text: 'Reconnect', onclick: () => dockConnect() }),
      h('button', { type: 'button', text: 'Pop out', title: 'Open in a separate terminal window', onclick: () => openTerminal(a) }),
      h('button', { type: 'button', text: '✕', title: 'Close (the shell keeps running)', onclick: closeDock })), body);
  document.body.append(dock);
  try { await loadXterm(); await act('terminal_start', { agent_id: a.id, title: a.name }); }
  catch (e) { dockState('○ ' + e.message); toast('Terminal: ' + e.message, 'err'); return; }
  if (DOCK.a !== a) return;
  const term = new Terminal({ cursorBlink: true, scrollback: 5000, fontFamily: "ui-monospace, 'DejaVu Sans Mono', monospace", fontSize: 13, allowProposedApi: false, theme: { background: '#0d1117', foreground: '#d7dde5' } });
  const fit = new FitAddon.FitAddon(); term.loadAddon(fit); term.open(body); fit.fit(); Object.assign(DOCK, { term, fit });
  const sendBytes = bytes => { const w = DOCK.ws; if (!w || w.readyState !== 1) return; for (let i = 0; i < bytes.length; i += 16384) w.send(bytes.subarray(i, i + 16384)); };    // a big paste arrives as ONE onData call: split it, the server caps a frame at 64 KiB
  term.onData(data => sendBytes(_enc.encode(data)));                                                   // keystrokes: raw bytes (Ctrl-C = 0x03, arrows/Esc = escape sequences)
  term.onBinary(data => sendBytes(Uint8Array.from(data, c => c.charCodeAt(0))));
  term.attachCustomKeyEventHandler(ev => { if (ev.type === 'keydown' && ev.ctrlKey && ev.shiftKey && ev.code === 'KeyC' && term.hasSelection()) { navigator.clipboard && navigator.clipboard.writeText(term.getSelection()); return false; } return true; });
  term.onResize(() => dockSendResize());
  DOCK.ro = new ResizeObserver(() => { clearTimeout(DOCK.rt); DOCK.rt = setTimeout(() => { try { DOCK.fit.fit(); } catch (e) {} }, 80); }); DOCK.ro.observe(body);
  body.addEventListener('mousedown', () => setTimeout(() => term.focus(), 0));
  S.terms[a.id] = S.terms[a.id] || 'detached'; await dockConnect();
}
window.addEventListener('mouseup', ev => {      // a press-and-release on a terminal node that barely moved is a click -> open the in-board terminal (a drag just moves the node)
  const t = S.dockTap; S.dockTap = null; if (!t || Math.hypot(ev.clientX - t.x, ev.clientY - t.y) > 4) return;
  const a = S.board && S.board.agents.find(q => q.id === t.id); if (a) openDock(a);
});
