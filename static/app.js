'use strict';

const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const state = {csrf:'', connection:{connected:false}, templates:[], builds:[], selectedTemplate:'', selectedBuild:'',
  jobs:[], sandboxes:[], templatePage:1, activeJob:'', managingJobs:false, notified:new Set(), polling:false, busy:false, actionPending:false, errors:0};
const pageNames = {overview:'工作台概览',templates:'模板与快照',sandboxes:'沙箱管理',tti:'TTI 性能测试',reports:'测试报告与 API'};
const kindNames = {build:'创建模板 / 构建',start_build:'构建快照',sandbox:'创建沙箱',connect_sandbox:'连接沙箱',tti:'TTI 测试'};
const statusNames = {ready:'Ready',succeeded:'已完成',running:'运行中',building:'构建中',waiting:'待构建',queued:'排队中',failed:'失败',error:'失败',cancelled:'已停止',cancelling:'停止中',deleted:'已销毁',unknown:'待确认',paused:'已暂停',pending:'检查待确认',warning:'已创建，检查待确认'};
const active = job => ['queued','running','cancelling'].includes(job.status);
const hiddenJobsKey = 'agentsphere-lab.hidden-activity-jobs';
const hiddenJobIds = new Set();
try {
  for(const id of JSON.parse(sessionStorage.getItem(hiddenJobsKey) || '[]'))hiddenJobIds.add(id);
} catch {}
const hasWork = () => state.busy || state.jobs.some(active);
const selectedTemplate = () => state.templates.find(t => t.id === state.selectedTemplate);
const selectedBuild = () => state.builds.find(b => b.id === state.selectedBuild && b.selectable);
const metric = (value, minimumFractionDigits=0) => value === null || value === undefined || value === '' ? '—' : Number(value).toLocaleString('zh-CN',{minimumFractionDigits,maximumFractionDigits:2});
const badge = status => `<span class="badge ${esc(Object.hasOwn(statusNames,status) ? status : 'unknown')}">${esc(statusNames[status] || status || '未知')}</span>`;
let toastTimer;

function toast(message, error=false) {
  $('toast').textContent=message; $('toast').classList.toggle('error',error); $('toast').hidden=false;
  clearTimeout(toastTimer); toastTimer=setTimeout(()=>$('toast').hidden=true,error?11000:5000);
}

async function api(path, data) {
  const options={credentials:'same-origin',cache:'no-store',headers:{}};
  if (data !== undefined) { options.method='POST'; options.headers={'Content-Type':'application/json','X-CSRF-Token':state.csrf}; options.body=JSON.stringify(data); }
  const response=await fetch(path,options);
  let result;
  try { result=await response.json(); } catch { throw new Error(`本地服务响应异常（HTTP ${response.status}）`); }
  if(!response.ok) throw new Error(result.error || `HTTP ${response.status}`);
  return result;
}

function go(page) {
  if(!pageNames[page]) page='overview';
  document.querySelectorAll('.page').forEach(node=>node.hidden=node.id !== `page-${page}`);
  document.querySelectorAll('.nav-item').forEach(node=>node.classList.toggle('active',node.dataset.page===page));
  $('breadcrumb-page').textContent=pageNames[page];
  history.replaceState(null,'',`#${page}`);
  window.scrollTo({top:0,behavior:'instant'});
}

function controls() {
  const authenticated=state.connection.connected, busy=hasWork();
  document.querySelectorAll('.needs-auth').forEach(b=>b.disabled=!authenticated||busy);
  document.querySelectorAll('.query-templates').forEach(b=>b.disabled=!authenticated);
  document.querySelectorAll('.needs-target').forEach(b=>b.disabled=!authenticated||busy||!selectedBuild());
  document.querySelectorAll('.sandbox-operation').forEach(b=>b.disabled=state.actionPending||!$('terminal-sandbox').value);
  $('refresh-builds').disabled=!authenticated||!state.selectedTemplate;
  $('connect-btn').disabled=busy;
  $('connect-btn').textContent=authenticated?'重新连接 / 查询':'连接并查询';
  $('connection-badge').className=`badge ${authenticated?'success':'muted'}`;
  $('connection-badge').textContent=authenticated?'已连接':'未连接';
  $('connection-hint').textContent=authenticated?`已连接 · API Key ${state.connection.key_mask}`:'使用自己的 API Key，查询云端资源。';
  $('api-key').placeholder=authenticated?`${state.connection.key_mask} · 更换时输入新 Key`:'输入 AgentSphere API Key';
  const target=selectedTemplate();
  $('tti-selected-hint').textContent=selectedBuild()?`已选择：${target?.name || state.selectedTemplate}`:'先选择可用快照';
}

async function withButton(button, fn) {
  if(button?.classList.contains('loading')) return;
  if(button) {button.classList.add('loading');button.disabled=true;}
  try { return await fn(); } catch(error) {toast(error.message,true);}
  finally {if(button){button.classList.remove('loading');button.disabled=false;}controls();}
}

async function connect(event) {
  event.preventDefault();
  await withButton($('connect-btn'), async()=>{
    const key=$('api-key').value.trim();
    if(!key) {
      if(state.connection.connected && ['api-url','sandbox-url','gateway-id'].every(id=>$(id).value.trim()===state.connection[id.replaceAll('-','_')])) return queryTemplates();
      throw new Error('请输入自己的 API Key；不会从磁盘自动读取密钥。');
    }
    const result=await api('/api/connect',{api_key:key,api_url:$('api-url').value,sandbox_url:$('sandbox-url').value,gateway_id:$('gateway-id').value});
    state.connection=result.connection;state.templates=result.templates;state.templatePage=1;
    $('api-key').value='';$('api-key').type='password';
    renderTemplates();controls();toast(`连接成功，查询到 ${result.templates.length} 个云端模板。`);
  });
}

async function queryTemplates() {
  if(!state.connection.connected) throw new Error('请先连接 AgentSphere');
  const data=await api('/api/templates');state.templates=data.templates;state.templatePage=1;
  $('template-list-hint').textContent=`已查询当前区域可见模板 · ${new Date().toLocaleTimeString('zh-CN')}`;
  if(!state.templates.some(t=>t.id===state.selectedTemplate)) {state.selectedTemplate='';state.selectedBuild='';state.builds=[];}
  renderTemplates();renderBuilds();
  if(state.selectedTemplate) await loadBuilds();
  controls();
}

function renderTemplates() {
  $('template-count').textContent=`${state.templates.length} 个`;
  $('nav-template-count').textContent=state.connection.connected?state.templates.length:'—';
  $('metric-templates').textContent=state.connection.connected?state.templates.length:'—';
  $('metric-builds').textContent=state.connection.connected?state.templates.filter(t=>t.status==='ready').length:'—';
  const pages=Math.max(1,Math.ceil(state.templates.length/10));state.templatePage=Math.min(Math.max(1,state.templatePage),pages);
  $('template-page-info').textContent=`第 ${state.templatePage} / ${pages} 页 · 共 ${state.templates.length} 个模板`;
  $('template-prev').disabled=state.templatePage<=1;$('template-next').disabled=state.templatePage>=pages;
  $('template-rows').innerHTML=state.templates.length?state.templates.slice((state.templatePage-1)*10,state.templatePage*10).map(t=>`<tr class="${t.id===state.selectedTemplate?'selected':''}"><td><span class="resource-name">${esc(t.name)}</span><span class="resource-id">${esc(t.id)}</span></td><td>${badge(t.status)}</td><td>${esc(t.cpu ?? '—')} vCPU<br><span class="subtle">${t.memory?metric(t.memory/1024)+' GiB':'—'}</span></td><td><button class="btn small secondary" data-template="${esc(t.id)}">查询快照</button></td></tr>`).join(''):'<tr><td colspan="4" class="empty-cell">当前还没有查询到模板。点击“查询云端模板”，或先创建一个模板。</td></tr>';
  renderTargetSelects();
}

function renderTargetSelects() {
  const templateOptions='<option value="">请选择云端模板</option>'+state.templates.map(t=>`<option value="${esc(t.id)}">${esc(t.name)} · ${esc(statusNames[t.status]||t.status)}</option>`).join('');
  document.querySelectorAll('.template-select').forEach(select=>{
    select.innerHTML=templateOptions;select.value=state.selectedTemplate;
  });
  const buildOptions='<option value="">请选择可用快照</option>'+state.builds.map(b=>`<option value="${esc(b.id)}" ${b.selectable?'':'disabled'}>${esc(b.id.slice(0,18))}… · ${esc(statusNames[b.status]||b.status)}${b.current?' / 当前默认':' / 历史只读'}</option>`).join('');
  document.querySelectorAll('.build-select').forEach(select=>{select.innerHTML=buildOptions;select.value=state.selectedBuild;});
}

async function chooseTemplate(tid) {
  state.selectedTemplate=tid;state.selectedBuild='';state.builds=[];
  renderTemplates();renderBuilds();controls();
  if(tid) await loadBuilds();
}

async function loadBuilds() {
  const tid=state.selectedTemplate;if(!tid) throw new Error('请先选择模板');
  $('snapshot-title').textContent='正在查询快照……';
  const result=await api(`/api/templates/${encodeURIComponent(tid)}/builds`);
  if(state.selectedTemplate!==tid)return;
  state.builds=result.builds;
  if(!state.builds.some(b=>b.id===state.selectedBuild&&b.selectable))state.selectedBuild='';
  renderBuilds();renderTargetSelects();controls();
}

function renderBuilds() {
  const target=selectedTemplate();
  $('snapshot-title').textContent=target?`${target.name} · ${state.builds.length} 条快照记录`:'先在上方选择一个模板，再查询其快照。';
  $('snapshot-list').innerHTML=state.builds.length?state.builds.map(b=>`<article class="snapshot ${state.selectedBuild===b.id?'chosen':''}"><svg><use href="#i-cube"/></svg><div class="snapshot-info"><code>${esc(b.id)}</code><p>${esc(b.created_at?new Date(b.created_at).toLocaleString('zh-CN'):'创建时间未返回')} ${b.current?' · 当前默认快照':' · 历史快照'}</p></div><div class="snapshot-actions">${badge(b.status)}<button class="btn small secondary" data-build-log="${esc(b.id)}">日志</button>${b.selectable?`<button class="btn small ${state.selectedBuild===b.id?'secondary':'primary'}" data-build-select="${esc(b.id)}">${state.selectedBuild===b.id?'已选择':'选择此快照'}</button>`:['waiting','error'].includes(b.status)?`<button class="btn small secondary" data-build-start="${esc(b.id)}" ${hasWork()?'disabled':''}>用上方配置构建</button>`:'<span class="subtle">只读</span>'}</div></article>`).join(''):`<div class="empty-state"><svg><use href="#i-cube"/></svg><strong>${target?'暂无快照记录':'选择一个模板'}</strong><p>${target?'可以创建新模板并构建，或稍后重新查询。':'查询后在这里选择 Ready 快照。'}</p></div>`;
  if(selectedBuild()) $('snapshot-list').insertAdjacentHTML('beforeend','<div class="form-footer" style="margin:4px 0 20px"><span class="field-help">这个快照将用于后续创建和测试。</span><div class="download-actions"><button class="btn small secondary" data-page="sandboxes">去创建沙箱 ↗</button><button class="btn small primary" data-page="tti">去测 TTI ↗</button></div></div>');
}

function buildForm() {
  return {image:$('build-image').value,name:$('build-name').value,cpu:Number($('build-cpu').value),memory:Number($('build-memory').value),arch:$('build-arch').value,gateway_id:$('gateway-id').value,
    start_cmd:$('build-start').value,ready_cmd:$('build-ready').value,app_port:Number($('build-port').value),health_path:$('build-path').value,
    env_vars:$('build-env').value,enable_probe:$('build-probe').checked,build_now:$('build-now').checked};
}

async function startJob(kind,config) {
  if(!state.connection.connected)throw new Error('请先连接 AgentSphere');
  if(hasWork())throw new Error('当前有任务执行中，请等待结束或停止后再提交。');
  state.busy=true;controls();
  try {
    const result=await api('/api/jobs',{kind,config});
    state.jobs.unshift(result.job);state.activeJob=result.job.id;renderJobs();
    toast(`${kindNames[kind]}任务已提交，可在“任务动态”查看进度。`);
    await pollState();
  } finally {state.busy=false;controls();}
}

function targetConfig() {
  if(!selectedBuild())throw new Error('请查询并选择当前默认的 Ready 快照。');
  return {template_id:state.selectedTemplate,build_id:state.selectedBuild};
}

function downloads(job) {
  return ['summary.csv','details.csv','md','html'].map(ext=>`<a class="btn small secondary" href="/api/reports/${job.id}.${ext}" download="${ext==='summary.csv'?'tti_summary.csv':ext==='details.csv'?'tti_details.csv':`report.${ext}`}" >${ext==='md'?'Markdown':ext==='details.csv'?'明细 CSV':ext==='summary.csv'?'汇总 CSV':ext.toUpperCase()} ↓</a>`).join('');
}

function renderSandboxes() {
  const running=state.sandboxes.filter(s=>s.state!=='deleted');
  $('metric-sandboxes').textContent=running.length;$('nav-sandbox-count').textContent=running.length;
  $('sandbox-cards').innerHTML=state.sandboxes.length?state.sandboxes.slice().reverse().map(s=>`<article class="card sandbox-item"><svg><use href="#i-terminal"/></svg><div><strong>${esc(s.id)}</strong><p>模板 ${esc(s.template_id || '未返回')} · ${s.owned?'本平台创建':'连接已有实例'}</p><p>实际到期时间：${esc(s.end_at || "未知，请查询状态")}</p>${s.warning?`<p class="row-error">${esc(s.warning)}</p>`:''}</div>${badge(s.state)}<div class="instance-actions"><button class="btn small secondary" data-sandbox-use="${esc(s.id)}" ${s.state==='deleted'?'disabled':''}>操作</button><button class="btn small danger" data-sandbox-delete="${esc(s.id)}" ${s.state==='deleted'?'disabled':''}>销毁</button></div></article>`).join(''):'<div class="card empty-state"><svg><use href="#i-terminal"/></svg><strong>还没有沙箱实例</strong><p>创建后可以在这里访问服务或销毁实例。</p></div>';
  const previous=$('terminal-sandbox').value;
  $('terminal-sandbox').innerHTML='<option value="">选择一个未销毁的实例</option>'+running.map(s=>`<option value="${esc(s.id)}">${esc(s.id)}</option>`).join('');
  if(running.some(s=>s.id===previous))$('terminal-sandbox').value=previous;
  else if(running.length===1)$('terminal-sandbox').value=running[0].id;
}

function latestTTI() {return state.jobs.find(j=>j.kind==='tti');}

function renderTTI() {
  const job=latestTTI();if(!job)return;
  const s=job.stats,rows=job.rows;
  $('tti-success').textContent=`${s.success} / ${s.attempted}`;
  $('tti-rate').textContent=s.success_rate===null?'等待结果':`成功率 ${s.success_rate}%`;
  for(const [id,key] of [['tti-mean','mean'],['tti-p50','p50'],['tti-p95','p95'],['tti-p99','p99']])$(id).innerHTML=`${metric(s[key])}<em>ms</em>`;
  $('tti-p99').innerHTML=`${s.p99==null?'N/A':metric(s.p99)}<em>ms</em>`;
  $('tti-p99-note').textContent=s.success<100?'有效样本少于100，尾部稳定性有限':'nearest-rank 分位数';
  $('tti-p95-note').textContent=s.success<20?'至少 20 个成功样本':'nearest-rank 分位数';
  $('metric-tti').innerHTML=`${metric(s.mean)}<em>ms</em>`;
  $('metric-tti-sub').textContent=`最近 ${s.attempted} 轮，成功 ${s.success} 轮`;
  $('tti-downloads').innerHTML=rows.length||job.finished_at?downloads(job):'';
  $('chart-subtitle').textContent=`${esc(job.config.diagnostic||'none')} · ${job.config.mode==='parallel'?'并行':'串行'} · 最大同时运行 ${job.config.concurrency||1} 个 · ${s.attempted}/${job.config.runs} 轮 · 批次总耗时 ${metric(job.result?.batch_elapsed_ms)} ms（含清理）`;
  $('tti-rows').innerHTML=rows.length?rows.map(r=>`<tr><td>#${r.round}</td><td>${badge(r.status==='success'?'succeeded':r.status)}</td><td class="mono">${metric(r.create_ms,2)}</td><td class="mono">${job.config.envd_enabled===false||r.envd_enabled===false||r.sandbox_status==='disabled'?'Disabled':metric(r.envd_ms,2)}</td><td class="mono">${metric(r.app_ready_ms,2)}</td><td class="mono">${metric(r.tti_total_ms,2)}</td><td><span class="resource-id">${esc(r.sandbox_id || '未取得实例 ID')}</span>${r.resource_state==='UNKNOWN_RESOURCE_STATE'?'<span class="row-error">创建结果待核实；未取得 ID 不代表资源不存在</span>':''}${r.error?`<span class="row-error">${esc(r.error)}</span>`:''}${r.cleanup_error?`<span class="row-error">清理失败：${esc(r.cleanup_error)}</span>`:''}</td></tr>`).join(''):'<tr><td colspan="7" class="empty-cell">正在等待第一轮结果……</td></tr>';
  if(!rows.length)return;
  const max=Math.max(1,...rows.flatMap(r=>[Number(r.create_ms)||0,Number(r.tti_total_ms)||0]))*1.2;
  const width=760,height=250,left=60,right=24,top=20,bottom=35,plotW=width-left-right,plotH=height-top-bottom,group=plotW/rows.length,bar=Math.max(1,Math.min(20,group*.26));
  let svg=`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="各轮创建耗时与 TTI，单位毫秒">`;
  for(let i=0;i<=4;i++){const y=top+plotH*i/4;svg+=`<line class="grid-line" x1="${left}" x2="${width-right}" y1="${y}" y2="${y}"/><text x="${left-10}" y="${y+3}" text-anchor="end">${Math.round(max*(1-i/4))}</text>`;}
  rows.forEach((r,i)=>{const x=left+group*(i+.5);for(const [key,offset,cls] of [['create_ms',-bar-2,'bar-create'],['tti_total_ms',2,'bar-tti']]){const value=Number(r[key])||0,h=value/max*plotH;svg+=`<rect class="${cls}" x="${x+offset}" y="${top+plotH-h}" width="${bar}" height="${Math.max(h,value?1:0)}" rx="3"><title>第 ${r.round} 轮 ${key}：${metric(r[key],2)} ms</title></rect>`;}if(r.status!=='success')svg+=`<circle cx="${x}" cy="${top+plotH-3}" r="3" fill="#c57f67"/>`;if(rows.length<=30||i%Math.ceil(rows.length/20)===0)svg+=`<text x="${x}" y="${height-12}" text-anchor="middle">#${r.round}</text>`;});
  $('tti-chart').innerHTML=svg+'</svg>';
}

function renderReports() {
  const jobs=state.jobs.filter(j=>j.kind==='tti'&&(j.rows.length||j.finished_at));
  if(!jobs.length)return;
  $('report-list').innerHTML=jobs.map(j=>`<article class="card report-card"><div class="report-icon"><svg><use href="#i-file"/></svg></div><div><h3>OpenClaw ${esc(j.config.diagnostic||'none')} 沙箱 TTI 报告 ${badge(j.status)}</h3><p>${esc(new Date(j.started_at).toLocaleString('zh-CN'))} · ${j.config.mode==='parallel'?'并行 '+j.config.concurrency:'串行'} · 成功 ${j.stats.success}/${j.stats.attempted} 轮 · 平均 ${metric(j.stats.mean)} ms · P99 ${j.stats.p99==null?'N/A':metric(j.stats.p99)+' ms'}</p><p>模板 ${esc(j.config.template_id)}</p></div><div class="download-actions">${downloads(j)}</div></article>`).join('');
}

function dismissFinishedJobs(id) {
  for(const job of state.jobs)if(!active(job)&&(!id||job.id===id))hiddenJobIds.add(job.id);
  try { sessionStorage.setItem(hiddenJobsKey,JSON.stringify([...hiddenJobIds])); } catch {}
  renderJobs();
}

function renderJobs() {
  const visibleJobs=state.jobs.filter(job=>active(job)||!hiddenJobIds.has(job.id));
  let job=visibleJobs.find(job=>job.id===state.activeJob);
  if(!job)job=visibleJobs[0];
  state.activeJob=job?.id||'';
  $('job-count').textContent=`${visibleJobs.length} 个任务`;
  const canDismiss=visibleJobs.some(job=>!active(job));
  if(!canDismiss)state.managingJobs=false;
  const manage=$('manage-jobs');
  manage.disabled=!canDismiss;
  manage.setAttribute('aria-pressed',String(state.managingJobs));
  $('clear-all-jobs').hidden=!state.managingJobs;
  const busy=state.jobs.some(active);$('activity-dot').classList.toggle('busy',busy);
  $('activity-hint').textContent=busy?'后台任务进行中；关闭网页不等于取消任务。':'后台任务、构建日志和测试进度会显示在这里。';
  const markup=visibleJobs.length?visibleJobs.map(j=>{
    const id=esc(j.id), shortId=esc(j.id.slice(0,8));
    const reference=state.managingJobs?`<small class="job-ref">${shortId}</small>`:'';
    const remove=state.managingJobs&&!active(j)?`<button type="button" class="icon-btn job-remove" data-dismiss-job="${id}" title="移除任务 ${shortId}" aria-label="移除任务 ${shortId}">×</button>`:'';
    return `<span class="job-entry"><button type="button" class="job-chip ${j.id===state.activeJob?'selected':''}" data-job="${id}">${esc(kindNames[j.kind]||j.kind)} ${badge(j.result?.warning?'warning':j.status)}${reference}</button>${remove}</span>`;
  }).join(''):'<div class="activity-empty">暂无任务动态。</div>';
  const list=$('job-list');
  if(list.innerHTML!==markup)list.innerHTML=markup;
  $('job-detail').hidden=!job;if(!job)return;
  $('job-detail-title').textContent=`${kindNames[job.kind]} · ${job.result?.warning?'实例已保留，检查待确认':statusNames[job.status]||job.status} · ${job.id.slice(0,8)}`;
  $('job-progress').style.width=`${job.status==='succeeded'?100:Math.max(4,job.completed/job.total*100)}%`;
  const logs=job.logs.map(log=>`[${log.time.slice(11,19)}] ${log.message}`).join('\n');
  const node=$('job-logs'),nearBottom=node.scrollTop+node.clientHeight>=node.scrollHeight-35;
  if(node.textContent!==logs){node.textContent=logs||'任务已排队……';if(nearBottom)node.scrollTop=node.scrollHeight;}
  $('cancel-job').hidden=!active(job)||!['build','start_build','tti'].includes(job.kind);
  $('cancel-job').disabled=job.status==='cancelling';
  $('cancel-job').textContent=job.kind==='tti'?'停止测试并清理':'停止本地等待';
}

async function pollState() {
  if(state.polling)return;state.polling=true;
  try {
    const result=await api('/api/state');state.errors=0;
    const prior=new Map(state.jobs.map(j=>[j.id,j.status]));
    state.connection=result.connection;state.jobs=result.jobs;state.sandboxes=result.sandboxes;
    renderJobs();renderSandboxes();renderTTI();renderReports();controls();
    let refresh=false;
    for(const job of state.jobs){if(!active(job)&&prior.has(job.id)&&!state.notified.has(job.id)){
      state.notified.add(job.id);toast(`${kindNames[job.kind]}：${job.result?.warning||statusNames[job.status]||job.status}${job.error?' · '+job.error:''}`,job.status==='failed');
      if(['build','start_build'].includes(job.kind))refresh=true;
    }}
    if(refresh&&state.connection.connected)await queryTemplates();
  }catch(error){state.errors++;if(state.errors===3)toast('本地服务暂时不可达。请确认启动服务的终端仍在运行。',true);}
  finally{state.polling=false;}
}

function remoteConfig() {return {user:$('remote-user').value,cwd:$('remote-cwd').value,config_path:$('remote-config').value,app_port:Number($('access-port').value),health_path:$('access-path').value};}

async function sandboxAction(action,sid=$('terminal-sandbox').value) {
  if(!sid)throw new Error('请先选择一个沙箱实例');
  if(state.actionPending)throw new Error('当前实例操作还在执行，请稍候。');
  const config={action,...remoteConfig()};
  if(action==='command')config.command=$('remote-command').value;
  if(action==='pair')config.request_id=$('pair-request-id').value.trim();
  state.actionPending=true;controls();
  try {
    if(!['access','gateway_token'].includes(action))$('terminal-output').textContent=`正在执行 ${action}……`;
    const result=await api(`/api/sandboxes/${encodeURIComponent(sid)}/action`,config);
    if(action==='access')showAccess(result);
    else if(action==='gateway_token'){$('gateway-token-value').value=result.gateway_token;$('token-dialog').showModal();}
    else if(action==='command'||action==='pair'){
      $('terminal-output').textContent=`${result.stdout||''}${result.stderr?'\n[stderr]\n'+result.stderr:''}\n[exit code: ${result.exit_code}]`;
      if(action==='pair'&&result.exit_code===0)toast('批准命令成功，回到浏览器等待连接或点击“立即检查”。');
    }else $('terminal-output').textContent=JSON.stringify(result,null,2);
    await pollState();
  }finally{state.actionPending=false;controls();}
}

let accessData=null;
function showAccess(result) {
  accessData=result;$('access-pattern').textContent=result.pattern;$('open-gateway').href=result.url;
  $('access-headers').innerHTML=Object.entries(result.headers).map(([name,value],index)=>`<div class="access-header"><div class="access-label"><strong>${esc(name)}</strong><button class="btn small secondary" data-copy-header="${index}">复制值</button></div><div class="access-value">${esc(name.includes('Token')?value.slice(0,5)+'••••••••'+value.slice(-4):value)}</div></div>`).join('');
  $('access-dialog').showModal();
}

async function copy(value) {
  try {await navigator.clipboard.writeText(value);toast('已复制。');}
  catch {throw new Error('浏览器暂不允许剪贴板访问，请确认使用 localhost 或 127.0.0.1。');}
}

function bindEvents() {
  document.addEventListener('click',event=>{
    const nav=event.target.closest('[data-page]');if(nav){event.preventDefault();go(nav.dataset.page);return;}
    const button=event.target.closest('button');if(!button)return;
    if(button.classList.contains('close-dialog')){button.closest('dialog').close();return;}
    if(button.classList.contains('query-templates'))return withButton(button,queryTemplates);
    if(button.dataset.template)return withButton(button,()=>chooseTemplate(button.dataset.template));
    if(button.dataset.buildSelect){state.selectedBuild=button.dataset.buildSelect;renderBuilds();renderTargetSelects();controls();toast('已选中这个快照，可在“沙箱管理”创建实例或去做 TTI 测试。');return;}
    if(button.dataset.buildLog)return withButton(button,async()=>{
      const result=await api(`/api/templates/${state.selectedTemplate}/builds/${button.dataset.buildLog}/status`);
      const lines=(result.logEntries||[]).map(l=>l.message).join('\n');
      const logText=`构建状态：${result.status}\n${result.reason?JSON.stringify(result.reason)+'\n':''}${lines||'该快照没有返回日志条目。'}`;
      showTextDialog('构建日志',logText);
    });
    if(button.dataset.buildStart)return withButton(button,()=>startJob('start_build',{...buildForm(),template_id:state.selectedTemplate,build_id:button.dataset.buildStart}));
    if(button.dataset.dismissJob){dismissFinishedJobs(button.dataset.dismissJob);return;}
    if(button.dataset.job){state.activeJob=button.dataset.job;renderJobs();return;}
    if(button.dataset.sandboxUse){$('terminal-sandbox').value=button.dataset.sandboxUse;controls();document.querySelector('.terminal-card').scrollIntoView({behavior:'smooth',block:'start'});return;}
    if(button.dataset.cloudConnect)return withButton(button,()=>startJob('connect_sandbox',{sandbox_id:button.dataset.cloudConnect}));
    if(button.dataset.sandboxDelete){if(confirm('销毁这个沙箱？实例中的临时数据会清除，模板和快照会保留。'))return withButton(button,()=>sandboxAction('delete',button.dataset.sandboxDelete));return;}
    if(button.classList.contains('sandbox-operation'))return withButton(button,()=>sandboxAction(button.dataset.action));
    if(button.dataset.copyHeader!==undefined)return withButton(button,()=>copy(Object.values(accessData.headers)[Number(button.dataset.copyHeader)]));
  });
  $('connect-form').addEventListener('submit',connect);
  $('toggle-key').addEventListener('click',()=>{$('api-key').type=$('api-key').type==='password'?'text':'password';});
  $('build-form').addEventListener('submit',event=>{event.preventDefault();withButton(event.submitter,()=>startJob('build',buildForm()));});
  $('build-now').addEventListener('change',()=>{$('build-form').querySelector('[type=submit]').innerHTML=$('build-now').checked?'<svg><use href="#i-plus"/></svg>创建模板并构建':'<svg><use href="#i-plus"/></svg>仅创建模板';});
  document.querySelectorAll('.template-select').forEach(select=>select.addEventListener('change',()=>withButton(null,()=>chooseTemplate(select.value))));
  document.querySelectorAll('.build-select').forEach(select=>select.addEventListener('change',()=>{state.selectedBuild=select.value;renderBuilds();renderTargetSelects();controls();}));
  $('refresh-builds').addEventListener('click',()=>withButton($('refresh-builds'),loadBuilds));
  $('create-sandbox').addEventListener('click',()=>withButton($('create-sandbox'),()=>{if($('sandbox-lifecycle').value==='timed'&&!$('sandbox-timeout').reportValidity())return;return startJob('sandbox',{...targetConfig(),lifecycle_mode:$('sandbox-lifecycle').value,...($('sandbox-lifecycle').value==='timed'?{timeout:Number($('sandbox-timeout').value)}:{})});}));
  const syncLifecycle=()=>{$('sandbox-timeout-label').hidden=$('sandbox-lifecycle').value!=='timed';$('sandbox-timeout').disabled=$('sandbox-lifecycle').value!=='timed';};
  $('sandbox-lifecycle').addEventListener('change',syncLifecycle);syncLifecycle();
  $('connect-sandbox').addEventListener('click',()=>withButton($('connect-sandbox'),()=>startJob('connect_sandbox',{sandbox_id:$('connect-sandbox-id').value.trim()})));
  $('refresh-state').addEventListener('click',()=>withButton($('refresh-state'),pollState));
  $('query-cloud-sandboxes').addEventListener('click',()=>withButton($('query-cloud-sandboxes'),async()=>{
    const result=await api('/api/cloud-sandboxes');$('cloud-sandbox-card').hidden=false;
    $('cloud-sandbox-rows').innerHTML=result.sandboxes.length?result.sandboxes.map(s=>`<tr><td><span class="resource-name mono">${esc(s.id)}</span><span class="resource-id">模板 ${esc(s.template_id)}</span></td><td>${badge(s.state)}</td><td>${esc(s.started_at?new Date(s.started_at).toLocaleString('zh-CN'):'—')}</td><td><button class="btn small secondary" data-cloud-connect="${esc(s.id)}">连接已有实例</button></td></tr>`).join(''):'<tr><td colspan="4" class="empty-cell">当前账号/区域没有返回运行或暂停中的实例。</td></tr>';
  }));
  $('terminal-sandbox').addEventListener('change',controls);
  function updateTTIMode(){
    const parallel=$('tti-mode').value==='parallel';
    $('tti-concurrency-label').hidden=false;
    if(!parallel)$('tti-concurrency').value=1;
    $('tti-concurrency').disabled=!parallel;
  }
  $('tti-mode').addEventListener('change',updateTTIMode);
  updateTTIMode();
  const syncWave = () => {
    const wave = $('tti-diagnostic').value === 'wave_burst';
    $('wave-count-label').hidden = !wave;
    $('tti-runs').readOnly = true;
    $('tti-mode').disabled = wave;
    if (wave) {
      $('tti-mode').value = 'parallel';
      $('tti-concurrency-label').hidden = false;
      $('tti-concurrency').disabled = false;
      $('tti-rounds').value = $('wave-count').value;
    }
  };
  $('tti-diagnostic').addEventListener('change', () => {
    if ($('tti-diagnostic').value === 'wave_burst') { $('tti-concurrency').value = 8; $('wave-count').value = 3; }
    syncWave();
  });

  const syncTotal=()=>{$('tti-runs').value=Number($('tti-rounds').value)*Number($('tti-concurrency').value);};
  $('tti-mode').addEventListener('change',syncTotal);
  $('tti-rounds').addEventListener('input',()=>{if($('tti-diagnostic').value==='wave_burst')$('wave-count').value=$('tti-rounds').value;syncTotal();});
  $('tti-diagnostic').addEventListener('change',syncTotal);
  $('tti-concurrency').addEventListener('input',syncTotal);
  $('wave-count').addEventListener('input',()=>{syncWave();syncTotal();});
  syncTotal();
  $('tti-concurrency').addEventListener('input', syncWave);
  $('start-tti').addEventListener('click',()=>withButton($('start-tti'),()=>{
    for (const id of ['tti-runs','tti-rounds','tti-batch-interval','tti-concurrency','wave-count']) {
      const field=$(id);
      if (!field.disabled && !field.checkValidity()) throw new Error('请检查总台数、并发数和波次数范围；总轮数最多 100，并发最多 50。');
    }
    if(['parallel_delay','serial_create'].includes($('tti-diagnostic').value) && ($('tti-mode').value!=='parallel' || Number($('tti-rounds').value)!==1))throw new Error('延迟/串行创建诊断须选择并行模式且执行轮数为1');
    return startJob('tti',{...targetConfig(),envd_enabled:$('tti-envd').checked,wave_count:Number($('wave-count').value),recovery_enabled:$('wave-recovery').checked,execution_engine:$('tti-engine').value,connection_strategy:$('tti-connection').value,rounds:Number($('tti-rounds').value),batch_interval_seconds:Number($('tti-batch-interval').value),runs:Number($('tti-runs').value),diagnostic:$('tti-diagnostic').value,diagnostic_delay:Number($('tti-diagnostic-delay').value),mode:$('tti-mode').value,concurrency:Number($('tti-concurrency').value),ready_timeout:Number($('tti-deadline').value),poll_interval:Number($('tti-poll').value),app_port:Number($('tti-port').value),health_path:$('tti-path').value});}));
  $('template-prev').addEventListener('click',()=>{state.templatePage--;renderTemplates();});
  $('template-next').addEventListener('click',()=>{state.templatePage++;renderTemplates();});
  const syncEnvd=()=>{$('tti-envd-state').textContent=$('tti-envd').checked?'开启':'关闭';};
  $('tti-envd').addEventListener('change',syncEnvd);syncEnvd();
  $('manage-jobs').addEventListener('click',()=>{state.managingJobs=!state.managingJobs;renderJobs();});
  $('clear-all-jobs').addEventListener('click',()=>dismissFinishedJobs());
  $('cancel-job').addEventListener('click',()=>withButton($('cancel-job'),async()=>{if(state.activeJob)await api(`/api/jobs/${state.activeJob}/cancel`,{});await pollState();}));
  $('copy-pattern').addEventListener('click',()=>withButton($('copy-pattern'),()=>copy(accessData.pattern)));
  $('copy-gateway-token').addEventListener('click',()=>withButton($('copy-gateway-token'),()=>copy($('gateway-token-value').value)));
  $('access-dialog').addEventListener('close',()=>{accessData=null;$('access-headers').replaceChildren();});
  $('token-dialog').addEventListener('close',()=>{$('gateway-token-value').value='';});
  window.addEventListener('hashchange',()=>go(location.hash.slice(1)));
}

function showTextDialog(title,text) {
  let dialog=$('text-dialog');
  if(!dialog){dialog=document.createElement('dialog');dialog.id='text-dialog';dialog.innerHTML='<div class="dialog-heading"><h2></h2><button class="icon-btn close-dialog" aria-label="关闭">✕</button></div><pre class="job-logs" style="margin-top:20px;max-height:65vh"></pre>';document.body.append(dialog);}
  dialog.querySelector('h2').textContent=title;dialog.querySelector('pre').textContent=text;dialog.showModal();
}

async function init() {
  $('local-address').textContent=location.host;
  bindEvents();go(location.hash.slice(1));controls();
  try {
    const data=await api('/api/bootstrap');state.csrf=data.csrf;state.connection=data.connection;
    const d=data.defaults;
    $('api-url').value=data.connection.api_url;$('sandbox-url').value=data.connection.sandbox_url;$('gateway-id').value=data.connection.gateway_id;
    const archSelect=$('build-arch');
    archSelect.value=d.arch??'x86_64';
    archSelect.querySelector('[value="arm64"]').disabled=!d.arch;
    for(const [id,key] of [['build-cpu','cpu'],['build-memory','memory'],['build-port','app_port'],['build-path','health_path'],['tti-port','app_port'],['tti-path','health_path'],['access-port','app_port'],['access-path','health_path'],['remote-user','user'],['remote-cwd','cwd'],['remote-config','config_path']])$(id).value=d[key];
    $('build-image').value=d.image;$('build-start').value=d.start_cmd;$('build-ready').value=d.ready_cmd;$('build-env').value=JSON.stringify(d.env_vars,null,2);
    controls();await pollState();if(state.connection.connected)await queryTemplates();
    setInterval(pollState,1600);
  }catch(error){toast('无法连接本地服务：'+error.message,true);}
}
init();
