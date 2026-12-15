
const API = '/api/v1';
const $ = id => document.getElementById(id);
let busy = false, anchorMemory = null, currentConv = null, editingDoc = null;
const EDITABLE_SUFFIXES = new Set(['md','markdown','txt','text','html','htm','csv','json','yaml','yml','toml','ini','xml','log','py','js','ts','jsx','tsx','css','sql']);
function isEditable(filename) { return EDITABLE_SUFFIXES.has((filename.split('.').pop() || '').toLowerCase()); }

function toast(msg) {
  $('toast').textContent = msg; $('toast').style.display = 'block';
  clearTimeout(toast.t); toast.t = setTimeout(() => $('toast').style.display = 'none', 3000);
}
function tenant() { return $('tenant').value || 'default'; }
function escapeHtml(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function safeUrl(u) {
  try { const p = new URL(String(u)); return (p.protocol === 'http:' || p.protocol === 'https:') ? p.href : ''; }
  catch (e) { return ''; }
}

async function checkHealth() {
  try {
    const d = await (await fetch('/health')).json();
    $('statusDot').className = 'dot on'; $('statusText').textContent = '服务正常';
    $('modelText').textContent = d.embedding_model + ' / ' + d.llm_model;
  } catch (e) { $('statusDot').className = 'dot off'; $('statusText').textContent = '服务不可用'; }
}

// ---------- 文档 ----------
let kbCache = [];

async function loadKbs() {
  try {
    kbCache = await (await fetch(`${API}/kb/list?tenant_id=${encodeURIComponent(tenant())}`)).json();
  } catch (e) { kbCache = []; }
  const sel = $('uploadKb');
  if (sel) {
    const prev = sel.value;
    sel.innerHTML = kbCache.map(k => `<option value="${escapeHtml(k.id)}">${escapeHtml(k.name)}</option>`).join('');
    if (prev && kbCache.some(k => k.id === prev)) sel.value = prev;
  }
  return kbCache;
}

function kbName(id) {
  const hit = kbCache.find(k => k.id === id);
  return hit ? hit.name : (id || 'default');
}

async function loadDocs() {
  try {
    const docs = await (await fetch(`${API}/documents?tenant_id=${encodeURIComponent(tenant())}`)).json();
    const list = $('docList'); list.innerHTML = '';
    if (!kbCache.length) await loadKbs();
    docs.forEach(d => {
      const el = document.createElement('div'); el.className = 'item';
      const canEdit = isEditable(d.filename);
      const off = d.is_enabled === false;
      el.innerHTML = `<div class="name">${escapeHtml(d.filename)}</div>
        <div class="sub"><span class="status ${d.status}">${d.status}</span> ${d.chunk_count} 分块 · ${(d.size_bytes/1024).toFixed(1)} KB
        <span class="tag2" style="font-size:10px;color:var(--accent);margin-left:6px">${escapeHtml(kbName(d.kb_id))}</span>
        ${off ? '<span class="tag2" style="font-size:10px;color:var(--err);margin-left:4px">已下架</span>' : ''}
        <span class="edit" title="${canEdit?'查看 / 修改':'替换文件'}" style="margin-left:auto">${canEdit?'✎ 编辑':'⇄ 替换'}</span>
        <span class="tog" title="${off?'上架':'下架'}" style="margin-left:8px">${off?'↑':'↓'}</span>
        <span class="del" title="删除" style="margin-left:8px">✕</span></div>`;
      el.querySelector('.edit').onclick = e => {
        e.stopPropagation();
        if (canEdit) openEditor(d); else replaceDocFile(d);
      };
      el.querySelector('.tog').onclick = e => { e.stopPropagation(); toggleDoc(d); };
      el.querySelector('.del').onclick = e => { e.stopPropagation(); removeDoc(d.id); };
      list.appendChild(el);
    });
    $('docCount').textContent = `${docs.filter(d=>d.status==='ready').length} 个文档就绪`;
  } catch (e) { toast('加载文档失败'); }
}

async function toggleDoc(d) {
  const next = !(d.is_enabled !== false);
  try {
    const r = await adminFetch(`${API}/documents/${d.id}/enabled?enabled=${next}&tenant_id=${encodeURIComponent(tenant())}`, {method:'PUT'});
    if (!r.ok) throw new Error(await r.text());
    toast(next ? '已上架，恢复可检索' : '已下架，任何检索都不会再召回');
    loadDocs();
  } catch (e) { toast('操作失败：' + e.message.slice(0, 100)); }
}

function replaceDocFile(d) {
  const input = document.createElement('input');
  input.type = 'file';
  input.onchange = async () => {
    const f = input.files[0];
    if (!f) return;
    if (!confirm(`用「${f.name}」整体替换「${d.filename}」并重新入库？旧分块会被清除。`)) return;
    const fd = new FormData();
    fd.append('file', f); fd.append('tenant_id', tenant());
    toast('正在替换并重新入库…');
    try {
      const r = await adminFetch(`${API}/documents/${d.id}/replace`, {method:'POST', body:fd});
      if (!r.ok) throw new Error(await r.text());
      const data = await r.json();
      toast(data.message || '已替换');
      loadDocs();
    } catch (e) { toast('替换失败：' + e.message.slice(0, 120)); }
  };
  input.click();
}

async function upload(files) {
  if (!files.length) return;
  const fd = new FormData();
  for (const f of files) fd.append('files', f);
  fd.append('tenant_id', tenant());
  fd.append('kb_id', $('uploadKb').value || 'default');
  fd.append('wait', 'false');
  toast(`正在上传 ${files.length} 个文件…`);
  try {
    const r = await adminFetch(`${API}/documents/upload`, { method:'POST', body:fd });
    if (!r.ok) throw new Error(await r.text());
    toast('上传成功，后台摄取中'); loadDocs();
    let n=0; const t=setInterval(async()=>{ await loadDocs(); if(++n>20) clearInterval(t); }, 2000);
  } catch (e) { toast('上传失败：'+e.message.slice(0,100)); }
}
async function removeDoc(id) {
  if (!confirm('删除该文档及全部分块？')) return;
  const r = await adminFetch(`${API}/documents/${id}?tenant_id=${encodeURIComponent(tenant())}`, {method:'DELETE'});
  if (r.status===204) { toast('已删除'); loadDocs(); }
}

// ---------- 外部知识库 ----------
let selectedSource = null, externalDocs = [];
let libs = [], curLib = null, libDocs = [];

async function loadSources() {
  try {
    const items = await (await fetch(`${API}/external/sources?tenant_id=${encodeURIComponent(tenant())}`)).json();

    // 临时拉取用的下拉
    const sel = $('sourceSelect');
    sel.innerHTML = items.map(s => {
      const disabled = !s.supported || !(s.configured || s.connected);
      return `<option value="${escapeHtml(s.name)}"${disabled?' disabled':''}>${escapeHtml(s.label)}${disabled?'（未配置）':''}</option>`;
    }).join('');
    if (!selectedSource) {
      const first = items.find(s => s.supported && (s.configured || s.connected));
      selectedSource = first ? first.name : null;
      if (selectedSource) sel.value = selectedSource;
    }
    sel.onchange = () => { selectedSource = sel.value; };

    // 账号状态列表：OAuth 平台在这里登录/断开
    const list = $('sourceList'); list.innerHTML = '';
    items.filter(s => s.oauth || !s.configured).forEach(s => {
      const el = document.createElement('div'); el.className = 'item';
      let state;
      if (!s.supported) state = '不支持';
      else if (!s.configured) state = '未配置';
      else if (s.oauth) state = s.connected ? '已连接 ' + (s.account_name || '') : '未登录';
      else state = '待配置 MCP';
      el.innerHTML = `<div class="name">${escapeHtml(s.label)} <span class="tag">${escapeHtml(state)}</span></div>
        <div class="sub">${escapeHtml(s.hint || '')}
        ${s.oauth && s.configured ? `<span class="revisit">${s.connected ? '↻ 重新登录' : '↗ 连接账号'}</span>` : ''}
        ${s.oauth && s.connected ? '<span class="del" title="断开授权">✕</span>' : ''}</div>`;
      const relogin = el.querySelector('.revisit');
      if (relogin) relogin.onclick = e => { e.stopPropagation(); connectSource(s.name); };
      const unlink = el.querySelector('.del');
      if (unlink) unlink.onclick = e => { e.stopPropagation(); disconnectSource(s.name); };
      list.appendChild(el);
    });
    if (!list.children.length) list.innerHTML = '<div class="empty-list">没有需要登录的平台</div>';
  } catch (e) { toast('加载外部知识源失败'); }
}

// 已接入的外部库
async function loadLibs() {
  try {
    const d = await (await fetch(`${API}/external/libraries?tenant_id=${encodeURIComponent(tenant())}`)).json();
    libs = d.items || [];
    const list = $('libList'); list.innerHTML = '';

    if (!libs.length) {
      list.innerHTML = '<div class="empty-list">还没有接入外部知识库<br>点右上角「+ 接入」开始</div>';
    }
    libs.forEach(lib => {
      const el = document.createElement('div'); el.className = 'item';
      if (curLib && curLib.kb_id === lib.kb_id) el.classList.add('anchored');
      const syncTxt = lib.last_sync_at
        ? `最后同步 ${lib.last_sync_at.slice(0,16).replace('T',' ')} · ${lib.last_sync_count} 篇`
        : '尚未同步';
      el.innerHTML = `<div class="name">${escapeHtml(lib.name)}
          <span class="tag">${escapeHtml(lib.provider_label)}</span>
          ${lib.is_enabled ? '' : '<span class="tag" style="color:#e5a03a">已停用</span>'}</div>
        <div class="sub">${lib.doc_count} 篇 · ${lib.chunk_count} 分块 · ${syncTxt}</div>`;
      el.onclick = () => selectLib(lib.kb_id);
      list.appendChild(el);
    });

    // 历史遗留：已同步但未登记的文档
    if ((d.orphans || []).length) {
      const tip = document.createElement('div');
      tip.className = 'item';
      tip.style.opacity = '.75';
      const n = d.orphans.reduce((a, o) => a + o.doc_count, 0);
      tip.innerHTML = `<div class="name">未登记的来源文档</div>
        <div class="sub">${n} 篇已同步文档所属的库还没登记，点这里批量认领</div>`;
      tip.onclick = adoptOrphans;
      list.appendChild(tip);
    }

    if (curLib) {
      const still = libs.find(l => l.kb_id === curLib.kb_id);
      if (still) curLib = still; else { curLib = null; $('libDetail').style.display = 'none'; }
    }
  } catch (e) { toast('加载外部库失败：' + e.message.slice(0,100)); }
}

async function selectLib(kbId) {
  curLib = libs.find(l => l.kb_id === kbId) || null;
  if (!curLib) return;
  $('libDetail').style.display = '';
  $('libDetailTitle').textContent = `${curLib.name} · ${curLib.provider_label} · ${curLib.doc_count} 篇`;
  await loadLibDocs();
  loadLibs();
}

async function loadLibDocs() {
  if (!curLib) return;
  const list = $('libDocs');
  try {
    const d = await (await fetch(
      `${API}/external/libraries/${encodeURIComponent(curLib.kb_id)}/documents?tenant_id=${encodeURIComponent(tenant())}`
    )).json();
    if (!d.items) throw new Error(d.detail || '加载失败');
    libDocs = d.items;
    list.innerHTML = '';
    if (!libDocs.length) {
      list.innerHTML = '<div class="empty-list">这个库里还没有文档<br>点上方「同步」从平台拉取</div>';
      return;
    }
    libDocs.forEach(doc => {
      const el = document.createElement('div'); el.className = 'item';
      const bad = doc.status !== 'ready';
      el.innerHTML = `<div class="name">${escapeHtml(doc.title)}
          ${bad ? `<span class="tag" style="color:#e5a03a">${escapeHtml(doc.status)}</span>` : ''}
          ${doc.is_enabled ? '' : '<span class="tag" style="color:#e5a03a">已下架</span>'}</div>
        <div class="sub">${doc.chunk_count} 分块 · ${(doc.size_bytes/1024).toFixed(1)} KB
          ${safeUrl(doc.source_url) ? ` · <a href="${escapeHtml(safeUrl(doc.source_url))}" target="_blank" rel="noopener" style="color:var(--accent)">原文</a>` : ''}
          <span class="revisit" data-act="edit">✎ 改内容</span>
          <span class="del" data-act="del" title="删除">✕</span></div>`;
      el.querySelector('[data-act="edit"]').onclick = e => { e.stopPropagation(); editLibDoc(doc); };
      el.querySelector('[data-act="del"]').onclick = e => { e.stopPropagation(); deleteLibDoc(doc); };
      list.appendChild(el);
    });
  } catch (e) {
    list.innerHTML = `<div class="empty-list">加载失败：${escapeHtml(String(e.message).slice(0,100))}</div>`;
  }
}

// 改内容：复用文档编辑接口，保存后自动重新分块入库
async function editLibDoc(doc) {
  try {
    const r = await fetch(`${API}/documents/${doc.id}/content?tenant_id=${encodeURIComponent(tenant())}`);
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    if (!d.editable) return toast(d.editable_reason || '该格式不支持在线修改');

    const next = prompt(`修改「${doc.title}」的内容：\n（保存后会重新分块并向量化）`, d.content);
    if (next === null || next === d.content) return;

    const save = await adminFetch(`${API}/documents/${doc.id}/content`, {
      method:'PUT', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({content: next, tenant_id: tenant(), expected_sha256: d.sha256}),
    });
    const sd = await save.json();
    if (!save.ok) throw new Error(sd.detail || save.statusText);
    toast(sd.message || '已保存并重新入库');
    loadLibDocs(); loadLibs();
  } catch (e) { toast('修改失败：' + String(e.message).slice(0,140)); }
}

async function deleteLibDoc(doc) {
  if (!confirm(`删除「${doc.title}」？\n\n只删本地这份，不会动平台上的原文。`)) return;
  try {
    const r = await adminFetch(
      `${API}/external/libraries/${encodeURIComponent(curLib.kb_id)}/documents/${doc.id}?tenant_id=${encodeURIComponent(tenant())}`,
      {method:'DELETE'});
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    toast('已删除');
    loadLibDocs(); loadLibs();
  } catch (e) { toast('删除失败：' + String(e.message).slice(0,140)); }
}

// 接入新外部库
async function createLib() {
  const providers = ['feishu','dingtalk','wecom','generic'];
  const labels = {feishu:'飞书知识库', dingtalk:'钉钉知识库', wecom:'企业微信文档', generic:'自定义 MCP'};
  const provider = prompt('平台？填其一：\n' + providers.map(p=>`${p} = ${labels[p]}`).join('\n'), 'feishu');
  if (!provider || !providers.includes(provider.trim())) return toast('平台无效');
  const name = prompt('给这个库起个名字，例如：飞书-产品制度库');
  if (!name) return;
  const kbId = prompt('本地知识库 ID（英文/数字，唯一），例如：feishu-prod', 'ext-' + Date.now().toString(36));
  if (!kbId) return;
  const query = prompt('默认同步关键词（留空 = 拉最近文档）', '') ?? '';

  try {
    const r = await adminFetch(`${API}/external/libraries`, {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        tenant_id: tenant(), kb_id: kbId.trim(), provider: provider.trim(),
        name: name.trim(), default_query: query, sync_limit: 50,
      }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    toast('已接入。注意：新库默认无任何用户授权，要去「知识库」标签页授权后才能被检索到。');
    await loadLibs();
    selectLib(kbId.trim());
  } catch (e) { toast('接入失败：' + String(e.message).slice(0,140)); }
}

async function editLib() {
  if (!curLib) return;
  const name = prompt('名称', curLib.name);
  if (name === null) return;
  const query = prompt('默认同步关键词', curLib.default_query);
  if (query === null) return;
  const limit = prompt('单次同步上限（1-500）', String(curLib.sync_limit));
  if (limit === null) return;
  try {
    const r = await adminFetch(`${API}/external/libraries/${encodeURIComponent(curLib.kb_id)}?tenant_id=${encodeURIComponent(tenant())}`, {
      method:'PATCH', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name, default_query: query, sync_limit: Number(limit) || 50}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    toast('已更新');
    curLib = d; loadLibs(); $('libDetailTitle').textContent = `${d.name} · ${d.provider_label} · ${d.doc_count} 篇`;
  } catch (e) { toast('更新失败：' + String(e.message).slice(0,140)); }
}

async function deleteLib() {
  if (!curLib) return;
  const onlyExternal = confirm(
    `删除外部库「${curLib.name}」\n\n` +
    `【确定】= 只删从 ${curLib.provider_label} 同步来的 ${curLib.doc_count} 篇文档，本地文档保留\n` +
    `【取消】= 下一步选择是否连知识库一起删`
  );
  let purge = false;
  if (!onlyExternal) {
    purge = confirm(
      `⚠ 连知识库一起删？\n\n` +
      `这会删掉「${curLib.kb_id}」下**所有**文档（包括你手动上传的）、` +
      `以及所有用户对它的授权。\n\n确定要这样吗？`
    );
    if (!purge && !confirm('那就只删外部文档，继续？')) return;
  }
  try {
    const r = await adminFetch(
      `${API}/external/libraries/${encodeURIComponent(curLib.kb_id)}?tenant_id=${encodeURIComponent(tenant())}&purge_kb=${purge}`,
      {method:'DELETE'});
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    toast(`已删除 ${d.deleted_documents} 篇文档` + (d.kept_kb ? '（知识库保留）' : '（知识库已删）'));
    curLib = null; $('libDetail').style.display = 'none';
    loadLibs(); loadDocs();
  } catch (e) { toast('删除失败：' + String(e.message).slice(0,140)); }
}

async function syncLib() {
  if (!curLib) return;
  if (!confirm(`从 ${curLib.provider_label} 同步到「${curLib.name}」？\n\n最多拉 ${curLib.sync_limit} 篇，会解析分块并向量化。`)) return;
  const btn = $('libSyncBtn'); btn.disabled = true; btn.textContent = '同步中…';
  try {
    const r = await adminFetch(
      `${API}/external/libraries/${encodeURIComponent(curLib.kb_id)}/sync?tenant_id=${encodeURIComponent(tenant())}`,
      {method:'POST'});
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    toast(d.result.message || '同步完成');
    curLib = d.library; await loadLibDocs(); loadLibs(); loadDocs();
  } catch (e) { toast('同步失败：' + String(e.message).slice(0,140)); }
  finally { btn.disabled = false; btn.textContent = '同步'; }
}

// 认领历史文档：把"已同步但库未登记"的文档绑定成正式外部库
async function adoptOrphans() {
  try {
    const d = await (await fetch(`${API}/external/libraries?tenant_id=${encodeURIComponent(tenant())}`)).json();
    const orphans = d.orphans || [];
    if (!orphans.length) return toast('没有待认领的文档');
    const o = orphans[0];
    const label = d.providers[o.provider] || o.provider;
    if (!confirm(`把 ${o.doc_count} 篇 ${label} 文档（库 ${o.kb_id}）登记为正式外部库？`)) return;
    const r = await adminFetch(`${API}/external/libraries`, {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        tenant_id: tenant(), kb_id: o.kb_id, provider: o.provider,
        name: `${label}（${o.kb_id}）`, sync_limit: 50,
      }),
    });
    const rd = await r.json();
    if (!r.ok) throw new Error(rd.detail || r.statusText);
    toast('已认领'); loadLibs();
  } catch (e) { toast('认领失败：' + String(e.message).slice(0,140)); }
}

async function previewExternal() {
  if (!selectedSource) return toast('先选择知识源');
  const q = $('externalQuery').value.trim();
  if (!q) return toast('请填写搜索关键词');
  const btn = $('externalPreviewBtn'); btn.disabled = true;
  try {
    const r = await fetch(`${API}/external/${selectedSource}/preview`, {method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({query:q, limit:20, tenant_id:tenant()})});
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    externalDocs = d.documents || [];
    const list = $('externalResult'); list.innerHTML = '';
    if (!externalDocs.length) { list.innerHTML = '<div class="empty-list">没有匹配文档</div>'; return; }
    externalDocs.forEach(doc => {
      const el = document.createElement('div'); el.className = 'item';
      el.innerHTML = `<div class="name">${escapeHtml(doc.title)}</div>
        <div class="sub">${doc.char_count} 字 · 来源 ${escapeHtml((doc.source_id||'').slice(0,10))}</div>`;
      list.appendChild(el);
    });
    toast(`预览到 ${externalDocs.length} 篇文档`);
  } catch (e) { toast('预览失败：' + String(e.message).slice(0,140)); }
  finally { btn.disabled = false; }
}

async function syncExternal() {
  if (!selectedSource) return toast('先选择知识源');
  if (!externalDocs.length) return toast('请先预览，确认要同步哪些文档');
  const q = $('externalQuery').value.trim();
  const target = prompt(
    `同步到哪个本地知识库？填 kb_id\n（已接入的外部库：${libs.map(l=>l.kb_id).join(', ') || '无'}）`,
    curLib ? curLib.kb_id : (libs[0] ? libs[0].kb_id : 'default')
  );
  if (!target) return;
  if (!confirm(`同步 ${externalDocs.length} 篇到知识库「${target}」？`)) return;
  const btn = $('externalSyncBtn'); btn.disabled = true; btn.textContent = '同步中…';
  try {
    const r = await adminFetch(`${API}/external/${selectedSource}/sync?kb_id=${encodeURIComponent(target)}`, {method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({query:q, limit:20, tenant_id:tenant(), wait:true})});
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    toast(d.message || '同步完成');
    loadDocs(); loadLibs(); if (curLib) loadLibDocs();
  } catch (e) { toast('同步失败：' + String(e.message).slice(0,140)); }
  finally { btn.disabled = false; btn.textContent = '同步'; }
}

async function connectSource(name) {
  try {
    const r = await fetch(`${API}/external/${name}/oauth/url?tenant_id=${encodeURIComponent(tenant())}`);
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.statusText);
    const w = window.open(d.url, 'oauth', 'width=560,height=720');
    toast('请在弹出的窗口登录并授权');
    let n = 0;
    const timer = setInterval(async () => {
      n++;
      try {
        const s = await (await fetch(`${API}/external/${name}/oauth/status?tenant_id=${encodeURIComponent(tenant())}`)).json();
        if (s.connected) {
          clearInterval(timer); toast('已连接：' + (s.account_name || '账号')); loadSources();
        }
      } catch (e) { /* 忽略轮询错误 */ }
      if (n > 60 || (w && w.closed && n > 2)) { clearInterval(timer); loadSources(); }
    }, 2000);
  } catch (e) { toast('发起授权失败：' + e.message.slice(0, 120)); }
}

async function disconnectSource(name) {
  if (!confirm(`确定断开「${name}」的账号授权吗？断开后将无法再拉取该账号的知识库。`)) return;
  const r = await fetch(`${API}/external/${name}/oauth?tenant_id=${encodeURIComponent(tenant())}`, {method:'DELETE'});
  if (r.status === 204) { toast('已断开授权'); if (selectedSource === name) selectedSource = null; loadSources(); }
  else toast('断开失败');
}

window.addEventListener('message', e => {
  if (e.data && e.data.type === 'external-oauth-done') {
    loadSources();
    if (e.data.ok) toast('授权完成');
  }
});

// ---------- 文件查看与编辑 ----------
async function openEditor(doc) {
  try {
    const r = await fetch(`${API}/documents/${doc.id}/content?tenant_id=${encodeURIComponent(tenant())}`);
    if (!r.ok) throw new Error(await r.text());
    const d = await r.json();
    editingDoc = d;
    $('editorTitle').textContent = d.filename;
    $('editorTag').textContent = d.editable ? '可修改' : '只读';
    $('editorText').value = d.content;
    $('editorText').readOnly = !d.editable;
    $('editorSave').style.display = d.editable ? '' : 'none';
    const note = $('editorNote');
    if (!d.editable) { note.textContent = d.editable_reason || '该格式不支持在线修改'; note.style.display = 'block'; }
    else { note.style.display = 'none'; }
    $('editorMask').classList.add('show');
  } catch (e) { toast('打开文件失败：' + e.message.slice(0, 120)); }
}
function closeEditor() { $('editorMask').classList.remove('show'); editingDoc = null; }
async function saveEditor() {
  if (!editingDoc || !editingDoc.editable) return;
  const next = $('editorText').value;
  if (next === editingDoc.content) { toast('内容没有变化'); closeEditor(); return; }
  if (!confirm(`确定修改「${editingDoc.filename}」并重新入库吗？\n\n修改会覆盖原文件，并重建该文档的全部分块与向量索引。此操作不可撤销。`)) return;
  const btn = $('editorSave'); btn.disabled = true; btn.textContent = '保存中…';
  try {
    const r = await adminFetch(`${API}/documents/${editingDoc.id}/content`, {
      method:'PUT', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({content:next, tenant_id:tenant(), expected_sha256:editingDoc.sha256})
    });
    if (!r.ok) { const e = await r.json().catch(()=>({detail:r.statusText})); throw new Error(e.detail || r.statusText); }
    const d = await r.json();
    toast(d.message || '已保存并重新入库');
    closeEditor();
    loadDocs(); loadConversations(); loadMemories($('memoryQuery').value.trim());
  } catch (e) { toast('保存失败：' + e.message.slice(0, 160)); }
  finally { btn.disabled = false; btn.textContent = '保存并重新入库'; }
}

// ---------- 记忆回溯 ----------
async function loadMemories(query) {
  try {
    const url = query
      ? `${API}/conversations/memories/search`
      : `${API}/conversations/memories/list?tenant_id=${encodeURIComponent(tenant())}&limit=100`;
    const opts = query ? {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({query, tenant_id:tenant(), top_k:30})} : {};
    const items = await (await fetch(url, opts)).json();
    const list = $('memoryList'); list.innerHTML = '';
    if (!items.length) {
      list.innerHTML = `<div class="empty-list">${query?'没有匹配的记忆':'还没有长期记忆<br>多聊几轮后会自动沉淀'}</div>`;
      return;
    }
    items.forEach(m => {
      const el = document.createElement('div'); el.className = 'item';
      if (anchorMemory && anchorMemory.id === m.id) el.classList.add('anchored');
      el.innerHTML = `<div class="name">${escapeHtml(m.content)}</div>
        <div class="sub"><span class="tag">记忆</span>${m.score!==undefined?'相关度 '+Number(m.score).toFixed(3):''}
        <span class="revisit">${anchorMemory&&anchorMemory.id===m.id?'✓ 已选中':'↗ 二次提问'}</span></div>`;
      el.onclick = () => setAnchor({id:m.id, content:m.content});
      list.appendChild(el);
    });
  } catch (e) { toast('加载记忆失败'); }
}
function setAnchor(mem) {
  anchorMemory = mem;
  $('anchorBar').classList.add('show');
  $('anchorText').textContent = mem.content;
  $('question').placeholder = '基于这条记忆，你想问什么？';
  loadMemories($('memoryQuery').value.trim());
}
function clearAnchor() {
  anchorMemory = null;
  $('anchorBar').classList.remove('show');
  $('question').placeholder = '输入问题，例如：差旅住宿标准是多少？';
  loadMemories($('memoryQuery').value.trim());
}

// ---------- 历史会话 ----------
async function loadConversations() {
  try {
    const convs = await (await fetch(`${API}/conversations?tenant_id=${encodeURIComponent(tenant())}`)).json();
    const list = $('convList'); list.innerHTML = '';
    if (!convs.length) { list.innerHTML='<div class="empty-list">还没有历史会话</div>'; return; }
    convs.forEach(c => {
      const el = document.createElement('div'); el.className='item';
      if (currentConv===c.id) el.classList.add('anchored');
      const d = new Date(c.updated_at);
      el.innerHTML = `<div class="name">${escapeHtml(c.title)}</div>
        <div class="sub">${d.toLocaleString('zh-CN')} <span class="revisit">${currentConv===c.id?'✓ 回放中':'↗ 回放'}</span></div>`;
      el.onclick = () => replayConversation(c.id);
      list.appendChild(el);
    });
  } catch (e) { toast('加载会话失败'); }
}
async function replayConversation(id) {
  try {
    const detail = await (await fetch(`${API}/conversations/${id}?tenant_id=${encodeURIComponent(tenant())}`)).json();
    currentConv = id;
    $('messages').innerHTML = '';
    detail.messages.forEach(m => addMessage(m.role, m.content, null, null));
    if (!detail.messages.length) $('messages').innerHTML = '<div class="empty">该会话暂无消息</div>';
    $('question').placeholder = '继续这个会话…';
    loadConversations();
    toast(`已回放会话：${detail.conversation.title}`);
  } catch (e) { toast('回放失败'); }
}
function newChat() {
  currentConv = null; clearAnchor();
  $('messages').innerHTML = `<div class="empty" id="emptyState"><h2>新会话</h2><div>上传文档后开始提问，或从左侧回溯记忆</div></div>`;
  $('question').placeholder = '输入问题，例如：差旅住宿标准是多少？';
}

// ---------- 问答 ----------
function addMessage(role, text, anchorText, sources) {
  const empty = $('emptyState'); if (empty) empty.remove();
  const el = document.createElement('div'); el.className = 'msg ' + role;
  let html = `<div class="role">${role==='user'?'你':'助手'}</div>`;
  if (anchorText) html += `<div class="anchor-note">基于记忆：${escapeHtml(anchorText)}</div>`;
  html += `<div class="bubble"></div>`;
  el.innerHTML = html;
  el.querySelector('.bubble').textContent = text;
  if (sources && sources.length) {
    const box = document.createElement('div'); box.className='sources';
    box.innerHTML = `<details><summary>参考来源 ${sources.length} 条</summary></details>`;
    const det = box.querySelector('details');
    sources.forEach(s => {
      const it = document.createElement('div'); it.className='source-item';
      it.innerHTML = `<b>[${s.index}]</b> ${escapeHtml(s.filename)} · 分块 ${s.ordinal}`;
      det.appendChild(it);
    });
    el.appendChild(box);
  }
  $('messages').appendChild(el);
  $('messages').scrollTop = $('messages').scrollHeight;
  return el;
}

async function ask() {
  if (busy) return;
  const q = $('question').value.trim(); if (!q) return;
  busy = true; $('askBtn').disabled = true;
  const usedAnchor = anchorMemory ? anchorMemory.content : null;
  addMessage('user', q, usedAnchor, null);
  $('question').value = '';
  const answerEl = addMessage('assistant', '');
  const bubble = answerEl.querySelector('.bubble');

  const body = { query:q, top_k:8, tenant_id:tenant(), include_sources:true };
  if (currentConv) body.conversation_id = currentConv;
  if (anchorMemory) body.anchor_memory_id = anchorMemory.id;

  try {
    const resp = await fetch(`${API}/query/ask/stream`, {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    if (!resp.ok) throw new Error(await resp.text());
    const reader = resp.body.getReader(), decoder = new TextDecoder();
    let buffer='', answer='';
    while (true) {
      const {done, value} = await reader.read(); if (done) break;
      buffer += decoder.decode(value, {stream:true});
      let idx;
      while ((idx=buffer.indexOf('\n\n'))!==-1) {
        const chunk=buffer.slice(0,idx); buffer=buffer.slice(idx+2);
        let event='', data='';
        for (const line of chunk.split('\n')) {
          if (line.startsWith('event: ')) event=line.slice(7);
          if (line.startsWith('data: ')) data=line.slice(6);
        }
        if (event==='sources') {
          const info=JSON.parse(data);
          if (info.conversation_id) currentConv=info.conversation_id;
          if (info.sources&&info.sources.length) {
            const box=document.createElement('div'); box.className='sources';
            box.innerHTML=`<details><summary>参考来源 ${info.sources.length} 条 · 召回 ${info.retrieved} 条</summary></details>`;
            const det=box.querySelector('details');
            info.sources.forEach(s=>{
              const it=document.createElement('div'); it.className='source-item';
              it.innerHTML=`<b>[${s.index}]</b> ${escapeHtml(s.filename)} · 分块 ${s.ordinal} · 相关度 ${Number(s.score).toFixed(4)}`;
              det.appendChild(it);
            });
            answerEl.appendChild(box);
          }
        } else if (event==='delta' && data!=='[DONE]') {
          answer+=data; bubble.textContent=answer;
          $('messages').scrollTop=$('messages').scrollHeight;
        }
      }
    }
    if (!answer) bubble.textContent='（未返回内容）';
    loadConversations(); loadMemories($('memoryQuery').value.trim());
  } catch (e) { bubble.textContent='请求失败：'+e.message.slice(0,200); }
  finally { busy=false; $('askBtn').disabled=false; }
}

// ---------- 知识库与授权 ----------
// 在某个知识库下直接增删文档（PDF/DOCX/TXT/MD 等）
async function loadKbDocs(kb, box) {
  box.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const r = await fetch(`${API}/documents?tenant_id=${encodeURIComponent(tenant())}&kb_id=${encodeURIComponent(kb.id)}&limit=200`);
    if (!r.ok) throw new Error(await r.text());
    const docs = await r.json();
    box.innerHTML = `<div class="hd"><button class="kbAdd" type="button">＋ 上传文件</button>
      <input type="file" class="kbFile" multiple accept=".pdf,.docx,.doc,.txt,.md,.html,.htm">
      <span style="color:var(--muted);font-size:10px">支持 PDF / Word / 文本等，上传即入库</span></div>` +
      (docs.length ? '' : '<div class="empty">该知识库还没有文档</div>') +
      docs.map(d => {
        const off = d.is_enabled === false;
        return `<div class="doc"><span class="status ${d.status}">${d.status}</span>
          <span class="fname" title="${escapeHtml(d.filename)}">${escapeHtml(d.filename)}</span>
          ${off ? '<span style="color:var(--err);font-size:10px">已下架</span>' : ''}
          <span class="del" title="删除" style="cursor:pointer">✕</span></div>`;
      }).join('');
    box.querySelector('.kbAdd').onclick = () => box.querySelector('.kbFile').click();
    box.querySelector('.kbFile').onchange = e => {
      const files = Array.from(e.target.files); e.target.value = '';
      if (files.length) uploadToKb(kb, files, box);
    };
    box.querySelectorAll('.doc').forEach((row, i) => {
      row.querySelector('.del').onclick = () => deleteKbDoc(docs[i], kb, box);
    });
  } catch (e) { box.innerHTML = `<div class="empty">加载失败：${escapeHtml(e.message.slice(0, 80))}</div>`; }
}

async function uploadToKb(kb, files, box) {
  const fd = new FormData();
  for (const f of files) fd.append('files', f);
  fd.append('tenant_id', tenant());
  fd.append('kb_id', kb.id);
  fd.append('wait', 'false');
  toast(`正在上传 ${files.length} 个文件到「${kb.name}」…`);
  try {
    const r = await adminFetch(`${API}/documents/upload`, {method:'POST', body:fd});
    if (!r.ok) throw new Error(await r.text());
    toast('上传成功，后台摄取中');
    loadKbDocs(kb, box);
    let n = 0; const t = setInterval(async () => {
      if (box.style.display === 'none') { clearInterval(t); return; }
      await loadKbDocs(kb, box); if (++n > 20) clearInterval(t);
    }, 2000);
  } catch (e) { toast('上传失败：' + e.message.slice(0, 100)); }
}

async function deleteKbDoc(doc, kb, box) {
  if (!confirm(`从「${kb.name}」删除「${doc.filename}」及全部分块？`)) return;
  try {
    const r = await adminFetch(`${API}/documents/${doc.id}?tenant_id=${encodeURIComponent(tenant())}`, {method:'DELETE'});
    if (r.status !== 204) throw new Error(await r.text());
    toast('已删除'); loadKbDocs(kb, box); loadDocs();
  } catch (e) { toast('删除失败：' + e.message.slice(0, 100)); }
}

async function loadKbPanel() {
  await loadKbs();
  const kbs = kbCache;
  const list = $('kbList'); list.innerHTML = '';
  if (!kbs.length) { list.innerHTML = emptyRow('还没有知识库'); }
  kbs.forEach(k => {
    const el = document.createElement('div'); el.className = 'item';
    el.innerHTML = `<div class="name">${escapeHtml(k.name)} <span style="color:var(--muted);font-size:11px">${escapeHtml(k.id)}</span></div>
      <div class="sub">${escapeHtml(k.description || '无描述')}
      <span class="kbdoc" style="margin-left:8px;color:var(--accent);cursor:pointer">文档 ▾</span>
      <span class="tog" style="margin-left:8px;color:${k.is_enabled?'var(--ok)':'var(--err)'}">${k.is_enabled?'启用中':'已停用'}</span></div>
      <div class="kbdocs" style="display:none"></div>`;
    el.querySelector('.tog').onclick = async () => {
      const next = !k.is_enabled;
      if (!confirm(`${next?'启用':'停用'}「${k.name}」？${next?'':'其下所有文档将立即不可检索。'}`)) return;
      try {
        const r = await adminFetch(`${API}/kb/${encodeURIComponent(k.id)}/enabled?enabled=${next}&tenant_id=${encodeURIComponent(tenant())}`, {method:'PUT'});
        if (!r.ok) throw new Error(await r.text());
        toast(next ? '已启用' : '已停用'); loadKbPanel();
      } catch (e) { toast('操作失败：' + e.message.slice(0, 100)); }
    };
    const docsBox = el.querySelector('.kbdocs');
    const kbdocBtn = el.querySelector('.kbdoc');
    kbdocBtn.onclick = e => {
      e.stopPropagation();
      const opening = docsBox.style.display === 'none';
      docsBox.style.display = opening ? '' : 'none';
      kbdocBtn.textContent = opening ? '文档 ▴' : '文档 ▾';
      if (opening) loadKbDocs(k, docsBox);
    };
    list.appendChild(el);
  });

  // 权限矩阵：行=用户，列=知识库
  let users = [], grants = [];
  try {
    users = await (await fetch(`${API}/kb/users?tenant_id=${encodeURIComponent(tenant())}`)).json();
    grants = await (await fetch(`${API}/kb/grants?tenant_id=${encodeURIComponent(tenant())}`)).json();
  } catch (e) { /* 空矩阵 */ }
  const has = new Set(grants.map(g => g.user_id + '\u0000' + g.kb_id));
  const box = $('grantMatrix'); box.innerHTML = '';
  if (!users.length || !kbs.length) { box.innerHTML = emptyRow('先建知识库和用户'); return; }
  const head = document.createElement('div');
  head.className = 'mini-row';
  head.innerHTML = '<span class="nm" style="color:var(--muted)">用户 \\ 知识库</span>' +
    kbs.map(k => `<span class="tag2" title="${escapeHtml(k.name)}">${escapeHtml(k.id)}</span>`).join('');
  box.appendChild(head);
  users.forEach(u => {
    const row = document.createElement('div');
    row.className = 'mini-row';
    row.innerHTML = `<span class="nm">${escapeHtml(u.display_name || u.user_id)}
      <span style="color:var(--muted);font-size:10px">${escapeHtml(u.user_id)}</span></span>` +
      kbs.map(k => {
        const on = has.has(u.user_id + '\u0000' + k.id);
        return `<span class="tag2" data-u="${escapeHtml(u.user_id)}" data-k="${escapeHtml(k.id)}"
          style="cursor:pointer;color:${on?'var(--ok)':'var(--border)'}">${on?'●':'○'}</span>`;
      }).join('');
    row.querySelectorAll('[data-u]').forEach(cell => {
      cell.onclick = () => toggleGrant(cell.dataset.u, cell.dataset.k);
    });
    box.appendChild(row);
  });
}

async function toggleGrant(userId, kbId) {
  const on = confirm(`给 ${userId} 授权「${kbName(kbId)}」？\n确定=授权，取消=撤销`);
  const body = JSON.stringify({ tenant_id: tenant(), user_id: userId, kb_id: kbId });
  try {
    const r = on
      ? await adminFetch(`${API}/kb/grant`, {method:'POST', headers:{'Content-Type':'application/json'}, body})
      : await adminFetch(`${API}/kb/revoke`, {method:'DELETE', headers:{'Content-Type':'application/json'}, body});
    if (!r.ok && r.status !== 204) throw new Error(await r.text());
    toast(on ? '已授权' : '已撤销');
    loadKbPanel();
  } catch (e) { toast('操作失败：' + e.message.slice(0, 100)); }
}

async function createKb() {
  const id = $('newKbId').value.trim(), name = $('newKbName').value.trim();
  if (!id || !name) { toast('id 和名称都要填'); return; }
  try {
    const r = await adminFetch(`${API}/kb/create`, {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({tenant_id: tenant(), id, name, description: $('newKbDesc').value.trim()})});
    if (!r.ok) throw new Error(await r.text());
    $('newKbId').value = $('newKbName').value = $('newKbDesc').value = '';
    toast('已创建'); loadKbPanel();
  } catch (e) { toast('创建失败：' + e.message.slice(0, 100)); }
}

async function addUser() {
  const uid = $('newUserId').value.trim();
  if (!uid) { toast('填个用户 id'); return; }
  try {
    const r = await adminFetch(`${API}/kb/users`, {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({tenant_id: tenant(), user_id: uid, display_name: uid})});
    if (!r.ok) throw new Error(await r.text());
    $('newUserId').value = '';
    toast('已添加'); loadKbPanel();
  } catch (e) { toast('添加失败：' + e.message.slice(0, 100)); }
}

// ---------- 运行时参数 ----------
let paramItems = [];
const SCOPE_TITLE = {retrieval: '检索', generation: '生成 · 防延伸', memory: '记忆'};

async function loadParams() {
  try {
    const res = await adminFetch(`${API}/admin/settings?tenant_id=${encodeURIComponent(tenant())}`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const d = await res.json();
    paramItems = d.items;
    renderParams();
    renderAudit(d.audit);
  } catch (e) {
    if (e.message !== 'unauthorized') toast('参数加载失败：' + e.message);
  }
}

function renderParams() {
  const groups = {};
  paramItems.forEach(p => { (groups[p.scope] = groups[p.scope] || []).push(p); });
  const html = Object.keys(SCOPE_TITLE).filter(s => groups[s]).map(scope => {
    const items = groups[scope].map(p => {
      const badge = p.overridden ? '<span class="badge">已改</span>' : '';
      let control = '';
      if (p.kind === 'bool') {
        control = `<label class="sw"><input type="checkbox" data-key="${p.key}" ${p.value?'checked':''}> 开启</label>`;
      } else if (p.key === 'strictness') {
        const names = ['自由', '宽松', '严格', '只复述'];
        control = '<div class="seg">' + names.map((n, i) =>
          `<button data-key="${p.key}" data-v="${i}" class="${Number(p.value)===i?'on':''}">${i} ${n}</button>`).join('') + '</div>';
      } else {
        const step = p.kind === 'int' ? 1 : 0.01;
        control = `<input type="range" data-key="${p.key}" min="${p.min}" max="${p.max}" step="${step}" value="${p.value}">
          <div class="rng"><span>${p.min}</span><span>${p.max}</span></div>
          <div class="row2" style="margin-top:4px"><input type="number" data-key="${p.key}" min="${p.min}" max="${p.max}" step="${step}" value="${p.value}">
          <span style="font-size:11px;color:var(--muted)">默认 ${p.default}</span></div>`;
      }
      return `<div class="param" data-key="${p.key}">
        <div class="param-head"><span class="lb">${escapeHtml(p.label)}</span>${badge}
          <span class="val" data-val="${p.key}">${p.value}</span></div>
        <div class="hp">${escapeHtml(p.help)}</div>
        ${control}</div>`;
    }).join('');
    return `<div class="panel-box" style="margin-bottom:12px">
      <h3>${SCOPE_TITLE[scope]}</h3>${items}</div>`;
  }).join('');
  $('paramGroups').innerHTML = html;

  // 滑块与数字框双向同步
  $('paramGroups').querySelectorAll('input[type=range]').forEach(r => {
    r.oninput = () => {
      const num = $('paramGroups').querySelector(`input[type=number][data-key="${r.dataset.key}"]`);
      if (num) num.value = r.value;
      const v = $('paramGroups').querySelector(`[data-val="${r.dataset.key}"]`);
      if (v) v.textContent = r.value;
    };
  });
  $('paramGroups').querySelectorAll('input[type=number]').forEach(n => {
    n.oninput = () => {
      const rng = $('paramGroups').querySelector(`input[type=range][data-key="${n.dataset.key}"]`);
      if (rng) rng.value = n.value;
      const v = $('paramGroups').querySelector(`[data-val="${n.dataset.key}"]`);
      if (v) v.textContent = n.value;
    };
  });
  $('paramGroups').querySelectorAll('.seg button').forEach(b => {
    b.onclick = () => {
      $('paramGroups').querySelectorAll(`.seg button[data-key="${b.dataset.key}"]`)
        .forEach(x => x.classList.toggle('on', x === b));
      const v = $('paramGroups').querySelector(`[data-val="${b.dataset.key}"]`);
      if (v) v.textContent = b.dataset.v;
    };
  });
}

function renderAudit(rows) {
  $('paramAudit').innerHTML = (rows && rows.length)
    ? rows.map(r => `<div class="audit-row"><span class="k2">${escapeHtml(r.key)}</span>
        <span>${r.old_value === null || r.old_value === undefined ? '—' : escapeHtml(JSON.stringify(r.old_value))}
        → ${r.new_value === null || r.new_value === undefined ? '默认' : escapeHtml(JSON.stringify(r.new_value))}</span>
        <span class="t2">${r.changed_at.slice(5, 16).replace('T', ' ')}</span></div>`).join('')
    : emptyRow('还没有改动记录');
}

function collectParams() {
  const out = {};
  $('paramGroups').querySelectorAll('input[type=checkbox][data-key]').forEach(c => { out[c.dataset.key] = c.checked; });
  $('paramGroups').querySelectorAll('input[type=number][data-key]').forEach(n => {
    const spec = paramItems.find(p => p.key === n.dataset.key);
    out[n.dataset.key] = spec && spec.kind === 'int' ? parseInt(n.value, 10) : parseFloat(n.value);
  });
  const seg = $('paramGroups').querySelector('.seg button.on');
  if (seg) out[seg.dataset.key] = parseInt(seg.dataset.v, 10);
  return out;
}

async function saveParams() {
  const values = collectParams();
  try {
    const res = await adminFetch(`${API}/admin/settings`, {method:'PUT', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({tenant_id: tenant(), values})});
    const d = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(d.detail || ('HTTP ' + res.status));
    paramItems = d.items; renderParams(); renderAudit(d.audit);
    toast(d.message || '已保存');
  } catch (e) { toast('保存失败：' + e.message.slice(0, 120)); }
}

async function resetParams() {
  if (!confirm('恢复该租户全部参数为 .env 默认值？')) return;
  try {
    const res = await adminFetch(`${API}/admin/settings?tenant_id=${encodeURIComponent(tenant())}`, {method:'DELETE'});
    const d = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(d.detail || ('HTTP ' + res.status));
    paramItems = d.items; renderParams(); renderAudit(d.audit);
    toast(d.message || '已恢复默认');
  } catch (e) { toast('恢复失败：' + e.message.slice(0, 120)); }
}

async function previewPrompt() {
  const box = $('promptBox');
  if (box.style.display !== 'none') { box.style.display = 'none'; return; }
  const level = collectParams().strictness;
  try {
    const res = await adminFetch(`${API}/admin/settings/preview-prompt?tenant_id=${encodeURIComponent(tenant())}` +
      (level !== undefined ? '&strictness=' + level : ''));
    const d = await res.json();
    $('promptText').textContent = '防延伸强度 ' + d.strictness + '\n\n' + d.system_prompt;
    box.style.display = '';
  } catch (e) { toast('读取提示词失败'); }
}

// ---------- 事件绑定 ----------
function selectTab(name) {
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.dataset.tab === name));
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  const panel = $('panel-' + name);
  if (panel) panel.classList.add('active');
  // 概览是宽屏看板：只让出对话区，左侧导航(tab)必须保留，否则进概览后无法切到别的标签页
  const isOverview = name === 'overview';
  document.querySelector('aside').classList.toggle('slim', isOverview);
  document.querySelector('.chat').style.display = isOverview ? 'none' : 'flex';
  if (isOverview) loadOverview();
  if (name === 'docs') loadKbs();
  if (name === 'kb') loadKbPanel();
  if (name === 'params') loadParams();
  if (name === 'external') { loadSources(); loadLibs(); }
  if (name === 'memories') loadMemories($('memoryQuery').value.trim());
  if (name === 'convs') loadConversations();
}

document.querySelectorAll('.tab').forEach(tab => {
  tab.onclick = () => selectTab(tab.dataset.tab);
});
$('uploadZone').onclick = () => $('fileInput').click();
$('fileInput').onchange = e => { upload(Array.from(e.target.files)); e.target.value=''; };
$('uploadZone').ondragover = e => { e.preventDefault(); $('uploadZone').classList.add('drag'); };
$('uploadZone').ondragleave = () => $('uploadZone').classList.remove('drag');
$('uploadZone').ondrop = e => { e.preventDefault(); $('uploadZone').classList.remove('drag'); upload(Array.from(e.dataTransfer.files)); };
$('externalPreviewBtn').onclick = previewExternal;
$('externalSyncBtn').onclick = syncExternal;
$('externalQuery').onkeydown = e => { if (e.key==='Enter') previewExternal(); };
$('newLibBtn').onclick = createLib;
$('libSyncBtn').onclick = syncLib;
$('libEditBtn').onclick = editLib;
$('libDelBtn').onclick = deleteLib;
$('memorySearchBtn').onclick = () => loadMemories($('memoryQuery').value.trim());
$('memoryQuery').onkeydown = e => { if (e.key==='Enter') loadMemories($('memoryQuery').value.trim()); };
$('anchorClear').onclick = clearAnchor;
$('editorClose').onclick = closeEditor;
$('editorCancel').onclick = closeEditor;
$('editorSave').onclick = saveEditor;
$('editorMask').onclick = e => { if (e.target === $('editorMask')) closeEditor(); };
$('newChatBtn').onclick = newChat;
$('askBtn').onclick = ask;
$('question').onkeydown = e => { if (e.key==='Enter' && !e.shiftKey) { e.preventDefault(); ask(); } };
$('tenant').onchange = () => { loadDocs(); loadMemories(); loadConversations(); loadKbs(); };
$('createKbBtn').onclick = createKb;
$('addUserBtn').onclick = addUser;
$('saveParamsBtn').onclick = saveParams;
$('resetParamsBtn').onclick = resetParams;
$('previewPromptBtn').onclick = previewPrompt;

// ---------- 管理端登录 ----------
const TOKEN_KEY = 'rag_admin_token';
let adminToken = sessionStorage.getItem(TOKEN_KEY) || '';

async function adminFetch(url, opts) {
  const o = opts || {};
  o.headers = Object.assign({}, o.headers || {}, adminToken ? { Authorization: 'Bearer ' + adminToken } : {});
  const res = await fetch(url, o);
  if (res.status === 401) { showLogin('登录已过期，请重新进入'); throw new Error('unauthorized'); }
  return res;
}

function showLogin(msg) {
  adminToken = ''; sessionStorage.removeItem(TOKEN_KEY);
  $('loginMask').classList.remove('hidden');
  $('loginErr').textContent = msg || '';
}

function enterAdmin(passwordless) {
  $('loginMask').classList.add('hidden');
  $('loginHint').textContent = passwordless
    ? '当前为免密模式，直接进入即可管理知识库。'
    : '请输入管理密码。';
  $('loginPassword').style.display = passwordless ? 'none' : 'block';
  checkHealth(); loadDocs(); loadConversations(); loadKbs(); selectTab('overview');
}

async function postLogin(password) {
  const res = await fetch(API + '/admin/login', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ password: password || '' })
  });
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, data };
}

async function doLogin() {
  const btn = $('loginBtn');
  btn.disabled = true; $('loginErr').textContent = '';
  try {
    const { ok, data } = await postLogin($('loginPassword').value);
    if (!ok) { $('loginErr').textContent = data.detail || '登录失败'; return; }
    adminToken = data.token;
    sessionStorage.setItem(TOKEN_KEY, adminToken);
    $('loginPassword').value = '';
    enterAdmin(data.passwordless);
  } catch (e) {
    $('loginErr').textContent = '连不上服务，确认后端已启动（./start.sh）';
  } finally { btn.disabled = false; }
}

async function boot() {
  // 已有 token 直接验一次，省掉重复登录
  if (adminToken) {
    try {
      const res = await adminFetch(API + '/admin/session');
      if (res.ok) { const d = await res.json(); enterAdmin(d.passwordless); return; }
    } catch (e) { /* 落到下面的登录页 */ }
  }
  // 探一次空密码：能过就是免密模式，顺便拿到 token
  try {
    const { ok, data } = await postLogin('');
    if (ok) {
      adminToken = data.token;
      sessionStorage.setItem(TOKEN_KEY, adminToken);
      $('loginHint').textContent = '当前为免密模式，直接进入即可管理知识库。';
      $('loginPassword').style.display = 'none';
    } else {
      $('loginHint').textContent = '请输入管理密码。';
      $('loginPassword').style.display = 'block';
    }
  } catch (e) {
    $('loginErr').textContent = '连不上服务，确认后端已启动（./start.sh）';
  }
}

// ---------- 概览看板 ----------
const PALETTE = ['#5b8cff', '#a371f7', '#3fb950', '#d29922', '#f85149', '#39c5cf', '#8b93a3'];

function fmtBytes(n) {
  n = Number(n) || 0;
  if (!n) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB']; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(i ? 1 : 0) + ' ' + u[i];
}

function renderCards(c) {
  const cards = [
    ['文档', c.documents, '就绪 ' + c.ready + ' · 失败 ' + c.failed],
    ['分块', c.chunks, '向量已入库'],
    ['提问', c.questions, '消息 ' + c.messages + ' 条'],
    ['会话', c.conversations, '可回放'],
    ['长期记忆', c.memories, '跨会话事实'],
    ['存储', fmtBytes(c.total_bytes), '原始文件体积'],
  ];
  $('statCards').innerHTML = cards.map(([k, v, s]) =>
    '<div class="card"><div class="k">' + k + '</div><div class="v">' + v +
    '</div><div class="s">' + s + '</div></div>').join('');
}

function renderDonut(el, data) {
  const total = data.reduce((s, d) => s + d.count, 0);
  if (!total) { el.innerHTML = '<div style="color:var(--muted);font-size:12px">还没有文档</div>'; return; }
  const size = 160, r = 58, cx = size / 2, cy = size / 2, sw = 16, C = 2 * Math.PI * r;
  let offset = 0, arcs = '';
  data.forEach((d, i) => {
    const len = C * d.count / total;
    arcs += '<circle cx="' + cx + '" cy="' + cy + '" r="' + r + '" fill="none" stroke="' +
      PALETTE[i % PALETTE.length] + '" stroke-width="' + sw + '" stroke-dasharray="' +
      len.toFixed(2) + ' ' + (C - len).toFixed(2) + '" stroke-dashoffset="' + (-offset).toFixed(2) +
      '" transform="rotate(-90 ' + cx + ' ' + cy + ')"/>';
    offset += len;
  });
  const legend = data.map((d, i) =>
    '<span><i style="background:' + PALETTE[i % PALETTE.length] + '"></i>' +
    escapeHtml(d.ext) + ' ' + d.count + '</span>').join('');
  el.innerHTML = '<div style="display:flex;align-items:center;gap:20px;flex-wrap:wrap">' +
    '<svg viewBox="0 0 ' + size + ' ' + size + '" width="' + size + '" height="' + size + '">' + arcs +
    '<text x="' + cx + '" y="' + (cy - 2) + '" text-anchor="middle" fill="var(--text)" font-size="20" font-weight="600">' + total + '</text>' +
    '<text x="' + cx + '" y="' + (cy + 16) + '" text-anchor="middle" fill="var(--muted)" font-size="11">个文件</text></svg>' +
    '<div class="legend" style="flex-direction:column;gap:8px;margin-top:0">' + legend + '</div></div>';
}

function renderBars(el, data) {
  if (!data.length) { el.innerHTML = '<div style="color:var(--muted);font-size:12px">暂无数据</div>'; return; }
  const w = 520, h = 160, padL = 10, padB = 26, padT = 20;
  const max = Math.max(1, Math.max.apply(null, data.map(d => d.count)));
  const bw = (w - padL * 2) / data.length;
  const barW = Math.min(36, bw * 0.5);
  let out = '';
  data.forEach((d, i) => {
    const bh = (h - padB - padT) * d.count / max;
    const x = padL + bw * i + (bw - barW) / 2;
    const y = h - padB - bh;
    out += '<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) +
      '" height="' + Math.max(bh, 2).toFixed(1) + '" rx="3" fill="' + (d.count ? '#5b8cff' : '#2b303b') + '"/>';
    if (d.count) {
      out += '<text x="' + (x + barW / 2).toFixed(1) + '" y="' + (y - 6).toFixed(1) +
        '" text-anchor="middle" fill="var(--muted)" font-size="10">' + d.count + '</text>';
    }
    out += '<text x="' + (padL + bw * i + bw / 2).toFixed(1) + '" y="' + (h - 9) +
      '" text-anchor="middle" fill="var(--muted)" font-size="10">' + d.label + '</text>';
  });
  el.innerHTML = '<svg viewBox="0 0 ' + w + ' ' + h + '" width="100%" height="' + h + '">' + out + '</svg>';
}

function renderJobs(el, c) {
  const rows = [
    ['排队中', c.jobs_queued, '#d29922'],
    ['执行中', c.jobs_running, '#5b8cff'],
    ['失败', c.jobs_failed, '#f85149'],
  ];
  el.innerHTML = rows.map(([k, v, color]) =>
    '<div class="mini-row"><span class="nm">' + k + '</span><span class="tag2" style="color:' +
    (v ? color : 'var(--muted)') + '">' + v + '</span></div>').join('') +
    '<div class="mini-row"><span class="nm">文档就绪 / 失败</span><span class="tag2">' +
    c.ready + ' / ' + c.failed + '</span></div>';
}

function emptyRow(text) {
  return '<div style="color:var(--muted);font-size:12px">' + text + '</div>';
}

async function loadOverview() {
  try {
    const res = await adminFetch(API + '/admin/overview?tenant_id=' + encodeURIComponent(tenant()));
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const d = await res.json();
    renderCards(d.counts);
    renderDonut($('chartTypes'), d.doc_types);
    renderBars($('chartDaily'), d.daily_questions);
    renderJobs($('chartJobs'), d.counts);
    $('recentDocs').innerHTML = d.recent_documents.length
      ? d.recent_documents.map(x =>
          '<div class="mini-row"><span class="nm" title="' + escapeHtml(x.filename) + '">' +
          escapeHtml(x.filename) + '</span><span class="tag2">' + x.chunk_count + ' 块</span></div>').join('')
      : emptyRow('还没有文档');
    $('recentConvs').innerHTML = d.recent_conversations.length
      ? d.recent_conversations.map(x =>
          '<div class="mini-row"><span class="nm">' + escapeHtml(x.title || '未命名') +
          '</span><span class="tag2">' + x.message_count + ' 条 · ' +
          x.created_at.slice(5, 16).replace('T', ' ') + '</span></div>').join('')
      : emptyRow('还没有会话');
  } catch (e) {
    if (e.message !== 'unauthorized') toast('看板加载失败：' + e.message);
  }
}

$('loginBtn').onclick = doLogin;
$('loginPassword').onkeydown = e => { if (e.key === 'Enter') doLogin(); };
$('logoutBtn').onclick = () => showLogin('');

boot();
