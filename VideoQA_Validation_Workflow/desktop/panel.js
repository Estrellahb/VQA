const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="panel-token"]').content;
const models = ['gemini-4-argon','gemini-4-carbon','gemini-4-neon'];
const labels = {receiving:'接收中',received:'已接收',prepared:'已准备',result_pass:'评估通过 · 已归档',result_fail:'评估未通过 · 已归档',ready:'可提交',blocked:'需处理',partial:'本次完成 · 有待补项',stopped:'已终止 · 可继续',awaiting_review_or_completion:'待复核或补轮',awaiting_qc_confirmation:'待确认 QC',difficulty_failed:'难度未达标',running:'运行中'};
let state, cursor = 0, reviewJob, oldFiles = '', oldJobs = '', timer;
const selection = new Set();
let neonProbing=false;

async function api(route, data) {
  const options = {headers:{'X-Panel-Token':token}};
  if (data !== undefined) Object.assign(options,{method:'POST',body:JSON.stringify(data)});
  const response = await fetch('/api/'+route, options);
  const result = await response.json();
  if (!response.ok) throw Error(result.error);
  return result;
}
function element(tag,text,cls) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function notify(message) {
  $('toast').textContent=message; $('toast').hidden=false;
  clearTimeout(timer); timer=setTimeout(()=>{$('toast').hidden=true;},6500);
}
const safe = fn => async event => {
  try { await fn(event); } catch (error) {notify(error.message);}
};
function queuedNames() {
  return new Set(state.queue.filter(row=>['排队','运行中','正在终止'].includes(row.status)).map(row=>row.name));
}
function count() {
  const queued=queuedNames();
  const eligible=state.files.filter(file=>!queued.has(file.name)).length;
  $('all').checked=eligible>0 && selection.size===eligible;
  $('start').disabled=!selection.size;
  const label=state.running?'加入队列':'开始评估';
  $('start').textContent=selection.size?label+' · '+selection.size+' 个':label;
}
function drawFiles() {
  const queued=queuedNames();
  const available=new Set(state.files.filter(file=>!queued.has(file.name)).map(file=>file.name));
  for (const name of selection) if (!available.has(name)) selection.delete(name);
  $('files').replaceChildren();
  if (!state.files.length) $('files').append(element('p','这个目录还没有 ZIP。','empty'));
  for (const file of state.files) {
    const row=element('label',undefined,'file'), check=element('input');
    check.type='checkbox';check.checked=selection.has(file.name);check.disabled=queued.has(file.name);
    check.onchange=()=>{if(check.checked)selection.add(file.name);else selection.delete(file.name);count();};
    const queuedStatus=state.queue.find(item=>item.name===file.name && ['排队','运行中','正在终止'].includes(item.status));
    row.append(check,element('span',file.name),element('small',queuedStatus?.status || (file.size/1048576).toFixed(1)+' MB'));
    $('files').append(row);
  }
  count();
}
function button(text, action) {
  const b=element('button',text);b.onclick=safe(action);return b;
}
function drawRounds(job) {
  const group=element('div',undefined,'modelProgress');
  for (const model of job.validation.models) {
    const line=element('div',undefined,'modelLine');
    const name=model.model.replace('gemini-4-','');
    const verdict={pass:'难度通过',fail:'难度未通过'}[model.verified_gate] || (model.auto_gate==='pass'?'自动通过 · 待复核':'');
    const paused=job.execution_models && !job.execution_models.includes(model.model);
    line.append(element('strong',verdict?name+' · '+verdict:paused?name+' · 已暂停':name));
    const rounds=element('div',undefined,'roundGrid');
    for (const round of model.rounds || []) {
      const card=element('div',undefined,'round');
      const label='第 '+round.round+' 轮';
      card.append(element('span',label));
      if (round.verified==='failure' || round.verified==='success') {
        const pass=round.verified==='failure';
        card.append(element('strong',pass?'通过 · 有错题':'未通过 · 全对',pass?'roundPass':'roundFail'));
      } else if (round.auto==='failure') {
        card.append(element('strong','自动通过 · 待复核','roundPending'));
      } else if (round.auto==='not_run_after_decision') {
        card.append(element('small','已提前结束'));
      } else if (!round.attempted) {
        card.append(element('small','未开始'));
      } else {
        const bar=element('progress');
        bar.max=round.total;bar.value=round.graded;
        bar.setAttribute('aria-label',name+' '+label+' 判分进度');
        card.append(bar,element('small',round.graded+'/'+round.total+(round.pending?' · 待复核 '+round.pending:job.state==='blocked'?' · 已暂停':'')));
      }
      rounds.append(card);
    }
    line.append(rounds);group.append(line);
  }
  return group;
}
function drawStopControls() {
  const controls=$('activeStops');
  const active=state.queue.filter(item=>item.can_stop && ['运行中','正在终止'].includes(item.status));
  controls.replaceChildren();
  controls.hidden=!active.length;
  for (const item of active) {
    const row=element('div',undefined,'activeStop');
    const stop=button(item.status==='正在终止'?'正在终止':'终止运行',async()=>{
      stop.disabled=true;
      try { await api('stop',{id:item.id}); await refresh(); }
      catch (error) { stop.disabled=false; throw error; }
    });
    stop.disabled=item.status==='正在终止';
    row.append(element('span',item.name),stop);
    controls.append(row);
  }
}
function drawJobs() {
  $('jobs').replaceChildren();
  if (!state.jobs.length) $('jobs').append(element('p','启动评估后，结果会出现在这里。','empty'));
  for (const job of state.jobs) {
    const row=element('div',undefined,'job'), title=element('div'), summary=element('div'), actions=element('div',undefined,'jobActions');
    const live=state.queue.find(x=>x.name===job.input_filename && ['运行中','正在终止'].includes(x.status));
    const queueIndex=state.queue.filter(item=>item.status==='排队').findIndex(item=>item.name===job.input_filename);
    const queued=queueIndex>=0;
    const status=job.state==='ready'?'可提交':live?.status||(queued?'排队 · 第 '+(queueIndex+1)+' 位':labels[job.state]||job.state);
    title.append(element('strong',job.input_filename),element('small',job.validation?.video_id||job.id));
    summary.append(element('span',status,'pill'));
    const stats=job.validation?.models?.map(m=>m.model.replace('gemini-4-','')+' '+m.completed_rounds+' 轮').join(' · ');
    if (stats) summary.append(element('small',stats+' · '+(job.validation?.requests ?? job.budget?.requests ?? 0)+' 次请求'));
    if (job.review_rows) summary.append(element('small',job.review_rows+' 条待复核'));
    if (job.error) summary.append(element('small',job.error));
    if(job.output) actions.append(button(job.result_output?'定位评估结果 ZIP ↗':'定位成品 ZIP ↗',()=>api('open',{id:job.id,target:'zip'})));
    else {
      if(job.case_dir) {
        const resume=button(queued?'已加入队列':'继续评估',()=>api('resume',{id:job.id}));
        resume.disabled=queued || Boolean(live);actions.append(resume);
      }
      if(job.validation) {
        const finish=button('复核与打包',()=>openReview(job));
        finish.disabled=queuedNames().has(job.input_filename);actions.append(finish);
      }
      actions.append(button('任务目录 ↗',()=>api('open',{id:job.id})));
    }
    row.append(title,summary,actions);
    if(job.validation?.models?.some(model=>model.rounds?.length)) row.append(drawRounds(job));
   $('jobs').append(row);
  }
}
function openReview(job) {
  reviewJob=job;
  $('reviewForm').reset();$('reviewName').textContent=job.input_filename;
  $('openReview').disabled=!job.snapshot;
  $('review').showModal();
}
async function refresh() {
  state=await api('state');
  if(document.activeElement!==$('folder')) $('folder').value=state.directory;
  $('system').textContent=!state.tools?'缺少 FFmpeg':state.running?'评估运行中':Object.values(state.key_status).every(Boolean)?'已配置网关':'待配置密钥';
  $('settings').disabled=state.running;
  $('probeNeon').disabled=state.running || !state.key_status.NEON_API_KEY || neonProbing;
  $('workersButton').disabled=state.running || !Number.isInteger(state.workers);
  $('workersButton').textContent='并发 · '+(state.video_workers ?? '—')+' 视频 × '+(state.workers ?? '—')+' 题';
  $('zipCount').textContent=state.files.length;
  $('readyCount').textContent=state.jobs.filter(j=>j.result_output||j.state==='ready').length;
  $('jobCount').textContent=state.jobs.length+' 个任务';
  const q=state.queue.filter(x=>x.status==='排队').length;
  $('queue').textContent=state.running?(q?q+' 个排队':'正在处理'):'';
  const f=JSON.stringify([state.directory,state.files,state.queue]);if(f!==oldFiles){oldFiles=f;drawFiles();}else count();
  const j=JSON.stringify([state.jobs,state.running,state.queue]);if(j!==oldJobs){oldJobs=j;drawJobs();drawStopControls();}
}
async function logs() {
  const result=await api('log?'+cursor);cursor=result.offset;
  const term=$('terminal'), fragment=document.createDocumentFragment();
  for(const event of result.events) {
    const line=element('div',undefined,/中止|失败|Stopped:|error/i.test(event.text)?'bad':'');
    line.append(element('time',event.time),element('b',event.source+' › '),document.createTextNode(event.text));
    fragment.append(line);
  }
  term.append(fragment);
  while(term.childElementCount>4000)term.firstChild.remove();
  if($('tail').checked)term.scrollTop=term.scrollHeight;
}
async function poll() {
  try{await Promise.all([refresh(),logs()]);}catch(error){$('system').textContent='连接中断';}
  setTimeout(poll,1000);
}
$('all').onchange=()=>{selection.clear();if($('all').checked){const queued=queuedNames();state.files.forEach(f=>{if(!queued.has(f.name))selection.add(f.name);});}drawFiles();};
$('start').onclick=safe(async()=>{await api('start',{names:[...selection],confirmed:$('confirmBatch').checked});selection.clear();oldFiles='';$('confirmBatch').checked=false;await refresh();});
$('directory').onsubmit=safe(async e=>{e.preventDefault();await api('directory',{path:$('folder').value});selection.clear();$('confirmBatch').checked=false;await refresh();});
$('choose').onclick=safe(async()=>{const {path}=await api('choose',{kind:'directory'});if(path){await api('directory',{path});selection.clear();$('confirmBatch').checked=false;await refresh();}});
$('ready').onclick=safe(()=>api('ready',{}));
function fillRoutes(routes,judge) {
  for(const model of models)$('configForm').elements[model].value=routes[model].base_url;
  $('configForm').elements.judge.value=judge;
}
$('workersButton').onclick=()=>{
  $('workersInput').value=state.workers;
  $('videoWorkersInput').value=state.video_workers;
  $('workersDialog').showModal();
};
$('workersForm').onsubmit=safe(async event=>{
  event.preventDefault();
  await api('workers',{workers:$('workersInput').valueAsNumber,video_workers:$('videoWorkersInput').valueAsNumber});
  $('workersDialog').close();
  await refresh();
  notify('并发设置已保存。');
});
$('probeNeon').onclick=safe(async()=>{
  neonProbing=true;
  $('probeNeon').disabled=true;
  notify('正在发送 Neon 文本探测。');
  try {
    const result=await api('probe-neon',{});
    notify(result.status==='ok'?'Neon 文本测试通过，返回 OK。':'Neon 文本测试未通过'+(result.error?' · '+result.error:''));
  } finally {
    neonProbing=false;
    await refresh();
  }
});
$('settings').onclick=safe(async()=>{
  const d=$('configForm');d.reset();$('urls').replaceChildren();
  for(const model of models){const label=element('label',model),input=element('input');input.name=model;input.type='url';input.required=true;label.append(input);$('urls').append(label);}
  fillRoutes(state.routes,state.judge);$('config').showModal();
});
$('preset').onclick=()=>fillRoutes(state.preset,'https://api.example.invalid');
$('configForm').onsubmit=safe(async e=>{
  e.preventDefault();const f=new FormData(e.target);
  await api('config',{urls:Object.fromEntries(models.map(m=>[m,f.get(m)])),judge:f.get('judge'),keys:{GEMINI_API_KEY:f.get('GEMINI_API_KEY'),NEON_API_KEY:f.get('NEON_API_KEY')}});
  e.target.reset();$('config').close();await refresh();notify('网关配置已应用。');
});
$('reviewForm').onsubmit=safe(async e=>{
  e.preventDefault();const f=new FormData(e.target);
  await api('finish',{id:reviewJob.id,report:f.get('report'),decisions:f.get('decisions'),reviewer:f.get('reviewer'),confirmed:f.has('confirmed')});
  $('review').close();await refresh();
  notify('已提交复核与打包请求，请查看运行记录。');
});
$('openReview').onclick=safe(()=>api('open',{id:reviewJob.id,target:'review'}));
for(const b of document.querySelectorAll('[data-close]')) b.onclick=()=>$(b.dataset.close).close();
for(const b of document.querySelectorAll('[data-pick]')) b.onclick=safe(async()=>{const {path}=await api('choose',{kind:b.dataset.pick});if(path)$('reviewForm').elements[b.dataset.pick].value=path;});
poll();
