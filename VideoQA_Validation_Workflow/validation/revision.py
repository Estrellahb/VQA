"""Reject stale handoffs before solving or publishing; never silently use old results."""
from pathlib import Path
import json,hashlib

def sha(path):
 with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def bind(review):
 return {name:{'path':str((review/name).resolve()),'sha256':sha(review/name)} for name in
         ('questions.json','questions.bilingual.json','audit.production.json','video.mp4') if (review/name).is_file()}

def verify(manifest):
 for name,item in manifest.get('reviewed_origin',{}).items():
  p=Path(item['path'])
  if not p.is_file() or sha(p)!=item['sha256']:
   raise ValueError('Reviewed source changed or missing: '+name+'; receive/prepare a new revision, do not reuse old answers')
