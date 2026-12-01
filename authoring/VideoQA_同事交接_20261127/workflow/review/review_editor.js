/* Offline reviewer drafts. Original archive data stays bound to its source hashes. */
const draftStates=new Map(),sourceCards=new Map();
const copyJSON=value=>JSON.parse(JSON.stringify(value));
let editorOpen=true;

function draftKey(v){return 'videoqa-editor-v1:'+v.id+':'+v.card_sha256+':'+v.video_sha256}
function slotKey(index=questionIndex,v=currentVideo()){
  if(index<v.card.questions.length)return 'q:'+index;
  let remaining=index-v.card.questions.length;
  for(let g=0;g<v.card.dialogues.length;g++){
    if(remaining<v.card.dialogues[g].length)return 'd:'+g+':'+remaining;
    remaining-=v.card.dialogues[g].length;
  }
  return '';
}
function refAt(index=questionIndex,v=currentVideo(),card=v.card){
  if(index<card.questions.length)return card.questions[index];
  let remaining=index-card.questions.length;
  for(const group of card.dialogues){if(remaining<group.length)return group[remaining];remaining-=group.length}
  return null;
}
function replaceRef(index,value,v=currentVideo()){
  if(index<v.card.questions.length){v.card.questions[index]=value;return}
  let remaining=index-v.card.questions.length;
  for(const group of v.card.dialogues){if(remaining<group.length){group[remaining]=value;return}remaining-=group.length}
}
function stateFor(v=currentVideo()){return draftStates.get(draftKey(v))}
function disposition(index=questionIndex,v=currentVideo()){return stateFor(v)?.dispositions[slotKey(index,v)]?.status||'keep'}
function originalAt(index=questionIndex,v=currentVideo()){
  return refAt(index,v,sourceCards.get(draftKey(v)));
}
function initDrafts(){
  DATA.videos.forEach(v=>{
    const key=draftKey(v);sourceCards.set(key,copyJSON(v.card));
    const state={dispositions:{},updated_at:null,saved_file_hashes:null};
    try{
      const saved=JSON.parse(localStorage.getItem(key)||'null');
      if(saved?.source_card_sha256===v.card_sha256&&saved.card?.video_id===v.id&&
         Array.isArray(saved.card.questions)&&Array.isArray(saved.card.dialogues)){
        v.card=saved.card;state.dispositions=saved.dispositions||{};state.updated_at=saved.updated_at||null;
        state.saved_file_hashes=saved.saved_file_hashes||null;
      }
    }catch{}
    draftStates.set(key,state);
  });
}
function hasDraftChanges(v=currentVideo()){
  const s=stateFor(v),original=sourceCards.get(draftKey(v));
  return JSON.stringify(v.card)!==JSON.stringify(original)||Object.values(s.dispositions).some(x=>x.status!=='keep');
}
function activeCard(v=currentVideo()){
  const card=copyJSON(v.card),s=stateFor(v);
  card.questions=card.questions.filter((_,i)=>s.dispositions['q:'+i]?.status!=='discarded');
  card.dialogues=card.dialogues.map((group,g)=>group.filter((_,t)=>s.dispositions['d:'+g+':'+t]?.status!=='discarded')).filter(group=>group.length);
  return card;
}
function checkDraft(v=currentVideo()){
  const card=activeCard(v),issues=[],ids=new Set(),duration=Number(card.duration_sec);
  const counted=card.questions.length+card.dialogues.reduce((n,g)=>n+g.length,0);
  if(counted!==10)issues.push('当前有效题数为 '+counted+'，须为 10 题');
  function check(q,form){
    const id=String(q.question_id||'').trim();
    if(!id||ids.has(id))issues.push('题号缺失或重复：'+(id||'空'));
    ids.add(id);
    if(!String(q.question_subcategory||'').trim())issues.push((id||'未编号')+' 缺题目子类');
    else if(Array.isArray(DATA.question_subcategories)&&!DATA.question_subcategories.includes(q.question_subcategory))issues.push((id||'未编号')+' 题目子类不在供应商分类表内');
    if(!String(q.question_text||'').trim()||!String(q.question_text_zh||'').trim())issues.push((id||'未编号')+' 缺中英题干');
    const answers=form==='multi_time'?q.instances:[q];
    if(form==='multi_time'&&(!Array.isArray(answers)||answers.length<2)){issues.push(id+' 至少需要两个时点');return}
    let prior=-1;const instanceIds=new Set();
    for(const answer of answers){
      let cutoff=duration;
      if(form==='multi_time'){
        const time=Number(answer.query_time_sec);
        if(!answer.instance_id||instanceIds.has(answer.instance_id))issues.push(id+' 实例编号缺失或重复');
        instanceIds.add(answer.instance_id);
        if(answer.query_time_sec==null||!Number.isFinite(time)||time<=prior||time>duration)issues.push(id+' 提问时点须严格递增且不越界');
        prior=time;cutoff=time;
      }
      if(!String(answer.answer_text||'').trim()||!String(answer.answer_text_zh||'').trim())issues.push(id+' 缺中英答案');
      if(!Array.isArray(answer.evidence)||!answer.evidence.length)issues.push(id+' 缺证据');
      for(const e of answer.evidence||[]){
        const start=Number(e.start_sec),end=Number(e.end_sec);
        if(e.start_sec==null||e.end_sec==null||!Number.isFinite(start)||!Number.isFinite(end)||start<0||start>end||end>cutoff)issues.push(id+' 证据时间错误或越过提问时点');
      }
    }
  }
  card.questions.forEach(q=>check(q,Object.hasOwn(q,'instances')?'multi_time':'ordinary'));
  card.dialogues.forEach((group,g)=>{
    if(group.length<2)issues.push('对话组 '+(g+1)+' 少于两轮');
    const earlier=new Set();
    group.forEach(q=>{
      const deps=q.depends_on_question_ids;
      if(!Array.isArray(deps)||deps.some(id=>!earlier.has(id)))issues.push((q.question_id||'未编号')+' 依赖了不存在的前轮');
      check(q,'dialogue');earlier.add(q.question_id);
    });
  });
  return [...new Set(issues)];
}
function saveDraft(){
  const v=currentVideo(),s=stateFor(v);s.updated_at=new Date().toISOString();
  try{
    localStorage.setItem(draftKey(v),JSON.stringify({source_card_sha256:v.card_sha256,card:v.card,dispositions:s.dispositions,updated_at:s.updated_at,saved_file_hashes:s.saved_file_hashes}));
    $('storageStatus').textContent='修改稿已暂存于此浏览器 · '+new Date().toLocaleTimeString('zh-CN')+'。请保存到题卡文件或导出修改稿交接。';
  }catch{$('storageStatus').textContent='浏览器暂存不可用；请立即导出修改稿。'}
  saveReview({mark:'revise'});renderNav();refreshDraftChrome();
}
function decorateNav(){
  $('questionNav').querySelectorAll('[data-question]').forEach(button=>{
    const status=disposition(+button.dataset.question);button.classList.toggle('discarded',status==='discarded');button.classList.toggle('replacement',status==='replacement');
    const label=button.querySelector('.type');const base=label.dataset.base||label.textContent;label.dataset.base=base;
    label.textContent=base+(status==='discarded'?' · 已丢弃':status==='replacement'?' · 重写稿':'');
  });
}
function refreshDraftChrome(){
  const v=currentVideo(),dirty=hasDraftChanges(v),issues=checkDraft(v),active=activeCard(v);
  $('draftBanner').hidden=!dirty;
  $('gates').classList.toggle('stale',dirty);
  if(dirty)$('draftBanner').textContent='当前为审核员修改稿；原内容、语言、难度及官方质检结论均不继承。'+(issues.length?' 仍需处理：'+issues.slice(0,3).join('；')+(issues.length>3?'…':''):' 结构初检无缺项，仍须重新人工与模型质检。');
  const count=active.questions.length+active.dialogues.reduce((n,g)=>n+g.length,0);
  const instances=active.questions.reduce((n,q)=>n+(q.instances?.length||1),0)+active.dialogues.reduce((n,g)=>n+g.length,0);
  $('summary').innerHTML=`<span><strong>${count}</strong>有效题 / 目标 10</span><span><strong>${instances}</strong>作答实例</span><span class="divider"></span><span>普通 <strong>${active.questions.filter(q=>!q.instances).length}</strong></span><span>多时点 <strong>${active.questions.filter(q=>q.instances).length}</strong></span><span>对话 <strong>${active.dialogues.reduce((n,g)=>n+g.length,0)}</strong>轮 / ${active.dialogues.length} 组</span>`;
  $('totals').innerHTML=`<strong>${DATA.videos.length}</strong> 视频 &nbsp; / &nbsp; <strong>${DATA.videos.reduce((n,item)=>{const card=activeCard(item);return n+card.questions.length+card.dialogues.reduce((m,g)=>m+g.length,0)},0)}</strong> 有效题`;
  $('videoTabs').querySelectorAll('[data-video]').forEach(button=>{
    const item=DATA.videos[+button.dataset.video],card=activeCard(item),total=card.questions.length+card.dialogues.reduce((n,g)=>n+g.length,0);
    const instances=card.questions.reduce((n,q)=>n+(q.instances?.length||1),0)+card.dialogues.reduce((n,g)=>n+g.length,0);
    const small=button.querySelector('small');if(small)small.textContent=total+' 有效题 · '+instances+' 作答实例 · '+fmt(item.card.duration_sec);
  });
  decorateNav();
}
function editField(label,field,value,kind='text',scope='q'){
  return `<label class="edit-field"><span>${esc(label)}</span>${kind==='textarea'?`<textarea data-${scope}field="${field}">${esc(value)}</textarea>`:`<input data-${scope}field="${field}" type="${kind}" value="${esc(value)}" ${kind==='number'?'min="0" step="any"':''} ${field==='question_subcategory'?'list="questionSubcategories"':''}>`}</label>`;
}
function evidenceEditor(e,i){
  return `<div class="editor-evidence"><div class="editor-evidence-head"><b>证据片段 ${i+1}</b><button data-remove-evidence="${i}">移除片段</button></div><div class="edit-grid"><div class="edit-time">${editField('起点（秒）',i+':start_sec',e.start_sec??'','number','e')}<button data-pick="${i}:start_sec">取当前</button></div><div class="edit-time">${editField('终点（秒）',i+':end_sec',e.end_sec??'','number','e')}<button data-pick="${i}:end_sec">取当前</button></div></div><div class="edit-grid">${editField('英文证据说明（可选）',i+':evidence_text',e.evidence_text||'','textarea','e')}${editField('中文证据说明（仅审核，可选）',i+':evidence_text_zh',e.evidence_text_zh||'','textarea','e')}</div></div>`;
}
function renderEditor(){
  const v=currentVideo(),q=refAt(),form=currentQuestion()._form,a=form==='multi_time'?q.instances[instanceIndex]:q;
  const status=disposition(),s=stateFor(v).dispositions[slotKey()]||{};
  const body=`<div class="editor-body"><p class="editor-status ${status}">${status==='discarded'?'此题已丢弃：保存时不计入有效题；可恢复原题或在此题位重写。':status==='replacement'?'此题是重写稿，原题保存在来源记录中；新内容须重新核查。':'直接修改下方字段。完成后点右上角“保存到题卡文件”，选择本审核包的解压文件夹。'}</p>
    <div class="edit-grid">${editField('题号','question_id',q.question_id)}${editField('题目子类（英文）','question_subcategory',q.question_subcategory||'')}</div><datalist id="questionSubcategories">${(DATA.question_subcategories||[]).map(value=>`<option value="${esc(value)}"></option>`).join('')}</datalist>
    ${form!=='dialogue'?`<div class="edit-block"><h4>题型</h4><label class="edit-field"><span>独立题形式</span><select id="editForm"><option value="ordinary" ${form==='ordinary'?'selected':''}>普通题</option><option value="multi_time" ${form==='multi_time'?'selected':''}>同题多时点</option></select></label><p class="edit-help">切换题型会重组答案结构；各时点及证据需重新核查。</p></div>`:''}
    <div class="edit-block"><h4>题干 · 中英分别修改</h4><div class="edit-grid">${editField('中文题干','question_text_zh',q.question_text_zh||'','textarea')}${editField('English question','question_text',q.question_text||'','textarea')}</div></div>
    ${form==='dialogue'?`<div class="edit-block"><h4>前轮依赖</h4><div class="edit-deps">${v.card.dialogues[currentQuestion()._group].slice(0,currentQuestion()._turn).map(p=>`<label><input type="checkbox" data-dependency="${esc(p.question_id)}" ${(q.depends_on_question_ids||[]).includes(p.question_id)?'checked':''}>${esc(p.question_id)} · ${esc((p.question_text_zh||'').slice(0,18))}</label>`).join('')||'<span class="small">首轮无前轮依赖</span>'}</div><p class="edit-help">修改依赖后，请检查前文指代和本轮新增判断。</p></div>`:''}
    ${form==='multi_time'?`<div class="edit-block"><h4>当前时点 ${instanceIndex+1} / ${q.instances.length}</h4><div class="edit-grid">${editField('实例 ID','instance_id',a.instance_id||'','text','a')}${editField('提问时点（秒）','query_time_sec',a.query_time_sec??'','number','a')}</div><div class="edit-actions"><button id="addInstance">＋ 添加时点</button><button id="removeInstance" ${q.instances.length<=2?'disabled':''}>移除当前时点</button></div><p class="edit-help">每个时点独立作答；证据不得晚于提问时点。</p></div>`:''}
    <div class="edit-block"><h4>${form==='multi_time'?'当前时点答案':'参考答案'} · 中英分别修改</h4><div class="edit-grid">${editField('中文答案','answer_text_zh',a.answer_text_zh||'','textarea','a')}${editField('English answer','answer_text',a.answer_text||'','textarea','a')}</div></div>
    <div class="edit-block"><h4>参考证据</h4>${(a.evidence||[]).map(evidenceEditor).join('')}<div class="edit-actions"><button id="addEvidence">＋ 添加证据片段</button></div><p class="edit-help">秒数以原片开头为零点。独立审核说明属于冻结历史，不随修改稿自动更新。</p></div>
    ${s.original_question_id?`<p class="edit-help">原题号：${esc(s.original_question_id)}</p>`:''}</div>`;
  $('editorPanel').innerHTML=`<div class="editor-head"><div><b>直接修改 · ${esc(q.question_id)}</b><p>中英题干、答案、分类、时点、依赖和证据均可编辑</p></div><div class="editor-tools"><button id="toggleEditor">${editorOpen?'收起':'展开'}</button><button id="discardQuestion" class="danger">${status==='discarded'?'已丢弃':'丢弃此题'}</button><button id="rewriteQuestion" class="danger">丢弃并重写</button><button id="restoreQuestion" class="restore">恢复原题</button></div></div>${editorOpen?body:''}`;
  $('toggleEditor').onclick=()=>{editorOpen=!editorOpen;renderEditor()};
  $('discardQuestion').onclick=()=>discardQuestion();$('rewriteQuestion').onclick=()=>rewriteQuestion();$('restoreQuestion').onclick=()=>restoreQuestion();
  if(!editorOpen){refreshDraftChrome();return}
  $('editorPanel').querySelectorAll('[data-qfield]').forEach(input=>{
    if(input.dataset.qfield==='question_id')input.onchange=()=>renameQuestion(input.value.trim());
    else {input.oninput=()=>{q[input.dataset.qfield]=input.value;saveDraft()};input.onchange=()=>renderQuestion()}
  });
  $('editorPanel').querySelectorAll('[data-afield]').forEach(input=>{
    input.oninput=()=>{a[input.dataset.afield]=input.dataset.afield==='query_time_sec'?numeric(input.value):input.value;saveDraft()};
    input.onchange=()=>renderQuestion();
  });
  $('editorPanel').querySelectorAll('[data-efield]').forEach(input=>{
    const [index,field]=input.dataset.efield.split(':');
    input.oninput=()=>{a.evidence[+index][field]=['start_sec','end_sec'].includes(field)?numeric(input.value):input.value;saveDraft()};
    input.onchange=()=>{renderQuestion()};
  });
  $('editorPanel').querySelectorAll('[data-pick]').forEach(button=>button.onclick=()=>{
    const [index,field]=button.dataset.pick.split(':');a.evidence[+index][field]=Math.round(Math.min($('player').currentTime,limit())*1000)/1000;saveDraft();renderQuestion();
  });
  $('editorPanel').querySelectorAll('[data-remove-evidence]').forEach(button=>button.onclick=()=>{
    a.evidence.splice(+button.dataset.removeEvidence,1);saveDraft();renderQuestion();
  });
  $('addEvidence').onclick=()=>{const t=Math.round(Math.min($('player').currentTime,limit())*1000)/1000;a.evidence.push({start_sec:t,end_sec:t,evidence_text:''});saveDraft();renderQuestion()};
  if(form==='multi_time'){
    $('addInstance').onclick=()=>{const n=q.instances.length+1;q.instances.push({instance_id:q.question_id+'_t'+n,query_time_sec:null,answer_text:'',answer_text_zh:'',evidence:[]});instanceIndex=n-1;saveDraft();renderQuestion()};
    $('removeInstance').onclick=()=>{if(q.instances.length<=2)return;q.instances.splice(instanceIndex,1);instanceIndex=Math.min(instanceIndex,q.instances.length-1);saveDraft();renderQuestion()};
  }
  if(form==='dialogue')$('editorPanel').querySelectorAll('[data-dependency]').forEach(input=>input.onchange=()=>{
    q.depends_on_question_ids=Array.from($('editorPanel').querySelectorAll('[data-dependency]:checked')).map(x=>x.dataset.dependency);saveDraft();renderQuestion();
  });
  if(form!=='dialogue')$('editForm').onchange=e=>convertForm(e.target.value);
  refreshDraftChrome();
}
function numeric(text){if(String(text).trim()==='')return null;const n=Number(text);return Number.isFinite(n)?n:null}
function renameQuestion(id){
  const q=refAt(),old=q.question_id;if(!id||id===old){renderQuestion();return}
  if(rows().some(x=>x.question_id===id)){toast('题号重复，请换一个');renderQuestion();return}
  q.question_id=id;
  if(currentQuestion()._form==='dialogue'){
    const group=currentVideo().card.dialogues[currentQuestion()._group];
    group.forEach(item=>{item.depends_on_question_ids=(item.depends_on_question_ids||[]).map(x=>x===old?id:x)});
  }
  saveDraft();renderQuestion();
}
function convertForm(form){
  const q=refAt(),current=currentQuestion()._form;if(form===current)return;
  if(form==='multi_time'&&current==='ordinary'){
    const firstTime=Math.max(0,...(q.evidence||[]).map(e=>Number(e.end_sec)||0));
    q.instances=[{instance_id:q.question_id+'_t1',query_time_sec:firstTime,answer_text:q.answer_text||'',answer_text_zh:q.answer_text_zh||'',evidence:q.evidence||[]},
      {instance_id:q.question_id+'_t2',query_time_sec:null,answer_text:'',answer_text_zh:'',evidence:[]}];
    delete q.answer_text;delete q.answer_text_zh;delete q.evidence;instanceIndex=0;
  }else if(form==='ordinary'&&current==='multi_time'){
    const selected=q.instances[instanceIndex]||q.instances[0];q.answer_text=selected.answer_text||'';q.answer_text_zh=selected.answer_text_zh||'';q.evidence=selected.evidence||[];
    delete q.instances;instanceIndex=0;
  }
  saveDraft();renderQuestion();renderNav();
}
function discardQuestion(){
  const status=disposition(),s=stateFor(),key=slotKey();
  s.dispositions[key]={...(s.dispositions[key]||{}),status:status==='discarded'?'keep':'discarded',original_question_id:originalAt().question_id,updated_at:new Date().toISOString()};
  saveDraft();renderQuestion();renderNav();renderVideoTabs();
}
function rewriteQuestion(){
  const v=currentVideo(),q=refAt(),old=q.question_id,original=originalAt(),form=currentQuestion()._form;
  let suffix=1,id;
  do{id=original.question_id+'_R'+suffix++}while(rows().some(x=>x.question_id===id&&x.question_id!==old));
  q.question_id=id;q.question_text='';q.question_text_zh='';
  if(form==='multi_time')q.instances.forEach((item,i)=>{item.instance_id=id+'_t'+(i+1);item.answer_text='';item.answer_text_zh='';item.evidence=[]});
  else {q.answer_text='';q.answer_text_zh='';q.evidence=[]}
  if(form==='dialogue'){
    q.depends_on_question_ids=[];
    const group=v.card.dialogues[currentQuestion()._group];
    group.slice(currentQuestion()._turn+1).forEach(item=>{
      if((item.depends_on_question_ids||[]).includes(old)){
        item.depends_on_question_ids=item.depends_on_question_ids.filter(x=>x!==old);
        const rec=loadRecords(v);rec[item.question_id]={...rec[item.question_id],mark:'revise',note:'前轮已重写；请重新核对本轮依赖和答案。'};
      }
    });
  }
  stateFor(v).dispositions[slotKey()]={status:'replacement',original_question_id:original.question_id,replacement_question_id:id,updated_at:new Date().toISOString()};
  saveDraft();renderQuestion();renderNav();renderVideoTabs();toast('已开新题位，请填写完整中英题目、答案和证据');
}
function restoreQuestion(){
  replaceRef(questionIndex,copyJSON(originalAt()));delete stateFor().dispositions[slotKey()];instanceIndex=0;saveDraft();renderQuestion();renderNav();renderVideoTabs();toast('已恢复此题的原始内容');
}
function downloadJSON(value,name){
  const url=URL.createObjectURL(new Blob([JSON.stringify(value,null,2)+'\n'],{type:'application/json;charset=utf-8'}));
  const link=document.createElement('a');link.href=url;link.download=name;document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),3000);
}
function englishCard(card){
  const evidence=items=>items.map(e=>Object.fromEntries(['start_sec','end_sec','evidence_text'].filter(k=>Object.hasOwn(e,k)).map(k=>[k,e[k]])));
  const question=q=>{
    const out=Object.fromEntries(['question_id','question_subcategory','question_text'].filter(k=>Object.hasOwn(q,k)).map(k=>[k,q[k]]));
    if(Array.isArray(q.instances))out.instances=q.instances.map(a=>({...Object.fromEntries(['instance_id','query_time_sec','answer_text'].filter(k=>Object.hasOwn(a,k)).map(k=>[k,a[k]])),evidence:evidence(a.evidence)}));
    else {out.answer_text=q.answer_text;out.evidence=evidence(q.evidence)}
    if(Object.hasOwn(q,'depends_on_question_ids'))out.depends_on_question_ids=q.depends_on_question_ids;
    return out;
  };
  return {...Object.fromEntries(['video_id','video_title','video_file','duration_sec','video_category','video_subcategory'].filter(k=>Object.hasOwn(card,k)).map(k=>[k,card[k]])),
    questions:card.questions.map(question),dialogues:card.dialogues.map(group=>group.map(question))};
}
function cardCounts(card){
  const ordinary=card.questions.filter(q=>!q.instances).length,multi_time=card.questions.length-ordinary;
  const dialogue=card.dialogues.reduce((n,g)=>n+g.length,0);
  return {scored:ordinary+multi_time+dialogue,instances:ordinary+card.questions.filter(q=>q.instances).reduce((n,q)=>n+q.instances.length,0)+dialogue,
    ordinary,multi_time,dialogue,groups:card.dialogues.length};
}
async function hashBytes(bytes){
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),b=>b.toString(16).padStart(2,'0')).join('');
}
async function writeHandle(handle,content){
  const writable=await handle.createWritable();
  try{await writable.write(content);await writable.close()}catch(error){try{await writable.abort()}catch{}throw error}
}
async function saveCardsToFolder(){
  const v=currentVideo(),issues=checkDraft(v),button=$('saveCards');
  if(DATA.videos.length!==1){toast('请使用单视频审核页保存题卡');return}
  if(issues.length){toast('尚不能保存：'+issues.slice(0,2).join('；'));return}
  if(!window.showDirectoryPicker||!crypto?.subtle){toast('此浏览器不能直接写入；请用最新版 Chrome/Edge，或导出修改稿');return}
  if(!v.english_card_sha256||!v.video_bytes){toast('此审核页缺少来源文件校验信息，请重新生成审核包');return}
  let directory;
  try{directory=await window.showDirectoryPicker({mode:'readwrite',id:'videoqa-review'})}
  catch(error){if(error?.name!=='AbortError')toast('未取得文件夹写入权限：'+error.message);return}
  button.disabled=true;button.textContent='正在核对并保存…';
  try{
    const bilingualHandle=await directory.getFileHandle('questions.bilingual.json');
    const englishHandle=await directory.getFileHandle('questions.json');
    const videoHandle=await directory.getFileHandle('video.mp4');
    const pageHandle=await directory.getFileHandle('review.html');
    const [bilingualFile,englishFile,videoFile,pageFile]=await Promise.all([bilingualHandle.getFile(),englishHandle.getFile(),videoHandle.getFile(),pageHandle.getFile()]);
    if(videoFile.size!==v.video_bytes)throw Error('所选文件夹的视频大小与审核页来源不同，已停止保存');
    const [bilingualBytes,englishBytes]=await Promise.all([bilingualFile.arrayBuffer(),englishFile.arrayBuffer()]);
    const [bilingualHash,englishHash]=await Promise.all([hashBytes(bilingualBytes),hashBytes(englishBytes)]);
    const baseline=stateFor(v).saved_file_hashes||{bilingual:v.card_sha256,english:v.english_card_sha256};
    if(bilingualHash!==baseline.bilingual||englishHash!==baseline.english)throw Error('题卡文件与本页上次保存版本不同；请检查文件夹或其他人的修改，已停止覆盖');
    const diskCard=JSON.parse(await bilingualFile.text());
    if(diskCard.video_id!==v.id)throw Error('题卡视频编号不匹配，已停止保存');
    const active=activeCard(v),newBilingual=JSON.stringify(active,null,2)+'\n',newEnglish=JSON.stringify(englishCard(active),null,2)+'\n';
    const pageText=await pageFile.text(),pageMatch=pageText.match(/(<script id="reviewData" type="application\/json">)([\s\S]*?)(<\/script>)/);
    if(!pageMatch)throw Error('所选文件夹中的审核页格式不匹配，已停止保存');
    const pageData=JSON.parse(pageMatch[2]);
    if(pageData.videos?.length!==1||pageData.videos[0].id!==v.id||pageData.videos[0].card_sha256!==baseline.bilingual)
      throw Error('审核页不是当前题卡版本，已停止保存');
    const encoder=new TextEncoder();
    const newHashes={bilingual:await hashBytes(encoder.encode(newBilingual)),english:await hashBytes(encoder.encode(newEnglish))};
    pageData.videos[0].card=active;pageData.videos[0].card_sha256=newHashes.bilingual;
    pageData.videos[0].english_card_sha256=newHashes.english;pageData.videos[0].counts=cardCounts(active);
    for(const gate of Object.values(pageData.videos[0].gates||{})){gate.status='pending';gate.note='题卡已由审核员修改，须重新审核此项'}
    const embedded=JSON.stringify(pageData).replace(/</g,'\\u003c').replace(/\u2028/g,'\\u2028').replace(/\u2029/g,'\\u2029');
    const newPage=pageText.replace(pageMatch[0],pageMatch[1]+embedded+pageMatch[3]);
    const suffix=new Date().toISOString().replace(/[:.]/g,'-')+'-'+Math.random().toString(36).slice(2,8);
    const backupBilingual=await directory.getFileHandle('questions.bilingual.before-review-'+suffix+'.json',{create:true});
    const backupEnglish=await directory.getFileHandle('questions.before-review-'+suffix+'.json',{create:true});
    const backupPage=await directory.getFileHandle('review.before-review-'+suffix+'.html',{create:true});
    await writeHandle(backupBilingual,bilingualBytes);await writeHandle(backupEnglish,englishBytes);await writeHandle(backupPage,pageText);
    try{await writeHandle(bilingualHandle,newBilingual);await writeHandle(englishHandle,newEnglish);await writeHandle(pageHandle,newPage)}
    catch(error){
      try{await writeHandle(bilingualHandle,bilingualBytes);await writeHandle(englishHandle,englishBytes);await writeHandle(pageHandle,pageText)}
      catch{throw Error('写入中断且自动恢复失败，请使用 before-review 备份恢复原文件：'+error.message)}
      throw Error('写入失败，已恢复原题卡：'+error.message);
    }
    const state=stateFor(v);
    state.saved_file_hashes=newHashes;
    saveDraft();
    v.gates=pageData.videos[0].gates;renderGates();
    $('storageStatus').textContent='已保存至所选文件夹的两份题卡；已创建保存前备份。旧质检结论须重新核查。';
    toast('题卡已覆盖并备份；请将整个文件夹或重新压缩包交接');
  }catch(error){toast(error.message||'保存失败，题卡未更新')}
  finally{button.disabled=false;button.textContent='保存到题卡文件'}
}
function exportDraftBundle(){
  const output={schema_version:1,kind:'videoqa_reviewer_draft',exported_at:new Date().toISOString(),videos:DATA.videos.map(v=>{
    const s=stateFor(v),discarded=[];
    Object.entries(s.dispositions).forEach(([slot,item])=>{if(item.status==='discarded')discarded.push({slot,original_question_id:item.original_question_id})});
    return {video_id:v.id,source_card_sha256:v.card_sha256,source_audit_sha256:v.audit_sha256,source_video_sha256:v.video_sha256,
      draft_card:copyJSON(v.card),active_card:activeCard(v),dispositions:copyJSON(s.dispositions),discarded,reviews:copyJSON(loadRecords(v)),validation_issues:checkDraft(v),changed:hasDraftChanges(v)};
  })};
  downloadJSON(output,'videoqa-review-edits.json');toast('已导出修改稿；原始题包不受影响');
}
async function importDraftBundle(event){
  const file=event.target.files?.[0];event.target.value='';if(!file)return;
  let bundle;
  try{bundle=JSON.parse(await file.text())}catch{toast('文件不是有效 JSON');return}
  if(bundle?.kind!=='videoqa_reviewer_draft'||!Array.isArray(bundle.videos)){toast('不是本审核页的修改稿');return}
  const candidates=[];
  for(const item of bundle.videos){
    const v=DATA.videos.find(x=>x.id===item.video_id);
    if(!v||v.card_sha256!==item.source_card_sha256||v.audit_sha256!==item.source_audit_sha256||v.video_sha256!==item.source_video_sha256||
       item.draft_card?.video_id!==v.id||!Array.isArray(item.draft_card.questions)||!Array.isArray(item.draft_card.dialogues)){
      toast('来源版本不匹配，已拒绝导入');return;
    }
    candidates.push([v,item]);
  }
  for(const [v,item]of candidates){
    v.card=copyJSON(item.draft_card);const s=stateFor(v);s.dispositions=copyJSON(item.dispositions||{});
    s.updated_at=new Date().toISOString();
    try{localStorage.setItem(draftKey(v),JSON.stringify({source_card_sha256:v.card_sha256,card:v.card,dispositions:s.dispositions,updated_at:s.updated_at,saved_file_hashes:s.saved_file_hashes}));
      if(item.reviews&&typeof item.reviews==='object'){reviews.set(storageKey(v),item.reviews);localStorage.setItem(storageKey(v),JSON.stringify(item.reviews))}
    }catch{}
  }
  questionIndex=0;instanceIndex=0;selectVideo(videoIndex);toast('修改稿已导入；请继续审核并重新导出');
}
