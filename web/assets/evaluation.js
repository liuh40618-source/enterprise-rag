const evalApi = `${API}/admin/evaluations`;
let evalTimer;
let evalVersion = 0;
const metric = value => value == null ? '-' : `${(value * 100).toFixed(1)}%`;

$('debugForm').onsubmit = async event => {
  event.preventDefault();
  const kb = $('debugKb').value.trim();
  const search = {tenant_id:$('debugTenant').value, user_id:$('debugUser').value,
    kb_ids:kb ? [kb] : null, top_k:Number($('debugK').value), query:$('debugQuery').value};
  $('debugHits').replaceChildren();
  $('debugRun').disabled = true;
  $('debugStatus').textContent = '检索中';
  const start = performance.now();
  try {
    const hits = await evaluationRequest(`${API}/query/search`, {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(search)});
    $('debugStatus').textContent = `${hits.length} 条命中 · ${Math.round(performance.now() - start)} ms`;
    for (const hit of hits) {
      const row = $('debugHits').insertRow();
      const entry = document.createElement('details');
      const title = document.createElement('summary');
      title.textContent = `${hit.kb_name} · ${hit.filename} · 分块 ${hit.ordinal + 1}`;
      entry.append(title, hit.content);
      row.insertCell().append(entry);
      for (const value of [hit.vector_score, hit.text_score, hit.score]) {
        row.insertCell().textContent = value == null ? '-' : value.toFixed(5);
      }
      row.insertCell().textContent = hit.fusion_position ?? '-';
      row.insertCell().textContent = hit.rerank_position ?? '-';
    }
  } catch (e) { $('debugStatus').textContent = e.message; }
  finally { $('debugRun').disabled = false; }
};

function openEvaluations() {
  $('evalTenant').value = tenant();
  if (!$('evalCases').value) {
    $('evalCases').value = JSON.stringify([
      {query:'一线城市住宿每晚最多报多少？', documents:['差旅制度.md'], reference:'每晚 800 元', keywords:['800']},
      {query:'公司今年的海外上市日期是什么时候？', refuse:true}
    ], null, 2);
    $('evalEdit').open = true;
  }
  refreshEvaluations();
}

function downloadEvaluation(value, filename) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], {type:'application/json'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function readCases() {
  const cases = JSON.parse($('evalCases').value);
  if (!Array.isArray(cases) || !cases.length || cases.length > 100) throw Error('题集应为 1 至 100 条问题的 JSON 数组');
  return cases;
}

async function evaluationRequest(url, options) {
  const res = await adminFetch(url, options);
  const value = await res.json();
  if (!res.ok) {
    const d = value.detail;
    throw Error(Array.isArray(d) ? d.map(x => `${x.loc.join('.')} ${x.msg}`).join(' / ') : d || '评测请求失败');
  }
  return value;
}

async function refreshEvaluations() {
  clearTimeout(evalTimer);
  const version = ++evalVersion;
  const scope = `?tenant_id=${encodeURIComponent($('evalTenant').value)}`;
  $('evalHistory').replaceChildren();
  $('evalDetail').replaceChildren();
  async function load() {
    if (version !== evalVersion || !$('panel-eval').classList.contains('active')) return;
    try {
      const jobs = await evaluationRequest(evalApi + scope);
      if (version !== evalVersion) return;
      const pending = jobs.filter(j => ['queued','running'].includes(j.status));
      $('evalStatus').textContent = !jobs.length ? '暂无评测记录' : pending.length ? `${pending.length} 个任务等待或执行中` : `最近 ${jobs.length} 次评测`;
      $('evalHistory').replaceChildren();
      for (const job of jobs) {
        const row = $('evalHistory').insertRow();
        const link = document.createElement('button');
        link.textContent = `${job.name} · ${job.dataset_hash?.slice(0,8) || '...'}`;
        link.onclick = async () => {
          try {
            const data = await evaluationRequest(`${evalApi}/${job.id}${scope}`);
            if (version === evalVersion) renderEvaluation(data);
          } catch (e) { toast(e.message); }
        };
        row.insertCell().append(link);
        const s = job.summary || {};
        const status = {queued:'排队中',running:'执行中',failed:'失败',done:`${s.errors} / ${s.total}`};
        const values = [new Date(job.created_at).toLocaleString('zh-CN'), job.ranking === 'rrf' ? 'RRF' : '精排',
          job.answers === 'true' ? '问答' : '检索', metric(s.recall_at_5), s.mrr ?? '-',
          metric(s.citation_accuracy), metric(s.citation_coverage), metric(s.keyword_coverage), metric(s.refusal_accuracy),
          s.p95_ms == null ? '-' : `${s.p95_ms} ms`, s.fallbacks ?? '-', status[job.status]];
        for (const v of values) row.insertCell().textContent = v;
        if (s.errors || job.status === 'failed') row.lastChild.className = 'issue';
      }
      if (pending.length) evalTimer = setTimeout(load, 3500);
    } catch (e) { $('evalStatus').textContent = e.message; }
  }
  await load();
}

function renderEvaluation({batch, report}) {
  const box = $('evalDetail');
  box.replaceChildren();
  const reuse = document.createElement('button');
  reuse.className = 'btn-ghost';
  reuse.textContent = '载入题集与参数';
  reuse.onclick = () => {
    $('evalName').value = batch.name;
    $('evalUser').value = batch.user_id;
    $('evalK').value = batch.top_k;
    $('evalAnswers').checked = batch.answers;
    $('evalRank').value = batch.ranking;
    $('evalCases').value = JSON.stringify(batch.cases, null, 2);
    $('evalEdit').open = true;
    $('evalName').focus();
  };
  box.append(reuse);
  if (!report) return;
  const save = document.createElement('button');
  save.textContent = '导出报告';
  save.onclick = () => downloadEvaluation(report, `${batch.name}-${batch.ranking}.json`);
  box.append(save);
  report.rows.forEach((row, i) => {
    const details = document.createElement('details');
    const title = document.createElement('summary');
    const metrics = Object.entries(row.metrics || {});
    const failed = row.error || row.rerank_fallback || metrics.some(([,v]) => v < 1);
    if (failed) title.className = 'issue';
    title.textContent = `${i+1}. ${row.query} · ${row.ms} ms${failed ? ' · 需复核' : ''}`;
    const body = document.createElement('pre');
    body.textContent = [row.error, row.rerank_fallback && '精排未生效，已回退 RRF', `参考答案　${batch.cases[i].reference || (batch.cases[i].refuse ? '应拒答' : '-')}`,
      `目标文档　${batch.cases[i].documents.join('、') || '-'}`,
      `实际排名　${row.files?.join(' → ') || '-'}`, row.answer, metrics.map(([k,v]) => `${k} ${v.toFixed(3)}`).join('   ')].filter(Boolean).join('\n');
    details.append(title, body);
    box.append(details);
  });
}

$('evalTenant').onchange = refreshEvaluations;
$('evalFile').onchange = async e => {
  const file = e.target.files[0];
  if (!file) return;
  try {
    if (file.size > 2000000) throw Error('题集文件超过 2 MB');
    const data = JSON.parse(await file.text());
    if (!Array.isArray(data)) throw Error('请选择题集 JSON 数组');
    $('evalCases').value = JSON.stringify(data, null, 2);
    $('evalName').value = file.name.replace(/\.json$/i,'');
  } catch (err) { toast(err.message); }
  e.target.value = '';
};
$('evalSave').onclick = () => {
  try { downloadEvaluation(readCases(), `${$('evalName').value}.json`); }
  catch (e) { toast(e.message); }
};
$('evalForm').onsubmit = async event => {
  event.preventDefault();
  $('evalRun').disabled = true;
  try {
    const batch = {name:$('evalName').value, tenant_id:$('evalTenant').value, user_id:$('evalUser').value,
      top_k:Number($('evalK').value), answers:$('evalAnswers').checked, ranking:$('evalRank').value, cases:readCases()};
    await evaluationRequest(evalApi, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(batch)});
    $('evalEdit').open = false;
    await refreshEvaluations();
  } catch (e) { $('evalStatus').textContent = e.message; }
  finally { $('evalRun').disabled = false; }
};
