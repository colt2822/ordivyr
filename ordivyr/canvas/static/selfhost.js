'use strict';
// Self-hosting control center (customer frontend). Pure logic first (testable in Node via tests/test_selfhost_js.js),
// then a thin DOM layer that only runs in the browser. Contract: docs/selfhost/CODEX_FRONTEND_CONTRACTS.md.
// Rules: never render a key/credential; a failed read is "unavailable", never zero; the server is authoritative
// for caps, plans, GPU policy and entitlements; a 404 on capabilities means the backend build lacks the harness.
const SH = (() => {
  const SECRET_RE = /key|secret|token|password|credential|authorization|bearer/i;

  function capabilityState(status, body) {
    if (status === 404) return { state: 'absent',
      title: 'Self-hosting control center is not in this server build',
      action: 'Update to a build that includes the universal harness backend, then start the server with ORDIVYR_SELFHOST=1.' };
    if (status === 0 || status == null) return { state: 'error', title: 'Cannot reach the control center',
      action: 'Check that the local server is running, then retry.' };
    if (status !== 200 || !body || typeof body !== 'object') return { state: 'error', title: 'Control center check failed',
      action: 'Retry. If it persists, check the server log.' };
    if (!body.enabled) return { state: 'disabled', title: 'Self-hosting is off on this server',
      action: 'Start the server with ORDIVYR_SELFHOST=1 (or set selfhost: true in settings).' };
    return { state: 'ready', title: 'Self-hosting control center', caps: body };
  }

  function readError(body) {
    if (!body || typeof body !== 'object' || body.error == null) return { code: '', message: 'Request failed' };
    if (typeof body.error === 'string') return { code: '', message: body.error || 'Request failed' };
    return { code: String(body.error.code || ''), message: String(body.error.message || 'Request failed') };
  }

  function offerableGpus(hw) {
    const ledger = hw && Array.isArray(hw.vram_ledger) ? hw.vram_ledger : [];
    return ledger.filter(g => g && g.allowed === true);
  }

  const canRemoveModel = m => !!m && m.managed !== false && m.read_only !== true;
  const canStartEngine = e => !!e && e.launch === 'managed';

  function validateCaps(caps) {
    const errs = [];
    for (const k of ['daily_usd', 'total_usd']) {
      const v = caps ? caps[k] : undefined;
      if (typeof v !== 'number' || !Number.isFinite(v) || !(v > 0)) errs.push(`${k} must be a finite number greater than 0`);
    }
    if (caps && caps.per_request_usd !== undefined && !(typeof caps.per_request_usd === 'number' && Number.isFinite(caps.per_request_usd) && caps.per_request_usd > 0))
      errs.push('per_request_usd must be greater than 0 when set');
    return errs;
  }

  const needsAuthorisation = ep => !!ep && ep.paid === true && ep.authorized !== true;

  const ENDPOINT_FIELDS = ['id', 'provider', 'base', 'protocol', 'paid', 'authorized', 'caps', 'capabilities', 'models',
    'has_key', 'spent_today_usd', 'spent_total_usd'];
  function endpointView(ep) {
    const out = {};
    for (const k of ENDPOINT_FIELDS) if (ep && ep[k] !== undefined && (k === 'has_key' || !SECRET_RE.test(k))) out[k] = ep[k];
    return out;
  }

  const TERMINAL_RUN = ['done', 'failed', 'error'];
  const isTerminalRun = s => TERMINAL_RUN.includes(s);
  const stepNeedsOwner = st => !!st && st.state === 'held';

  function usageView(u) {
    if (!u || !Array.isArray(u.rows)) return { available: false, text: 'Usage unavailable' };
    return { available: true, text: u.rows.length ? `${u.rows.length} usage rows` : 'No usage recorded yet' };
  }

  function actionBody(name, fields, options = {}) {
    const body = { action: 'selfhost_' + name };
    for (const [k, v] of Object.entries(fields || {})) {
      if (SECRET_RE.test(k) && !(options.allowCredential === true && k === 'key' && /^endpoint_add_(cloud|local)$/.test(name))) throw new Error(`refusing to send secret field "${k}" from the browser action helper`);
      if (v !== undefined) body[k] = v;
    }
    return body;
  }

  const modelSearchResults = payload => payload && Array.isArray(payload.results) ? payload.results : [];
  const filterSearchModels = (models, capability) => {
    const list = Array.isArray(models) ? models : [];
    if (!['text', 'vision'].includes(capability)) return list;
    return list.filter(m => {
      const pipeline = String(m && m.pipeline || '').toLowerCase();
      const tags = Array.isArray(m && m.tags) ? m.tags.map(String).join(' ').toLowerCase() : '';
      const vision = Boolean(m && m.vision === true) || /image-text|vision|multimodal/.test(pipeline + ' ' + tags);
      const knownText = /^(text-generation|text2text-generation|conversational|fill-mask|question-answering|summarization|translation|zero-shot-classification|feature-extraction|sentence-similarity|token-classification)$/.test(pipeline);
      return capability === 'vision' ? vision : knownText && !vision;
    });
  };
  const recommendationByName = (payload, name) => payload && Array.isArray(payload.variants)
    ? payload.variants.find(v => v && v.name === name) || null : null;
  function buildBoardPayload(id, budget, steps) {
    const normalized = Array.isArray(steps) ? steps.map(s => ({
      id: String(s.id), agent: String(s.agent), prompt: String(s.prompt || ''),
      needs: Array.isArray(s.needs) ? s.needs.map(String) : [],
      max_attempts: Math.max(1, Number(s.max_attempts) || 1)
    })) : [];
    const ids = new Set(normalized.map(s => s.id));
    if (!normalized.length) throw new Error('Add at least one task step.');
    if (ids.size !== normalized.length) throw new Error('Task step IDs must be unique.');
    for (const s of normalized) {
      if (!s.agent) throw new Error(`Step ${s.id} needs an agent.`);
      for (const dep of s.needs) if (!ids.has(dep)) throw new Error(`Step ${s.id} depends on unknown step ${dep}.`);
      const refs = [...s.prompt.matchAll(/\{\{\s*([a-zA-Z0-9_-]+)\.text\s*\}\}/g)].map(m => m[1]);
      for (const ref of refs) if (!s.needs.includes(ref)) throw new Error(`Step ${s.id} references ${ref}.text without declaring that dependency.`);
    }
    const visiting = new Set(), visited = new Set();
    const visit = id => {
      if (visiting.has(id)) throw new Error('Task dependencies cannot contain a cycle.');
      if (visited.has(id)) return;
      visiting.add(id);
      for (const dep of normalized.find(s => s.id === id).needs) visit(dep);
      visiting.delete(id); visited.add(id);
    };
    for (const s of normalized) visit(s.id);
    const amount = Number(budget);
    if (!Number.isFinite(amount) || amount <= 0) throw new Error('Set a positive board spend cap.');
    return { board: { id: String(id), budget_usd: amount, steps: normalized } };
  }

  function formatUsd(n) {
    if (typeof n !== 'number' || !isFinite(n)) return '—';
    return n > 0 && n < 0.01 ? '$' + n.toPrecision(2).replace(/0+$/, '').replace(/\.$/, '') : '$' + n.toFixed(2);
  }
  function formatBytes(n) {
    if (typeof n !== 'number' || !isFinite(n)) return '—';
    const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; let v = n;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (i === 0 ? String(v) : v.toFixed(1)) + ' ' + u[i];
  }

  return { capabilityState, readError, offerableGpus, canRemoveModel, canStartEngine, validateCaps, needsAuthorisation,
    endpointView, isTerminalRun, stepNeedsOwner, usageView, actionBody, modelSearchResults, filterSearchModels, recommendationByName,
    buildBoardPayload, formatUsd, formatBytes };
})();

if (typeof module !== 'undefined' && module.exports) module.exports = SH;


// Browser control center. Every displayed value and mutation comes from the documented API.
if (typeof document !== 'undefined') {
  (() => {
    const $ = (sel, root = document) => root.querySelector(sel);
    const node = (tag, attrs = {}, ...children) => {
      const el = document.createElement(tag);
      for (const [k, v] of Object.entries(attrs)) {
        if (k === 'text') el.textContent = v;
        else if (k === 'class') el.className = v;
        else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
        else if (v !== undefined && v !== null) el.setAttribute(k, v);
      }
      for (const c of children.flat()) if (c != null) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
      return el;
    };
    const esc = v => String(v == null ? '' : v);
    let csrf = '', activeJobs = new Map(), poller = null;
    const panel = node('section', { id: 'selfhost-panel', class: 'sh-panel', hidden: '' });
    const nav = node('button', { id: 'selfhost-open', type: 'button', text: 'Model & Agent Hub', 'aria-expanded': 'false' });
    const host = $('header#top');
    const main = $('main');
    if (!host || !main) return;
    host.append(nav); main.append(panel);

    async function request(url, body) {
      const r = await fetch(url, body ? { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf }, body: JSON.stringify(body) } : {});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(SH.readError(j).message || `Request failed (${r.status})`);
      return j;
    }
    const get = p => request('/api/selfhost/' + p);
    const act = (name, fields = {}, options = {}) => request('/api/action', SH.actionBody(name, fields, options));
    const core = (action, fields = {}) => request('/api/action', { action, ...fields });   // non-harness server actions (terminals, settings): never prefixed
    const field = (label, input) => node('label', { class: 'sh-field' }, node('span', { text: label }), input);
    const input = (placeholder, type = 'text', value = '') => node('input', { type, placeholder, value });
    const button = (label, fn, cls = '') => node('button', { type: 'button', class: cls, text: label, onclick: async ev => { ev.preventDefault(); try { await fn(); } catch (e) { notify(e.message, true); } } });
    function notify(message, bad = false) { const n = $('#sh-notice', panel); if (n) { n.textContent = message; n.className = bad ? 'sh-notice bad' : 'sh-notice'; } }
    function heading(title, detail = '') { return node('div', { class: 'sh-heading' }, node('div', {}, node('h2', { text: title }), detail ? node('p', { text: detail }) : null)); }
    function card(title, ...content) { return node('article', { class: 'sh-card' }, node('h3', { text: title }), ...content); }
    function row(...children) { return node('div', { class: 'sh-row' }, ...children); }
    function value(label, val) { return node('div', { class: 'sh-stat' }, node('small', { text: label }), node('b', { text: esc(val) })); }
    async function load() {
      panel.replaceChildren(heading('ORDIVYR · Universal Harness', 'Local inference and hybrid agent operations.'), node('div', { id: 'sh-notice', class: 'sh-notice', role: 'status' }), node('div', { class: 'sh-loading', text: 'Checking backend capability…' }));
      const notice = $('#sh-notice', panel);
      try {
        const caps = await get('capabilities');
        const state = SH.capabilityState(200, caps);
        if (state.state !== 'ready') {
          panel.lastChild.remove(); const c = card(state.title, node('p', { text: state.action })); panel.append(c);
          if (state.state === 'disabled') c.append(button('Turn on Universal Harness', async () => { csrf = (await request('/api/bootstrap')).csrf; await core('settings_update', { values: { selfhost: true } }); await load(); }, 'primary'));   // existing installs predate the default-on change and keep their choice until the owner opts in
          return;
        }
        csrf = (await request('/api/bootstrap')).csrf;
        panel.replaceChildren(heading('ORDIVYR · Universal Harness', 'Local inference and hybrid agent operations.'), node('div', { id: 'sh-notice', class: 'sh-notice', role: 'status' }), tabs());
        await showSection('overview');
      } catch (e) {
        const absent = /404|not found/i.test(e.message);
        panel.lastChild.remove(); panel.append(card(absent ? 'Harness backend unavailable in this build' : 'Could not load the harness', node('p', { text: absent ? SH.capabilityState(404).action : e.message })));
      }
    }
    function tabs() {
      const t = node('nav', { class: 'sh-tabs', 'aria-label': 'Harness sections' });
      for (const [id, label] of [['overview','Overview'],['models','Model hub'],['providers','Providers'],['agents','Agents & boards']])
        t.append(button(label, () => showSection(id), 'sh-tab'));
      return t;
    }
    async function showSection(id) {
      const existing = $('.sh-content', panel); if (existing) existing.remove();
      const content = node('div', { class: 'sh-content', 'aria-live': 'polite' }); panel.append(content);
      try {
        if (id === 'overview') await overview(content);
        if (id === 'models') await models(content);
        if (id === 'providers') await providers(content);
        if (id === 'agents') await agents(content);
      } catch (e) { content.replaceChildren(card('Data unavailable', node('p', { text: e.message }), button('Retry', () => showSection(id)))); }
    }
    async function overview(root) {
      root.append(heading('System status', 'Hardware policy and service health are supplied by the local backend.'));
      // First-run checklist: every tick is read from the backend (never a local flag), so it can't claim progress that did not happen.
      const gs = card('Get started'); root.append(gs);
      Promise.allSettled([get('models/installed'), get('instances'), get('endpoints'), get('agents'), get('runs')]).then(([m, i, e, a, r]) => {
        const n = (x, k) => x.status === 'fulfilled' && Array.isArray(x.value[k]) ? x.value[k].length : null;
        const steps = [
          ['Download a model', n(m, 'models') > 0, 'models', 'Search Hugging Face, check it fits this machine, and download it.'],
          ['Start local inference', i.status === 'fulfilled' && (i.value.instances || []).some(x => x.state === 'running'), 'models', 'Load the model on CPU or an allowed GPU.'],
          ['Connect a provider (optional)', n(e, 'endpoints') > 1, 'providers', 'Add a cloud or local endpoint. Paid providers stay off until you set spend caps.'],
          ['Create an agent', n(a, 'agents') > 0, 'agents', 'Pick an endpoint and model for it.'],
          ['Run a task or board', n(r, 'runs') > 0, 'agents', 'Run a single agent or a multi-step hybrid board.']];
        const nextIdx = steps.findIndex(x => !x[1]);
        gs.append(node('p', { text: nextIdx < 0 ? 'Everything is set up. Your workspace is ready.' : 'Next: ' + steps[nextIdx][0] }));
        for (const [label, done, tab, hint] of steps) gs.append(row(node('b', { text: (done ? '✓ ' : '○ ') + label }), node('small', { text: hint }), done ? null : button('Go', () => showSection(tab))));
      });
      const results = await Promise.allSettled([get('hardware'), get('instances'), get('health')]);
      for (const [i, title] of ['Hardware & GPU policy','Inference engines','Service health & recovery'].entries()) {
        const r = results[i]; if (r.status !== 'fulfilled') { root.append(card(title, node('p',{text:'Unavailable: '+r.reason.message}))); continue; }
        const d = r.value, c = card(title); if(i===0)SH.hardwareCache=d;
        if (i === 0) {
          c.append(row(value('CPU threads', d.cpu_threads ?? '—'), value('RAM', d.ram_mb ? SH.formatBytes(d.ram_mb*1048576) : '—'), value('Free disk', d.disk_free_mb ? SH.formatBytes(d.disk_free_mb*1048576) : '—')));
          for (const g of d.gpus || []) c.append(row(value(g.name, `${g.free_mb ?? '?'} MB free`), value('Policy', (d.vram_ledger || []).find(x=>x.index===g.index)?.allowed ? 'Allowed' : 'Reserved / denied')));
        } else if (i === 1) {
          for (const [name,e] of Object.entries(d.engines || {})) c.append(row(value(name, e.installed ? 'Installed' : 'Not installed'), value('Launch mode', e.launch || 'Unknown'), ...(e.launch === 'adapter-only' ? [node('small',{text:'Detected only; starting is unavailable.'})] : [])));
          for (const ins of d.instances || []) c.append(row(value(ins.alias || ins.id, ins.state), value('Engine', ins.engine || '—'), value('GPU', ins.gpu ?? 'CPU'), ...(ins.state !== 'stopped' ? [button('Stop instance', async () => { await act('instance_stop', { instance: ins.id }); await showSection('overview'); })] : [])));
        } else {
          c.append(row(value('Overall', d.ok ? 'Healthy' : 'Needs attention'), value('Tasks', JSON.stringify(d.tasks || {}))));
          for (const err of d.errors || []) c.append(node('p',{class:'sh-error',text:esc(err.message || err)}));
          for (const rec of d.recovery || []) c.append(node('p',{text:`Recovery: ${esc(rec.message || rec)}`}));
        }
        root.append(c);
      }
    }
    async function models(root) {
      root.append(heading('Model hub','Search Hugging Face GGUF models. Recommendations and actions are hardware-checked by the backend.'));
      const search = input('Search models…'); const sizeFilter=input('Maximum download size in GB (optional)','number'); const capability=node('select',{},...['Any capability','Text','Vision'].map((x,i)=>node('option',{value:['any','text','vision'][i],text:x}))); const formatFilter=node('select',{},node('option',{value:'any',text:'Any format'}),node('option',{value:'gguf',text:'GGUF'})); const quantFilter=input('Quantization contains (optional)'); const results = node('div',{class:'sh-results'});
      const installed = node('div',{class:'sh-results'}); const files = node('div',{class:'sh-results'});
      const searchRun = async () => {
        results.replaceChildren(node('p',{text:'Searching Hugging Face…'}));
        const d=await get('models/search?q='+encodeURIComponent(search.value)+'&limit=30');
        const found=SH.modelSearchResults(d);
        const visible=SH.filterSearchModels(found,capability.value);
        results.replaceChildren(...visible.map(m=>modelCard(m,files)));
        if (!visible.length) results.append(node('p',{text:'No models match these search filters.'}));
      };
      root.append(card('Find a model', row(search,sizeFilter,capability,formatFilter,quantFilter,button('Search',searchRun,'primary'),button('Filter results',()=>searchRun())),results),card('Model files & hardware recommendations',files),card('Installed models',installed));
      // Loading a model registers it as a gateway endpoint (one per model), otherwise agents would have nothing to attach to.
      const endpointFor = m => 'local-' + String(m.variant || m.file || m.id || 'model').toLowerCase().replace(/\.gguf$/, '').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 32);
      async function refreshInstalled(){ const d=await get('models/installed'); installed.replaceChildren(...(d.models||[]).map(m=>{
        const c=node('article',{class:'sh-model'},node('b',{text:m.repo||m.id}),node('span',{text:`${m.variant||m.file||''} · ${m.managed===false?'External, read-only':'Managed'} · ${m.present===false?'Missing files':''}`}));
        if(m.managed!==false&&m.present!==false)c.append(button('Load · CPU',async()=>{await act('instance_start',{model_id:m.id,endpoint_id:endpointFor(m),gpu:null});notify('Model load requested on CPU. When it is running, it appears under Providers as '+endpointFor(m)+' and can be chosen when creating an agent.');await refreshInstalled();},'primary'));
        if(m.managed!==false&&m.present!==false)for(const gpu of SH.offerableGpus(SH.hardwareCache||{}))c.append(button(`Load · ${gpu.name}`,async()=>{await act('instance_start',{model_id:m.id,endpoint_id:endpointFor(m),gpu:gpu.index});notify('Model load requested.');await refreshInstalled();},'primary'));
        if(m.managed!==false&&m.present!==false&&m.instance)c.append(button('Stop',async()=>{await act('instance_stop',{instance:m.instance});await refreshInstalled();}));
        if(SH.canRemoveModel(m)) c.append(button('Remove',async()=>{if(!confirm('Remove this managed model and its downloaded files?'))return;await act('model_remove',{model_id:m.id});await refreshInstalled();}));
        return c;
      })); }
      function modelCard(m, dest){ const c=node('article',{class:'sh-model'},node('b',{text:m.id||m.repo}),node('span',{text:`${m.downloads??'—'} downloads · ${m.gated?'Gated (HF token setup unavailable)':'Public'} · ${m.license||'License unspecified'}${m.pipeline?' · '+m.pipeline:''}`})); c.append(button('View variants',async()=>{const d=await get('models/files?repo='+encodeURIComponent(m.id||m.repo));dest.replaceChildren(...(d.variants||[]).map(f=>variantCard(m.id||m.repo,{...f,vision:d.vision,projector:d.projector})).filter(Boolean));})); return c; }
      function variantCard(repo,f){
        if(formatFilter.value!=='any'&&f.format!==formatFilter.value)return null;
        if(quantFilter.value&&!String(f.quant||'').toLowerCase().includes(quantFilter.value.toLowerCase()))return null;
        if(sizeFilter.value&&f.size>Number(sizeFilter.value)*1024*1024*1024)return null;
        const c=node('article',{class:'sh-model'},node('b',{text:f.name||'Model variant'}),node('span',{text:`${f.quant||'Quant unknown'} · ${f.size?SH.formatBytes(f.size):'size unknown'}${f.format?' · '+f.format:''}${f.vision?` · Vision projector: ${f.projector||'not required'}`:''}`}));
        const compatibility=button('Check compatibility',async()=>{
          const d=await get('models/recommend?repo='+encodeURIComponent(repo));
          const r=(d.variants||[]).find(x=>x.name===f.name);
          c.querySelectorAll('.sh-compat,.sh-download,.sh-progress,.sh-cancel').forEach(x=>x.remove());
          c.append(node('p',{class:'sh-compat',text:r?`Fit: ${r.fits?'Yes':'No'} · ${r.where||'No compatible device'} · ${r.need_mb??'?'} MB needed · Disk ${r.disk_ok?'OK':'insufficient'}`:'No recommendation available'}));
          if(r?.fits&&r?.disk_ok){
            const dl=button('Download compatible variant',async()=>{
              const out=await act('download_start',{repo,variant:f.name,with_projector:true}); const id=out.job;
              const progress=node('progress',{class:'sh-progress',max:1,value:0});
              const cancel=button('Cancel download',async()=>{await act('download_cancel',{job:id});notify('Cancellation requested; partial bytes are retained for resume.');},'danger'); cancel.classList.add('sh-cancel');
              c.append(progress,cancel); activeJobs.set(id,{repo,progress,cancel}); notify('Download queued; progress is reported by the backend.'); await pollJobs();
            },'primary'); dl.classList.add('sh-download'); c.append(dl);
          }
        }); c.append(compatibility); return c;
      }
      async function pollJobs(){
        if(poller)return;
        const tick=async()=>{
          for(const id of [...activeJobs.keys()])try{
            const j=await get('downloads/'+encodeURIComponent(id)),entry=activeJobs.get(id);
            if(entry?.progress){entry.progress.max=j.total||1;entry.progress.value=j.done||0;}
            notify(`${j.state}: ${SH.formatBytes(j.done??0)} / ${SH.formatBytes(j.total??0)}${j.bps?` · ${SH.formatBytes(j.bps)}/s`:''}${j.error?` · ${j.error}`:''}`);
            if(['done','failed','gated','cancelled'].includes(j.state)){entry?.progress?.remove();entry?.cancel?.remove();activeJobs.delete(id);}
          }catch(e){notify(e.message,true);}
          if(activeJobs.size)poller=setTimeout(tick,1200);else{poller=null;await refreshInstalled();}
        }; await tick();
      }
      await refreshInstalled();
    }
    async function providers(root) {
      root.append(heading('Provider connections','Secrets are write-only. Paid providers stay unauthorized until you explicitly set finite caps.'));
      const [d,u]=await Promise.all([get('endpoints'),get('usage?by=endpoint')]); const list=node('div',{class:'sh-results'});
      const usageRows=(u.rows||[]).map(x=>node('p',{text:`${x.endpoint||x.model||'Usage'} · ${x.calls??'?'} calls · ${x.tokens_in??'?'} in / ${x.tokens_out??'?'} out · ${x.cost_usd===undefined?'cost unavailable':SH.formatUsd(x.cost_usd)}`}));
      if(!usageRows.length)usageRows.push(node('p',{text:'No usage recorded yet (the backend returned an empty ledger).'}));
      root.append(card('Usage & limits',...usageRows));
      const rates=card('Model rates for budget reservations',node('small',{text:'Use the rates from your provider. Saving rates does not authorize spending. Final provider billing can differ from these configured estimates.'}));
      for(const [model,price] of Object.entries(d.model_prices||{}))rates.append(node('p',{text:`${model} · input $${price[0]}/million · output $${price[1]}/million`}));
      const rateModel=input('Model id'),rateIn=input('Input USD per million tokens','number'),rateOut=input('Output USD per million tokens','number');
      rates.append(row(field('Model',rateModel),field('Input rate',rateIn),field('Output rate',rateOut)),button('Save model rates',async()=>{const incoming=Number(rateIn.value),outgoing=Number(rateOut.value);if(!rateModel.value.trim()||!rateIn.value||!rateOut.value||![incoming,outgoing].every(x=>Number.isFinite(x)&&x>=0))throw Error('Enter a model and finite nonnegative input/output rates.');const previous=d.model_prices?.[rateModel.value.trim()];await act('price_set',{model:rateModel.value.trim(),in_per_mtok:incoming,out_per_mtok:outgoing,cache_read_per_mtok:previous?.[2],cache_write_per_mtok:previous?.[3]});await showSection('providers');},'primary'));root.append(rates);
      for(const raw of d.endpoints||[]){const e=SH.endpointView(raw);const c=node('article',{class:'sh-model'},node('b',{text:`${e.id} · ${e.provider}`}),node('span',{text:`${e.paid?'Paid':'Local'} · ${e.authorized?'Authorized':'Not authorized'} · ${e.has_key?'Credential saved':'No credential'} · ${Object.keys(e.capabilities||{}).filter(k=>e.capabilities[k]).join(', ')||'Capabilities unknown'}`}));
        c.append(row(value('Today',e.spent_today_usd===undefined?'Unavailable':SH.formatUsd(e.spent_today_usd)),value('Total',e.spent_total_usd===undefined?'Unavailable':SH.formatUsd(e.spent_total_usd)),value('Models',(e.models||[]).join(', ')||'Not reported')));
        if(e.paid){const daily=input('Daily USD cap','number',String(e.caps?.daily_usd||'')),total=input('Lifetime USD cap','number',String(e.caps?.total_usd||'')),per=input('Per-request cap (optional)','number',String(e.caps?.per_request_usd||''));c.append(row(daily,total,per,button(e.authorized?'Update authorization':'Authorize paid usage',async()=>{const caps={daily_usd:Number(daily.value),total_usd:Number(total.value)};if(per.value) caps.per_request_usd=Number(per.value);const errors=SH.validateCaps(caps);if(errors.length)throw Error(errors.join('; '));if(!confirm(`Authorize paid inference up to ${SH.formatUsd(caps.daily_usd)} daily and ${SH.formatUsd(caps.total_usd)} total?`))return;await act('endpoint_authorize',{id:e.id,...caps});await showSection('providers');},'primary')));if(e.authorized)c.append(button('Revoke authorization',async()=>{await act('endpoint_revoke',{id:e.id});await showSection('providers');}));}
        list.append(c); }
      const form=card('Connect endpoint');const provider=node('select',{},...['openai','anthropic','google','openrouter','deepseek','custom'].map(x=>node('option',{value:x,text:x})));const id=input('Unique endpoint id'),base=input('Base URL (known provider default is used if blank)'),modelsInput=input('Model ids, comma separated'),secret=input('API key (write-only)','password');
      form.append(row(provider,id),field('Base URL',base),field('Models',modelsInput),field('Credential',secret),button('Save endpoint',async()=>{const common={id:id.value,base:base.value||undefined,models:modelsInput.value.split(',').map(x=>x.trim()).filter(Boolean)};if(secret.value)common.key=secret.value;await act('endpoint_add_cloud',{provider:provider.value,...common},{allowCredential:true});secret.value='';await showSection('providers');},'primary'));
      const local=card('Connect a local OpenAI-compatible endpoint');const lid=input('Unique id'),url=input('http://127.0.0.1:port/v1'),lkey=input('Optional endpoint credential','password');local.append(row(lid,url,lkey),button('Save local endpoint',async()=>{await act('endpoint_add_local',{id:lid.value,base_url:url.value,key:lkey.value||undefined},{allowCredential:true});lkey.value='';await showSection('providers');}));
      root.append(list,form,local);
    }
    async function agents(root) {
      root.append(heading('Agents & hybrid boards','Create gateway agents here, bind them in a drawing’s Identity panel, then choose Run drawing. Connectors pass upstream results to the next agent.'));
      const cap=await get('capabilities');if(!cap.features?.terminals)root.append(card('Terminal launch unavailable',node('p',{text:'This backend build does not advertise terminals.'})));
      if(!cap.features?.boards)root.append(card('Board runner unavailable',node('p',{text:'This backend build does not advertise board execution.'})));
      const [ad, epd]=await Promise.all([get('agents'),get('endpoints')]);const endpoints=epd.endpoints||[];const list=node('div',{class:'sh-results'});
      try{const runs=await get('runs');root.append(card('Execution history',...(runs.runs||[]).map(r=>node('p',{text:`${r.agent||'Agent'} · ${r.status||'unknown'} · ${r.model||''} · ${r.usd===undefined?'cost unavailable':SH.formatUsd(r.usd)} · ${r.error||''}`}))));}catch(e){root.append(card('Execution history unavailable',node('p',{text:e.message})));}
      for(const a of ad.agents||[]){const c=node('article',{class:'sh-model'},node('b',{text:a.name}),node('span',{text:`${a.endpoint} · ${a.model} · Tools: ${(a.tools||[]).join(', ')||'none'} · permissions: ${JSON.stringify(a.permissions||{})}`}));c.append(button('Change model',async()=>{const ep=await askText('Logical endpoint id',a.endpoint);if(!ep)return;const model=await askText('Model id',a.model);if(!model)return;await act('agent_switch',{id:a.id,endpoint:ep,model});await showSection('agents');}));list.append(c);}
      const name=input('Agent name'),model=input('Model id'),system=input('System instructions'),ep=node('select',{},...endpoints.map(e=>node('option',{value:e.id,text:`${e.id}${e.paid?' · PAID':''}`}))),tools=input('Tool names, comma separated'),budget=input('Per-agent budget USD (optional)','number');
      const memory=input('Memory namespace (optional)'),maxSteps=input('Maximum execution steps','number','8');const create=card('Create agent');create.append(field('Name',name),row(field('Endpoint',ep),field('Model',model)),field('System prompt',system),field('Tools',tools),row(field('Memory namespace',memory),field('Maximum steps',maxSteps),field('Budget USD',budget)),button('Create agent',async()=>{await act('agent_create',{name:name.value,endpoint:ep.value,model:model.value,system:system.value,tools:tools.value.split(',').map(x=>x.trim()).filter(Boolean),budget_usd:budget.value?Number(budget.value):undefined,memory_ns:memory.value||undefined,max_steps:Math.max(1,Number(maxSteps.value)||8),permissions:{write:false,web:false,terminal:'none'}});await showSection('agents');},'primary'));
      const board=card('Run a hybrid board');const boardId=input('Board id (optional)'),boardBudget=input('Board spend cap USD','number');const report=node('div',{class:'sh-report',hidden:''});
      const agentOptions=()=>(ad.agents||[]).map(a=>node('option',{value:a.id,text:`${a.name} (${a.endpoint})`}));
      if(!(ad.agents||[]).length)board.append(node('p',{class:'sh-notice bad',text:'Create at least one agent before running a board.'}));
      const stepRows=[];const stepsBox=node('div',{class:'sh-steps'});
      const addStep=()=>{const n=stepRows.length+1;const r={id:input('Step id','text','step-'+n),agent:node('select',{},...agentOptions()),prompt:node('textarea',{placeholder:'Task for this step. Use {{step-1.text}} to hand over an earlier step’s output (also list it under Needs).'}),needs:input('Needs (step ids, comma-separated)'),attempts:input('Max attempts','number','2')};
        r.box=node('article',{class:'sh-model'},row(field('Step id',r.id),field('Agent',r.agent)),field('Task',r.prompt),row(field('Needs',r.needs),field('Max attempts',r.attempts)),button('Remove step',()=>{stepRows.splice(stepRows.indexOf(r),1);r.box.remove();},'danger'));stepRows.push(r);stepsBox.append(r.box);};
      addStep();
      const renderReport=x=>{report.replaceChildren(node('p',{text:`Board ${x.state||'running'} · total cost ${x.cost_usd===undefined?'unavailable':SH.formatUsd(x.cost_usd)}`}),...Object.entries(x.steps||{}).map(([sid,st])=>node('article',{class:'sh-model'},node('b',{text:`${sid} · ${st.state}`}),node('span',{text:`${st.endpoint||'no endpoint'} · attempts ${st.attempts??0} · ${st.cost_usd===undefined||st.cost_usd===null?'cost unavailable':SH.formatUsd(st.cost_usd)}${st.error?' · '+st.error:''}`}),st.text?node('pre',{text:st.text}):null)));};
      board.append(field('Board id',boardId),field('Spend cap USD (required)',boardBudget),stepsBox,button('Add step',addStep),button('Start board run',async()=>{
        const payload=SH.buildBoardPayload(boardId.value||'studio-'+Date.now(),boardBudget.value,stepRows.map(r=>({id:r.id.value.trim(),agent:r.agent.value,prompt:r.prompt.value,needs:r.needs.value.split(',').map(x=>x.trim()).filter(Boolean),max_attempts:r.attempts.value})));
        const r=await act('board_run',payload);const runId=r.run_id;report.hidden=false;report.replaceChildren(node('p',{text:'Board started; waiting for the backend report…'}));
        const poll=setInterval(async()=>{try{const x=await get('board-runs/'+encodeURIComponent(runId));renderReport(x);if(SH.isTerminalRun(x.state)){if(Object.values(x.steps||{}).some(st=>SH.stepNeedsOwner(st)))notify('Board held: owner authorization or cap update is required.',true);clearInterval(poll);}}catch(e){report.textContent=e.message;clearInterval(poll);}},1200);},'primary'),report);
      const term=card('Terminal');const TB='harness-terminal',TN='owner';const termOut=node('pre',{class:'sh-report',hidden:''}),cmd=input('Command (policy-checked, runs in a real tmux session)');
      const termNote=node('p',{text:'Checking terminal availability…'});term.append(termNote);
      (async()=>{try{const st=(await request('/api/bootstrap')).settings||{};
        if(st.mode!=='devops'){termNote.textContent='Terminals are a Dev-Ops mode feature. Switch mode to use them.';term.append(button('Switch to Dev-Ops mode',async()=>{await core('settings_update',{values:{mode:'devops'}});await showSection('agents');}));return;}
        termNote.textContent='Dev-Ops mode is on. Commands go through the same policy filter, audit chain and isolation as board terminals.';
        term.append(button('Open terminal',async()=>{const o=await core('terminal_open',{board_id:TB,agent_id:TN,title:'ORDIVYR Terminal'});notify(o.opened?'Terminal window opened.':`Session ready (no display). Attach with: ${o.attach}`);}),field('Command',cmd),
          button('Run',async()=>{const o=await core('terminal_run',{board_id:TB,agent_id:TN,command:cmd.value,timeout:60});termOut.hidden=false;termOut.textContent=`${o.output||''}\n[exit ${o.exit===null?'timed out':o.exit}]`;},'primary'),
          button('Read output',async()=>{const o=await core('terminal_read',{board_id:TB,agent_id:TN,lines:200});termOut.hidden=false;termOut.textContent=o.output||o.text||JSON.stringify(o);}),termOut);
      }catch(e){termNote.textContent='Terminal status unavailable: '+e.message;}})();
      root.append(list,create,board,term);
    }
    nav.addEventListener('click', async()=>{const open=panel.hidden;panel.hidden=!open;nav.setAttribute('aria-expanded',String(open));if(open)await load();else if(poller){clearTimeout(poller);poller=null;}});
  })();
}
