// ---- 启动数据（由模板的 <script id="boot" type="application/json"> 提供）----
const boot = JSON.parse(document.getElementById('boot').textContent);
for(const key of ['csrf', 'scope', 'stats', 'models']){
  if(!(key in boot)) console.error('[boot] 缺少字段:', key);
}
const jsonHeaders = {'Content-Type':'application/json', 'X-CSRF-Token': boot.csrf || ''};
const currentScope = boot.scope || {provider:'', project:'', branch:''};
const STATS = boot.stats || {commit_history: [], langs: [], counts: {}};
const initialModels = boot.models || [[], ''];

for(const key of ['ai_sessions','ai_history','ai_current']) { try { localStorage.removeItem(key); } catch(e) {} }
addEventListener('pageshow', event => { if(event.persisted) location.reload(); });

function scopeQuery(extra = {}){ return new URLSearchParams({...currentScope, ...extra}); }

// ---- 标签页切换 ----
document.querySelectorAll('.tab').forEach(btn => {
  btn.addEventListener('click', event => {
    if(event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    document.querySelectorAll('.tab').forEach(x => {
      x.classList.remove('active');
      x.removeAttribute('aria-current');
    });
    document.querySelectorAll('.tab-pane').forEach(x => x.classList.remove('active'));
    btn.classList.add('active');
    btn.setAttribute('aria-current', 'page');
    hideTip();
    const pane = document.querySelector('.tab-pane[data-pane="' + btn.dataset.tab + '"]');
    if(pane) pane.classList.add('active');
    document.getElementById('filterTab').value = btn.dataset.tab;
    const url = new URL(location.href);
    url.searchParams.set('tab', btn.dataset.tab);
    history.replaceState(null, '', url);
  });
});

document.querySelector('main').addEventListener('click', event => {
  const button = event.target.closest('button[data-review], button[data-diff]');
  if(!button) return;
  const {review, id, title, diff} = button.dataset;
  if(diff) openDiff(diff, button);
  else reviewContext(review, id, title, button);
});
// ---- 模块内搜索(下拉框 + 搜索框) ----
// rowSel: 数据行选择器; valueSel: 下拉取值单元格选择器 (取其首个文本节点)
function bindCardSearch(inputId, dlId, rowSel, valueSel){
  const input = document.getElementById(inputId);
  if(!input) return;
  const card = input.closest('.card');
  const dl = dlId ? document.getElementById(dlId) : null;
  const emptyRow = card.querySelector('.no-match');
  const rows = Array.from(card.querySelectorAll(rowSel));
  if(!rows.length) return;
  if(dl){
    const seen = new Set();
    rows.forEach(r => {
      const cell = valueSel ? r.querySelector(valueSel) : r;
      const t = cell ? (cell.firstChild && cell.firstChild.nodeType===3 ? cell.firstChild.textContent : cell.textContent).trim() : '';
      if(t && !seen.has(t)){ seen.add(t); const o=document.createElement('option'); o.value=t; dl.appendChild(o); }
    });
  }
  input.addEventListener('input', () => {
    const q = input.value.trim().toLowerCase();
    let vis = 0;
    rows.forEach(r => {
      const m = !q || r.textContent.toLowerCase().includes(q);
      r.style.display = m ? '' : 'none';
      if(m) vis++;
    });
    if(emptyRow) emptyRow.style.display = vis===0 ? '' : 'none';
  });
}
bindCardSearch('search-s1','dl-s1','tr[data-platform]','td:nth-child(3) a');
bindCardSearch('search-s2','dl-s2','tr[data-platform]','td:first-child');
bindCardSearch('search-s4','dl-s4','tr[data-platform]','td:first-child');
bindCardSearch('search-s5','dl-s5','.commit-entry','.commit-project');
bindCardSearch('search-s6','dl-s6','tbody tr:has(code)','td:first-child code');
// ③ 贡献者提交搜索(动态条目)
function rebuildS3Datalist(){
  const dl = document.getElementById('dl-s3'); if(!dl) return;
  const seen = new Set(); dl.innerHTML = '';
  document.querySelectorAll('#contribInline .contrib-item .ci-title').forEach(t => {
    const v = t.textContent.trim();
    if(v && !seen.has(v)){ seen.add(v); const o=document.createElement('option'); o.value=v; dl.appendChild(o); }
  });
}
const s3input = document.getElementById('search-s3');
if(s3input){
  s3input.addEventListener('input', () => {
    const q = s3input.value.trim().toLowerCase();
    const items = document.querySelectorAll('#contribInline .contrib-item');
    let vis = 0;
    items.forEach(it => {
      const m = !q || it.textContent.toLowerCase().includes(q);
      it.style.display = m ? '' : 'none';
      if(m) vis++;
    });
    const nm = document.querySelector('#contribInline .no-match');
    if(nm) nm.style.display = (vis===0 && items.length) ? '' : 'none';
  });
}
// ---- 图表 / 实例统计 ----
let tipEl = null;
function getTip(){
  if(!tipEl){ tipEl = document.createElement('div'); tipEl.className = 'chart-tip'; document.body.appendChild(tipEl); }
  return tipEl;
}
function showTip(e, html){
  const t = getTip();
  t.innerHTML = html;
  t.style.opacity = '1';
  t.style.left = Math.min(e.clientX + 12, window.innerWidth - 160) + 'px';
  t.style.top = (e.clientY - 34) + 'px';
}
function hideTip(){ if(tipEl) tipEl.style.opacity = '0'; }

let actChartType = localStorage.getItem('act_chart_type') === 'bar' ? 'bar' : 'line';
const activityChart = document.getElementById('activityChart');
function setChartType(t){
  actChartType = t;
  localStorage.setItem('act_chart_type', t);
  hideTip();
  renderActivityChart();
}

function renderActivityChart(){
  const width = activityChart.clientWidth;
  if(!width) return;
  for(const [id, type] of [['tgBar', 'bar'], ['tgLine', 'line']]){
    const button = document.getElementById(id);
    const selected = actChartType === type;
    button.classList.toggle('active', selected);
    button.setAttribute('aria-pressed', selected);
  }
  if(!STATS.commit_history.length){
    activityChart.innerHTML = '<div class="empty">所选范围内近 40 天没有提交。</div>';
    return;
  }
  const counts = new Map(STATS.commit_history);
  const msPerDay = 86_400_000;
  const first = Date.parse(STATS.commit_history[0][0]);
  const last = Date.parse(STATS.commit_history.at(-1)[0]);
  const days = (last - first) / msPerDay + 1;
  const hist = days <= 40
    ? Array.from({length: days}, (_, i) => new Date(first + i * msPerDay).toISOString().slice(0, 10))
    : [...counts.keys()];
  const cnt = hist.map(date => counts.get(date) ?? 0);
  const W = width, H = 206, padL = 28, padB = 24, padT = 10, padR = 20;
  const max = Math.max(...cnt, 1);
  const tick = Math.max(1, Math.ceil(max / 4));
  const ceiling = Math.ceil(max / tick) * tick;
  const iw = W - padL - padR, ih = H - padT - padB;
  const n = cnt.length, bw = iw / n;
  let svg = '<svg viewBox="0 0 '+W+' '+H+'" class="bar-chart" role="img" aria-label="近 40 天提交趋势">';
  // gridlines + y labels
  for(let value=0; value<=ceiling; value+=tick){
    const y = padT + ih * (1 - value / ceiling);
    svg += '<line class="axisline" x1="'+padL+'" y1="'+y+'" x2="'+(W-padR)+'" y2="'+y+'"/>';
    svg += '<text x="'+(padL-6)+'" y="'+y+'" text-anchor="end" dy="4">'+value+'</text>';
  }
  if(actChartType === 'line'){
    // 折线: 点位置在每格中心
    const pts = cnt.map((v,i)=>[padL + i*bw + bw/2, padT + ih - v/ceiling*ih]);
    svg += '<polyline class="line" points="'+pts.map(p=>p[0]+','+p[1]).join(' ')+'"/>';
    pts.forEach((p,i)=>{
      svg += '<g class="dot-grp" data-i="'+i+'"><circle class="dot-hit" cx="'+p[0]+'" cy="'+p[1]+'" r="11"/><circle class="dot" cx="'+p[0]+'" cy="'+p[1]+'" r="3.2"/><title>'+hist[i]+': '+cnt[i]+' 次</title></g>';
    });
  } else {
    // 柱状图
    cnt.forEach((v,i)=>{
      const h = v/ceiling*ih;
      const x = padL + i*bw + bw*0.22, w = Math.max(bw*0.56, 2);
      svg += '<rect data-i="'+i+'" x="'+x+'" y="'+(padT+ih-h)+'" width="'+w+'" height="'+h+'"><title>'+hist[i]+': '+v+' 次</title></rect>';
    });
  }
  // x labels: first, middle, last date
  const idx = [0, Math.floor((n-1)/2), n-1].filter((v,i,a)=>a.indexOf(v)===i);
  idx.forEach(i=>{
    svg += '<text x="'+(padL + i*bw + bw/2)+'" y="'+(H-6)+'" text-anchor="middle">'+hist[i].slice(5)+'</text>';
  });
  svg += '</svg>';
  activityChart.innerHTML = svg;
  const svgEl = activityChart.querySelector('svg');
  activityChart.querySelectorAll('[data-i]').forEach(el=>{
    const i = +el.dataset.i;
    const visDot = el.querySelector && el.querySelector('.dot');
    el.onmouseenter = ()=>{ svgEl.classList.add('hov'); el.classList.add('active'); if(visDot) visDot.setAttribute('r','5'); };
    el.onmousemove = (e)=>showTip(e, '<div class="t-label">'+hist[i]+'</div><div class="t-val">'+cnt[i]+' 次提交</div>');
    el.onmouseleave = ()=>{ svgEl.classList.remove('hov'); el.classList.remove('active'); if(visDot) visDot.setAttribute('r','3.2'); hideTip(); };
  });
}

new ResizeObserver(() => renderActivityChart()).observe(activityChart);

let sessions = [];
let currentSessionId;
let pendingReply = null;

function currentSession(){ return sessions.find(s => s.id === currentSessionId); }

function sessId(){ return 'sess_'+Date.now().toString(36)+Math.random().toString(36).slice(2,6); }
function createSession(){
  const s = {id:sessId(), title:'新对话', messages:[], updatedAt:Date.now()};
  sessions.unshift(s);
  return s;
}
function selectSession(s){
  currentSessionId = s.id;
  hideSessionList();
  renderHistory();
}
selectSession(createSession());

function newChat(){ selectSession(createSession()); }
function showSessionList(){
  const list = document.getElementById('aiSessionList');
  list.innerHTML = '<div class="ai-sessions-head"><b>历史对话</b><button class="btn" onclick="hideSessionList()" aria-label="返回对话"><svg class="ic" aria-hidden="true"><use href="#i-x"/></svg></button></div>';
  if(!sessions.length){
    list.innerHTML += '<div class="empty">暂无历史对话</div>';
  } else {
    sessions.forEach(s=>{
      const item = document.createElement('div');
      item.className = 'sess-item' + (s.id===currentSessionId?' active':'');
      const d = new Date(s.updatedAt);
      const dateStr = isNaN(d) ? '' : d.toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
      item.innerHTML = '<div class="sess-title"></div>'
        + '<div class="sess-meta"></div><div class="sess-actions"></div>';
      item.querySelector('.sess-title').textContent = s.title || '新对话';
      item.querySelector('.sess-meta').textContent = dateStr+'，'+s.messages.length+' 条消息';
      const actions = item.querySelector('.sess-actions');
      if(s.id === currentSessionId){
        const current = document.createElement('span');
        current.className = 'muted';
        current.textContent = '当前';
        actions.appendChild(current);
      } else {
        const open = document.createElement('button');
        open.className = 'btn';
        open.textContent = '切换';
        open.onclick = () => selectSession(s);
        actions.appendChild(open);
      }
      const remove = document.createElement('button');
      remove.className = 'btn';
      remove.textContent = '删除';
      remove.onclick = () => deleteSession(s.id);
      actions.appendChild(remove);
      list.appendChild(item);
    });
  }
  list.classList.add('show');
  list.querySelector('button').focus();
}
function hideSessionList(){
  const list = document.getElementById('aiSessionList');
  if(list.contains(document.activeElement)) document.getElementById('aiHistoryBtn').focus();
  list.classList.remove('show');
}
function deleteSession(id){
  sessions = sessions.filter(s => s.id !== id);
  if(id === currentSessionId) selectSession(sessions[0] || createSession());
  else showSessionList();
}

const sel = document.getElementById('aiModel');
function populateModels(models, def){
  sel.innerHTML = '';
  if(!models || !models.length){
    const o=document.createElement('option'); o.value=''; o.text='(未配置模型)'; sel.appendChild(o);
    sel.value=''; return;
  }
  models.forEach(m => { const o=document.createElement('option'); o.value=m; o.text=m; sel.appendChild(o); });
  const saved = localStorage.getItem('ai_model');
  sel.value = (saved && models.includes(saved)) ? saved : (def || models[0]);
  sel.onchange = () => localStorage.setItem('ai_model', sel.value);
}
async function loadAIConfig(){
  try{
    const r = await fetch('/api/ai/models');
    if(!r.ok) throw new Error('模型列表加载失败');
    const d = await r.json();
    populateModels(d.models, d.default);
    document.getElementById('aiHint').textContent = '';
  }catch(e){ document.getElementById('aiHint').textContent = e.message; }
}
populateModels(...initialModels);

async function openAISettings(){
  document.getElementById('aiSettingsOverlay').showModal();
  const hint = document.getElementById('aiSetHint');
  hint.textContent=''; hint.className='ai-set-hint';
  document.getElementById('aiSetModels').innerHTML='';
  try{
    const r = await fetch('/api/ai/config');
    const d = await r.json();
    document.getElementById('aiSetUrl').value = d.url || '';
    document.getElementById('aiSetFormat').value = d.format || 'openai';
    const keyInput = document.getElementById('aiSetKey');
    keyInput.value = '';
    keyInput.placeholder = d.has_key ? '已设置(留空则不修改)' : '必填';
    if(d.models && d.models.length){
      document.getElementById('aiSetModels').innerHTML = '<div class="muted" style="margin-bottom:4px">已扫描 '+d.models.length+' 个模型</div>' + d.models.map(m=>'<span class="m">'+escapeHtml(m)+'</span>').join('');
    }
  }catch(e){ hint.textContent='加载配置失败: '+e.message; hint.className='ai-set-hint err'; }
}
function closeAISettings(){ document.getElementById('aiSettingsOverlay').close(); }

async function saveAISettings(){
  const hint = document.getElementById('aiSetHint');
  hint.textContent='保存中...'; hint.className='ai-set-hint';
  const body = {
    url: document.getElementById('aiSetUrl').value.trim(),
    format: document.getElementById('aiSetFormat').value,
    key: document.getElementById('aiSetKey').value
  };
  try{
    const r = await fetch('/api/ai/config', {method:'POST', headers:jsonHeaders, body:JSON.stringify(body)});
    const d = await r.json();
    if(!r.ok) throw new Error(d.error||('HTTP '+r.status));
    hint.textContent='已保存'; hint.className='ai-set-hint ok';
    loadAIConfig();
  }catch(e){ hint.textContent='操作失败：'+e.message; hint.className='ai-set-hint err'; }
}

async function scanAIModels(){
  const hint = document.getElementById('aiSetHint');
  const btn = document.getElementById('aiSetScanBtn');
  hint.textContent='扫描中...'; hint.className='ai-set-hint'; btn.disabled=true;
  const body = {
    url: document.getElementById('aiSetUrl').value.trim(),
    format: document.getElementById('aiSetFormat').value,
    key: document.getElementById('aiSetKey').value
  };
  try{
    const r = await fetch('/api/ai/models/scan', {method:'POST', headers:jsonHeaders, body:JSON.stringify(body)});
    const d = await r.json();
    if(!r.ok) throw new Error(d.error||('HTTP '+r.status));
    hint.textContent='已扫描到 '+d.models.length+' 个模型'; hint.className='ai-set-hint ok';
    const keyInput = document.getElementById('aiSetKey');
    keyInput.value=''; keyInput.placeholder='已设置(留空则不修改)';
    document.getElementById('aiSetModels').innerHTML = '<div class="muted" style="margin-bottom:4px">已扫描 '+d.models.length+' 个模型</div>' + d.models.map(m=>'<span class="m">'+escapeHtml(m)+'</span>').join('');
    loadAIConfig();
  }catch(e){ hint.textContent='操作失败：'+e.message; hint.className='ai-set-hint err'; }
  finally{ btn.disabled=false; }
}

function renderHistory(){
  const box = document.getElementById('aiMsgs');
  const s = currentSession();
  const context = s.context;
  document.getElementById('aiCtx').textContent = context ? context.label : '无上下文';
  box.querySelectorAll('.ai-msg').forEach(el => el.remove());
  if(!s.messages.length && !context){
    box.insertAdjacentHTML('beforeend', '<div class="ai-msg assistant">选择仓库或提交的「审阅」按钮，可带入上下文。</div>');
  }
  s.messages.forEach(h => box.appendChild(makeMsg(h.role, h.content)));
  if(pendingReply && pendingReply.session === s) box.appendChild(pendingReply.element);
  box.scrollTop = box.scrollHeight;
}

function makeMsg(role, text){
  const d = document.createElement('div');
  d.className = 'ai-msg ' + role;
  d.innerHTML = role === 'user' ? escapeHtml(text) : renderMd(text);
  return d;
}

function escapeHtml(s){ return (s||'').replace(/[&<>"]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

function renderMd(text){
  let html = '', parts = (text||'').split('```');
  for(let i=0;i<parts.length;i++){
    if(i%2===1){
      let code = parts[i];
      code = code.replace(/^\w*\n/, '');
      html += '<pre class="code-block">'+escapeHtml(code.replace(/\n$/,''))+'</pre>';
    } else {
      let t = escapeHtml(parts[i]);
      t = t.replace(/`([^`]+)`/g, '<code>$1</code>');
      t = t.replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>');
      t = t.replace(/^### (.+)$/gm, '<b>$1</b>');
      t = t.replace(/^## (.+)$/gm, '<b>$1</b>');
      html += t.replace(/\n/g,'<br>');
    }
  }
  return html;
}

function toggleCard(button){
  const collapsed = button.closest('.card').classList.toggle('collapsed');
  button.setAttribute('aria-expanded', !collapsed);
  hideTip();
}

const aiPanel = document.getElementById('aiPanel');
const aiLaunch = document.getElementById('aiLaunch');
let aiReturnFocus;

function showAI(trigger){
  aiReturnFocus = trigger;
  aiPanel.classList.add('show');
  aiLaunch.setAttribute('aria-expanded', 'true');
}

function closeAI(){
  aiPanel.classList.remove('show');
  aiLaunch.setAttribute('aria-expanded', 'false');
  hideSessionList();
  const target = aiReturnFocus?.getClientRects().length ? aiReturnFocus : aiLaunch;
  target.focus();
}

function toggleAI(){
  if(aiPanel.classList.contains('show')) closeAI();
  else {
    showAI(aiLaunch);
    renderHistory();
    document.getElementById('aiInput').focus();
  }
}

function clearCtx(){
  const s = currentSession();
  if(s.context && s.messages.length) newChat();
  else { delete s.context; renderHistory(); }
  closeAI();
}

aiPanel.addEventListener('keydown', event => {
  if(event.key === 'Escape') closeAI();
});

function reviewContext(type, id, title, trigger){
  let s = currentSession();
  if(s.messages.length && (s.context?.type !== type || s.context?.id !== id)) s = createSession();
  const label = (type === 'project' ? '项目：' : '提交：') + title;
  s.context = {type, id, label};
  selectSession(s);
  showAI(trigger);
  promptReview(type === 'project'
    ? '请审阅这个项目的整体代码结构、技术栈和代码质量,指出潜在问题和改进建议。'
    : '请审阅这次提交的代码变更:做了什么、实现是否合理、有无 bug 或安全风险、改进建议。');
}
function promptReview(text){
  document.getElementById('aiInput').value = text;
  document.getElementById('aiInput').focus();
}

function onKey(e){ if(e.key==='Enter' && !e.shiftKey && !e.isComposing){ e.preventDefault(); sendChat(); } }

async function sendChat(){
  if(pendingReply) return;
  const input = document.getElementById('aiInput');
  const msg = input.value.trim();
  if(!msg) return;
  const session = currentSession();
  const context = session.context;
  const history = session.messages.slice(-20);
  input.value = '';
  document.getElementById('aiSend').disabled = true;

  session.messages.push({role:'user', content:msg});
  if(session.title === '新对话') session.title = msg.slice(0,20);
  session.updatedAt = Date.now();
  const box = document.getElementById('aiMsgs');
  const aiEl = document.createElement('div');
  aiEl.className = 'ai-msg assistant';
  aiEl.innerHTML = '<span class="spinner"></span><span class="muted">思考中...</span>';
  pendingReply = {session, element:aiEl};
  renderHistory();

  const body = {
    message: msg,
    model: sel.value,
    context_type: context?.type ?? null,
    context_id: context?.id ?? null,
    history
  };
  let full = '';
  try{
    const resp = await fetch('/api/ai/chat?' + scopeQuery(), {
      method:'POST', headers:jsonHeaders,
      body: JSON.stringify(body)
    });
    if(!resp.ok){ const e = await resp.json().catch(()=>({})); throw new Error(e.error||('HTTP '+resp.status)); }
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    aiEl.innerHTML = '';
    while(true){
      const {done, value} = await reader.read();
      if(done) break;
      buf += dec.decode(value, {stream:true});
      const lines = buf.split('\n');
      buf = lines.pop();
      for(const line of lines){
        if(!line.startsWith('data: ')) continue;
        const data = line.slice(6);
        if(data === '[DONE]') continue;
        try{
          const obj = JSON.parse(data);
          if(obj.error){ aiEl.classList.add('err'); aiEl.innerHTML += escapeHtml(obj.error); }
          if(obj.content){ full += obj.content; aiEl.innerHTML = renderMd(full); }
        }catch(e){}
      }
      if(session === currentSession()) box.scrollTop = box.scrollHeight;
    }
    if(!full && !aiEl.classList.contains('err')) aiEl.textContent = '(空响应)';
    if(full && sessions.includes(session)) session.messages.push({role:'assistant', content:full});
  }catch(e){
    aiEl.classList.add('err');
    aiEl.textContent = '操作失败：' + e.message;
  }finally{
    pendingReply = null;
    document.getElementById('aiSend').disabled = false;
    if(sessions.includes(session)) session.updatedAt = Date.now();
    if(session === currentSession()) box.scrollTop = box.scrollHeight;
  }
}

const diffOverlay = document.getElementById('diffOverlay');
let diffRequest;
diffOverlay.addEventListener('close', () => {
  if(!diffOverlay.open) diffRequest?.abort();
});

async function openDiff(commitId, trigger){
  diffRequest?.abort();
  const request = diffRequest = new AbortController();
  document.getElementById('diffTitle').textContent = '提交详情';
  document.getElementById('diffMeta').textContent = commitId.split(':').pop().slice(0,8);
  document.getElementById('diffBody').innerHTML = '<div class="empty" role="status"><span class="spinner" aria-hidden="true"></span>正在加载变更…</div>';
  diffOverlay.showModal();
  const btn = document.getElementById('diffReviewBtn');
  btn.onclick = () => { closeDiff(); reviewContext('commit', commitId, '详情', trigger); };
  try{
    const r = await fetch('/api/commits/'+encodeURIComponent(commitId)+'/diff?' + scopeQuery(), {signal: request.signal});
    const d = await r.json();
    if(request.signal.aborted || !diffOverlay.open) return;
    if(!r.ok) throw new Error(d.error || ('HTTP '+r.status));
    document.getElementById('diffTitle').textContent = '完整 Diff';
    document.getElementById('diffMeta').textContent = '+'+d.total_additions+' / -'+d.total_deletions+'，'+d.files.length+' 个文件';
    let html = '';
    d.files.forEach(f=>{
      html += '<div class="diff-file"><div class="diff-file-head"><span>'+escapeHtml(f.path)+'</span><span><span class="add">+'+f.additions+'</span> <span class="del">-'+f.deletions+'</span></span></div><div class="diff-pre">';
      (f.diff||'').split('\n').forEach(line=>{
        let cls = '';
        if(line.startsWith('+++')||line.startsWith('---')||line.startsWith('@@')) cls='hk';
        else if(line.startsWith('+')) cls='add';
        else if(line.startsWith('-')) cls='del';
        html += '<span class="line '+cls+'">'+escapeHtml(line)+'</span>';
      });
      html += '</div></div>';
    });
    document.getElementById('diffBody').innerHTML = html || '<div class="empty">无 diff 内容</div>';
  }catch(e){
    if(request.signal.aborted || !diffOverlay.open) return;
    document.getElementById('diffBody').innerHTML = '<div class="empty" role="alert">加载变更失败：'+escapeHtml(e.message)+'</div>';
  }
}
function closeDiff(){ diffOverlay.close(); }

function makeContribRow(it){
  const row = document.createElement('tr');
  row.className = 'contrib-item';
  row.innerHTML = '<td class="muted" data-label="时间"></td><td data-label="项目"></td><td class="msg wide commit-title ci-title"></td>'
    + '<td class="wide" data-label="变更"><span class="add"></span> <span class="del"></span> <span class="muted"></span></td>'
    + '<td class="btn-row"><button class="btn"><svg class="ic" aria-hidden="true"><use href="#i-file"/></svg>详情</button> '
    + '<button class="btn ai"><svg class="ic" aria-hidden="true"><use href="#i-spark"/></svg>审阅</button></td>';
  row.cells[0].textContent = (it.committed_date || '').slice(0,16).replace('T',' ');
  row.cells[1].textContent = it.project_name || '-';
  row.cells[2].textContent = it.title || '(无标题)';
  row.querySelector('.add').textContent = '+' + (it.additions ?? '-');
  row.querySelector('.del').textContent = '-' + (it.deletions ?? '-');
  row.querySelector('td:nth-child(4) .muted').textContent = (it.files_changed ?? '-') + ' 文件';
  const [details, review] = row.querySelectorAll('button');
  details.dataset.diff = it.id;
  Object.assign(review.dataset, {review:'commit', id:it.id, title:(it.title || '').slice(0,40)});
  return row;
}

renderHistory();

// ---- 贡献者下拉框 ----
const contribSelect = document.getElementById('contribSelect');
const contribInline = document.getElementById('contribInline');
let contributorRequest;

async function loadContributors(){
  try{
    const r = await fetch('/api/contributors?' + scopeQuery({limit:500}));
    if(!r.ok) throw new Error('加载贡献者失败');
    const d = await r.json();
    contribSelect.innerHTML = '<option value="">选择贡献者</option>';
    (d.items||[]).forEach(p=>{
      const o = document.createElement('option');
      o.value = p.email;
      o.text = p.name + ' (' + p.count + ')';
      contribSelect.appendChild(o);
    });
  }catch(e){ contribSelect.innerHTML = '<option value="">加载失败</option>'; }
}
contribSelect.onchange = () => {
  contributorRequest?.abort();
  if(!contribSelect.value){
    contribInline.innerHTML = '<div class="empty">选择一个贡献者查看其最近提交</div>';
    rebuildS3Datalist();
    return;
  }
  loadContributorCommits();
};
async function loadContributorCommits(offset = 0){
  const email = contribSelect.value;
  const controller = new AbortController();
  contributorRequest = controller;
  const more = document.getElementById('contribMoreInline');
  if(more) more.disabled = true;
  if(!offset) contribInline.innerHTML = '<div class="empty"><span class="spinner"></span>加载中…</div>';
  try{
    const query = scopeQuery({email, offset, limit:20, days:30});
    const r = await fetch('/api/contributors/commits?' + query, {signal:controller.signal});
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || '加载提交失败');
    if(controller.signal.aborted) return;
    if(!offset){
      if(!d.items.length){
        contribInline.innerHTML = '<div class="empty">近 30 天无提交</div>';
        rebuildS3Datalist();
        return;
      }
      contribInline.innerHTML = '<div class="muted" id="contribTotal" style="margin:0 0 10px"></div>'
        + '<div class="contrib-table-wrap"><table class="records" role="table"><thead><tr><th>时间</th><th>项目</th><th>提交</th><th>变更</th><th>操作</th></tr></thead><tbody id="contribTbody"></tbody></table></div>'
        + '<div class="empty no-match" style="display:none">无匹配结果</div>';
      document.getElementById('contribTotal').textContent = (d.name || email) + '，共 ' + d.total + ' 条提交';
    }
    const tbody = document.getElementById('contribTbody');
    d.items.forEach(it => tbody.appendChild(makeContribRow(it)));
    rebuildS3Datalist();
    s3input.dispatchEvent(new Event('input'));
    if(more) more.remove();
    const nextOffset = offset + d.items.length;
    if(d.items.length && nextOffset < d.total){
      const button = document.createElement('button');
      button.id = 'contribMoreInline';
      button.className = 'btn';
      button.style.display = 'block';
      button.style.margin = '12px auto';
      button.textContent = '加载更多(' + (d.total - nextOffset) + ' 条)';
      button.onclick = () => loadContributorCommits(nextOffset);
      contribInline.appendChild(button);
    }
  }catch(e){
    if(controller.signal.aborted) return;
    if(more){
      more.disabled = false;
      more.textContent = '加载失败，重试';
    } else {
      const error = document.createElement('div');
      error.className = 'empty';
      error.textContent = '加载失败: ' + e.message;
      contribInline.replaceChildren(error);
    }
  }
}
loadContributors();

// ---- 刷新提交 diff ----
async function refreshDiffs(){
  const btn = document.getElementById('refreshDiffsBtn');
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>刷新中...';
  try{
    const r = await fetch('/api/commits/refresh-diffs', {method:'POST', headers:jsonHeaders, body:'{}'});
    const d = await r.json();
    if(!r.ok) throw new Error(d.error||('HTTP '+r.status));
    btn.textContent = '已请求补抓';
    setTimeout(() => { location.reload(); }, 5000);
  }catch(e){
    btn.textContent = '操作失败：' + e.message;
    btn.disabled = false;
    setTimeout(() => { btn.innerHTML = orig; }, 3000);
  }
}

// ---- 事件绑定（替代模板内联处理器）----
function bindUI(){
  // 卡片折叠：委托到 document，卡片是服务端渲染的
  document.addEventListener('click', event => {
    const toggle = event.target.closest('.card-toggle');
    if(toggle) toggleCard(toggle);
  });

  // 筛选栏联动：换实例清空项目与分支，换项目清空分支，然后提交
  const scopeForm = document.querySelector('.scope-form');
  if(scopeForm){
    const provider = scopeForm.querySelector('select[name="provider"]');
    const project = scopeForm.querySelector('select[name="project"]');
    const branch = scopeForm.querySelector('select[name="branch"]');
    provider?.addEventListener('change', () => {
      if(project) project.value = '';
      if(branch) branch.value = '';
      scopeForm.requestSubmit();
    });
    project?.addEventListener('change', () => {
      if(branch) branch.value = '';
      scopeForm.requestSubmit();
    });
    branch?.addEventListener('change', () => scopeForm.requestSubmit());
  }

  // 图表类型切换
  document.querySelectorAll('[data-chart-type]').forEach(button => {
    button.addEventListener('click', () => setChartType(button.dataset.chartType));
  });

  // AI 面板动作
  const aiActions = {
    toggle: () => toggleAI(),
    new: () => newChat(),
    history: () => showSessionList(),
    clear: () => clearCtx(),
    settings: () => openAISettings(),
    scan: () => scanAIModels(),
    save: () => saveAISettings(),
  };
  document.querySelectorAll('[data-ai-action]').forEach(button => {
    const action = aiActions[button.dataset.aiAction];
    if(action) button.addEventListener('click', action);
  });

  document.getElementById('aiSend')?.addEventListener('click', sendChat);
  document.getElementById('aiInput')?.addEventListener('keydown', onKey);
  document.getElementById('refreshDiffsBtn')?.addEventListener('click', refreshDiffs);

  // 弹窗关闭按钮
  document.querySelectorAll('[data-close]').forEach(button => {
    button.addEventListener('click', () => {
      if(button.dataset.close === 'diff') closeDiff();
      else closeAISettings();
    });
  });

  // 点击遮罩关闭弹窗
  for(const [id, close] of [['aiSettingsOverlay', closeAISettings], ['diffOverlay', closeDiff]]){
    const dialog = document.getElementById(id);
    if(dialog) dialog.addEventListener('click', event => { if(event.target === dialog) close(); });
  }
}
bindUI();
