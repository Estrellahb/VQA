#!/usr/bin/env python3
"""Portable reviewed-ZIP intake -> validation -> review -> final case."""
import argparse,contextlib,datetime,getpass,io,json,math,os,re,shlex,shutil,sys,tempfile
if __name__ == '__main__' and not sys.flags.utf8_mode:
 os.execv(sys.executable, [sys.executable, '-X', 'utf8', *sys.argv])
from pathlib import Path
BASE=Path(__file__).resolve().parent
sys.path.insert(0,str(BASE/'validation'))
import run as engine
import receive,deliver

KNOWN_EVAL_MODELS = ('gemini-4-neon', 'gemini-4-argon', 'gemini-4-carbon', 'claude-opus-5-5')

def parse_model_list(raw):
 if not raw: return []
 items = [raw] if isinstance(raw, str) else list(raw)
 out = []
 for item in items:
  for part in re.split(r'[,\s]+', str(item or '').strip()):
   if part and part not in out:
    out.append(part)
 return out

def compute_skipped_models(invoked, explicit_skip=None):
 inv_set = set(invoked or [])
 skipped = [m for m in KNOWN_EVAL_MODELS if m not in inv_set]
 for m in parse_model_list(explicit_skip):
  if m not in inv_set and m not in skipped:
   skipped.append(m)
 return skipped

GEMINI_FPS_AUTO_THRESHOLD_SEC = 600.0
GEMINI_FPS_AUTO_SHORT = 1.0
GEMINI_FPS_AUTO_LONG = 0.5

def format_cli_command(action, target, models=None, skip_models=None, rounds=None, gemini_fps=None):
 parts = ['python3', 'VideoQA_Validation_Workflow/workflow.py', action, str(target)]
 inv = parse_model_list(models)
 if inv:
  parts.extend(['--models', ','.join(inv)])
 sk = parse_model_list(skip_models)
 if sk:
  parts.extend(['--skip-models', ','.join(sk)])
 if rounds is not None:
  parts.extend(['--rounds', str(int(rounds))])
 if gemini_fps is not None:
  parts.extend(['--gemini-fps', format_gemini_fps_arg(gemini_fps)])
 return ' '.join(shlex.quote(p) for p in parts)

def normalize_rounds(rounds):
 if rounds is None: return None
 val = int(rounds)
 if val < 1 or val > 5:
  raise ValueError('--rounds must be between 1 and 5')
 return val

def normalize_gemini_fps(gemini_fps):
 if gemini_fps is None: return None
 if isinstance(gemini_fps, str):
  s = gemini_fps.strip().lower()
  if not s: return None
  if s == 'auto': return 'auto'
 val = float(gemini_fps)
 if not math.isfinite(val) or not (0 < val <= 30):
  raise ValueError('--gemini-fps must be "auto" or in (0, 30]')
 return val

def format_gemini_fps_arg(gemini_fps):
 norm = normalize_gemini_fps(gemini_fps)
 if norm == 'auto':
  return 'auto'
 return f'{float(norm):g}'

def resolve_effective_gemini_fps(raw_fps, duration_sec=None, cfg=None):
 norm = normalize_gemini_fps(raw_fps)
 if norm is None:
  norm = normalize_gemini_fps((cfg or {}).get('gemini_fps')) or 0.25
 if norm == 'auto':
  threshold = float((cfg or {}).get('gemini_fps_auto_threshold_sec', GEMINI_FPS_AUTO_THRESHOLD_SEC))
  short_fps = float((cfg or {}).get('gemini_fps_short', GEMINI_FPS_AUTO_SHORT))
  long_fps = float((cfg or {}).get('gemini_fps_long', GEMINI_FPS_AUTO_LONG))
  if duration_sec is None:
   return long_fps
  return short_fps if float(duration_sec) < threshold else long_fps
 return float(norm)

def read(p):return json.loads(Path(p).read_text(encoding='utf-8'))
def save(p,d):engine.save(p,d)
def stamp():return datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')
def paths():
 for n in ['inbox','jobs','ready','results']: (BASE/n).mkdir(exist_ok=True)
def job_path(name):
 p=(BASE/'jobs'/name).resolve()
 if p.parent!=(BASE/'jobs').resolve() or not (p/'job.json').is_file():raise ValueError('Unknown job; use the job ID from start/status')
 return p
def credentials():
 from routes import ENV_VAR_NAMES
 env=BASE/'.env.local'
 if env.exists():
  for line in env.read_text(encoding='utf-8').splitlines():
   stripped=line.strip()
   if not stripped or stripped.startswith('#'):continue
   k,sep,v=stripped.removeprefix('export ').partition('=')
   if sep and k in ENV_VAR_NAMES:os.environ.setdefault(k,v.strip().strip('"\''))

def solver_setup(routes_cfg=None, settings_cfg=None, models=None, skip_models=None):
 from routes import resolve_solver_setup, is_valid_model_id
 routes_cfg=read(BASE/'config/routes.json') if routes_cfg is None else routes_cfg
 settings_cfg=read(BASE/'config/settings.json') if settings_cfg is None else settings_cfg
 explicit_models = parse_model_list(models)
 explicit_skip = parse_model_list(skip_models)
 if explicit_models:
  bad = [m for m in explicit_models if not is_valid_model_id(m)]
  if bad:
   raise ValueError('Invalid --models value: ' + ', '.join(bad))
  env_copy = dict(os.environ)
  env_copy['SOLVER_MODELS'] = ','.join(explicit_models)
  setup = resolve_solver_setup(routes_cfg, settings_cfg, env=env_copy)
  setup['source'] = 'cli'
 else:
  setup = resolve_solver_setup(routes_cfg, settings_cfg, env=os.environ)
 if explicit_skip:
  skip_set = set(explicit_skip)
  remaining = [m for m in setup['models'] if m not in skip_set]
  if not remaining:
   raise ValueError('No execution models left after applying --skip-models: ' + ', '.join(explicit_skip))
  setup['models'] = remaining
  setup['routes'] = {m: r for m, r in setup['routes'].items() if m in remaining}
 setup['invoked_models'] = list(setup['models'])
 setup['skipped_models'] = compute_skipped_models(setup['models'], explicit_skip)
 return setup

def doctor():
 from routes import resolve_role_config, MODEL_ROLE_PREFIX
 tools={n:shutil.which(n) for n in ['ffmpeg','ffprobe']}
 routes_cfg=read(BASE/'config/routes.json'); settings_cfg=read(BASE/'config/settings.json')
 setup=solver_setup(routes_cfg, settings_cfg)
 active_routes=setup['routes']
 active_models=setup['models'] or ['gemini-4-argon','gemini-4-carbon','gemini-4-neon']
 roles={}
 for m in active_models:
  r=active_routes.get(m, {})
  role=MODEL_ROLE_PREFIX.get(m) or ('SOLVER' if r.get('key_env')=='SOLVER_API_KEY' else m.upper())
  default_url=r.get('base_url', settings_cfg['base_url'])
  default_key=r.get('key_env', 'SOLVER_API_KEY')
  try:
   url,key,backup=resolve_role_config(role, default_url, default_key)
   entry=roles.get(role)
   if entry and 'models' in entry:
    if m not in entry['models']:
     entry['models'].append(m)
   else:
    roles[role]={
     'models':[m],'url':url,'protocol':r.get('protocol','gemini_native'),
     'video_mode':r.get('video_mode','gemini_inline'),'key_present':bool(key),
     'backup_url':backup[0] if backup else None,'backup_ready':bool(backup),
    }
  except ValueError as err:
   roles[role]={'models':[m],'error':str(err)}
 try:
  url,key,backup=resolve_role_config('JUDGE',settings_cfg['base_url'],'GEMINI_API_KEY')
  roles['JUDGE']={'url':url,'judge_model':settings_cfg['judge_model'],'key_present':bool(key),'backup_url':backup[0] if backup else None,'backup_ready':bool(backup)}
 except ValueError as err:
  roles['JUDGE']={'error':str(err)}
 return {'python':sys.version.split()[0], 'python_ok':sys.version_info>=(3,11),'tools':tools,
         'solver_source':setup['source'],'active_models':active_models,
         'credentials_present':{k:bool(os.environ.get(k)) for k in ['SOLVER_API_KEY','GEMINI_API_KEY','ALT_GATEWAY_API_KEY','NEON_API_KEY','ARGON_API_KEY','CARBON_API_KEY','JUDGE_API_KEY']},
         'effective_roles':roles,
         'input':str(BASE/'inbox'),'output':str(BASE/'ready'),'configured_routes':active_routes}
def update(job,**fields):
 d=read(job/'job.json');d.update(fields);save(job/'job.json',d);return d

def start(source=None,offline=False,confirmed=False,stop_file=None,video_accel=None,models=None,skip_models=None,rounds=None,gemini_fps=None):
 paths()
 rounds = normalize_rounds(rounds)
 gemini_fps = normalize_gemini_fps(gemini_fps)
 cfg_default = read(BASE/'config/settings.json')
 eff_gemini_fps = gemini_fps if gemini_fps is not None else (normalize_gemini_fps(cfg_default.get('gemini_fps')) or 0.25)
 setup_preview = solver_setup(models=models, skip_models=skip_models)
 if source is None:
  files=list((BASE/'inbox').glob('*.zip'))
  if len(files)!=1:raise ValueError('Place exactly one ZIP in inbox or specify its path')
  source=files[0]
 source=Path(source).resolve();digest=engine.sha(source)
 registrations=BASE/'jobs'/'.intake'
 registrations.mkdir(exist_ok=True)
 claim=registrations/digest
 claim.mkdir(exist_ok=True)
 with engine.run_lock(claim):
  for f in (BASE/'jobs').glob('*/job.json'):
   if read(f).get('input_sha256')==digest:raise ValueError('This ZIP already has job '+f.parent.name+'; use resume/status, not duplicate billing')
  name=stamp()+'_'+digest[:8];job=(BASE/'jobs'/name).resolve();job.mkdir()
  target_rounds = rounds if rounds is not None else 2
  save(job/'job.json',{
   'id':name,'input_sha256':digest,'input_filename':source.name,'state':'receiving',
   'invoked_models':setup_preview['invoked_models'],
   'skipped_models':setup_preview['skipped_models'],
   'target_rounds':target_rounds,
   'gemini_fps':eff_gemini_fps,
   'gemini_fps_policy':'auto' if eff_gemini_fps == 'auto' else 'fixed',
   'cli_command':format_cli_command('start', source.name, setup_preview['invoked_models'], rounds=target_rounds, gemini_fps=eff_gemini_fps),
  })
 try:
  with contextlib.redirect_stdout(io.StringIO()):receive.receive(source,job/'received')
  receipt=read(job/'received/validation_case/revision-receipt.json')
  review=Path(receipt['review_folder']);case=job/'received/validation_case'
  update(job,review_folder=str(review.relative_to(job)),case_dir=str(case.relative_to(job)),state='received')
  return resume(name,offline,confirmed,stop_file=stop_file,video_accel=video_accel,models=models,skip_models=skip_models,rounds=rounds,gemini_fps=eff_gemini_fps)
 except Exception as e:
  update(job,state='blocked',error=engine.Runner.__module__+': '+type(e).__name__ if not isinstance(e,ValueError) else str(e));raise

def run_path(job):
 name=read(job/'job.json').get('run_directory','run')
 path=(job/name).resolve()
 if path.parent!=job.resolve():raise ValueError('Run directory must be directly inside job')
 return path

def prepare(job,accept_missing_review_binding=False,video_accel=None,models=None,skip_models=None,rounds=None,gemini_fps=None):
 d=read(job/'job.json');run=run_path(job)
 if (run/'run.json').is_file():return
 if run.exists():raise ValueError('Partial prepare exists; inspect job/run before retry. No automatic deletion')
 cfg=read(BASE/'config/settings.json')
 setup=solver_setup(settings_cfg=cfg, models=models, skip_models=skip_models)
 exec_models=setup['models']
 target_rounds = normalize_rounds(rounds) if rounds is not None else int(d.get('target_rounds') or 2)
 requested_fps = normalize_gemini_fps(gemini_fps)
 if requested_fps is None:
  saved_fps_spec = 'auto' if d.get('gemini_fps_policy') == 'auto' else d.get('gemini_fps')
  requested_fps = normalize_gemini_fps(saved_fps_spec)
 if requested_fps is None:
  requested_fps = normalize_gemini_fps(cfg.get('gemini_fps')) or 0.25
 if requested_fps == 'auto':
  card_path = job/d['review_folder']/'questions.bilingual.json'
  duration_sec = read(card_path).get('duration_sec') if card_path.is_file() else None
  eff_gemini_fps = resolve_effective_gemini_fps('auto', duration_sec, cfg)
  threshold = float(cfg.get('gemini_fps_auto_threshold_sec', GEMINI_FPS_AUTO_THRESHOLD_SEC))
  if duration_sec is not None:
   cmp_op = '<' if float(duration_sec) < threshold else '>='
   print(f'[Gemini FPS] auto 自适应策略：视频时长 {float(duration_sec):.1f}s {cmp_op} {threshold:g}s → 使用 {eff_gemini_fps:g} fps', flush=True)
  else:
   print(f'[Gemini FPS] auto 自适应策略：未读取到时长，保守回退使用 {eff_gemini_fps:g} fps', flush=True)
  fps_policy = 'auto'
 else:
  eff_gemini_fps = float(requested_fps)
  fps_policy = 'fixed'
 identity_policy=setup['overrides'].get('solver_identity_policy', cfg.get('solver_identity_policy'))
 max_output_tokens=setup['overrides'].get('solver_max_output_tokens', cfg.get('solver_max_output_tokens'))
 with tempfile.TemporaryDirectory(prefix='routes-',dir=job) as tmp_routes_dir:
  routes_path=BASE/'config/routes.json'
  if setup['source'] in ('env', 'cli') or setup['routes']:
   routes_path=Path(tmp_routes_dir)/'routes.resolved.json'
   save(routes_path, setup['routes'])
  args=engine.parser().parse_args(['prepare','--case-dir',str(job/d['case_dir']),
   '--review-folder',str(job/d['review_folder']),'--run-dir',str(run),
   '--base-url',cfg['base_url'],'--judge-model',cfg['judge_model'],
   '--routes',str(routes_path),'--workers',str(cfg['workers']),
   '--fps',f'{eff_gemini_fps:g}',
   '--max-inline-mb',str(cfg['max_inline_mb']),'--max-requests',str(cfg['max_requests']),
   '--video-accel',engine.resolve_video_accel(video_accel,cfg.get('video_accel','auto')),
   *(['--models', *exec_models, '--plan-models', *exec_models] if exec_models else []),
   *(['--solver-identity-policy', identity_policy] if identity_policy else []),
   *(['--solver-max-output-tokens', str(max_output_tokens)] if max_output_tokens is not None else []),
   *(['--transcode', '--crf', str(cfg.get('transcode_crf',23))] if cfg.get('transcode') else []),
   *(['--auto-transport'] if cfg.get('auto_transport') else []),
   *(['--accept-missing-review-binding'] if accept_missing_review_binding else []),
   *(['--direct-default'] if cfg.get('default_use_proxy') is False else [])])
  engine.prepare(args)
 update(job,state='prepared',error=None,
        execution_models=exec_models,
        invoked_models=setup['invoked_models'],
        skipped_models=setup['skipped_models'],
        target_rounds=target_rounds,
        gemini_fps=eff_gemini_fps,
        gemini_fps_policy=fps_policy,
        cli_command=d.get('cli_command') or format_cli_command('start', d.get('input_filename') or job.name, exec_models, rounds=target_rounds, gemini_fps=requested_fps))

def collect(job,confirmed=False,target_rounds=None,expected_models=None,skipped_models=None):
 d=read(job/'job.json');run=run_path(job);ctx=deliver.context(run)
 if d['state']=='ready' and (BASE/d['output']).is_file():return status(job.name)
 case=job/d['case_dir'];report=case/'qc-report.md'
 if report.is_file() and report.stat().st_size:
  binding={'report_sha256':engine.sha(report),'plan_id':ctx.plan['plan_id']}
  if confirmed:update(job,qc_confirmation=binding)
  confirmed=confirmed or d.get('qc_confirmation')==binding
 else:confirmed=False
 snapshot=job/'review'/stamp();snapshot.mkdir(parents=True)
 review=deliver.review_export(ctx,snapshot/'decisions.csv')
 exported=deliver.export_case(ctx,job/d['case_dir'],snapshot/'case')
 update(job,state='awaiting_review_or_completion',snapshot=str(snapshot.relative_to(job)),
        review_rows=review['review_rows'],verified_gate=ctx.report['verified_gate'])
 policy=read(BASE/'config/settings.json').get('result_policy')
 eff_rounds = normalize_rounds(target_rounds) if target_rounds is not None else int(d.get('target_rounds') or 2)
 eff_models = list(expected_models) if expected_models else (d.get('invoked_models') or d.get('execution_models') or None)
 eff_skipped = list(skipped_models) if skipped_models is not None else (d.get('skipped_models') if isinstance(d.get('skipped_models'), list) else compute_skipped_models(eff_models or []))
 if policy=='two_rounds_any_model':
  outcome=deliver.two_round_outcome(ctx, target_rounds=eff_rounds, expected_models=eff_models)
  if outcome['status']!='pending':
   output,outcome=deliver.archive_result(
    ctx,snapshot,BASE/'results',job.name,
    target_rounds=eff_rounds, expected_models=eff_models, skipped_models=eff_skipped
   )
   update(job,state='result_'+outcome['status'],result_outcome=outcome,
          result_output=str(output.relative_to(BASE)),output=str(output.relative_to(BASE)))
 if ctx.report['verified_gate']=='pass' and confirmed:
  ready=BASE.resolve()/'ready'/(ctx.plan['video_id']+'_'+job.name+'_case.zip')
  if ready.exists():
   from case_pack import inspect_case
   if not inspect_case(ready,manual_report_binding=True)['formal_ready']:
    raise ValueError('Existing ready ZIP failed verification')
  else:
   with tempfile.TemporaryDirectory(prefix='case-stage-',dir=job) as staging:
    staged=Path(staging)/ready.name
    deliver.finalize(ctx,snapshot/'case',staged,True)
    staged.replace(ready)
  update(job,state='ready',output=str(ready.relative_to(BASE.resolve())))
 elif ctx.report['verified_gate']=='pass':update(job,state='awaiting_qc_confirmation')
 elif ctx.report['verified_gate']=='fail':update(job,state='difficulty_failed')
 return status(job.name)

def models_for_resume(run, selected):
 if not selected:return selected
 manifest=read(run/'run.json')
 frozen=read(run/manifest['result_dir']/'plan.json')['config']
 frozen_active=set(frozen.get('active_models') or frozen.get('models') or [])
 if frozen_active:
  dropped=[model for model in selected if model not in frozen_active]
  if dropped:
   print('按冻结运行计划延续已有模型，跳过未冻结模型：'+', '.join(dropped),flush=True)
   selected=[model for model in selected if model in frozen_active]
   if not selected:raise ValueError('No selected execution models exist in this frozen run plan')
 if 'gemini-4-carbon' not in selected:return selected
 route=frozen.get('model_routes',{}).get('gemini-4-carbon',{})
 if route.get('key_env')=='NEON_API_KEY' or route.get('base_url','').startswith('http://gateway.example.invalid:18620'):
  print('Carbon 暂不加入此旧任务：冻结路由仍是团队网关，需要用旧网关建立新运行版本。',flush=True)
  remaining=[model for model in selected if model!='gemini-4-carbon']
  if not remaining:raise ValueError('Carbon must use the old gateway; migrate this run before continuing')
  return remaining
 return selected

def _copy_or_link(src, dst):
 try:
  os.link(src, dst)
 except OSError:
  shutil.copy2(src, dst)


def _prune_run_models_locked(job, target_models, *, reason_key='model_prune_revision', version_prefix='run-subset-'):
 """Create a clean versioned run restricted to target_models, preserving all verified records for retained models."""
 previous=run_path(job)
 with engine.run_lock(previous):
  current=read(job/'job.json')
  if current['state']=='ready':raise ValueError('Do not modify a delivered ready job')
  manifest,bundle=engine.load_run(previous)
  old_plan=bundle['plan']
  old_config=old_plan['config']
  old_models=list(old_plan.get('models') or old_config.get('models') or [])
  target_set=set(target_models or [])
  target=[m for m in target_models if m in set(old_models)]
  if not target:raise ValueError('No selected execution models exist in this frozen run plan')
  old_active=list(old_config.get('active_models') or old_models)
  if set(old_models)==set(target) and set(old_active)==set(target):
   return previous
  dropped=[m for m in old_models if m not in target_set]
  new_config={**old_config,'models':target,'active_models':target}
  if 'model_routes' in new_config and isinstance(new_config['model_routes'],dict):
   new_config['model_routes']={k:v for k,v in new_config['model_routes'].items() if k in target_set}
  plan={**old_plan,'models':target,'config':new_config}
  plan['calls']=[c for c in old_plan['calls'] if c['model'] in target_set]
  plan.pop('plan_id',None)
  plan['plan_id']=engine.protocol.digest(plan)
  engine.protocol.validate_plan(plan)
  retained={}
  carried=0
  for call in old_plan['calls']:
   if call['model'] not in target_set:continue
   cid=call['call_id']
   record=bundle['records'].get(cid)
   if record is None:continue
   if record.get('plan_id')!=old_plan['plan_id']:
    raise ValueError('Existing call does not belong to the previous plan: '+cid)
   if record.get('status')=='ok':
    if engine.protocol._response_issues(old_plan,call,record) or not record.get('solver_raw') or not record.get('solver_request'):
     raise ValueError('Cannot verify saved solver response: '+cid)
    carried+=1
   migrated=dict(record)
   if record.get('status')=='ok':
    for key in ('grade','human_review'):
     if key in record:
      grade=record[key]
      if engine.protocol._grade_issue(old_plan,call,record,grade,human=key=='human_review') is None:
       migrated[key]={**grade,'plan_id':plan['plan_id'],
                      'original_grade_plan_id':grade.get('original_grade_plan_id',old_plan['plan_id'])}
   retained[cid]={**migrated,'plan_id':plan['plan_id'],'original_solver_plan_id':record.get('original_solver_plan_id',old_plan['plan_id'])}
  version=version_prefix+stamp()
  root=job/version
  with tempfile.TemporaryDirectory(prefix='prune-models-stage-',dir=job) as temp:
   stage=Path(temp)/'run';stage.mkdir()
   for directory in ('source','media'):shutil.copytree(previous/directory,stage/directory,copy_function=_copy_or_link)
   updated={
    **manifest,
    'plan_id':plan['plan_id'],
    'created_at':engine.now(),
    'solver_calls_at_two_rounds':len(target)*2*plan['instances_per_round'],
    'solver_calls_at_five_rounds':len(target)*5*plan['instances_per_round'],
    reason_key:{
     'prior_run':previous.name,
     'prior_plan_id':old_plan['plan_id'],
     'prior_models':old_models,
     'dropped_models':dropped,
     'new_models':target,
     'saved_answers':carried,
    },
   }
   save(stage/'run.json',updated)
   save(stage/updated['result_dir']/'plan.json',plan)
   save(stage/updated['result_dir']/'records.json',retained)
   shutil.copy2(previous/'budget.json',stage/'budget.json')
   engine.load_run(stage)
   stage.replace(root)
  engine.refresh_status(root,'prepared')
  update(job,run_directory=version,prior_run_directory=previous.name,state='prepared',
         error=None,snapshot=None,review_rows=0,qc_confirmation=None,verified_gate='undetermined',
         execution_models=target,invoked_models=target,skipped_models=compute_skipped_models(target),
         result_outcome=None,result_output=None,output=None)
  print(f"按选中模型裁剪冻结运行计划：剔除 {', '.join(dropped)}，保留 {', '.join(target)}（复用已验证作答 {carried} 条，新版本 {version}）。",flush=True)
  return root


def resume(name,offline=False,confirmed=False,retry_failures=False,stop_file=None,accept_missing_review_binding=False,video_accel=None,models=None,skip_models=None,rounds=None,gemini_fps=None):
 rounds = normalize_rounds(rounds)
 gemini_fps = normalize_gemini_fps(gemini_fps)
 job=job_path(name);prepare(job,accept_missing_review_binding,video_accel,models=models,skip_models=skip_models,rounds=rounds,gemini_fps=gemini_fps)
 if offline:return status(name)
 # Engine owns exclusive execution lock, frozen hashes, budget and no-blind-retry policy.
 data=read(job/'job.json')
 if data['state']=='ready' and (BASE/data['output']).is_file():return status(name)
 if data['state'] in ('result_pass','result_fail') and data.get('result_output') and (BASE/data['result_output']).is_file():
  return status(name)
 with engine.run_lock(job):
  settings=read(BASE/'config/settings.json')
  run=run_path(job)
  result_policy=settings.get('result_policy')=='two_rounds_any_model'
  eff_rounds = rounds if rounds is not None else int(data.get('target_rounds') or 2)
  setup = solver_setup(settings_cfg=settings, models=models, skip_models=skip_models)
  selected=models_for_resume(run, setup['models'] or None)
  eff_skipped = compute_skipped_models(selected, skip_models)
  if selected:
   frozen_plan=read(run/read(run/'run.json')['result_dir']/'plan.json')
   frozen_models=list(frozen_plan.get('models') or frozen_plan.get('config',{}).get('models') or [])
   frozen_active=list(frozen_plan.get('config',{}).get('active_models') or frozen_models)
   if set(selected)<set(frozen_models) or set(selected)<set(frozen_active):
    run=_prune_run_models_locked(job, selected)
  if result_policy and deliver.two_round_outcome(deliver.context(run), target_rounds=eff_rounds, expected_models=selected)['status']!='pending':
   with engine.run_lock(run):return collect(job,confirmed,target_rounds=eff_rounds,expected_models=selected,skipped_models=eff_skipped)
  update(job,execution_models=selected,invoked_models=selected,skipped_models=eff_skipped,target_rounds=eff_rounds,error=None)
  result=engine.execute(run,execution_models=selected,retry_failures=retry_failures,stop_file=stop_file,
                        judge_fallback_model=settings.get('judge_fallback_model'),round_ceiling=eff_rounds if result_policy else rounds)
  update(job,state=result['state'])
  with engine.run_lock(run):
   collected=collect(job,confirmed,target_rounds=eff_rounds,expected_models=selected,skipped_models=eff_skipped)
  if result['state'] in ('blocked','partial','stopped') and collected['state'] not in ('ready','result_pass','result_fail'):
   update(job,state=result['state'])
   return status(name)
  return collected

def change_judge(name, model, refresh_carbon=False):
 if not model.strip():raise ValueError('Judge model is required')
 job=job_path(name)
 with engine.run_lock(job):
  previous=run_path(job)
  with engine.run_lock(previous):
   current=read(job/'job.json')
   if current['state']=='ready':raise ValueError('Do not change the Judge of a delivered job')
   manifest,bundle=engine.load_run(previous)
   old_plan=bundle['plan']
   old_config=old_plan['config']
   judge_changed=old_config['judge_model']!=model
   new_config={**old_config,'judge_model':model}
   if refresh_carbon:
    carbon=read(BASE/'config/routes.json')['gemini-4-carbon']
    if carbon['base_url']!='https://api.example.invalid' or carbon['key_env']!='GEMINI_API_KEY':
     raise ValueError('Carbon route must use the authorized old gateway')
    new_config['model_routes']={**old_config.get('model_routes',{}),'gemini-4-carbon':carbon}
   if new_config==old_config:return status(name)
   plan={**old_plan,'config':new_config}
   plan.pop('plan_id')
   plan['plan_id']=engine.protocol.digest(plan)
   engine.protocol.validate_plan(plan)
   retained={}
   carried=0
   for call in old_plan['calls']:
    cid=call['call_id']
    record=bundle['records'].get(cid)
    if record is None:continue
    if record.get('plan_id')!=old_plan['plan_id']:
     raise ValueError('Existing call does not belong to the previous plan: '+cid)
    if record.get('status')=='ok':
     if engine.protocol._response_issues(old_plan,call,record) or not record.get('solver_raw') or not record.get('solver_request'):
      raise ValueError('Cannot verify saved solver response: '+cid)
     carried+=1
    migrated={key:value for key,value in record.items() if not judge_changed or (
              key not in ('grade','human_review') and not key.startswith(('judge_', 'recovery_', 'parse_recovery_')))}
    if not judge_changed and record.get('status')=='ok':
     for key in ('grade','human_review'):
      if key in record:
       grade=record[key]
       if engine.protocol._grade_issue(old_plan,call,record,grade,human=key=='human_review') is None:
        migrated[key]={**grade,'plan_id':plan['plan_id'],
                       'original_grade_plan_id':grade.get('original_grade_plan_id',old_plan['plan_id'])}
    retained[cid]={**migrated,'plan_id':plan['plan_id'],'original_solver_plan_id':record.get('original_solver_plan_id',old_plan['plan_id'])}
   version=('run-carbon-' if refresh_carbon else 'run-judge-')+stamp()
   root=job/version
   with tempfile.TemporaryDirectory(prefix='judge-stage-',dir=job) as temp:
    stage=Path(temp)/'run';stage.mkdir()
    for directory in ('source','media'):shutil.copytree(previous/directory,stage/directory)
    updated={**manifest,'plan_id':plan['plan_id'],'created_at':engine.now(),
             'judge_revision':{'prior_run':previous.name,'prior_plan_id':old_plan['plan_id'],
             'prior_judge':old_plan['config']['judge_model'],'new_judge':model,'saved_answers':carried}}
    if refresh_carbon:
     updated['carbon_route_revision']={'previous':old_config.get('model_routes',{}).get('gemini-4-carbon'),
                                       'new':new_config['model_routes']['gemini-4-carbon']}
    save(stage/'run.json',updated)
    save(stage/updated['result_dir']/'plan.json',plan)
    save(stage/updated['result_dir']/'records.json',retained)
    shutil.copy2(previous/'budget.json',stage/'budget.json')
    engine.load_run(stage)
    stage.replace(root)
   engine.refresh_status(root,'prepared')
   update(job,run_directory=version,prior_run_directory=previous.name,state='prepared',
          error=None,snapshot=None,review_rows=0,qc_confirmation=None,verified_gate='undetermined',judge_model=model)
   if refresh_carbon:
    update(job,execution_models=read(BASE/'config/settings.json')['execution_models'])
    collect(job,False)
 return status(name)

def wait_to_change_judge(name, model, refresh_carbon=False):
 import time
 job=job_path(name)
 deadline=time.monotonic()+7200
 while True:
  try:
   return change_judge(name,model,refresh_carbon)
  except ValueError as error:
   if not str(error).startswith('Validation lock exists') or time.monotonic()>=deadline:
    raise
   if not (job/'.validation.lock').exists() and not (run_path(job)/'.validation.lock').exists():
    continue
   time.sleep(3)

def add_carbon(name):
 """Create a new versioned run adding gemini-4-carbon while retaining verified argon/neon records and spent budget."""
 job=job_path(name)
 with engine.run_lock(job):
  previous=run_path(job)
  with engine.run_lock(previous):
   current=read(job/'job.json')
   if current['state']=='ready':raise ValueError('Do not modify a delivered ready job')
   manifest,bundle=engine.load_run(previous)
   old_plan=bundle['plan']
   old_config=old_plan['config']
   old_models=list(old_plan.get('models') or old_config.get('models') or [])
   if 'gemini-4-carbon' in old_models and 'gemini-4-carbon' in (old_config.get('active_models') or old_models):
    return status(name)
   target_models=[m for m in ('gemini-4-argon','gemini-4-carbon','gemini-4-neon') if m in set(old_models)|{'gemini-4-carbon'}]
   new_config={**old_config,'models':target_models,'active_models':target_models}
   routes_file=BASE/'config/routes.json'
   if routes_file.is_file():
    routes_cfg=read(routes_file)
    if 'gemini-4-carbon' in routes_cfg:
     new_config['model_routes']={**old_config.get('model_routes',{}),'gemini-4-carbon':routes_cfg['gemini-4-carbon']}
   plan={**old_plan,'models':target_models,'config':new_config}
   plan['calls']=[
    {'call_id':f"{old_plan['video_id']}__{model}__r{rnd}__{unit['question_id']}__{task['instance_id']}",
     'model':model,'round':rnd,'question_id':unit['question_id'],
     'instance_id':task['instance_id'],'cutoff_sec':task['cutoff_sec'],
     'question_text':unit['question_text'],'ancestors':list(unit['ancestors'])}
    for model in target_models for rnd in range(1,old_plan['rounds']+1)
    for unit in old_plan['units'] for task in unit['task_instances']
   ]
   plan.pop('plan_id',None)
   plan['plan_id']=engine.protocol.digest(plan)
   engine.protocol.validate_plan(plan)
   retained={}
   carried=0
   for call in old_plan['calls']:
    cid=call['call_id']
    record=bundle['records'].get(cid)
    if record is None:continue
    if record.get('plan_id')!=old_plan['plan_id']:
     raise ValueError('Existing call does not belong to the previous plan: '+cid)
    if record.get('status')=='ok':
     if engine.protocol._response_issues(old_plan,call,record) or not record.get('solver_raw') or not record.get('solver_request'):
      raise ValueError('Cannot verify saved solver response: '+cid)
     carried+=1
    migrated=dict(record)
    if record.get('status')=='ok':
     for key in ('grade','human_review'):
      if key in record:
       grade=record[key]
       if engine.protocol._grade_issue(old_plan,call,record,grade,human=key=='human_review') is None:
        migrated[key]={**grade,'plan_id':plan['plan_id'],
                       'original_grade_plan_id':grade.get('original_grade_plan_id',old_plan['plan_id'])}
    retained[cid]={**migrated,'plan_id':plan['plan_id'],'original_solver_plan_id':record.get('original_solver_plan_id',old_plan['plan_id'])}
   version='run-add-carbon-'+stamp()
   root=job/version
   with tempfile.TemporaryDirectory(prefix='carbon-stage-',dir=job) as temp:
    stage=Path(temp)/'run';stage.mkdir()
    for directory in ('source','media'):shutil.copytree(previous/directory,stage/directory)
    updated={**manifest,'plan_id':plan['plan_id'],'created_at':engine.now(),
             'carbon_backfill_revision':{'prior_run':previous.name,'prior_plan_id':old_plan['plan_id'],
             'prior_models':old_models,'new_models':target_models,'saved_answers':carried}}
    save(stage/'run.json',updated)
    save(stage/updated['result_dir']/'plan.json',plan)
    save(stage/updated['result_dir']/'records.json',retained)
    shutil.copy2(previous/'budget.json',stage/'budget.json')
    engine.load_run(stage)
    stage.replace(root)
   engine.refresh_status(root,'prepared')
   update(job,run_directory=version,prior_run_directory=previous.name,state='prepared',
          error=None,snapshot=None,review_rows=0,qc_confirmation=None,verified_gate='undetermined',
          execution_models=target_models,result_outcome=None,result_output=None,output=None)
 return status(name)

def drop_carbon(name):
 """Create a clean two-model (argon+neon) versioned run retaining verified argon/neon records and spent budget."""
 job=job_path(name)
 with engine.run_lock(job):
  previous=run_path(job)
  with engine.run_lock(previous):
   current=read(job/'job.json')
   if current['state']=='ready':raise ValueError('Do not modify a delivered ready job')
   manifest,bundle=engine.load_run(previous)
   old_plan=bundle['plan']
   old_config=old_plan['config']
   old_models=list(old_plan.get('models') or old_config.get('models') or [])
   target_models=[m for m in ('gemini-4-argon','gemini-4-neon') if m in old_models]
   if not target_models:raise ValueError('No argon/neon models found in existing plan')
   if old_models==target_models and list(old_config.get('active_models') or old_models)==target_models:
    return status(name)
   new_config={**old_config,'models':target_models,'active_models':target_models}
   if 'model_routes' in new_config and isinstance(new_config['model_routes'],dict):
    new_config['model_routes']={k:v for k,v in new_config['model_routes'].items() if k!='gemini-4-carbon'}
   plan={**old_plan,'models':target_models,'config':new_config}
   plan['calls']=[c for c in old_plan['calls'] if c['model'] in target_models]
   plan.pop('plan_id',None)
   plan['plan_id']=engine.protocol.digest(plan)
   engine.protocol.validate_plan(plan)
   retained={}
   carried=0
   for call in old_plan['calls']:
    if call['model'] not in target_models:continue
    cid=call['call_id']
    record=bundle['records'].get(cid)
    if record is None:continue
    if record.get('plan_id')!=old_plan['plan_id']:
     raise ValueError('Existing call does not belong to the previous plan: '+cid)
    if record.get('status')=='ok':
     if engine.protocol._response_issues(old_plan,call,record) or not record.get('solver_raw') or not record.get('solver_request'):
      raise ValueError('Cannot verify saved solver response: '+cid)
     carried+=1
    migrated=dict(record)
    if record.get('status')=='ok':
     for key in ('grade','human_review'):
      if key in record:
       grade=record[key]
       if engine.protocol._grade_issue(old_plan,call,record,grade,human=key=='human_review') is None:
        migrated[key]={**grade,'plan_id':plan['plan_id'],
                       'original_grade_plan_id':grade.get('original_grade_plan_id',old_plan['plan_id'])}
    retained[cid]={**migrated,'plan_id':plan['plan_id'],'original_solver_plan_id':record.get('original_solver_plan_id',old_plan['plan_id'])}
   version='run-drop-carbon-'+stamp()
   root=job/version
   with tempfile.TemporaryDirectory(prefix='drop-carbon-stage-',dir=job) as temp:
    stage=Path(temp)/'run';stage.mkdir()
    for directory in ('source','media'):shutil.copytree(previous/directory,stage/directory)
    updated={**manifest,'plan_id':plan['plan_id'],'created_at':engine.now(),
             'carbon_drop_revision':{'prior_run':previous.name,'prior_plan_id':old_plan['plan_id'],
             'prior_models':old_models,'new_models':target_models,'saved_answers':carried}}
    save(stage/'run.json',updated)
    save(stage/updated['result_dir']/'plan.json',plan)
    save(stage/updated['result_dir']/'records.json',retained)
    shutil.copy2(previous/'budget.json',stage/'budget.json')
    engine.load_run(stage)
    stage.replace(root)
   engine.refresh_status(root,'prepared')
   update(job,run_directory=version,prior_run_directory=previous.name,state='prepared',
          error=None,snapshot=None,review_rows=0,qc_confirmation=None,verified_gate='undetermined',
          execution_models=target_models,result_outcome=None,result_output=None,output=None)
 return status(name)

def bump_max_tokens(name, max_tokens=None):
 """Create a new versioned run updating solver_max_output_tokens while retaining verified records and spent budget."""
 target=int(read(BASE/'config/settings.json').get('solver_max_output_tokens') or 24576) if max_tokens is None else int(max_tokens)
 if target<=0:raise ValueError('solver_max_output_tokens must be a positive integer')
 job=job_path(name)
 with engine.run_lock(job):
  previous=run_path(job)
  with engine.run_lock(previous):
   current=read(job/'job.json')
   if current['state']=='ready':raise ValueError('Do not modify a delivered ready job')
   manifest,bundle=engine.load_run(previous)
   old_plan=bundle['plan']
   old_config=old_plan['config']
   old_max=old_config.get('solver_max_output_tokens')
   if old_max==target:return status(name)
   new_config={**old_config,'solver_max_output_tokens':target}
   plan={**old_plan,'config':new_config}
   plan.pop('plan_id',None)
   plan['plan_id']=engine.protocol.digest(plan)
   engine.protocol.validate_plan(plan)
   retained={}
   carried=0
   for call in old_plan['calls']:
    cid=call['call_id']
    record=bundle['records'].get(cid)
    if record is None:continue
    if record.get('plan_id')!=old_plan['plan_id']:
     raise ValueError('Existing call does not belong to the previous plan: '+cid)
    if record.get('status')=='ok':
     if engine.protocol._response_issues(old_plan,call,record) or not record.get('solver_raw') or not record.get('solver_request'):
      raise ValueError('Cannot verify saved solver response: '+cid)
     carried+=1
    migrated=dict(record)
    if record.get('status')=='ok':
     for key in ('grade','human_review'):
      if key in record:
       grade=record[key]
       if engine.protocol._grade_issue(old_plan,call,record,grade,human=key=='human_review') is None:
        migrated[key]={**grade,'plan_id':plan['plan_id'],
                       'original_grade_plan_id':grade.get('original_grade_plan_id',old_plan['plan_id'])}
    retained[cid]={**migrated,'plan_id':plan['plan_id'],'original_solver_plan_id':record.get('original_solver_plan_id',old_plan['plan_id'])}
   version='run-maxtok-'+stamp()
   root=job/version
   with tempfile.TemporaryDirectory(prefix='maxtok-stage-',dir=job) as temp:
    stage=Path(temp)/'run';stage.mkdir()
    for directory in ('source','media'):shutil.copytree(previous/directory,stage/directory)
    updated={**manifest,'plan_id':plan['plan_id'],'created_at':engine.now(),
             'max_tokens_revision':{'prior_run':previous.name,'prior_plan_id':old_plan['plan_id'],
             'prior_max_output_tokens':old_max,'new_max_output_tokens':target,'saved_answers':carried}}
    save(stage/'run.json',updated)
    save(stage/updated['result_dir']/'plan.json',plan)
    save(stage/updated['result_dir']/'records.json',retained)
    shutil.copy2(previous/'budget.json',stage/'budget.json')
    engine.load_run(stage)
    stage.replace(root)
   engine.refresh_status(root,'prepared')
   update(job,run_directory=version,prior_run_directory=previous.name,state='prepared',
          error=None,snapshot=None,review_rows=0,qc_confirmation=None,verified_gate='undetermined',
          result_outcome=None,result_output=None,output=None)
 return status(name)

def status(name=None):
 if name is None:return [read(p) for p in sorted((BASE/'jobs').glob('*/job.json'))]
 job=job_path(name);d=read(job/'job.json')
 if (run_path(job)/'summary.json').exists():d['validation']=read(run_path(job)/'summary.json')
 d['job_directory']=str(job);return d

def finish(name,report=None,confirmed=False,decisions=None,reviewer=None):
 job=job_path(name);d=read(job/'job.json')
 if d['state']=='ready' and (BASE/d['output']).is_file():return status(name)
 with engine.run_lock(job), engine.run_lock(run_path(job)):
  engine.load_run(run_path(job))
  if report:
   target=job/d['case_dir']/'qc-report.md'
   if target.exists() and target.read_bytes()!=Path(report).read_bytes():
    history=job/'report_history';history.mkdir(exist_ok=True);shutil.copy2(target,history/(stamp()+'.md'))
   if Path(report).resolve()!=target.resolve():shutil.copy2(report,target)
  if decisions:
   if not reviewer:raise ValueError('Supply the actual reviewer name')
   deliver.review_import(deliver.context(run_path(job)),Path(decisions),reviewer)
   engine.refresh_status(run_path(job))
  return collect(job,confirmed)

def main():
 paths();credentials();p=argparse.ArgumentParser(description=__doc__)
 p.add_argument('--stop-file',type=Path,help=argparse.SUPPRESS)
 p.add_argument('--panel-log',action='store_true',help=argparse.SUPPRESS)
 s=p.add_subparsers(dest='command',required=True)
 s.add_parser('doctor')
 a=s.add_parser('start');a.add_argument('zip',nargs='?',type=Path);a.add_argument('--prepare-only',action='store_true');a.add_argument('--prompt-key',action='store_true');a.add_argument('--qc-confirmed',action='store_true')
 a.add_argument('--video-accel',choices=engine.VIDEO_ACCEL_MODES,help='FFmpeg acceleration for newly prepared media')
 a.add_argument('--models',nargs='+',help='Explicit models to invoke (comma or space separated; unselected models are skipped)')
 a.add_argument('--skip-models',nargs='+',help='Models to explicitly skip (comma or space separated)')
 a.add_argument('--rounds',type=int,help='Number of evaluation rounds per model (default: 2)')
 a.add_argument('--gemini-fps',type=normalize_gemini_fps,help='Gemini inline videoMetadata.fps ("auto": <600s 1fps / >=600s 0.5fps, or float in (0,30]; Opus frame_fps stays 1.0)')
 a=s.add_parser('resume');a.add_argument('job');a.add_argument('--accept-missing-review-binding',action='store_true');a.add_argument('--prepare-only',action='store_true');a.add_argument('--prompt-key',action='store_true');a.add_argument('--qc-confirmed',action='store_true')
 a.add_argument('--retry-failures',action='store_true',help='Retry failed solver/judge calls when resuming (default enabled for CLI resume)')
 a.add_argument('--video-accel',choices=engine.VIDEO_ACCEL_MODES,help='FFmpeg acceleration for newly prepared media')
 a.add_argument('--models',nargs='+',help='Explicit models to invoke (comma or space separated; unselected models are skipped)')
 a.add_argument('--skip-models',nargs='+',help='Models to explicitly skip (comma or space separated)')
 a.add_argument('--rounds',type=int,help='Number of evaluation rounds per model (default: 2)')
 a.add_argument('--gemini-fps',type=normalize_gemini_fps,help='Gemini inline videoMetadata.fps ("auto" or float; only applies when preparing a new run)')
 a=s.add_parser('status');a.add_argument('job',nargs='?')
 a=s.add_parser('change-judge');a.add_argument('job');a.add_argument('--model',required=True);a.add_argument('--wait',action='store_true');a.add_argument('--refresh-carbon-route',action='store_true')
 a=s.add_parser('add-carbon');a.add_argument('job')
 a=s.add_parser('drop-carbon');a.add_argument('job')
 a=s.add_parser('bump-max-tokens');a.add_argument('job');a.add_argument('--tokens',type=int)
 a=s.add_parser('finish');a.add_argument('job');a.add_argument('--qc-report',type=Path);a.add_argument('--qc-confirmed',action='store_true');a.add_argument('--decisions',type=Path);a.add_argument('--reviewer')
 a=p.parse_args()
 if getattr(a,'prompt_key',False):
  needed={'GEMINI_API_KEY'} | {r['key_env'] for r in solver_setup(models=getattr(a,'models',None), skip_models=getattr(a,'skip_models',None))['routes'].values()}
  for name in sorted(needed):
   if not os.environ.get(name):os.environ[name]=getpass.getpass(name+' (hidden; process memory only): ')
 try:
  if a.command=='doctor':r=doctor()
  elif a.command=='start':r=start(a.zip,a.prepare_only,a.qc_confirmed,stop_file=a.stop_file,video_accel=a.video_accel,models=a.models,skip_models=a.skip_models,rounds=a.rounds,gemini_fps=a.gemini_fps)
  elif a.command=='resume':r=resume(a.job,a.prepare_only,a.qc_confirmed,retry_failures=True,stop_file=a.stop_file,accept_missing_review_binding=a.accept_missing_review_binding,video_accel=a.video_accel,models=a.models,skip_models=a.skip_models,rounds=a.rounds,gemini_fps=a.gemini_fps)
  elif a.command=='change-judge':r=(wait_to_change_judge if a.wait else change_judge)(a.job,a.model,a.refresh_carbon_route)
  elif a.command=='add-carbon':r=add_carbon(a.job)
  elif a.command=='drop-carbon':r=drop_carbon(a.job)
  elif a.command=='bump-max-tokens':r=bump_max_tokens(a.job,a.tokens)
  elif a.command=='finish':r=finish(a.job,a.qc_report,a.qc_confirmed,a.decisions,a.reviewer)
  else:r=status(a.job)
  if a.panel_log:
   print(f"任务 {r['id']} · {r['state']}" + (f" · {r['output']}" if r.get('output') else ''),flush=True)
  else:print(json.dumps(r,ensure_ascii=False,indent=2))
  if a.command in ('start','resume') and not a.prepare_only and r.get('state')=='blocked':
   p.exit(2, 'Stopped: validation blocked; see task status and saved call details.\n')
 except Exception as e:
  message=str(e) if isinstance(e,ValueError) else type(e).__name__
  p.exit(2,'Stopped: '+message+'\n')
if __name__=='__main__':main()
