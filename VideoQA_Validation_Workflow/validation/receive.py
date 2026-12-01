"""Receive a reviewed ZIP offline; never invent a QC report or reviewer approval."""
import argparse,json,zipfile,stat,shutil,sys,hashlib
from pathlib import Path,PurePosixPath
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'production'/'review'))
from import_edits import english_card

def receive(source,target):
 if target.exists():raise ValueError('Use a new version directory')
 with zipfile.ZipFile(source) as z:
  for i in z.infolist():
   p=PurePosixPath(i.filename)
   if p.is_absolute() or '..' in p.parts or '\\' in i.filename or stat.S_ISLNK(i.external_attr>>16):raise ValueError('Unsafe ZIP member')
  if sum(i.file_size for i in z.infolist())>20*1024**3:raise ValueError('ZIP exceeds intake limit')
  if z.testzip():raise ValueError('Corrupt ZIP')
  z.extractall(target)
 cards=list(target.rglob('questions.bilingual.json'))
 if len(cards)!=1:raise ValueError('Returned ZIP must contain exactly one final bilingual card')
 review=cards[0].parent;c=json.loads(cards[0].read_text(encoding='utf-8-sig'));vid=c['video_id']
 if not vid or any(x not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for x in vid):raise ValueError('Unsafe video ID')
 for n in ['video.mp4','audit.production.json','questions.json']:
  if not (review/n).is_file():raise ValueError('Missing reviewed file: '+n)
 if json.loads((review/'questions.json').read_text(encoding='utf-8-sig'))!=english_card(c):raise ValueError('English and bilingual cards differ; return for correction')
 case=target/'validation_case';case.mkdir()
 # Always rebuild from the exact saved reviewer files; nested old ZIPs are history only.
 with zipfile.ZipFile(case/(vid+'_VideoQA.zip'),'x') as z:
  z.write(review/'video.mp4','video.mp4',compress_type=zipfile.ZIP_STORED)
  z.write(review/'questions.json','questions.json',compress_type=zipfile.ZIP_DEFLATED)
 receipt={'authority':'saved_reviewer_cards','video_id':vid,
          'review_folder':str(review.resolve()),'rebuilt_from_saved_files':True}
 (case/'revision-receipt.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
 reports=list(target.rglob('qc-report.md'))
 if len(reports)==1:shutil.copy2(reports[0],case/'qc-report.md')
 print(json.dumps({'review_folder':str(review),'case_dir':str(case),'qc_report_present':len(reports)==1,'status':'received_not_approved; prepare checks references, human must confirm original QC/version'},ensure_ascii=False))
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('zip',type=Path);p.add_argument('--output',required=True,type=Path);a=p.parse_args();receive(a.zip,a.output)
