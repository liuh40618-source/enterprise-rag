
  // 首屏防闪：在样式应用前定好主题，避免浅色闪一下再变深色
  (function () {
    var t = localStorage.getItem('kbq_theme');
    if (t !== 'dark' && t !== 'light') {
      t = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    }
    document.documentElement.setAttribute('data-theme', t);
  })();


const API = '/api/v1';
const $ = id => document.getElementById(id);
let TENANT = new URLSearchParams(location.search).get('tenant') || 'default';
let API_TICKET = '';
const rawFetch = window.fetch.bind(window);
window.fetch = (url, opts) => {
  const u = String(url);
  if (u.startsWith('/api/v1/') && API_TICKET) {
    opts = opts || {};
    opts.headers = Object.assign({}, opts.headers || {}, {'X-RAG-Ticket': API_TICKET});
  }
  return rawFetch(url, opts);
};

/* ---------- 日间 / 夜间亮度 ---------- */
function applyTheme(t) {
  document.documentElement.setAttribute('data-theme', t);
  localStorage.setItem('kbq_theme', t);
  $('themeBtn').textContent = t === 'dark' ? '夜间' : '日间';
  $('themeBtn').title = t === 'dark' ? '当前夜间，点击切到日间' : '当前日间，点击切到夜间';
}
applyTheme(document.documentElement.getAttribute('data-theme') || 'light');
$('themeBtn').onclick = () => {
  const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  applyTheme(next);
};

let ws = null, reconnectTimer = null, reconnectDelay = 1000;
let busy = false, conversationId = null, selectedKb = '';
let pending = new Map();   // request_id -> {ack, stage, bubble, sourcesEl, answer}
let kbs = [];

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function now() { const d = new Date(); return d.toTimeString().slice(0,8); }
function log(msg) {
  const box = $('logBox');
  const line = document.createElement('div');
  line.className = 'log-line';
  line.innerHTML = `<span class="t">${now()}</span> ${escapeHtml(msg)}`;
  box.prepend(line);
  while (box.children.length > 40) box.removeChild(box.lastChild);
}
function setConn(state, text) {
  $('conn').className = 'conn ' + state;
  $('connText').textContent = text;
}

/* ---------- WebSocket ---------- */
async function connect() {
  try {
    const r = await rawFetch(`${API}/query/ticket`);
    const d = await r.json();
    API_TICKET = d.ticket || '';
    TENANT = d.tenant_id || TENANT;
  } catch (e) {
    API_TICKET = '';
    log('票据获取失败，连接将被拒绝');
  }
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const url = `${proto}://${location.host}/ws` + (API_TICKET ? `?ticket=${encodeURIComponent(API_TICKET)}` : '');
  setConn('wait', '连接中');
  ws = new WebSocket(url);

  ws.onopen = () => {
    reconnectDelay = 1000;
    setConn('on', '实时已连接');
    log('通道已建立');
    ws.send(JSON.stringify({type:'subscribe', stats:true, interval:3}));
    loadAccessibleKbs(); loadConversations();
  };
  ws.onmessage = e => {
    let m; try { m = JSON.parse(e.data); } catch { return; }
    handleMessage(m);
  };
  ws.onclose = () => {
    setConn('off', '连接断开，重连中');
    log('通道断开');
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(connect, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, 15000);
  };
  ws.onerror = () => { /* onclose 会处理重连 */ };
}
function send(msg) {
  if (!ws || ws.readyState !== WebSocket.OPEN) { toast('通道未连接，请稍候'); return false; }
  ws.send(JSON.stringify(msg)); return true;
}
function toast(msg) {
  $('ackLine').textContent = msg;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { if (!busy) $('ackLine').textContent = ''; }, 3000);
}

function handleMessage(m) {
  switch (m.type) {
    case 'hello':
      log('已订阅 tenant=' + m.tenant_id);
      break;
    case 'pong':
      break;
    case 'stats':
      updateStats(m.data, m.jobs, m.ts);
      break;
    case 'subscribed':
      break;
    case 'ack':
      handleAck(m);
      break;
    case 'event':
      handleEvent(m);
      break;
    case 'ask_done':
      handleDone(m);
      break;
    case 'error':
      log('错误：' + m.message);
      toast(m.message);
      if (m.request_id && pending.has(m.request_id)) {
        const p = pending.get(m.request_id);
        setStage(p.stage, '失败：' + m.message, true);
        busy = false; $('askBtn').disabled = false;
        pending.delete(m.request_id);
      }
      break;
  }
}

/* ---------- 状态推送 ---------- */
function updateStats(d, jobs, ts) {
  if (!d) return;
  $('sDocs').textContent = d.documents ?? '—';
  $('sReady').textContent = d.ready ?? '—';
  $('sQueue').textContent = (d.queued ?? 0) + (d.running ?? 0);
  $('sConvs').textContent = d.conversations ?? '—';
  $('d1').textContent = `${d.ready ?? 0} / ${d.documents ?? 0}`;
  $('d2').textContent = d.chunks ?? 0;
  $('d3').textContent = `${d.queued ?? 0} / ${d.running ?? 0}`;
  $('d4').textContent = `${d.failed ?? 0} / ${d.job_failed ?? 0}`;
  $('syncTime').textContent = new Date(ts*1000).toTimeString().slice(0,8);
  $('statStrip').querySelectorAll('.stat-pill').forEach(el => {
    el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
  });
  renderJobs(jobs || []);
}
function renderJobs(jobs) {
  const box = $('jobList');
  $('jobCount').textContent = jobs.length;
  if (!jobs.length) { box.innerHTML = '<div class="empty-mini">暂无处理中的任务</div>'; return; }
  box.innerHTML = jobs.map(j => {
    const bar = j.status === 'done' ? 100 : j.status === 'running' ? 60 : 20;
    const color = j.status === 'done' ? 'var(--ok)' : j.status === 'failed' ? 'var(--err)' : 'var(--accent)';
    return `<div class="job-row">
      <div class="top"><span class="type">${escapeHtml(j.job_type)}</span>
        <span class="tag ${j.status}">${j.status}</span>
        <span class="time">${j.created_at ? j.created_at.slice(11,19) : ''}</span></div>
      <div class="bar"><i style="width:${bar}%;background:${color}"></i></div></div>`;
  }).join('');
}

/* ---------- 知识库 / 会话 ---------- */
async function loadAccessibleKbs() {
  try {
    kbs = await (await fetch(`${API}/query/accessible-kbs?tenant_id=${encodeURIComponent(TENANT)}`)).json();
    const box = $('kbList');
    if (!Array.isArray(kbs) || !kbs.length) { box.innerHTML = '<div class="empty-mini">没有可访问的知识库</div>'; return; }
    // 只有一个可访问库时不显示「全部」选项——用户没得选，摆一个单选项只会添乱
    const showAll = !(kbs.length <= 1);
    if (!showAll && !selectedKb) selectedKb = kbs[0].id;
    box.innerHTML = (showAll ? `<div class="kb-item ${selectedKb===''?'active':''}" data-kb=""><span class="nm">全部知识库</span></div>` : '') +
      kbs.map(k => `<div class="kb-item ${selectedKb===k.id?'active':''}" data-kb="${escapeHtml(k.id)}">
        <span class="nm">${escapeHtml(k.name)}</span><span class="badge">${escapeHtml(k.id)}</span></div>`).join('');
    box.querySelectorAll('.kb-item').forEach(el => el.onclick = () => {
      selectedKb = el.dataset.kb;
      $('scopeTag').textContent = selectedKb ? (kbs.find(k=>k.id===selectedKb)?.name || selectedKb) : '全部知识库';
      loadAccessibleKbs();
    });
    $('scopeTag').textContent = selectedKb ? (kbs.find(k=>k.id===selectedKb)?.name || selectedKb) : '全部知识库';
    renderPrompts();
  } catch (e) { log('知识库加载失败'); }
}
function renderPrompts() {
  const names = kbs.slice(0,3).map(k => k.name);
  const qs = names.length
    ? names.map(n => `查一下${n}里的相关规定`)
    : ['这个知识库里有哪些制度？'];
  $('prompts').innerHTML = qs.map(q => `<div class="prompt-chip">${escapeHtml(q)}</div>`).join('');
  $('prompts').querySelectorAll('.prompt-chip').forEach(el => el.onclick = () => {
    $('question').value = el.textContent; $('question').focus();
  });
}
async function loadConversations() {
  try {
    const list = await (await fetch(`${API}/conversations?tenant_id=${encodeURIComponent(TENANT)}&limit=20`)).json();
    const box = $('convList');
    if (!Array.isArray(list) || !list.length) { box.innerHTML = '<div class="empty-mini">还没有会话</div>'; return; }
    box.innerHTML = list.map(c => `<div class="conv-item ${conversationId===c.id?'active':''}" data-id="${c.id}">
      <span class="t">${escapeHtml(c.title || '未命名会话')}</span></div>`).join('');
    box.querySelectorAll('.conv-item').forEach(el => el.onclick = () => {
      conversationId = el.dataset.id; loadConversations(); log('已切换会话');
    });
  } catch (e) { /* 忽略 */ }
}

/* ---------- 问答流程 ---------- */
function hideWelcome() { const w = $('welcome'); if (w) w.remove(); }
function addMsg(role, text) {
  hideWelcome();
  const wrap = document.createElement('div'); wrap.className = 'msg ' + role;
  wrap.innerHTML = `<div class="avatar">${role==='user'?'我':'AI'}</div>
    <div class="content"><div class="stage" style="display:none"><span class="spin"></span><span class="st"></span></div>
    <div class="bubble"></div><div class="src-slot"></div></div>`;
  wrap.querySelector('.bubble').textContent = text || '';
  $('messages').appendChild(wrap);
  $('messages').scrollTop = $('messages').scrollHeight;
  return wrap;
}
function setStage(stageEl, text, done) {
  if (!stageEl) return;
  stageEl.style.display = '';
  stageEl.classList.toggle('done', !!done);
  stageEl.querySelector('.st').textContent = text;
}
function ask() {
  if (busy) return;
  const q = $('question').value.trim();
  if (!q) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) { toast('通道未连接，请稍候'); return; }

  busy = true; $('askBtn').disabled = true;
  const rid = 'r' + Date.now() + Math.random().toString(36).slice(2,6);
  addMsg('user', q);
  const bot = addMsg('bot', '');
  const bubble = bot.querySelector('.bubble');
  const stage = bot.querySelector('.stage');
  setStage(stage, '已发送，等待后端接收');
  $('question').value = '';
  $('ackLine').textContent = '';

  pending.set(rid, { stage, bubble, bot, answer: '', sourcesDone: false });
  const msg = {type:'ask', query:q, request_id:rid, top_k:8};
  if (conversationId) msg.conversation_id = conversationId;
  if (selectedKb) msg.kb_ids = [selectedKb];
  if (!send(msg)) { busy = false; $('askBtn').disabled = false; pending.delete(rid); }
  log('提问已发出 ' + rid);
}
function handleAck(m) {
  const p = pending.get(m.request_id); if (!p) return;
  if (m.status === 'accepted') {
    setStage(p.stage, '后端已接收，正在检索知识库');
    $('ackLine').textContent = '后端已接收请求';
  } else {
    setStage(p.stage, '通道忙，请求被拒绝', true);
    busy = false; $('askBtn').disabled = false; pending.delete(m.request_id);
  }
}
function handleEvent(m) {
  const p = pending.get(m.request_id); if (!p) return;
  if (m.event === 'sources') {
    let info; try { info = JSON.parse(m.data); } catch { return; }
    if (info.conversation_id) {
      conversationId = info.conversation_id;
      loadConversations();
    }
    if (info.strictness !== undefined) $('strictTag').style.display = 'none';
    const slot = p.bot.querySelector('.src-slot');
    const srcs = info.sources || [];
    if (srcs.length) {
      const box = document.createElement('details'); box.className = 'sources';
      box.innerHTML = `<summary>参考来源 ${srcs.length} 条 · 召回 ${info.retrieved || 0} 条</summary>` +
        srcs.map(s => `<div class="source-row"><span class="idx">[${s.index}]</span>
          <span class="f">${escapeHtml(s.filename)} · 分块 ${s.ordinal}</span>
          <span class="s">${Number(s.score).toFixed(4)}</span></div>`).join('');
      slot.appendChild(box);
    }
    setStage(p.stage, `检索完成：召回 ${info.retrieved || 0} 条，生成中`);
  } else if (m.event === 'delta') {
    if (m.data === '[DONE]') return;
    p.answer += m.data;
    p.bubble.textContent = p.answer;
    $('messages').scrollTop = $('messages').scrollHeight;
  } else if (m.event === 'done') {
    /* 由 ask_done 收尾 */
  }
}
function handleDone(m) {
  const p = pending.get(m.request_id); if (!p) return;
  if (!p.answer) p.bubble.textContent = '（没有返回内容）';
  setStage(p.stage, '完成', true);
  busy = false; $('askBtn').disabled = false;
  $('ackLine').textContent = '';
  pending.delete(m.request_id);
  $('question').focus();
}

/* ---------- 事件绑定 ---------- */
$('askBtn').onclick = ask;
$('question').onkeydown = e => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(); }
};
$('question').addEventListener('input', e => {
  e.target.style.height = 'auto';
  e.target.style.height = Math.min(e.target.scrollHeight, 140) + 'px';
});
$('newChatBtn').onclick = () => {
  conversationId = null;
  $('messages').innerHTML = `<div class="welcome" id="welcome">
    <div class="mark">K</div><h2>有什么可以帮你查的？</h2>
    <p>回答只依据知识库资料并标注出处。查不到会直接说明，不做推断。</p>
    <div class="prompts" id="prompts"></div></div>`;
  renderPrompts(); loadConversations(); $('question').focus();
  log('已开启新对话');
};

connect();
