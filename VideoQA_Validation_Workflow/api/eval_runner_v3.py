"""Bounded real-model runner. Credentials are supplied in memory by the caller."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import base64, hashlib, json, math, os, subprocess, tempfile, threading, time, re
from datetime import datetime, timezone
from gemini import extract
import protocol_v3 as protocol


def _ffmpeg_thread_args():
    raw = os.environ.get('VQA_FFMPEG_THREADS', '').strip()
    if not raw:
        return []
    try:
        n = int(raw)
    except ValueError:
        return []
    return ['-threads', str(n)] if n >= 1 else []


def _parse_json_content(content):
    if not isinstance(content, str) or not content.strip():
        raise ValueError('Invalid response: empty output')
    text = content.strip()
    if text.startswith('```') and text.endswith('```'):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].strip().lower() in ('```', '```json') and lines[-1].strip() == '```':
            text = '\n'.join(lines[1:-1]).strip()
    return json.loads(text)


def extract_video_frames(path, max_frames=500, width=768, quality=5, frame_fps=1.0, fps_hint=None):
    """Sample JPEG frames at frame_fps (default 1 fps); uniformly downsample to max_frames if exceeded."""
    path = Path(path)
    probe_cmd = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(path)]
    probe_res = subprocess.run(probe_cmd, check=True, capture_output=True, text=True)
    duration = float((json.loads(probe_res.stdout).get('format') or {}).get('duration') or 0.0)
    if duration <= 0:
        duration = 1.0
    effective_fps = float(frame_fps if frame_fps is not None else (fps_hint or 1.0))
    cap = max(1, int(max_frames))
    natural_frames = max(1, int(math.ceil(duration * effective_fps)))
    downsampled = natural_frames > cap
    target_frames = cap if downsampled else natural_frames
    scale_filter = f"scale='min(iw,{int(width)})':-2"
    with tempfile.TemporaryDirectory(prefix='vqa-frames-') as td:
        out_pattern = str(Path(td) / 'frame_%04d.jpg')
        targs = _ffmpeg_thread_args()
        if target_frames == 1:
            cmd = ['ffmpeg', '-nostdin', '-v', 'error', *targs, '-i', str(path),
                   *targs, '-vf', scale_filter, '-frames:v', '1', '-q:v', str(int(quality)), out_pattern]
        else:
            rate = f'{cap}/{duration:.6f}' if downsampled else f'{effective_fps:.6f}'
            cmd = ['ffmpeg', '-nostdin', '-v', 'error', *targs, '-i', str(path),
                   *targs, '-vf', f'fps={rate},{scale_filter}', '-frames:v', str(target_frames),
                   '-q:v', str(int(quality)), out_pattern]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        files = sorted(Path(td).glob('frame_*.jpg'))
        if not files:
            raise ValueError('No frames could be extracted from video clip')
        total = len(files)
        pad = max(2, len(str(total)))
        frames = []
        for idx, frame_path in enumerate(files):
            t = (idx + 0.5) * duration / total
            label = f'[Frame {idx + 1:0{pad}d}/{total:0{pad}d} @ {int(t // 60):02d}:{t % 60:04.1f} ({t:.1f}s)]'
            frames.append((label, base64.b64encode(frame_path.read_bytes()).decode()))
        return frames


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
    return h.hexdigest()

def save(path, value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    replace_snapshot(tmp, path)


def replace_snapshot(source, target):
    for attempt in range(8):
        try:
            source.replace(target)
            return
        except PermissionError as error:
            if getattr(error, 'winerror', None) not in (5, 32, 33) or attempt == 7:
                raise
            time.sleep(.025 * (attempt + 1))

def now():return datetime.now(timezone.utc).isoformat()

def safe_error(error):
    # Preserve a useful timeout category without exposing URL/headers/body.
    import socket, urllib.error
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, (TimeoutError, socket.timeout)): return "Network timeout"
    text=str(error)
    return text if text.startswith(('Gemini HTTP ','Unexpected model identity:','Invalid response:','Media limit:','Generation missing or incomplete','Incomplete chat response','Cross-origin', 'Gemini transport failure', 'HTTP redirect blocked')) else type(error).__name__

def is_truncated_thought_only(raw):
    if not isinstance(raw, dict) or raw.get('modelVersion') or raw.get('model'):
        return False
    cands = raw.get('candidates')
    if not isinstance(cands, list) or not cands or not isinstance(cands[0], dict):
        return False
    c0 = cands[0]
    if c0.get('finishReason'):
        return False
    parts = (c0.get('content') or {}).get('parts')
    return isinstance(parts, list) and bool(parts) and all(isinstance(p, dict) and p.get('thought') is True for p in parts)


def identity_matches(requested, returned):
    return isinstance(returned,str) and (returned==requested or re.fullmatch(re.escape(requested)+r'-\d{4}-\d{2}-\d{2}',returned) is not None)

def parse_grade_response(raw):
    choices = raw.get('choices') if isinstance(raw, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(choice, dict) or choice.get('finish_reason') != 'stop':
        raise ValueError('Invalid response: judge did not finish')
    message = choice.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError('Invalid response: empty judge output')
    text = content.strip()
    if text.startswith('```') and text.endswith('```'):
        lines=text.splitlines()
        if lines[0].strip().lower() in ('```','```json') and lines[-1].strip()=='```':
            text='\n'.join(lines[1:-1])
    grade=json.loads(text)
    if not isinstance(grade,dict) or grade.get('verdict') not in protocol.VERDICTS or not isinstance(grade.get('reason'),str) or not grade['reason'].strip():raise ValueError('Invalid response: judge verdict')
    if any(not isinstance(grade.get(k),list) or not all(isinstance(x,str) for x in grade[k]) for k in ['matched_claims','missing_claims','contradictions']):raise ValueError('Invalid response: judge claims')
    return grade

class DeferredCall(RuntimeError):
    """The endpoint was already deferred for this pass; no request was sent."""


class Runner:
    isolate_resume_errors = False

    def __init__(self, client, config, bundles, output, update, protocol_impl=protocol, execution_models=None):
        self.protocol=protocol_impl
        self.resume_blocks = {}
        self.has_gaps = False
        self.execution_models = tuple(config['active_models'] if execution_models is None else execution_models)
        if not self.execution_models or not set(self.execution_models) <= set(config['active_models']):
            raise ValueError('Execution models must be a nonempty subset of the frozen active models')
        self.client,self.config,self.bundles,self.output,self.update=client,config,bundles,Path(output),update
        self.request_limit=config['max_requests']
        self.lock=threading.RLock();self.calls=0;self.events=[];self.state='ready';self.message='准备开始首轮试跑';self.active={}
        self.usage={'requests':0,'successful_responses':0,'input_tokens':0,'output_tokens':0,'total_tokens':0,'estimated_cost':None}
        self.stop_event=threading.Event();self.media_cache={};self._media_locks={}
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
            present={x['call_id']:x for m in resume['models'] if m['model'] in self.execution_models for r in m['rounds'] for u in r['units'] for x in u['instances'] if x['call_id'] in b['records']}
            for cid,item in present.items():
                if item['auto_outcome']=='incomplete':
                    prior=b['records'][cid]
                    resolved_review = (prior.get('status')=='ok' and prior.get('answer_text')
                                       and item.get('human_review') and item['verified_outcome'] in ('correct','incorrect'))
                    recover_missing_judge = (config.get('solver_identity_policy') in ('strict','report_only','requested') and prior.get('identity_status')!='mismatch' and prior.get('status')=='ok' and prior.get('answer_text') and not prior.get('grade') and ((config.get('solver_identity_policy')=='report_only' and prior.get('judge_error')=='RuntimeError') or prior.get('recovery_authorized',{}).get('action')=='retry_missing_judge_once'))
                    if not (resolved_review or recover_missing_judge):
                        reason = prior.get('error') or prior.get('judge_error') or prior.get('status', 'unknown')
                        message = f'Existing incomplete/invalid call requires explicit reconciliation: {cid} ({reason})'
                        if not self.isolate_resume_errors:
                            raise ValueError(message)
                        model = next(call['model'] for call in plan['calls'] if call['call_id'] == cid)
                        self.resume_blocks.setdefault(name, {}).setdefault(model, message)
    def matches_identity(self,requested,returned):
        if self.config.get('solver_identity_policy')=='requested':return True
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
            if self.calls>=self.request_limit:raise RuntimeError('Call budget reached')
            self.calls+=1;self.usage['requests']+=1
        # Exactly one attempt: interrupted/failed billable requests are not blindly retried.
        raw,_=self.client.request(path,body)
        with self.lock:
            self.usage['successful_responses']+=1
            u=raw.get('usageMetadata',raw.get('usage',{}))
            inp=u.get('promptTokenCount',u.get('prompt_tokens',u.get('input_tokens',0))) or 0
            outp=u.get('candidatesTokenCount',u.get('completion_tokens',u.get('output_tokens',0))) or 0
            tot=u.get('totalTokenCount',u.get('total_tokens',inp+outp)) or 0
            self.usage['input_tokens']+=inp
            self.usage['output_tokens']+=outp
            self.usage['total_tokens']+=tot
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
    def video_frames(self,bundle,call,route):
        key='full' if call['cutoff_sec'] is None else str(call['cutoff_sec']).removesuffix('.0')
        item=bundle['media'][key];path=Path(item['path'])
        if item.get('boundary_verified') is not True:raise ValueError('Unverified media boundary')
        if path.stat().st_size!=item['bytes']:raise ValueError('Media size differs from freeze')
        frame_fps=float(route.get('frame_fps', 1.0))
        max_frames=int(route.get('max_frames', 500))
        width=int(route.get('frame_width', 768))
        quality=int(route.get('frame_quality', 5))
        cache_key=('frames', str(path), frame_fps, max_frames, width, quality)
        with self.lock:
            cached=self.media_cache.get(cache_key)
            if cached is not None:
                return cached
            key_lock=self._media_locks.setdefault(cache_key, threading.Lock())
        with key_lock:
            with self.lock:
                cached=self.media_cache.get(cache_key)
                if cached is not None:
                    return cached
            if sha(path)!=item['sha256']:raise ValueError('Media changed after freeze')
            frames=extract_video_frames(path, max_frames=max_frames, width=width, quality=quality, frame_fps=frame_fps)
            with self.lock:
                self.media_cache[cache_key]=frames
            return frames
    def persist(self,b):
        with self.lock:
            save(self.output/b['name']/'records.json',b['records'])
            save(self.output/b['name']/'summary.json',self.protocol.summarize(b['plan'],b['records']))
            self.update(self)
    def can_skip_call_error(self, error):
        return False

    def solve(self,b,call):
        plan=b['plan'];record={k:call[k] for k in ('call_id','model','round','question_id','instance_id','cutoff_sec')}
        record.update(plan_id=plan['plan_id'],status='running',started_at=now())
        with self.lock:
            b['records'][call['call_id']]=record
            self.persist(b)
        label = f"{b['label']} · {call['model']} · R{call['round']:02d} · {call['question_id']} / {call['instance_id']}"
        try:
            self.emit(label + '：正在请求视频作答')
            with self.lock:
                payload=self.protocol.solver_payload(plan,call,b['records'])
            prompt=self.protocol.SOLVER_PROMPT+'\nINPUT DATA:\n'+json.dumps(payload,ensure_ascii=False)
            route=self.config.get('model_routes',{}).get(call['model'],{})
            route_proto=route.get('protocol','gemini_native')
            chat=route_proto=='openai_chat'
            anthropic=route_proto=='anthropic_messages'
            video_mode=route.get('video_mode') or ('image_frames' if anthropic else ('video_url' if chat else 'gemini_inline'))
            if anthropic:
                frames=self.video_frames(b,call,route)
                content=[]
                archived_content=[]
                for frame_label, frame_b64 in frames:
                    content.append({'type':'text','text':frame_label})
                    content.append({'type':'image','source':{'type':'base64','media_type':'image/jpeg','data':frame_b64}})
                    archived_content.append({'type':'text','text':frame_label})
                    archived_content.append({'type':'image','source':{'type':'base64','media_type':'image/jpeg','data':'[IMAGE_BASE64_OMITTED]'}})
                content.append({'type':'text','text':prompt})
                archived_content.append({'type':'text','text':prompt})
                body={'model':call['model'],
                      'system':'Always return a single valid JSON object matching {"answer_text": "..."} with no surrounding prose or markdown.',
                      'messages':[{'role':'user','content':content}],
                      'max_tokens':self.config['solver_max_output_tokens']}
                endpoint='/v1/messages'
                archived_request={**{k:v for k,v in body.items() if k!='messages'},
                                  'messages':[{'role':'user','content':archived_content}]}
            elif chat:
                if video_mode=='image_frames':
                    frames=self.video_frames(b,call,route)
                    content=[]
                    for frame_label, frame_b64 in frames:
                        content.append({'type':'text','text':frame_label})
                        content.append({'type':'image_url','image_url':{'url':'data:image/jpeg;base64,'+frame_b64}})
                    content.append({'type':'text','text':prompt})
                    body={'model':call['model'],'messages':[{'role':'user','content':content}],
                          'temperature':self.config['solver_temperature'],
                          'max_tokens':self.config['solver_max_output_tokens']}
                    if route.get('response_format','json_object')!='none':
                        body['response_format']={'type':'json_object'}
                    endpoint='/v1/chat/completions'
                    archived_content=[]
                    for part in content:
                        if part.get('type')=='image_url':
                            archived_content.append({'type':'image_url','image_url':{'url':'data:image/jpeg;base64,[IMAGE_BASE64_OMITTED]'}})
                        else:
                            archived_content.append(dict(part))
                    archived_request={**{k:v for k,v in body.items() if k!='messages'},
                                      'messages':[{'role':'user','content':archived_content}]}
                else:
                    media_part=self.media(b,call)
                    data=media_part['inlineData']['data']
                    body={'model':call['model'],'messages':[{'role':'user','content':[
                        {'type':'video_url','video_url':{'url':'data:video/mp4;base64,'+data}},
                        {'type':'text','text':prompt}]}], 'temperature':self.config['solver_temperature'],
                        'max_tokens':self.config['solver_max_output_tokens']}
                    if route.get('response_format','json_object')!='none':
                        body['response_format']={'type':'json_object'}
                    endpoint='/v1/chat/completions'
                    archived_request=json.loads(json.dumps(body))
                    archived_request['messages'][0]['content'][0]['video_url']['url']='data:video/mp4;base64,[VIDEO_BASE64_OMITTED]'
            else:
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
            effective_base=(self.client.active_base_url(call['model']) if hasattr(self.client,'active_base_url') else None) or route.get('base_url',self.config.get('endpoint'))
            record.update(solver_request={'model':call['model'],**archived_request},solver_endpoint=endpoint,
                          solver_base_url=effective_base)

            self.persist(b)
            raw=self.request(endpoint,body,'solver')
            post_base=self.client.active_base_url(call['model']) if hasattr(self.client,'active_base_url') else None
            with self.lock:
                if post_base:record['solver_base_url']=post_base
                record['solver_raw']=raw
                record['usage']=raw.get('usageMetadata',raw.get('usage',{}))
                self.persist(b)
            if not isinstance(raw, dict) or not raw:
                raise ValueError('Invalid response: empty solver response')
            if is_truncated_thought_only(raw):
                raise ValueError('Invalid response: truncated thought-only stream')
            returned=raw.get('model') if (chat or anthropic) else raw.get('modelVersion')
            if not self.matches_identity(call['model'],returned):
                with self.lock:
                    record.update(reported_model_version=returned,identity_status='mismatch',solver_raw=raw,usage=raw.get('usageMetadata',raw.get('usage',{})))
                raise ValueError('Unexpected model identity: '+str(returned))
            if anthropic:
                if raw.get('stop_reason') not in (None, 'end_turn'):
                    raise ValueError('Incomplete chat response')
                text=''.join(part.get('text','') for part in raw.get('content',[]) if isinstance(part,dict) and part.get('type')=='text')
                answer=_parse_json_content(text)
            elif chat:
                choice=raw.get('choices',[{}])[0]
                if choice.get('finish_reason')!='stop':raise ValueError('Incomplete chat response')
                answer=_parse_json_content(choice.get('message',{}).get('content',''))
            else:
                answer=extract(raw)
            if not isinstance(answer,dict) or not isinstance(answer.get('answer_text'),str) or not answer['answer_text'].strip():raise ValueError('Invalid response: missing answer_text')
            with self.lock:
                record.update(status='ok',answer_text=answer['answer_text'],answer_sha256=self.protocol.answer_sha256(answer['answer_text']),reported_model_version=returned,identity_status=('requested' if self.config.get('solver_identity_policy')=='requested' else 'unresolved' if self.config.get('solver_identity_policy')=='report_only' else 'verified'),usage=raw.get('usageMetadata',raw.get('usage',{})),solver_raw=raw,completed_at=now())
                self.persist(b)
            self.emit(label + '：已取得答案，正在判分')
            self.grade(b,call,record,payload['prior_generated_turns'])
        except Exception as error:
            skip = self.can_skip_call_error(error)
            if not skip:
                self.stop_event.set()
            err_base=self.client.active_base_url(call['model']) if hasattr(self.client,'active_base_url') else None
            with self.lock:
                if err_base and record.get('status')!='ok':record['solver_base_url']=err_base
                if record.get('status')!='ok':record.update(status='error',error=safe_error(error),completed_at=now())
                else:record['judge_error']=safe_error(error)
                if hasattr(error,'transport_details'):
                    record['judge_transport_error' if record.get('status')=='ok' else 'solver_transport_error']=error.transport_details
                self.persist(b)
            if not isinstance(error, DeferredCall):
                self.emit(label + ('：本次跳过 · ' if skip else '：调用中止 · ') + safe_error(error), 'warning' if skip else 'error')
            raise
    def judge_options(self):
        return [(self.config['judge_model'], 2048)]

    def grade(self, b, call, record, actual_prior):
        plan = b['plan']
        if self.protocol.digest(b['card']) != plan['card_content_sha256'] or self.protocol.digest(b['audit']) != plan['audit_content_sha256']:
            raise ValueError('Reference changed')
        payload = self.protocol.judge_payload(b['card'], b['audit'], call, record['answer_text'], actual_prior)
        prompt = self.protocol.JUDGE_PROMPT+'\nINPUT DATA:\n'+json.dumps(payload, ensure_ascii=False)
        options = self.judge_options()
        for number, (model, max_tokens) in enumerate(options, 1):
            body = {'model':model, 'messages':[{'role':'user','content':prompt}], 'temperature':0,
                    'max_tokens':max_tokens, 'response_format':{'type':'json_object'}}
            attempt = {'attempt_in_pass':number, 'model':model, 'max_tokens':max_tokens, 'started_at':now()}
            with self.lock:
                record.setdefault('judge_attempts', []).append(attempt)
                self.persist(b)
            try:
                raw = self.request('/v1/chat/completions', body, 'judge')
            except Exception as error:
                with self.lock:
                    attempt.update(error=safe_error(error), finished_at=now())
                    if hasattr(error, 'transport_details'):
                        attempt['transport_error'] = error.transport_details
                    self.persist(b)
                raise
            with self.lock:
                attempt.update(response=raw, finished_at=now())
                record.update(judge_raw=raw, judge_requested_model=model)
                self.persist(b)
            reported = raw.get('model') if isinstance(raw, dict) else None
            if self.config.get('solver_identity_policy') not in ('requested', 'strict') and not self.matches_identity(model, reported):
                raise ValueError('Unexpected model identity: '+str(reported))
            try:
                grade = parse_grade_response(raw)
            except ValueError as error:
                with self.lock:
                    attempt['error'] = safe_error(error)
                    self.persist(b)
                if number == len(options):
                    raise
                self.emit(f"{call['call_id']} Judge 第 {number} 次输出无效，下一次用 {options[number][0]} 重试。", 'warning')
                continue
            grade.update(plan_id=plan['plan_id'], call_id=call['call_id'], answer_sha256=record['answer_sha256'],
                         source='model', model=model, reported_model_version=reported)
            with self.lock:
                record.pop('judge_error', None)
                record.pop('judge_transport_error', None)
                record.pop('recovery_authorized', None)
                record.update(grade=grade, judge_usage=raw.get('usage', {}))
                self.persist(b)
            break
        self.emit(f"{b['label']} · {call['model']} · R{call['round']:02d} · {call['question_id']} / {call['instance_id']}：自动判分 {grade['verdict']}")
        if grade['verdict'] == 'invalid_reference':
            self.stop_event.set()
            raise ValueError('Invalid response: reference requires review')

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
                for model in self.execution_models:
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
    def operator_stop_requested(self):
        return False

    def run(self):
        self.state='running';self.emit(self.config.get('run_label','Argon 首轮试跑')+'已开始；指定三模型验收与本次诊断分开记录。')
        with ThreadPoolExecutor(max_workers=self.config['workers']) as pool:list(pool.map(self.video_round,self.bundles))
        if self.operator_stop_requested():
            self.state = 'stopped'
            self.emit('已终止本次运行。已收到的结果已保存，可继续评估。')
        elif self.stop_event.is_set():
            self.state = 'blocked'
            self.emit('试跑暂停，技术异常未计成答错。', 'error')
        elif self.has_gaps:
            self.state = 'partial'
            self.emit('本次已跑完可运行的题，未完成项可在续跑时补齐。')
        else:
            self.state = 'complete'
            self.emit('当前批次执行结束，请查看逐模型汇总及待复核状态。')
