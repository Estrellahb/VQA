import contextlib,io,json,tempfile,unittest,zipfile
from pathlib import Path
import run as workflow
import receive,revision
from test_protocol_v3 import fixture
from import_edits import english_card

class RevisionTest(unittest.TestCase):
 def test_saved_card_wins_over_old_nested_zip(self):
  with tempfile.TemporaryDirectory() as t:
   p=Path(t);card,audit=fixture();card['questions'][0]['question_text']='Latest reviewer question?'
   eng=json.dumps(english_card(card)).encode();old=io.BytesIO()
   with zipfile.ZipFile(old,'w') as z:z.writestr('video.mp4',b'old');z.writestr('questions.json',b'{}')
   source=p/'returned.zip'
   with zipfile.ZipFile(source,'w') as z:
    for name,data in {'questions.bilingual.json':json.dumps(card),'questions.json':eng,'audit.production.json':json.dumps(audit),'video.mp4':b'new video','old_VideoQA.zip':old.getvalue()}.items():z.writestr('review/'+name,data)
   with contextlib.redirect_stdout(io.StringIO()):receive.receive(source,p/'intake')
   with zipfile.ZipFile(next((p/'intake/validation_case').glob('*.zip'))) as z:
    self.assertEqual(set(z.namelist()),{'video.mp4','questions.json'});self.assertEqual(z.read('questions.json'),eng);self.assertEqual(z.read('video.mp4'),b'new video')
 def test_source_edit_invalidates_frozen_origin(self):
  with tempfile.TemporaryDirectory() as t:
   p=Path(t);f=p/'questions.json';f.write_text('{}');manifest={'reviewed_origin':revision.bind(p)};revision.verify(manifest)
   f.write_text('{"changed":true}')
   with self.assertRaisesRegex(ValueError,'new revision'):revision.verify(manifest)
