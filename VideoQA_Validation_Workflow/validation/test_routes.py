import os,json,unittest
from unittest.mock import patch
import run as workflow
from routes import RoutedClient,validate_routes
from test_run import FakeClient
import test_run

ROUTE={'gemini-4-neon':{'base_url':'https://alt-gateway.example.invalid','protocol':'openai_chat','key_env':'ALT_GATEWAY_API_KEY','max_request_bytes':10485760}}
class RoutesTest(unittest.TestCase):
 def test_secrets_rejected(self):
  r=json.loads(json.dumps(ROUTE));r['gemini-4-neon']['api_key']='secret'
  with self.assertRaises(ValueError):validate_routes(r)
 def test_route_and_judge_separation(self):
  default=FakeClient()
  with patch.dict(os.environ,{'ALT_GATEWAY_API_KEY':'test-only'}),patch('routes.Client') as client:
   obj=RoutedClient(default,ROUTE);obj.request('/v1/chat/completions',{'model':'gemini-4-neon'})
   client.return_value.request.assert_called_once()
 def test_cap_before_network(self):
  with patch.dict(os.environ,{'ALT_GATEWAY_API_KEY':'test-only'}),patch('routes.Client') as client:
   obj=RoutedClient(FakeClient(),ROUTE)
   with self.assertRaises(ValueError):obj.request('/v1/chat/completions',{'model':'gemini-4-neon','data':'x'*10485760})
   client.return_value.request.assert_not_called()

 def test_mixed_transport_archives_actual_chat(self):
  case=test_run.OrchestrationTest();case.setUp()
  try:
   path=case.root/'routes.json';path.write_text(json.dumps(ROUTE));case.prepare('--routes',str(path))
   class Chat(FakeClient):
    def request(self,path,body):
     payload=json.loads(body['messages'][0]['content'][1]['text'].split('INPUT DATA:\n')[1])
     return {'model':'provider-routed-backend','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'answer_text':'Actual generated answer for '+payload['question']})}}],'usage':{}},{}
   with patch.dict(os.environ,{'ALT_GATEWAY_API_KEY':'test-only'}),patch('routes.Client',return_value=Chat()):case.execute(FakeClient())
   records=json.loads(next((case.run_dir/'results').rglob('records.json')).read_text())
   neon=[r for r in records.values() if r['model']=='gemini-4-neon']
   self.assertTrue(neon)
   for r in neon:
    self.assertIn('messages',r['solver_request']);self.assertIn('choices',r['solver_raw'])
    self.assertEqual(r['model'],'gemini-4-neon')
    self.assertEqual(r['solver_request']['model'],'gemini-4-neon')
    self.assertEqual(r['solver_raw']['model'],'provider-routed-backend')
    self.assertEqual(r['status'],'ok')
    self.assertIn('[VIDEO_BASE64_OMITTED]',json.dumps(r['solver_request']))
  finally:case.doCleanups()

class GatewayTest(unittest.TestCase):
 def route(self):
  return {'gemini-4-neon':{'base_url':'http://gateway.example.invalid:18620/v1beta','protocol':'gemini_native','key_env':'NEON_API_KEY','auth_mode':'bearer','allow_http':True,'max_request_bytes':104857600}}
 def test_http_needs_explicit_config(self):
  r=self.route();del r['gemini-4-neon']['allow_http']
  with self.assertRaises(ValueError):validate_routes(r)
 def test_v1beta_normalization_and_bearer_only(self):
  from gemini import Client
  from unittest.mock import MagicMock
  response=MagicMock();response.__enter__.return_value=response;response.read.return_value=b'{"candidates":[]}'
  response.headers={}
  with patch.dict(os.environ,{'NEON_API_KEY':'test-credential'}),patch('urllib.request.build_opener') as opener:
   opener.return_value.open.return_value=response
   c=RoutedClient(FakeClient(),self.route());c.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
   req=opener.return_value.open.call_args.args[0]
   self.assertEqual(req.full_url,'http://gateway.example.invalid:18620/v1beta/models/gemini-4-neon:generateContent')
   self.assertEqual(req.get_header('Authorization'),'Bearer test-credential')
   self.assertIsNone(req.get_header('X-goog-api-key'))
   with self.assertRaises(ValueError):c.clients['gemini-4-neon'].request('http://gateway.example.invalid:10001/v1beta/models/x:generateContent',{})
 def test_error_body_redacted_and_request_id_retained(self):
  from gemini import Client
  import urllib.error,io
  error=urllib.error.HTTPError('http://gateway.example.invalid:18620',401,'bad',{'X-Request-Id':'unit-id'},io.BytesIO(b'{"error":"test-credential rejected"}'))
  with patch('urllib.request.build_opener') as opener:
   opener.return_value.open.side_effect=error
   with self.assertRaises(RuntimeError) as caught:Client('test-credential','http://gateway.example.invalid:18620',allow_http=True,auth_mode='bearer').request('/v1beta/models/x:generateContent',{})
   self.assertEqual(caught.exception.transport_details['request_id'],'unit-id')
   self.assertNotIn('test-credential',json.dumps(caught.exception.transport_details))
 def test_explicit_direct_route_ignores_environment_proxy(self):
  from unittest.mock import MagicMock
  import urllib.request
  route=self.route();route['gemini-4-neon']['use_proxy']=False
  response=MagicMock();response.__enter__.return_value=response;response.read.return_value=b'{}';response.headers={}
  with patch.dict(os.environ,{'NEON_API_KEY':'test-credential'}),patch('urllib.request.build_opener') as opener:
   opener.return_value.open.return_value=response
   RoutedClient(FakeClient(),route).request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
   handlers=opener.call_args.args
   self.assertTrue(any(isinstance(h,urllib.request.ProxyHandler) and h.proxies=={} for h in handlers))

class TeamConfigTest(unittest.TestCase):
 def test_team_and_old_gateway_routes(self):
  from pathlib import Path
  root=Path(__file__).resolve().parents[1]
  for filename in ('routes.json','routes.team.json'):
   routes=json.loads((root/'config'/filename).read_text())
   validate_routes(routes)
   self.assertEqual(routes['gemini-4-carbon']['key_env'],'GEMINI_API_KEY')
   self.assertEqual(routes['gemini-4-carbon']['base_url'],'https://api.example.invalid')
   for model in ('gemini-4-argon','gemini-4-neon'):
    self.assertEqual(routes[model]['key_env'],'NEON_API_KEY')
    self.assertEqual(routes[model]['base_url'],'http://gateway.example.invalid:18620/v1beta')
    self.assertEqual(routes[model]['auth_mode'],'bearer')
    self.assertFalse(routes[model]['use_proxy'])
  settings=json.loads((root/'config/settings.json').read_text())
  self.assertEqual(settings['base_url'],'https://api.example.invalid')

 def test_neon_probe_uses_direct_native_bearer_request(self):
  from pathlib import Path
  root=Path(__file__).resolve().parents[1]
  model='gemini-4-neon'
  route=json.loads((root/'config/routes.json').read_text())[model]
  with patch.dict(os.environ,{'NEON_API_KEY':'offline-placeholder'}), patch('gemini.urllib.request.build_opener') as opener:
   client=RoutedClient(FakeClient(),{model:route})
   opened=opener.return_value.open
   response=opened.return_value.__enter__.return_value
   response.read.return_value=b'{"candidates":[]}'
   response.headers={}
   client.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
   request=opened.call_args.args[0]
   self.assertEqual(request.full_url,'http://gateway.example.invalid:18620/v1beta/models/gemini-4-neon:generateContent')
   self.assertEqual(request.get_header('Authorization'),'Bearer offline-placeholder')
   self.assertIsNone(request.get_header('X-goog-api-key'))
   self.assertEqual(opener.call_args.args[1].proxies,{})

 def test_four_role_env_and_timeout_auto_failover(self):
  from pathlib import Path
  from unittest.mock import MagicMock
  from routes import FailoverClient, resolve_judge_credentials
  root=Path(__file__).resolve().parents[1]
  routes=json.loads((root/'config/routes.json').read_text())
  default=MagicMock()
  response=MagicMock();response.__enter__.return_value=response;response.read.return_value=b'{"candidates":[]}';response.headers={}
  env_vars={
   'ARGON_BASE_URL':'http://gateway.example.invalid:18620/v1beta','ARGON_API_KEY':'a-key',
   'CARBON_BASE_URL':'https://api.example.invalid','CARBON_API_KEY':'c-key',
   'NEON_BASE_URL':'https://backup-relay.example.invalid/v1','NEON_API_KEY':'n-key',
   'JUDGE_BASE_URL':'https://api.example.invalid','JUDGE_API_KEY':'j-key',
  }
  with patch.dict(os.environ,env_vars,clear=False), patch('gemini.urllib.request.build_opener') as opener:
   opener.return_value.open.return_value=response
   client=RoutedClient(default,routes)
   client.request('/v1beta/models/gemini-4-argon:generateContent',{'contents':[]})
   self.assertEqual(opener.return_value.open.call_args.args[0].full_url,'http://gateway.example.invalid:18620/v1beta/models/gemini-4-argon:generateContent')
   client.request('/v1beta/models/gemini-4-carbon:generateContent',{'contents':[]})
   self.assertEqual(opener.return_value.open.call_args.args[0].full_url,'https://api.example.invalid/v1beta/models/gemini-4-carbon:generateContent')
   client.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
   self.assertEqual(opener.return_value.open.call_args.args[0].full_url,'https://backup-relay.example.invalid/v1beta/models/gemini-4-neon:generateContent')
   ep,jkey,jbak=resolve_judge_credentials('https://fallback.example.com')
   self.assertEqual((ep,jkey,jbak),('https://api.example.invalid','j-key',None))

  # Verify 3 consecutive 15s timeouts trigger automatic switch to backup
  timeout_err=RuntimeError('Gemini transport failure');timeout_err.transport_details={'reason_type':'TimeoutError','reason':'timed out'}
  primary=MagicMock();primary.timeout=1200;primary.request.side_effect=timeout_err
  backup=MagicMock();backup.request.return_value=({'ok':True},{})
  fc=FailoverClient('NEON',primary,backup,timeout_sec=15,max_timeouts=3)
  with self.assertRaises(RuntimeError):fc.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
  with self.assertRaises(RuntimeError):fc.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
  backup.request.assert_not_called()
  res=fc.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
  self.assertEqual(res,({'ok':True},{}))
  backup.request.assert_called_once()
  # Subsequent request stays on backup directly
  fc.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
  self.assertEqual(backup.request.call_count,2)
  self.assertEqual(primary.request.call_count,3)

 def test_http_502_503_504_auto_failover_and_active_base_url(self):
  from pathlib import Path
  from unittest.mock import MagicMock
  from routes import FailoverClient
  err502=RuntimeError('Gemini HTTP 502');err502.transport_details={'http_status':502,'error_body':'Upstream service temporarily unavailable'}
  err503=RuntimeError('Gemini HTTP 503');err503.transport_details={'http_status':503,'error_body':'UNAVAILABLE'}
  err504=RuntimeError('Gemini HTTP 504');err504.transport_details={'http_status':504,'error_body':'DEADLINE_EXCEEDED'}
  err400=RuntimeError('Gemini HTTP 400');err400.transport_details={'http_status':400,'error_body':'INVALID_ARGUMENT'}

  primary=MagicMock(base='https://backup-relay.example.invalid');primary.timeout=1200
  backup=MagicMock(base='http://gateway.example.invalid:18620');backup.request.return_value=({'ok':True},{})
  fc=FailoverClient('NEON',primary,backup,timeout_sec=15,max_timeouts=3)

  # Non-failover 400 must raise immediately without hitting backup
  primary.request.side_effect=err400
  with self.assertRaises(RuntimeError):fc.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
  backup.request.assert_not_called()
  self.assertEqual(fc.base,'https://backup-relay.example.invalid')

  # 3 consecutive 502/503/504 errors rescue each call on backup and permanently flip on the 3rd
  primary.request.side_effect=[err502,err503,err504]
  for i in range(3):
   res=fc.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
   self.assertEqual(res,({'ok':True},{}))
   self.assertEqual(fc._thread_local.last_base,'http://gateway.example.invalid:18620')
  self.assertTrue(fc._using_backup)
  self.assertEqual(fc.base,'http://gateway.example.invalid:18620')
  self.assertEqual(primary.request.call_count,4) # 1 (400) + 3 (502/503/504)
  self.assertEqual(backup.request.call_count,3)

  # Subsequent request skips primary completely
  fc.request('/v1beta/models/gemini-4-neon:generateContent',{'contents':[]})
  self.assertEqual(primary.request.call_count,4)
  self.assertEqual(backup.request.call_count,4)

  # RoutedClient exposes actual resolved primary/backup URL instead of static routes.json default
  root=Path(__file__).resolve().parents[1]
  routes=json.loads((root/'config/routes.json').read_text())
  env_vars={
   'NEON_BASE_URL':'https://backup-relay.example.invalid/v1','NEON_API_KEY':'n-key',
   'NEON_BACKUP_BASE_URL':'http://gateway.example.invalid:18620/v1beta','NEON_BACKUP_API_KEY':'b-key',
   'ARGON_BASE_URL':'http://gateway.example.invalid:18620/v1beta','ARGON_API_KEY':'a-key',
   'CARBON_BASE_URL':'https://api.example.invalid','CARBON_API_KEY':'c-key',
  }
  with patch.dict(os.environ,env_vars,clear=False):
   rc=RoutedClient(MagicMock(),routes)
   self.assertEqual(rc.active_base_url('gemini-4-neon'),'https://backup-relay.example.invalid')
   self.assertTrue(rc.has_unused_backup('gemini-4-neon'))
   rc.clients['gemini-4-neon']._using_backup=True
   self.assertEqual(rc.active_base_url('gemini-4-neon'),'http://gateway.example.invalid:18620')
   self.assertFalse(rc.has_unused_backup('gemini-4-neon'))

 def test_fake_model_version_triggers_auto_failover_to_backup(self):
  from routes import FailoverClient
  class FakeRoute:
   def __init__(self, base, raw):
    self.base=base; self.raw=raw; self.calls=[]
   def request(self, path, body=None, headers=None, method=None):
    self.calls.append(path)
    return dict(self.raw), {}
  primary=FakeRoute('https://primary.invalid', {'modelVersion':'3.1-flash-lite-05-2026','candidates':[]})
  backup=FakeRoute('https://backup.invalid', {'modelVersion':'gemini-4-carbon','candidates':[]})
  fc=FailoverClient('CARBON', primary, backup)
  with patch('routes._record_fake_model_failover_event') as rec:
   res, _ = fc.request('/v1beta/models/gemini-4-carbon:generateContent', {'contents': []})
   self.assertEqual(res['modelVersion'], 'gemini-4-carbon')
   self.assertEqual(len(primary.calls), 1)
   self.assertEqual(len(backup.calls), 1)
   rec.assert_called_once()
   res2, _ = fc.request('/v1beta/models/gemini-4-carbon:generateContent', {'contents': []})
   self.assertEqual(res2['modelVersion'], 'gemini-4-carbon')
   self.assertEqual(len(primary.calls), 1)
   self.assertEqual(len(backup.calls), 2)

 def test_wrapped_http200_error_and_missing_version_failover_to_backup(self):
  from routes import FailoverClient
  class SeqRoute:
   def __init__(self, base, items):
    self.base=base; self.items=list(items); self.calls=[]
   def request(self, path, body=None, headers=None, method=None):
    self.calls.append(path)
    return dict(self.items.pop(0)), {}
  primary=SeqRoute('https://primary.invalid', [
   {'error': {'code': 502, 'message': 'upstream output is not JSON', 'status': 'INTERNAL'}},
   {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'hi'}]}}]},
  ])
  backup=SeqRoute('https://backup.invalid', [
   {'modelVersion': 'gemini-4-carbon', 'candidates': [{'finishReason': 'STOP'}]},
   {'modelVersion': 'gemini-4-carbon', 'candidates': [{'finishReason': 'STOP'}]},
  ])
  fc=FailoverClient('CARBON', primary, backup)
  r1, _ = fc.request('/v1beta/models/gemini-4-carbon:generateContent', {'contents': []})
  r2, _ = fc.request('/v1beta/models/gemini-4-carbon:generateContent', {'contents': []})
  self.assertEqual(r1['modelVersion'], 'gemini-4-carbon')
  self.assertEqual(r2['modelVersion'], 'gemini-4-carbon')
  self.assertEqual(len(primary.calls), 2)
  self.assertEqual(len(backup.calls), 2)


class EnvSolverAbstractionTest(unittest.TestCase):
 def test_resolve_solver_setup_from_env_and_routed_client_failover(self):
  from unittest.mock import MagicMock
  from routes import resolve_solver_setup, RoutedClient, FailoverClient
  env = {
   'SOLVER_MODELS': 'claude-opus-5-5',
   'SOLVER_BASE_URL': 'https://solver.example.invalid/v1',
   'SOLVER_API_KEY': 'test-opus-key',
   'SOLVER_PROTOCOL': 'openai_chat',
   'SOLVER_VIDEO_MODE': 'image_frames',
   'SOLVER_MAX_FRAMES': '48',
   'SOLVER_FRAME_WIDTH': '768',
   'SOLVER_FRAME_QUALITY': '5',
   'SOLVER_AUTH_MODE': 'bearer',
   'SOLVER_USE_PROXY': 'false',
   'SOLVER_MAX_REQUEST_BYTES': '33554432',
   'SOLVER_MAX_OUTPUT_TOKENS': '32000',
   'SOLVER_IDENTITY_POLICY': 'strict',
   'SOLVER_RESPONSE_FORMAT': 'json_object',
   'SOLVER_BACKUP_BASE_URL': 'https://backup-solver.example.invalid/v1',
   'SOLVER_BACKUP_API_KEY': 'test-backup-key',
  }
  setup = resolve_solver_setup({}, {}, env=env)
  self.assertEqual(setup['source'], 'env')
  self.assertEqual(setup['models'], ['claude-opus-5-5'])
  self.assertEqual(setup['overrides'], {'solver_identity_policy': 'strict', 'solver_max_output_tokens': 32000})
  route = setup['routes']['claude-opus-5-5']
  self.assertEqual(route['protocol'], 'openai_chat')
  self.assertEqual(route['video_mode'], 'image_frames')
  self.assertEqual(route['key_env'], 'SOLVER_API_KEY')
  self.assertEqual(route['max_frames'], 48)
  with patch.dict(os.environ, env, clear=False):
   rc = RoutedClient(MagicMock(), setup['routes'])
   self.assertIsInstance(rc.clients['claude-opus-5-5'], FailoverClient)
   self.assertEqual(rc.active_base_url('claude-opus-5-5'), 'https://solver.example.invalid')
   self.assertTrue(rc.has_unused_backup('claude-opus-5-5'))

 def test_opus_image_frames_end_to_end_prepare_execute_and_export(self):
  import sys
  from pathlib import Path
  from types import SimpleNamespace
  sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
  import export_rollout, score_workbook
  case = test_run.OrchestrationTest()
  case.setUp()
  try:
   route_doc = {
    'claude-opus-5-5': {
     'base_url': 'https://solver.example.invalid/v1',
     'base_url_env': 'SOLVER_BASE_URL',
     'protocol': 'anthropic_messages',
     'video_mode': 'image_frames',
     'max_frames': 4,
     'frame_width': 512,
     'frame_quality': 5,
     'key_env': 'SOLVER_API_KEY',
     'auth_mode': 'bearer',
     'allow_http': False,
     'use_proxy': False,
     'max_request_bytes': 33554432,
    }
   }
   routes_path = case.root / 'opus_routes.json'
   routes_path.write_text(json.dumps(route_doc), encoding='utf-8')
   case.prepare('--routes', str(routes_path), '--models', 'claude-opus-5-5', '--plan-models', 'claude-opus-5-5', '--solver-identity-policy', 'strict')

   class OpusAnthropic(FakeClient):
    def request(self, path, body):
     self.assert_path = path
     content = body['messages'][0]['content']
     self.assert_frames = [p for p in content if isinstance(p, dict) and p.get('type') == 'image']
     text_part = next(p['text'] for p in reversed(content) if p.get('type') == 'text')
     payload = json.loads(text_part.split('INPUT DATA:\n')[1])
     fenced = '```json\n' + json.dumps({'answer_text': 'Opus frame answer for ' + payload['question']}) + '\n```'
     return {'model': 'claude-opus-5-5', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': fenced}], 'usage': {'input_tokens': 100, 'output_tokens': 20}}, {}

   fake_frames = [('[Frame 01/02 @ 00:01.0 (1.0s)]', 'RkFLRV9KUEVH'), ('[Frame 02/02 @ 00:02.0 (2.0s)]', 'RkFLRV9KUEVH')]
   with patch.dict(os.environ, {'SOLVER_API_KEY': 'test-only'}, clear=False), \
        patch('routes.Client', return_value=OpusAnthropic()), \
        patch('eval_runner_v3.extract_video_frames', return_value=fake_frames):
    case.execute(FakeClient())

   result_dir = next((case.run_dir / 'results').iterdir())
   records = json.loads((result_dir / 'records.json').read_text(encoding='utf-8'))
   self.assertTrue(records)
   for rec in records.values():
    self.assertEqual(rec['model'], 'claude-opus-5-5')
    self.assertEqual(rec['status'], 'ok')
    self.assertEqual(rec['identity_status'], 'verified')
    self.assertEqual(rec['reported_model_version'], 'claude-opus-5-5')
    self.assertIn('[IMAGE_BASE64_OMITTED]', json.dumps(rec['solver_request']))
    self.assertNotIn('RkFLRV9KUEVH', json.dumps(rec['solver_request']))

   # Export rollout and build scores.xlsx for non-Gemini model
   out_rollout = case.root / 'rollout_opus'
   tool_zip = next(case.case.glob('*_VideoQA.zip'))
   export_rollout.run(SimpleNamespace(
    output=out_rollout, tool_zip=tool_zip,
    bilingual_card=case.review / 'questions.bilingual.json',
    audit=case.review / 'audit.production.json',
    run_dir=result_dir,
   ))
   vid = json.loads((result_dir / 'plan.json').read_text(encoding='utf-8'))['video_id']
   score_workbook.build_scores(out_rollout / vid / 'scores_input.csv', out_rollout / vid / 'scores.xlsx', 12)
   self.assertTrue((out_rollout / vid / 'scores.xlsx').is_file())
  finally:
   case.doCleanups()

 def test_resolve_solver_setup_mixed_gemini_and_opus(self):
  from pathlib import Path
  from unittest.mock import MagicMock
  from routes import resolve_solver_setup, RoutedClient, FailoverClient
  root = Path(__file__).resolve().parents[1]
  routes_cfg = json.loads((root / 'config/routes.json').read_text(encoding='utf-8'))
  settings_cfg = json.loads((root / 'config/settings.json').read_text(encoding='utf-8'))
  env = {
   'SOLVER_MODELS': 'gemini-4-neon,claude-opus-5-5',
   'SOLVER_BASE_URL': 'http://gateway.example.invalid:18620',
   'SOLVER_API_KEY': 'test-opus-key',
   'SOLVER_PROTOCOL': 'anthropic_messages',
   'SOLVER_VIDEO_MODE': 'image_frames',
   'NEON_BASE_URL': 'https://relay.example.invalid/v1beta',
   'NEON_API_KEY': 'test-neon-key',
   'NEON_BACKUP_BASE_URL': 'https://backup-relay.example.invalid/v1beta',
   'NEON_BACKUP_API_KEY': 'test-neon-backup-key',
   'ARGON_BASE_URL': 'https://relay.example.invalid/v1beta',
   'ARGON_API_KEY': 'test-argon-key',
  }
  setup = resolve_solver_setup(routes_cfg, settings_cfg, env=env)
  self.assertEqual(setup['source'], 'env')
  self.assertEqual(setup['models'], ['gemini-4-neon', 'claude-opus-5-5'])
  self.assertEqual(setup['routes']['gemini-4-neon']['protocol'], 'gemini_native')
  self.assertEqual(setup['routes']['claude-opus-5-5']['protocol'], 'anthropic_messages')
  self.assertEqual(setup['routes']['claude-opus-5-5']['video_mode'], 'image_frames')
  with patch.dict(os.environ, env, clear=False):
   rc = RoutedClient(MagicMock(), setup['routes'])
   self.assertIsInstance(rc.clients['gemini-4-neon'], FailoverClient)
   self.assertEqual(rc.active_base_url('gemini-4-neon'), 'https://relay.example.invalid')
   self.assertTrue(rc.has_unused_backup('gemini-4-neon'))
   self.assertEqual(rc.active_base_url('claude-opus-5-5'), 'http://gateway.example.invalid:18620')

  # Also verify config fallback mode synthesizes claude-opus-5-5 when SOLVER_MODELS is unset
  env_cfg = {k: v for k, v in env.items() if k != 'SOLVER_MODELS'}
  setup_cfg = resolve_solver_setup(routes_cfg, settings_cfg, env=env_cfg)
  self.assertEqual(setup_cfg['source'], 'config')
  self.assertEqual(setup_cfg['models'], ['gemini-4-neon', 'claude-opus-5-5'])
  self.assertEqual(setup_cfg['routes']['gemini-4-neon']['protocol'], 'gemini_native')
  self.assertEqual(setup_cfg['routes']['claude-opus-5-5']['protocol'], 'anthropic_messages')

 def test_workflow_cli_models_skip_and_rounds_metadata(self):
  import sys
  from pathlib import Path
  from types import SimpleNamespace
  root = Path(__file__).resolve().parents[1]
  sys.path.insert(0, str(root))
  import workflow as wf
  import deliver
  routes_cfg = json.loads((root / 'config/routes.json').read_text(encoding='utf-8'))
  settings_cfg = json.loads((root / 'config/settings.json').read_text(encoding='utf-8'))
  env = {
   'SOLVER_MODELS': 'gemini-4-neon,claude-opus-5-5',
   'SOLVER_BASE_URL': 'http://gateway.example.invalid:18620',
   'SOLVER_API_KEY': 'test-opus-key',
   'SOLVER_PROTOCOL': 'anthropic_messages',
   'NEON_BASE_URL': 'https://relay.example.invalid/v1beta',
   'NEON_API_KEY': 'test-neon-key',
   'ARGON_BASE_URL': 'https://relay.example.invalid/v1beta',
   'ARGON_API_KEY': 'test-argon-key',
  }
  with patch.dict(os.environ, env, clear=False):
   s1 = wf.solver_setup(routes_cfg, settings_cfg, models=['claude-opus-5-5'])
   self.assertEqual(s1['source'], 'cli')
   self.assertEqual(s1['invoked_models'], ['claude-opus-5-5'])
   self.assertEqual(s1['skipped_models'], ['gemini-4-neon', 'gemini-4-argon', 'gemini-4-carbon'])
   self.assertEqual(list(s1['routes'].keys()), ['claude-opus-5-5'])

   s2 = wf.solver_setup(routes_cfg, settings_cfg, models=['gemini-4-argon,gemini-4-neon,claude-opus-5-5'], skip_models=['gemini-4-argon'])
   self.assertEqual(s2['invoked_models'], ['gemini-4-neon', 'claude-opus-5-5'])
   self.assertEqual(s2['skipped_models'], ['gemini-4-argon', 'gemini-4-carbon'])

   with self.assertRaises(ValueError):
    wf.solver_setup(routes_cfg, settings_cfg, models=['claude-opus-5-5'], skip_models=['claude-opus-5-5'])

  # Verify deliver.two_round_outcome respects target_rounds & expected_models without failing on skipped models
  fake_ctx = SimpleNamespace(
   plan={'video_id': '999', 'plan_id': 'pid-1', 'models': ['gemini-4-neon', 'claude-opus-5-5'], 'config': {'active_models': ['gemini-4-neon', 'claude-opus-5-5']}},
   report={'models': [
    {'model': 'claude-opus-5-5', 'rounds': [{'round': 1, 'auto_outcome': 'failure'}, {'round': 2, 'auto_outcome': 'failure'}]},
    {'model': 'gemini-4-neon', 'rounds': [{'round': 1, 'auto_outcome': 'not_run'}]},
   ]},
  )
  out_single = deliver.two_round_outcome(fake_ctx, target_rounds=2, expected_models=['claude-opus-5-5'])
  self.assertEqual(out_single['status'], 'pass')
  self.assertEqual(out_single['passing_models'], ['claude-opus-5-5'])
  out_1r = deliver.two_round_outcome(fake_ctx, target_rounds=1, expected_models=['claude-opus-5-5'])
  self.assertEqual(out_1r['status'], 'pass')
  self.assertEqual(out_1r['target_rounds'], 1)

 def test_transport_similarity_aligns_nonzero_start_time(self):
  import subprocess, tempfile
  from pathlib import Path
  with tempfile.TemporaryDirectory(prefix='ssim_pts_test_') as td:
   root = Path(td)
   src = root / 'src_offset.mp4'
   der = root / 'prefix_zero.mp4'
   # Create a 6s moving test pattern whose first PTS is shifted to +0.04s (1 frame at 25fps)
   subprocess.run([
    'ffmpeg', '-y', '-loglevel', 'error',
    '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=25:duration=6',
    '-vf', 'setpts=PTS+0.04/TB', '-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p',
    '-copyts', '-start_at_zero', str(src),
   ], check=True)
   # Actually shift container start_time via -output_ts_offset 0.04 so ffprobe start_time == 0.04s
   src_shifted = root / 'src_shifted.mp4'
   subprocess.run([
    'ffmpeg', '-y', '-loglevel', 'error', '-i', str(src),
    '-c', 'copy', '-output_ts_offset', '0.04', str(src_shifted),
   ], check=True)
   workflow.derive_media(src_shifted, der, 4.0, True, False, crf=23, video_max_kbps=800, video_accel='cpu')
   ssim = workflow.transport_similarity(src_shifted, der, 4.0, video_accel='cpu')
   self.assertIsNotNone(ssim)
   self.assertGreaterEqual(ssim, 0.95)

   # Also test full.mp4 (cutoff=None) when video start_time=0.041667s (24fps) and audio start_time=0.0s (b163_121 case)
   src_av = root / 'src_av_offset.mp4'
   der_full = root / 'full_aligned.mp4'
   subprocess.run([
    'ffmpeg', '-y', '-loglevel', 'error',
    '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=24:duration=6',
    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=6',
    '-filter_complex', '[0:v]setpts=PTS+0.041667/TB[v]',
    '-map', '[v]', '-map', '1:a',
    '-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
    '-copyts', str(src_av),
   ], check=True)
   workflow.derive_media(src_av, der_full, None, True, True, crf=23, video_max_kbps=800, video_accel='cpu')
   ssim_full = workflow.transport_similarity(src_av, der_full, 6.0, video_accel='cpu')
   self.assertIsNotNone(ssim_full)
   self.assertGreaterEqual(ssim_full, 0.95)

 def test_gemini_slot_limiter_and_transient_5xx_backoff_retry(self):
  import tempfile, threading, time
  from pathlib import Path
  from unittest.mock import MagicMock
  from routes import FailoverClient, RoutedClient, _GeminiSlotLimiter, resolve_solver_setup

  # 1) Slot limiter caps concurrent large-video requests at per_process/global_max
  with tempfile.TemporaryDirectory(prefix='gemini_slots_test_') as td:
   limiter = _GeminiSlotLimiter(per_process=2, global_max=2, slots_dir=td)
   lock = threading.Lock()
   in_flight = 0
   max_in_flight = 0
   def slow_call(_path, _body=None, _h=None, _m=None):
    nonlocal in_flight, max_in_flight
    with lock:
     in_flight += 1
     max_in_flight = max(max_in_flight, in_flight)
    time.sleep(0.08)
    with lock:
     in_flight -= 1
    return {'modelVersion': 'gemini-4-neon', 'candidates': []}, {}
   primary = MagicMock(base='https://relay.example.invalid')
   primary.request.side_effect = slow_call
   fc = FailoverClient('NEON', primary, None, retry_delays=(0.01,), slot_limiter=limiter, sleep_fn=lambda _s: None)
   big_body = {'contents': [{'parts': [{'inlineData': {'mimeType': 'video/mp4', 'data': 'A' * 1024}}]}]}
   threads = [threading.Thread(target=fc.request, args=('/v1beta/models/gemini-4-neon:generateContent', big_body)) for _ in range(6)]
   for t in threads: t.start()
   for t in threads: t.join()
   self.assertLessEqual(max_in_flight, 2)
   self.assertEqual(primary.request.call_count, 6)

  # 2) RoutedClient attaches slot_limiter ONLY to gemini_native, NOT anthropic_messages (Opus 5.5)
  root = Path(__file__).resolve().parents[1]
  routes_cfg = json.loads((root / 'config/routes.json').read_text(encoding='utf-8'))
  settings_cfg = json.loads((root / 'config/settings.json').read_text(encoding='utf-8'))
  env = {
   'SOLVER_MODELS': 'gemini-4-neon,claude-opus-5-5',
   'SOLVER_BASE_URL': 'http://gateway.example.invalid:18620',
   'SOLVER_API_KEY': 'test-opus-key',
   'SOLVER_PROTOCOL': 'anthropic_messages',
   'NEON_BASE_URL': 'https://relay.example.invalid/v1beta',
   'NEON_API_KEY': 'test-neon-key',
  }
  setup = resolve_solver_setup(routes_cfg, settings_cfg, env=env)
  with patch.dict(os.environ, env, clear=False):
   rc = RoutedClient(MagicMock(), setup['routes'])
   self.assertIsNotNone(rc.clients['gemini-4-neon'].slot_limiter)
   self.assertIsNone(rc.clients['claude-opus-5-5'].slot_limiter)

  # 3) When both primary and backup hit HTTP 500, bounded backoff retries rescue the request
  err500 = RuntimeError('Gemini HTTP 500'); err500.transport_details = {'http_status': 500, 'error_body': 'Upstream gateway error'}
  sleeps = []
  p_500 = MagicMock(base='https://relay.example.invalid'); p_500.timeout = 1200
  b_500 = MagicMock(base='https://backup-relay.example.invalid')
  p_500.request.side_effect = [err500, err500]
  b_500.request.side_effect = [err500, ({'modelVersion': 'gemini-4-neon', 'candidates': []}, {})]
  fc_retry = FailoverClient('NEON', p_500, b_500, retry_delays=(5.0, 15.0, 30.0), sleep_fn=sleeps.append)
  res, _ = fc_retry.request('/v1beta/models/gemini-4-neon:generateContent', {'contents': []})
  self.assertEqual(res['modelVersion'], 'gemini-4-neon')
  self.assertEqual(len(sleeps), 2)

  # 4) Fake-model primary (-trial) is blacklisted and NEVER retried; backup hitting transient 500 or -trial once also retries cleanly
  p_trial = MagicMock(base='https://relay.example.invalid'); p_trial.timeout = 1200
  p_trial.request.return_value = ({'modelVersion': 'gemini-4-argon-trial', 'candidates': []}, {})
  b_clean = MagicMock(base='https://backup-relay.example.invalid')
  b_clean.request.side_effect = [
   ({'modelVersion': 'gemini-4-argon-trial', 'candidates': []}, {}),
   err500,
   ({'modelVersion': 'gemini-4-argon', 'candidates': []}, {}),
  ]
  fc_trial = FailoverClient('ARGON', p_trial, b_clean, retry_delays=(0.01, 0.01, 0.01), sleep_fn=lambda _s: None)
  with patch('routes._record_fake_model_failover_event'):
   res_t, _ = fc_trial.request('/v1beta/models/gemini-4-argon:generateContent', {'contents': []})
  self.assertEqual(res_t['modelVersion'], 'gemini-4-argon')
  self.assertEqual(p_trial.request.call_count, 1)
  self.assertEqual(b_clean.request.call_count, 3)

 def test_gemini_180s_timeout_and_large_video_same_line_retry(self):
  import tempfile
  from pathlib import Path
  from unittest.mock import MagicMock
  from routes import FailoverClient, RoutedClient, _GeminiSlotLimiter, _classify_failover_error, _is_timeout_error, resolve_solver_setup

  # 1) RoutedClient sets 180s default timeout on gemini_native (primary + backup) and leaves anthropic_messages at 1200s
  root = Path(__file__).resolve().parents[1]
  routes_cfg = json.loads((root / 'config/routes.json').read_text(encoding='utf-8'))
  settings_cfg = json.loads((root / 'config/settings.json').read_text(encoding='utf-8'))
  base_env = {
   'SOLVER_MODELS': 'gemini-4-neon,claude-opus-5-5',
   'SOLVER_BASE_URL': 'http://gateway.example.invalid:18620',
   'SOLVER_API_KEY': 'test-opus-key',
   'SOLVER_PROTOCOL': 'anthropic_messages',
   'NEON_BASE_URL': 'https://api.example.invalid',
   'NEON_API_KEY': 'test-neon-key',
   'NEON_BACKUP_BASE_URL': 'https://relay.example.invalid/v1beta',
   'NEON_BACKUP_API_KEY': 'test-neon-backup-key',
  }
  setup = resolve_solver_setup(routes_cfg, settings_cfg, env=base_env)
  with patch.dict(os.environ, base_env, clear=False):
   os.environ.pop('VQA_GEMINI_TIMEOUT_SEC', None)
   rc = RoutedClient(MagicMock(), setup['routes'])
   self.assertEqual(rc.clients['gemini-4-neon'].primary.timeout, 180)
   self.assertEqual(rc.clients['gemini-4-neon'].backup.timeout, 180)
   self.assertEqual(rc.clients['claude-opus-5-5'].primary.timeout, 1200)
  with patch.dict(os.environ, {**base_env, 'VQA_GEMINI_TIMEOUT_SEC': '120'}, clear=False):
   rc_custom = RoutedClient(MagicMock(), setup['routes'])
   self.assertEqual(rc_custom.clients['gemini-4-neon'].primary.timeout, 120)
   self.assertEqual(rc_custom.clients['gemini-4-neon'].backup.timeout, 120)
   self.assertEqual(rc_custom.clients['claude-opus-5-5'].primary.timeout, 1200)

  # 2) _is_timeout_error catches TimeoutError / Network timeout, but NOT HTTP 504 Gateway Timeout
  err504 = RuntimeError('Gemini HTTP 504: Gateway Timeout')
  err504.transport_details = {'http_status': 504, 'error_body': 'Gateway Timeout'}
  self.assertFalse(_is_timeout_error(err504))
  self.assertEqual(_classify_failover_error(err504), (True, 'HTTP 504', True))
  self.assertTrue(_is_timeout_error(TimeoutError('timed out')))
  self.assertTrue(_is_timeout_error(RuntimeError('Network timeout')))

  big_body = {'contents': [{'parts': [{'inlineData': {'mimeType': 'video/mp4', 'data': 'A' * 1024}}]}]}

  # 3) Large-video timeout retries twice on SAME primary (api.example.invalid) with slot released during sleep, without touching backup or flipping _using_backup
  with tempfile.TemporaryDirectory(prefix='gemini_to_slot_') as td:
   limiter = _GeminiSlotLimiter(per_process=1, global_max=1, slots_dir=td)
   slot_free_during_sleep = []
   def check_sleep(_sec):
    # If slot were still held, acquiring per_process=1 semaphore non-blocking would fail
    acquired = limiter._sem.acquire(blocking=False)
    slot_free_during_sleep.append(acquired)
    if acquired:
     limiter._sem.release()
   p1 = MagicMock(base='https://api.example.invalid'); p1.timeout = 180
   b1 = MagicMock(base='https://relay.example.invalid'); b1.timeout = 180
   p1.request.side_effect = [
    TimeoutError('The read operation timed out'),
    RuntimeError('Network timeout'),
    ({'modelVersion': 'gemini-4-neon', 'candidates': []}, {}),
   ]
   fc1 = FailoverClient('NEON', p1, b1, retry_delays=(5.0, 15.0, 30.0), slot_limiter=limiter, sleep_fn=check_sleep)
   res1, _ = fc1.request('/v1beta/models/gemini-4-neon:generateContent', big_body)
   self.assertEqual(res1['modelVersion'], 'gemini-4-neon')
   self.assertEqual(p1.request.call_count, 3)
   self.assertEqual(b1.request.call_count, 0)
   self.assertFalse(fc1._using_backup)
   self.assertEqual(slot_free_during_sleep, [True, True])

  # 4) For inlineData video/mp4, ALL 3 timeout retries stay on primary (api.example.invalid) — never hitting relay.example.invalid!
  p2 = MagicMock(base='https://api.example.invalid'); p2.timeout = 180
  b2 = MagicMock(base='https://relay.example.invalid'); b2.timeout = 180
  p2.request.side_effect = [
   TimeoutError('timed out #1'),
   TimeoutError('timed out #2'),
   TimeoutError('timed out #3'),
   ({'modelVersion': 'gemini-4-neon', 'candidates': []}, {}),
  ]
  sleeps2 = []
  fc2 = FailoverClient('NEON', p2, b2, retry_delays=(5.0, 15.0, 30.0), sleep_fn=sleeps2.append)
  res2, _ = fc2.request('/v1beta/models/gemini-4-neon:generateContent', big_body)
  self.assertEqual(res2['modelVersion'], 'gemini-4-neon')
  self.assertEqual(p2.request.call_count, 4)
  self.assertEqual(b2.request.call_count, 0)
  self.assertEqual(len(sleeps2), 3)
  self.assertFalse(fc2._using_backup)

  # 4b) If backup ever gets called on inlineData video/mp4 (e.g. primary HTTP 502) and returns HTTP 400 unsupported MIME,
  #     blacklist backup for inline video and rescue cleanly back on primary!
  err502 = RuntimeError('Gemini HTTP 502'); err502.transport_details = {'http_status': 502, 'error_body': 'Bad Gateway'}
  err400_mime = RuntimeError('Gemini HTTP 400')
  err400_mime.transport_details = {'http_status': 400, 'error_body': 'convert Gemini content: inlineData MIME type "video/mp4" is unsupported by OpenAI-compatible upstream'}
  p2b = MagicMock(base='https://api.example.invalid'); p2b.timeout = 180
  b2b = MagicMock(base='https://relay.example.invalid'); b2b.timeout = 180
  p2b.request.side_effect = [err502, ({'modelVersion': 'gemini-4-neon', 'candidates': []}, {})]
  b2b.request.side_effect = [err400_mime]
  fc2b = FailoverClient('NEON', p2b, b2b, retry_delays=(5.0, 15.0, 30.0), sleep_fn=lambda _s: None)
  res2b, _ = fc2b.request('/v1beta/models/gemini-4-neon:generateContent', big_body)
  self.assertEqual(res2b['modelVersion'], 'gemini-4-neon')
  self.assertEqual(p2b.request.call_count, 2)
  self.assertEqual(b2b.request.call_count, 1)
  self.assertTrue(fc2b._backup_rejects_inline_video)

  # 4c) Non-inlineData large payloads (e.g. image_frames) still fall back to backup on retry #3 without flipping _using_backup
  img_body = {'messages': [{'role': 'user', 'content': [{'type': 'image', 'source': {'data': 'A' * 1024}}]}]}
  p2c = MagicMock(base='https://primary.invalid'); p2c.timeout = 180
  b2c = MagicMock(base='https://backup.invalid'); b2c.timeout = 180
  p2c.request.side_effect = [TimeoutError('t1'), TimeoutError('t2'), TimeoutError('t3')]
  b2c.request.return_value = ({'model': 'claude-opus-5-5', 'content': []}, {})
  fc2c = FailoverClient('SOLVER', p2c, b2c, retry_delays=(5.0, 15.0, 30.0), sleep_fn=lambda _s: None)
  res2c, _ = fc2c.request('/v1/messages', img_body)
  self.assertEqual(res2c['model'], 'claude-opus-5-5')
  self.assertEqual(p2c.request.call_count, 3)
  self.assertEqual(b2c.request.call_count, 1)
  self.assertFalse(fc2c._using_backup)

  # 5) Single-endpoint (backup=None) large-video timeout also retries cleanly on primary
  p3 = MagicMock(base='https://api.example.invalid'); p3.timeout = 180
  p3.request.side_effect = [
   TimeoutError('timed out once'),
   ({'modelVersion': 'gemini-4-neon', 'candidates': []}, {}),
  ]
  fc3 = FailoverClient('NEON', p3, None, retry_delays=(5.0, 15.0, 30.0), sleep_fn=lambda _s: None)
  res3, _ = fc3.request('/v1beta/models/gemini-4-neon:generateContent', big_body)
  self.assertEqual(res3['modelVersion'], 'gemini-4-neon')
  self.assertEqual(p3.request.call_count, 2)



