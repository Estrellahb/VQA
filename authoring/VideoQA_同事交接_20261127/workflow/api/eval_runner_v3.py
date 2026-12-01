"""Bounded real-model runner. Credentials are supplied in memory by the caller."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import base64, hashlib, json, threading, time, re
from datetime import datetime, timezone
from gemini import extract
import protocol_v3 as protocol


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
    return h.hexdigest()

def save(path, value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.tmp');tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n');tmp.replace(path)

def now():return datetime.now(timezone.utc).isoformat()

def safe_error(error):
    text=str(error)
    return text if text.startswith(('Gemini HTTP ','Unexpected model identity:','Invalid response:','Media limit:')) else type(error).__name__

def identity_matches(requested, returned):
    return isinstance(returned,str) and (returned==requested or re.fullmatch(re.escape(requested)+r'-\d{4}-\d{2}-\d{2}',returned) is not None)

class Runner:
    def __init__(self, client, config, bundles, output, update, protocol_impl=protocol):
        self.protocol=protocol_impl
        self.client,self.config,self.bundles,self.output,self.update=client,config,bundles,Path(output),update
        self.lock=threading.RLock();self.calls=0;self.events=[];self.state='ready';self.message='准备开始首轮试跑';self.active={}
        self.usage={'requests':0,'successful_responses':0,'input_tokens':0,'output_tokens':0,'total_tokens':0,'estimated_cost':None}
        self.stop_event=threading.Event();self.media_cache={}
        self.output.mkdir(parents=True,exist_ok=True)
        for b in bundles:
            name=b['name'];folder=self.output/name;folder.mkdir(exist_ok=True)
            plan=b['plan'];self.protocol.validate_plan(plan)
            for field,value in config.items():
                if plan['config'].get(field)!=value:raise ValueError('Runtime config differs from frozen plan: '+field)
            frozen_media=plan['config'].get('derived_media',{})
            if set(frozen_media)!=set(b['media']):raise ValueError('Derived media set differs from plan')
            for media_id,item in b['media'].items():
                expected=frozen_media[media_id]
                if any(item.get(k)!=expected.get(k) for k in ['sha256','bytes','boundary_verified']):raise ValueError('Derived media metadata differs from plan')
            for item,field in [('video','video_sha256'),('card_path','card_sha256'),('audit_path','audit_sha256')]:
                if sha(b[item])!=plan[field]:raise ValueError('Frozen source changed: '+item)
            if self.protocol.digest(b['card'])!=plan['card_content_sha256'] or self.protocol.digest(b['audit'])!=plan['audit_content_sha256']:raise ValueError('Frozen content changed')
            if (folder/'plan.json').exists() and json.loads((folder/'plan.json').read_text())!=plan:raise ValueError('Resume plan differs')
            save(folder/'plan.json',plan)
            records_path=folder/'records.json';b['records']=json.loads(records_path.read_text()) if records_path.exists() else {}
            resume=self.protocol.summarize(plan,b['records'])
            present={x['call_id']:x for m in resume['models'] for r in m['rounds'] for u in r['units'] for x in u['instances'] if x['call_id'] in b['records']}
            for cid,item in present.items():
                if item['auto_outcome']=='incomplete':
                    prior=b['records'][cid]
                    resolved_review = (prior.get('status')=='ok' and prior.get('answer_text')
                                       and item.get('human_review') and item['verified_outcome'] in ('correct','incorrect'))
                    recover_missing_judge = (config.get('solver_identity_policy')=='report_only' and prior.get('status')=='ok' and prior.get('answer_text') and not prior.get('grade') and (prior.get('judge_error')=='RuntimeError' or prior.get('recovery_authorized',{}).get('action')=='retry_missing_judge_once'))
                    if not (resolved_review or recover_missing_judge):raise ValueError('Existing incomplete/invalid call requires explicit reconciliation')
            # A persisted request without a terminal outcome is not silently billed again.
            if any(x.get('status')=='running' for x in b['records'].values()):raise ValueError('Interrupted request needs explicit reconciliation')
    def matches_identity(self,requested,returned):
        if self.config.get('solver_identity_policy')=='report_only' and requested in self.config['active_models']:
            return isinstance(returned,str) and bool(returned)
        allowed=self.config.get('allowed_returned_versions',{}).get(requested)
        return returned in allowed if allowed is not None else identity_matches(requested,returned)
    def emit(self,message,level='info'):
        with self.lock:
            self.events.append({'time':now(),'level':level,'message':message});self.message=message;self.update(self)
        print(message,flush=True)
    def request(self,path,body,kind):
        with self.lock:
            if self.stop_event.is_set():raise RuntimeError('Run stopped after technical failure')
            if self.calls>=self.config['max_requests']:raise RuntimeError('Call budget reached')
            self.calls+=1;self.usage['requests']+=1
        # Exactly one attempt: interrupted/failed billable requests are not blindly retried.
        raw,_=self.client.request(path,body)
        with self.lock:
            self.usage['successful_responses']+=1
            u=raw.get('usageMetadata',raw.get('usage',{}))
            self.usage['input_tokens']+=u.get('promptTokenCount',u.get('prompt_tokens',0)) or 0
            self.usage['output_tokens']+=u.get('candidatesTokenCount',u.get('completion_tokens',0)) or 0
            self.usage['total_tokens']+=u.get('totalTokenCount',u.get('total_tokens',0)) or 0
        return raw
    def media(self,bundle,call):
        key='full' if call['cutoff_sec'] is None else str(call['cutoff_sec']).removesuffix('.0')
        item=bundle['media'][key];path=Path(item['path'])
        if item.get('boundary_verified') is not True:raise ValueError('Unverified media boundary')
        if path.stat().st_size!=item['bytes']:raise ValueError('Media size differs from freeze')
        if path.stat().st_size>self.config['max_inline_bytes']:raise ValueError('Media limit: inline input exceeds frozen byte cap')
        with self.lock:
            if str(path) not in self.media_cache:
                if sha(path)!=item['sha256']:raise ValueError('Media changed after freeze')
                self.media_cache[str(path)]=base64.b64encode(path.read_bytes()).decode()
            data=self.media_cache[str(path)]
        return {'inlineData':{'mimeType':'video/mp4','data':data},'videoMetadata':{'fps':self.config['fps']}}
    def persist(self,b):
        with self.lock:
            save(self.output/b['name']/'records.json',b['records'])
            save(self.output/b['name']/'summary.json',self.protocol.summarize(b['plan'],b['records']))
            self.update(self)
    def solve(self,b,call):
        plan=b['plan'];record={k:call[k] for k in ('call_id','model','round','question_id','instance_id','cutoff_sec')}
        record.update(plan_id=plan['plan_id'],status='running',started_at=now())
        with self.lock:
            b['records'][call['call_id']]=record
            self.persist(b)
        try:
            with self.lock:
                payload=self.protocol.solver_payload(plan,call,b['records'])
            prompt=self.protocol.SOLVER_PROMPT+'\nINPUT DATA:\n'+json.dumps(payload,ensure_ascii=False)
            body={'contents':[{'role':'user','parts':[self.media(b,call),{'text':prompt}]}],
                  'generationConfig':{'temperature':self.config['solver_temperature'],'maxOutputTokens':self.config['solver_max_output_tokens'],'responseMimeType':'application/json'}}
            endpoint='/v1beta/models/'+call['model']+':generateContent'
            archived_request={'contents':[], 'generationConfig':dict(body['generationConfig'])}
            for content in body['contents']:
                archived_content={'role':content['role'],'parts':[]}
                for part in content['parts']:
                    if isinstance(part.get('inlineData'),dict):
                        archived_content['parts'].append({**{key:value for key,value in part.items() if key!='inlineData'},
                            'inlineData':{**{key:value for key,value in part['inlineData'].items() if key!='data'},
                                          'data':'[VIDEO_BASE64_OMITTED]'}})
                    else:
                        archived_content['parts'].append(dict(part))
                archived_request['contents'].append(archived_content)
            record.update(solver_request={'model':call['model'],**archived_request},solver_endpoint=endpoint)
            self.persist(b)
            raw=self.request(endpoint,body,'solver')
            returned=raw.get('modelVersion')
            if not self.matches_identity(call['model'],returned):
                with self.lock:
                    record.update(reported_model_version=returned,identity_status='mismatch',solver_raw=raw,usage=raw.get('usageMetadata',{}))
                raise ValueError('Unexpected model identity: '+str(returned))
            answer=extract(raw)
            if not isinstance(answer,dict) or not isinstance(answer.get('answer_text'),str) or not answer['answer_text'].strip():raise ValueError('Invalid response: missing answer_text')
            with self.lock:
                record.update(status='ok',answer_text=answer['answer_text'],answer_sha256=self.protocol.answer_sha256(answer['answer_text']),reported_model_version=returned,identity_status=('unresolved' if self.config.get('solver_identity_policy')=='report_only' else 'verified'),usage=raw.get('usageMetadata',{}),solver_raw=raw,completed_at=now())
                self.persist(b)
            self.emit(f"{b['label']} · {call['question_id']} / {call['instance_id']}：已取得答案，正在判分")
            self.grade(b,call,record,payload['prior_generated_turns'])
        except Exception as error:
            self.stop_event.set()
            with self.lock:
                if record.get('status')!='ok':record.update(status='error',error=safe_error(error),completed_at=now())
                else:record['judge_error']=safe_error(error)
                self.persist(b)
            self.emit('已暂停后续请求：'+safe_error(error),'error');raise
    def grade(self,b,call,record,actual_prior):
        plan=b['plan']
        if self.protocol.digest(b['card'])!=plan['card_content_sha256'] or self.protocol.digest(b['audit'])!=plan['audit_content_sha256']:raise ValueError('Reference changed')
        payload=self.protocol.judge_payload(b['card'],b['audit'],call,record['answer_text'],actual_prior)
        prompt=self.protocol.JUDGE_PROMPT+'\nINPUT DATA:\n'+json.dumps(payload,ensure_ascii=False)
        body={'model':self.config['judge_model'],'messages':[{'role':'user','content':prompt}],'temperature':0,'max_tokens':2048,'response_format':{'type':'json_object'}}
        raw=self.request('/v1/chat/completions',body,'judge')
        if not self.matches_identity(self.config['judge_model'],raw.get('model')):raise ValueError('Unexpected model identity: '+str(raw.get('model')))
        choice=raw.get('choices',[{}])[0]
        if choice.get('finish_reason')!='stop':raise ValueError('Invalid response: judge did not finish')
        g=json.loads(choice.get('message',{}).get('content',''))
        if g.get('verdict') not in self.protocol.VERDICTS or (not isinstance(g.get('reason'),str) or not g['reason'].strip()):raise ValueError('Invalid response: judge verdict')
        if any(not isinstance(g.get(k),list) or not all(isinstance(x,str) for x in g[k]) for k in ['matched_claims','missing_claims','contradictions']):raise ValueError('Invalid response: judge claims')
        g.update(plan_id=plan['plan_id'],call_id=call['call_id'],answer_sha256=record['answer_sha256'],source='model',model=self.config['judge_model'],reported_model_version=raw.get('model'))
        with self.lock:
            record.pop('judge_error',None)
            record.update(grade=g,judge_raw=raw,judge_usage=raw.get('usage',{}))
            self.persist(b)
        self.emit(f"{b['label']} · {call['question_id']} / {call['instance_id']}：自动判分 {g['verdict']}")
        if g['verdict']=='invalid_reference':
            self.stop_event.set();raise ValueError('Invalid response: reference requires review')
    def video_round(self,b):
        announced=set()
        def threshold_decision(model):
            if b['plan']['config']['mode']!='threshold_only':return None
            with self.lock:
                result=next(m for m in self.protocol.summarize(b['plan'],b['records'])['models'] if m['model']==model)
            # Automatic grades may stop further spending, but never upgrade the
            # verified gate: wrong answers still await the required review.
            return result if result['should_stop'] or result['auto_gate'] in ('pass','fail') else None
        def announce(model,decision):
            if model in announced:return
            announced.add(model)
            self.emit(f"{b['label']} · {model}：自动阈值 {decision['auto_gate']}，停止新增轮次；正式状态 {decision['verified_gate']}，待复核结果仍保留。")
        try:
            for rnd in range(1,self.config['round_limit']+1):
                for model in self.config['active_models']:
                    decision=threshold_decision(model)
                    with self.lock:
                        attempted=any(c['call_id'] in b['records'] for c in b['plan']['calls'] if c['round']==rnd and c['model']==model)
                    if decision and not attempted:
                        announce(model,decision);continue
                    for call in b['plan']['calls']:
                        if call['round']!=rnd or call['model']!=model:continue
                        if self.stop_event.is_set():return
                        with self.lock:
                            old=b['records'].get(call['call_id'])
                        if old:
                            if old.get('status')=='ok' and old.get('grade'):continue
                            raise ValueError('Existing incomplete call requires explicit reconciliation')
                        self.solve(b,call)
                    # Finish every instance in the round before evaluating its
                    # outcome. On resume, finish an already-started later round
                    # even if an earlier round has since reached the threshold.
                    decision=threshold_decision(model)
                    if decision:announce(model,decision)
        except Exception as e:
            self.stop_event.set();self.emit(b['label']+'暂停：'+safe_error(e),'error')
    def run(self):
        self.state='running';self.emit(self.config.get('run_label','Argon 首轮试跑')+'已开始；指定三模型验收与本次诊断分开记录。')
        with ThreadPoolExecutor(max_workers=self.config['workers']) as pool:list(pool.map(self.video_round,self.bundles))
        self.state='blocked' if self.stop_event.is_set() else 'complete'
        self.emit('试跑暂停，技术异常未计成答错。' if self.stop_event.is_set() else '当前批次执行结束（'+ '、'.join(b['label'] for b in self.bundles)+'）；以逐模型汇总及待复核状态为准。', 'error' if self.stop_event.is_set() else 'info')
