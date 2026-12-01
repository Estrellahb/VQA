import json,shutil,unittest
from pathlib import Path
import extend
import run as workflow
from test_run import OrchestrationTest

class ExtensionTest(unittest.TestCase):
 def setUp(self):
  self.base=OrchestrationTest();self.base.setUp();self.addCleanup(self.base.doCleanups)
  self.base.prepare('--models','gemini-4-argon')
  self.manifest,self.bundle=workflow.load_run(self.base.run_dir)
  self.source=self.base.root/'legacy';shutil.copytree(self.base.run_dir/'source',self.source)
  (self.source/'audit.production.json').rename(self.source/'audit.json')
  (self.source/'questions.json').rename(self.source/'questions.english.json')
  self.plan=self.base.run_dir/self.manifest['result_dir']/'plan.json';self.target=self.base.root/'extension'
 def freeze(self):
  return extend.prepare(self.plan,self.source,self.bundle['media'],self.target,['gemini-4-neon'],{},2,1)
 def test_empty_extension_binds_source_media_and_two_rounds(self):
  self.freeze();m,b=workflow.load_run(self.target)
  self.assertEqual(b['records'],{});self.assertEqual(b['plan']['config']['active_models'],['gemini-4-neon'])
  self.assertEqual(b['plan']['config']['round_limit'],2)
  self.assertEqual(b['plan']['config']['solver_identity_policy'],'requested')
  self.assertEqual(b['plan']['card_sha256'],self.bundle['plan']['card_sha256'])
  self.assertTrue((self.target/'source/audit.production.json').exists())
 def test_modified_card_rejected(self):
  with (self.source/'questions.bilingual.json').open('a') as f:f.write(' ')
  with self.assertRaisesRegex(ValueError,'source changed'):self.freeze()
  self.assertFalse(self.target.exists())
 def test_modified_media_rejected(self):
  self.bundle['media']['full']['sha256']='bad'
  with self.assertRaisesRegex(ValueError,'media differs'):self.freeze()
  self.assertFalse(self.target.exists())
 def test_append_round_three_only_without_replaying_earlier_rounds(self):
  from test_run import FakeClient
  import contextlib,io
  extend.prepare(self.plan,self.source,self.bundle['media'],self.target,['gemini-4-neon'],{},3,2,start_round=3)
  client=FakeClient()
  with contextlib.redirect_stdout(io.StringIO()):workflow.execute(self.target,client=client)
  _,bundle=workflow.load_run(self.target)
  self.assertEqual({r['round'] for r in bundle['records'].values()},{3})
  self.assertEqual(len(bundle['records']),12)
  self.assertEqual(len(client.calls),24)
if __name__=='__main__':unittest.main()
