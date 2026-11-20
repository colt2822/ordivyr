'use strict';
// Pure geometry for the whiteboard (no DOM): stroke clean-up, circle/square recognition, smooth hand-drawn connector paths, auto-organise.
// Loaded in the page (globals) and in Node (tests/test_draw.js) via module.exports.
const Draw = (() => {
  const dist = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);
  const pathLen = pts => pts.reduce((s, p, i) => i ? s + dist(pts[i - 1], p) : 0, 0);
  const bbox = pts => { const xs = pts.map(p => p.x), ys = pts.map(p => p.y); const x0 = Math.min(...xs), y0 = Math.min(...ys), x1 = Math.max(...xs), y1 = Math.max(...ys); return { x: x0, y: y0, w: x1 - x0, h: y1 - y0, cx: (x0 + x1) / 2, cy: (y0 + y1) / 2 }; };
  const area = pts => Math.abs(pts.reduce((s, p, i) => { const q = pts[(i + 1) % pts.length]; return s + (p.x * q.y - q.x * p.y); }, 0)) / 2;

  // Ramer-Douglas-Peucker
  function rdp(pts, eps) {
    if (pts.length < 3) return pts.slice();
    const a = pts[0], b = pts[pts.length - 1]; let dm = 0, im = 0;
    const L = dist(a, b) || 1e-9;
    for (let i = 1; i < pts.length - 1; i++) { const p = pts[i]; const d = Math.abs((b.x - a.x) * (a.y - p.y) - (a.x - p.x) * (b.y - a.y)) / L; if (d > dm) { dm = d; im = i; } }
    if (dm <= eps) return [a, b];
    return rdp(pts.slice(0, im + 1), eps).slice(0, -1).concat(rdp(pts.slice(im), eps));
  }
  // Reduce a mouse trail to at most `max` waypoints that keep its shape.
  function simplify(pts, max = 24) {
    if (pts.length <= 2) return pts.slice();
    let eps = 1.5, out = rdp(pts, eps);
    while (out.length > max && eps < 400) { eps *= 1.4; out = rdp(pts, eps); }
    return out;
  }

  // 'circle' (circles and ovals) | 'square' (hard-cornered rectangles only) | null.  Closed loops only (end near start); size must be at least 40 px each way.
  // Uniform-spacing resample (linear): a fast stroke arrives as a handful of far-apart mouse samples, which cut the corners off a square and made it read as a circle.
  function resample(pts, n = 96) {
    const P = pathLen(pts); if (!(P > 0)) return pts.slice(); const step = P / (n - 1), out = [pts[0]]; let acc = 0;
    for (let i = 1; i < pts.length; i++) {
      let a = pts[i - 1], b = pts[i], d = dist(a, b);
      while (d > 0 && acc + d >= step) { const t = (step - acc) / d, q = { x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t }; out.push(q); a = q; d = dist(a, b); acc = 0; }
      acc += d;
    }
    if (out.length < n) out.push(pts[pts.length - 1]); return out;
  }

  function recognize(pts) {
    if (pts.length < 6) return null;
    pts = resample(pts);
    pts = pts.map((p, i) => { if (i < 2 || i > pts.length - 3) return p; let x = 0, y = 0; for (let k = -2; k <= 2; k++) { x += pts[i + k].x; y += pts[i + k].y; } return { x: x / 5, y: y / 5 }; });   // damp hand jitter (a wobbly circle must not look like a polygon)
    const P = pathLen(pts), bb = bbox(pts), gap = dist(pts[0], pts[pts.length - 1]);
    if (bb.w < 40 || bb.h < 40 || gap > 0.22 * P) return null;
    const asp = Math.max(bb.w, bb.h) / Math.min(bb.w, bb.h); if (asp > 2.6) return null;
    const closed = pts.concat([pts[0]]), circ = 4 * Math.PI * area(pts) / (P + gap) ** 2;
    const diag = Math.hypot(bb.w, bb.h); let far = 0; closed.forEach((p, i) => { if (dist(p, closed[0]) > dist(closed[far], closed[0])) far = i; });   // a closed loop has no baseline: split it at the point farthest from the start
    const corners = rdp(closed.slice(0, far + 1), 0.09 * diag).length + rdp(closed.slice(far), 0.09 * diag).length - 3;
    // A terminal needs hard corners: a rectangle fills ~90-100% of its bounding box, an oval/circle only pi/4 (~79%). The corner count alone cannot tell
    // a wide oval (RDP leaves it 3-6 vertices) from a rectangle, so ovals of any allowed aspect ratio read as agents, never terminals.
    let box = Infinity;                                  // smallest ROTATED bounding box, so a tilted square still counts as a rectangle
    for (let t = 0; t < 90; t += 3) { const c = Math.cos(t * Math.PI / 180), n = Math.sin(t * Math.PI / 180); let a0 = Infinity, a1 = -Infinity, b0 = Infinity, b1 = -Infinity; for (const p of pts) { const u = p.x * c + p.y * n, v = -p.x * n + p.y * c; a0 = Math.min(a0, u); a1 = Math.max(a1, u); b0 = Math.min(b0, v); b1 = Math.max(b1, v); } box = Math.min(box, (a1 - a0) * (b1 - b0)); }
    const fill = area(pts) / box;
    if (corners >= 3 && corners <= 6 && circ >= 0.5 && fill >= 0.86) return 'square';
    if (circ >= 0.86 || (corners >= 7 && circ >= 0.7) || (fill < 0.86 && circ >= 0.5)) return 'circle';
    return null;
  }

  // Catmull-Rom -> cubic Bezier through [start, ...waypoints, end]: the line the user drew, smoothed (not straightened).
  function smoothPath(pts) {
    if (pts.length < 2) return '';
    if (pts.length === 2) return `M${pts[0].x},${pts[0].y} L${pts[1].x},${pts[1].y}`;
    let d = `M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
    for (let i = 0; i < pts.length - 1; i++) {
      const p0 = pts[i - 1] || pts[i], p1 = pts[i], p2 = pts[i + 1], p3 = pts[i + 2] || p2;
      const c1 = { x: p1.x + (p2.x - p0.x) / 6, y: p1.y + (p2.y - p0.y) / 6 }, c2 = { x: p2.x - (p3.x - p1.x) / 6, y: p2.y - (p3.y - p1.y) / 6 };
      d += ` C${c1.x.toFixed(1)},${c1.y.toFixed(1)} ${c2.x.toFixed(1)},${c2.y.toFixed(1)} ${p2.x.toFixed(1)},${p2.y.toFixed(1)}`;
    }
    return d;
  }

  // Layered auto-organise: parents above children, siblings ordered to cut crossings, department members kept side by side.
  function autoLayout(board, W, H) {
    const ags = board.agents || [], ids = new Set(ags.map(a => a.id)), E = (board.edges || []).filter(e => ids.has(e.from) && ids.has(e.to) && e.from !== e.to);
    const out = {}, kids = {}, par = {}; for (const a of ags) { kids[a.id] = []; par[a.id] = []; }
    for (const e of E) { kids[e.from].push(e.to); par[e.to].push(e.from); }
    const depth = {}, state = {};
    const visit = id => { if (id in depth) return depth[id]; if (state[id]) return 0; state[id] = 1; let d = 0; for (const p of par[id]) if (!state[p]) d = Math.max(d, visit(p) + 1); state[id] = 0; return depth[id] = d; };
    for (const a of ags) visit(a.id);
    const linked = a => kids[a.id].length || par[a.id].length, loose = ags.filter(a => !linked(a)), main = ags.filter(linked);
    const nLayers = main.length ? Math.max(...main.map(a => depth[a.id])) + 1 : 0, layers = Array.from({ length: nLayers }, () => []);
    for (const a of main) layers[depth[a.id]].push(a.id);
    const drank = {}; (board.departments || []).forEach((d, i) => { drank[d.id] = i; });
    const byId = Object.fromEntries(ags.map(a => [a.id, a])), rank = id => { const d = byId[id].dept; return d in drank ? drank[d] : -1; };
    const xpos = {}; layers.forEach(l => l.forEach((id, i) => { xpos[id] = i; }));
    const bary = (id, nb) => { const xs = nb.map(n => xpos[n]).filter(v => v != null); return xs.length ? xs.reduce((s, v) => s + v, 0) / xs.length : xpos[id]; };
    const sweep = (order, nbf) => { for (const l of order) { l.sort((a, b) => (rank(a) - rank(b)) || (bary(a, nbf(a)) - bary(b, nbf(b))) || (xpos[a] - xpos[b])); l.forEach((id, i) => { xpos[id] = i; }); } };
    for (let k = 0; k < 4; k++) { sweep(layers.slice(1), id => par[id]); sweep(layers.slice().reverse().slice(1), id => kids[id]); }
    const GX = 56, GY = 110, DG = 40, rows = [];
    layers.forEach(l => rows.push(l));
    if (loose.length) { const per = Math.max(3, Math.ceil(Math.sqrt(loose.length * 2))); for (let i = 0; i < loose.length; i += per) rows.push(loose.slice(i, i + per).map(a => a.id)); }
    const widths = rows.map(r => r.reduce((s, id, i) => s + W + (i ? GX + (i && rank(r[i - 1]) !== rank(id) ? DG : 0) : 0), 0)), maxW = Math.max(0, ...widths);
    rows.forEach((r, ri) => { let x = 80 + (maxW - widths[ri]) / 2; r.forEach((id, i) => { if (i) x += GX + (rank(r[i - 1]) !== rank(id) ? DG : 0); out[id] = { x: Math.round(x / 8) * 8, y: 100 + ri * (H + GY) }; x += W; }); });
    const depts = {};
    for (const d of board.departments || []) {
      const m = ags.filter(a => a.dept === d.id && out[a.id]); if (!m.length || d.collapsed) continue;
      const x0 = Math.min(...m.map(a => out[a.id].x)) - 24, y0 = Math.min(...m.map(a => out[a.id].y)) - 48, x1 = Math.max(...m.map(a => out[a.id].x + W)) + 24, y1 = Math.max(...m.map(a => out[a.id].y + H)) + 24;
      depts[d.id] = { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
    }
    return { pos: out, depts };
  }
  return { dist, pathLen, bbox, rdp, simplify, resample, recognize, smoothPath, autoLayout };
})();
if (typeof module !== 'undefined') module.exports = Draw;
