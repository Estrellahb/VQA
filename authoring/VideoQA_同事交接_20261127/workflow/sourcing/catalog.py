#!/usr/bin/env python3
"""Offline quota, duplicate and admission coordinator. Does not search, download or call models."""
from __future__ import annotations
import argparse, hashlib, json, math, os, re, sqlite3, subprocess, uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

QUOTAS = json.loads(Path(__file__).with_name('quotas.json').read_text(encoding='utf-8'))['categories']
CATEGORIES = {x['value']: x for x in QUOTAS}
SCREENS = {'english', 'subtitles', 'watermark', 'content', 'visual_answerability'}
ACTIVE = {'reserved', 'produced'}


def now(): return datetime.now(timezone.utc).isoformat()
def read(path): return json.loads(Path(path).read_text(encoding='utf-8'))
def dump(path, value): Path(path).write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()

def source_key(url):
    if not isinstance(url,str): raise ValueError('source_url must be an HTTP(S) URL')
    u=urlsplit(url.strip());host=(u.hostname or '').lower()
    if u.scheme not in ('http','https') or not host or u.username or u.password:raise ValueError('source_url must be a public HTTP(S) URL without credentials')
    video_id=None
    if host in ('youtube.com','www.youtube.com','m.youtube.com','music.youtube.com'):
        if u.path.rstrip('/')=='/watch':video_id=parse_qs(u.query).get('v',[None])[0]
        else:
            parts=u.path.strip('/').split('/')
            if len(parts)==2 and parts[0] in ('shorts','embed','live'):video_id=parts[1]
    elif host in ('youtu.be','www.youtu.be'):video_id=u.path.strip('/').split('/')[0]
    if video_id:
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}',video_id):raise ValueError('invalid YouTube video ID')
        return 'youtube:'+video_id
    return 'url:'+urlunsplit((u.scheme.lower(),u.netloc.lower(),u.path.rstrip('/') or '/',u.query,''))

def canonical_url(url):
    key=source_key(url)
    return 'https://www.youtube.com/watch?v='+key.split(':',1)[1] if key.startswith('youtube:') else key[4:]

def allocation(total=1000):
    if not isinstance(total,int) or total<1:raise ValueError('target_total must be positive')
    q={x['value']:total*x['count']//1000 for x in QUOTAS}
    order=sorted(range(len(QUOTAS)),key=lambda i:(-(total*QUOTAS[i]['count']%1000),i))
    for i in order[:total-sum(q.values())]:q[QUOTAS[i]['value']]+=1
    return q

@contextmanager
def connect(path,readonly=False):
    path=Path(path).expanduser().resolve()
    if readonly:
        if not path.is_file():raise ValueError('catalog missing; sync the shared catalog first')
        c=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=30)
    else:
        path.parent.mkdir(parents=True,exist_ok=True);c=sqlite3.connect(path,timeout=30)
    c.row_factory=sqlite3.Row
    if not readonly:
        c.executescript('''CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS library_assets(id TEXT PRIMARY KEY, source_key TEXT, media_sha256 TEXT, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS candidates(id TEXT PRIMARY KEY, source_key TEXT NOT NULL, media_sha256 TEXT NOT NULL, category TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS candidate_source ON candidates(source_key);
        CREATE INDEX IF NOT EXISTS candidate_hash ON candidates(media_sha256);''')
        c.commit()
    try:
        with c:yield c
    finally:c.close()

def require_initialized(c):
    configured=c.execute("SELECT key FROM config WHERE key IN ('library_root','explicit_empty')").fetchone()
    if not configured:raise ValueError('catalog is uninitialized; sync an existing library or explicitly init --empty')

def _safe_card(library,meta,vid,revision):
    relative=Path(meta.get('review_path',f'videos/{vid}/r{revision:03d}/review.html')).parent/'questions.bilingual.json'
    path=(library/relative).resolve()
    if not path.is_relative_to(library):raise ValueError('registry card path escapes library')
    return read(path)

def sync(db,library):
    library=Path(library).expanduser().resolve()
    with connect(library/'registry.sqlite',readonly=True) as source:
        rows=source.execute('SELECT e.* FROM entries e JOIN (SELECT video_id,MAX(revision) r FROM entries GROUP BY video_id) latest ON latest.video_id=e.video_id AND latest.r=e.revision').fetchall()
    payloads=[]
    for row in rows:
        meta=json.loads(row['meta_json'] or '{}');card=_safe_card(library,meta,row['video_id'],row['revision']);category=card.get('video_category')
        if category not in CATEGORIES:raise ValueError(f"unknown category for {row['video_id']}: {category}")
        url=row['source_url'] or '';key=source_key(url) if url else 'library:'+row['video_id']
        payloads.append({'id':'library:'+row['video_id'],'source_key':key,'source_url':canonical_url(url) if url else '',
            'media_sha256':row['media_sha256'],'title':row['title'],'category':category,'subcategory':card.get('video_subcategory',''),
            'state':'produced','verification':'not_inferred_from_registry','revision':row['revision'],
            'creator':meta.get('creator',''),'series':meta.get('series',''),'tags':meta.get('tags',[])})
    with connect(db) as c:
        c.execute('BEGIN IMMEDIATE');c.execute('DELETE FROM library_assets')
        c.executemany('INSERT INTO library_assets VALUES(?,?,?,?)',[(x['id'],x['source_key'],x['media_sha256'],json.dumps(x,ensure_ascii=False)) for x in payloads])
        c.execute('INSERT OR REPLACE INTO config VALUES(?,?)',('library_root',str(library)))
        c.execute('INSERT OR REPLACE INTO config VALUES(?,?)',('last_sync',now()))
    return {'synced_latest_records':len(payloads),'library':str(library),'counts':snapshot(db)['counts']}

def rows(c):
    result=[json.loads(r['payload']) for r in c.execute('SELECT payload FROM library_assets')]
    for r in c.execute('SELECT * FROM candidates'):
        p=json.loads(r['payload']);p.update(id=r['id'],state=r['state'],source_key=r['source_key'],media_sha256=r['media_sha256'],reason=r['reason']);result.append(p)
    return result

def unique_assets(items):
    # Union aliases by URL OR byte hash, including transitive duplicates.
    active=[x for x in items if x['state'] in ACTIVE]
    parent=list(range(len(active)))
    def find(i):
        while parent[i]!=i:parent[i]=parent[parent[i]];i=parent[i]
        return i
    aliases={}
    for i,x in enumerate(active):
        for key in ('source_key','media_sha256'):
            if not x.get(key):continue
            alias=(key,x[key])
            if alias in aliases:parent[find(i)]=find(aliases[alias])
            else:aliases[alias]=i
    groups={}
    for i,x in enumerate(active):groups.setdefault(find(i),[]).append(x)
    out=[]
    for group in groups.values():
        categories={x['category'] for x in group}
        if len(categories)>1:raise ValueError('same media has conflicting categories; resolve catalog classification first')
        out.append(next((x for x in group if x['state']=='produced'),group[0]))
    return out

def snapshot(db):
    with connect(db,readonly=True) as c:
        require_initialized(c);data=rows(c);config={r['key']:r['value'] for r in c.execute('SELECT * FROM config')}
    unique=unique_assets(data);counts={category:{'existing':sum(x['category']==category and x['state']=='produced' for x in unique),
        'reserved':sum(x['category']==category and x['state']=='reserved' for x in unique)} for category in CATEGORIES}
    for value in counts.values():value['pending_validation']=value['existing'];value['accepted']='not tracked; no acceptance inferred'
    return {'counts':counts,'assets':unique,'config':config,'rejected':sum(x['state']=='rejected' for x in data)}

def plan(db,count,total=1000,category=None,theme=''):
    if count<1:raise ValueError('count must be positive')
    if category is not None and category not in CATEGORIES:raise ValueError('unknown category')
    state=snapshot(db);limits=allocation(total);used={k:v['existing']+v['reserved'] for k,v in state['counts'].items()};picks=[]
    for _ in range(count):
        eligible=[x for x in CATEGORIES if used[x]<limits[x] and (category is None or x==category)]
        if not eligible:break
        next_total=sum(used.values())+1
        chosen=max(eligible,key=lambda x:(next_total*CATEGORIES[x]['count']/1000-used[x],-list(CATEGORIES).index(x)))
        used[chosen]+=1;picks.append(chosen)
    return {'theme':theme,'requested':count,'assigned':len(picks),'unfilled':count-len(picks),'search_order':picks,
            'targets':limits,'current':state['counts'],'planned':dict(Counter(picks)),
            'diversity_context':[{k:x.get(k) for k in ('id','title','category','subcategory','creator','series','tags')} for x in state['assets'][:12]],'total_assets':len(state['assets']),'context_truncated':len(state['assets'])>12,'last_sync':state['config'].get('last_sync'),
            'note':'Theme constrains the search; classify actual content. Existing/reserved are planning occupancy, not accepted submissions.'}

def tokens(value): return set(re.findall(r'[a-z0-9]+|[\u3400-\u9fff]+',str(value).lower()))
def jaccard(a,b):return len(a&b)/len(a|b) if a|b else 0

def candidate_base(candidate):
    if candidate.get('category') not in CATEGORIES:raise ValueError('candidate needs an official category')
    if candidate.get('subcategory') not in CATEGORIES[candidate['category']]['subcategories']:raise ValueError('subcategory does not belong to category')
    if not isinstance(candidate.get('title'),str) or not candidate['title'].strip():raise ValueError('candidate title is required')
    source_key(candidate.get('source_url'))
    if any(not isinstance(candidate.get(k,''),str) for k in ('creator','series')):raise ValueError('creator/series must be text')
    if not isinstance(candidate.get('tags',[]),list) or not all(isinstance(x,str) and x.strip() for x in candidate.get('tags',[])):raise ValueError('tags must be a list of text labels')
    return candidate

def inspect_candidate(c,candidate,media_hash=None):
    candidate_base(candidate);key=source_key(candidate['source_url']);h=media_hash or candidate.get('media_sha256');exact=[];neighbors=[]
    for x in rows(c):
        same=x['source_key']==key or bool(h and x.get('media_sha256')==h)
        if same and x['state'] in ACTIVE|{'rejected'}:exact.append({k:x.get(k) for k in ('id','title','state','reason')})
        if x['state'] not in ACTIVE or same:continue
        title=jaccard(tokens(candidate['title']),tokens(x.get('title','')))
        tags=jaccard(set(candidate.get('tags',[])),set(x.get('tags',[])))
        creator=bool(candidate.get('creator') and candidate['creator'].casefold()==str(x.get('creator','')).casefold())
        series=bool(candidate.get('series') and candidate['series'].casefold()==str(x.get('series','')).casefold())
        same_subcategory=candidate.get('subcategory')==x.get('subcategory')
        score=min(1.0,.6*title+.5*tags+.25*creator+.35*series+.1*same_subcategory)
        if score>0:
            neighbors.append({'id':x['id'],'title':x.get('title',''),'score':round(score,3),'shared_creator':creator,'shared_series':series,'same_subcategory':same_subcategory,'shared_tags':sorted(set(candidate.get('tags',[]))&set(x.get('tags',[])))})
    neighbors.sort(key=lambda x:(-x['score'],x['id']))
    return {'canonical_source':key,'exact_matches':exact,'nearest':neighbors[:5],
            'decision':'blocked_duplicate_or_rejected' if exact else 'screen_and_compare',
            'note':'Similarity is a review hint, not a semantic duplicate verdict. Missing tags/creator reduce coverage.'}

def check(db,candidate):
    with connect(db,readonly=True) as c:
        require_initialized(c);return inspect_candidate(c,candidate)

def probe(video):
    result=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration:stream=codec_type,width,height','-of','json',str(video)],capture_output=True,text=True)
    if result.returncode:raise ValueError('ffprobe failed')
    data=json.loads(result.stdout);v=next((x for x in data.get('streams',[]) if x.get('codec_type')=='video'),None)
    if not v:raise ValueError('no video stream')
    duration=float(data['format']['duration']);short=min(int(v['width']),int(v['height']))
    if not math.isfinite(duration) or not 300<=duration<=900 or short<720:raise ValueError('video must be 300–900 seconds and short side at least 720')
    return {'video_duration_sec':duration,'short_edge':short,'video_sha256':sha(video)}

def check_screen(candidate,duration):
    screen=candidate.get('screen',{})
    if not isinstance(screen,dict) or not SCREENS.issubset(screen) or any(v!='pass' for v in screen.values()):raise ValueError('all required screening checks must actually pass')
    if candidate.get('observation_scope')!='full_video':raise ValueError('full-video screening must precede generation')
    targets=candidate.get('potential_targets',[])
    if not isinstance(targets,list) or len(targets)<10:raise ValueError('at least ten distinct potential targets are required')
    names=set();forms=set()
    for target in targets:
        name=' '.join(str(target.get('target','')).lower().split())
        if not name or name in names:raise ValueError('potential targets must be distinct')
        names.add(name);forms.add(target.get('form'));intervals=target.get('intervals')
        if not isinstance(intervals,list) or not intervals:raise ValueError('each target needs observed intervals')
        for pair in intervals:
            if (not isinstance(pair,list) or len(pair)!=2 or any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in pair) or not 0<=pair[0]<=pair[1]<=duration):raise ValueError('invalid target interval')
    if forms != {'ordinary','multi_time','dialogue'}:raise ValueError('potential targets must support all three forms')

def reserve(db,candidate,video,receipt,total=1000):
    db=Path(db).expanduser().resolve();video=Path(video).expanduser().resolve();receipt=Path(receipt).expanduser().resolve()
    if receipt.exists():raise ValueError('receipt already exists')
    if video.suffix.lower()!='.mp4':raise ValueError('admitted video must be an MP4')
    candidate_base(candidate);media=probe(video);check_screen(candidate,media['video_duration_sec'])
    with connect(db,readonly=True) as c:
        require_initialized(c);row=c.execute('SELECT value FROM config WHERE key=?',('library_root',)).fetchone()
    if row:sync(db,row['value'])
    receipt.parent.mkdir(parents=True,exist_ok=True);created=False
    try:
        with connect(db) as c:
            c.execute('BEGIN IMMEDIATE');comparison=inspect_candidate(c,candidate,media['video_sha256'])
            if comparison['exact_matches']:raise ValueError('source/video already exists, is reserved, or was rejected')
            review=candidate.get('diversity_review',{})
            nearest={x['id'] for x in comparison['nearest'][:3]}
            compared=review.get('compared_ids',[]) if isinstance(review,dict) else None
            if (not isinstance(review,dict) or not isinstance(review.get('difference'),str) or not review['difference'].strip()
                    or not isinstance(compared,list) or not all(isinstance(x,str) for x in compared) or not nearest.issubset(set(compared))):
                raise ValueError('record a short diversity difference and compare the nearest IDs')
            unique=unique_assets(rows(c));category=candidate['category'];used=sum(x['category']==category for x in unique)
            if used>=allocation(total)[category]:raise ValueError('category capacity already occupied')
            identifier='candidate-'+uuid.uuid4().hex[:16];payload=dict(candidate,**media,id=identifier,source_url=canonical_url(candidate['source_url']),source_key=source_key(candidate['source_url']),state='reserved',verification='not_tested',admitted_at=now())
            c.execute('INSERT INTO candidates(id,source_key,media_sha256,category,state,payload,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',(identifier,payload['source_key'],media['video_sha256'],category,'reserved',json.dumps(payload,ensure_ascii=False),now(),now()))
            document={'schema_version':1,'status':'admitted','candidate_id':identifier,'source_url':payload['source_url'],'category':category,'subcategory':candidate['subcategory'],**media,'targets_count':len(candidate['potential_targets']),'db':os.path.relpath(db,receipt.parent),'admitted_at':payload['admitted_at']}
            with receipt.open('x',encoding='utf-8') as stream:created=True;stream.write(json.dumps(document,ensure_ascii=False,indent=2)+'\n')
        return document
    except Exception:
        if created:receipt.unlink(missing_ok=True)
        raise

def finish(db,identifier,status,reason):
    if status not in {'rejected','released','produced'} or not reason.strip():raise ValueError('valid status and reason required')
    with connect(db) as c:
        require_initialized(c);c.execute('BEGIN IMMEDIATE');row=c.execute('SELECT id FROM candidates WHERE id=?',(identifier,)).fetchone()
        if not row:raise ValueError('candidate not found')
        c.execute('UPDATE candidates SET state=?,reason=?,updated_at=? WHERE id=?',(status,reason,now(),identifier))
    return {'id':identifier,'state':status,'reason':reason}

def reject(db,candidate,reason,video=None):
    if not isinstance(reason,str) or not reason.strip():raise ValueError('rejection reason required')
    key=source_key(candidate.get('source_url'))
    if not isinstance(candidate.get('title'),str) or not candidate['title'].strip():raise ValueError('candidate title required')
    media_hash=sha(video) if video else candidate.get('media_sha256','')
    with connect(db,readonly=True) as c:require_initialized(c)
    with connect(db) as c:
        c.execute('BEGIN IMMEDIATE')
        for item in rows(c):
            if item['state'] in ACTIVE and (item['source_key']==key or bool(media_hash and item.get('media_sha256')==media_hash)):
                raise ValueError('existing/reserved video cannot be rejected by a new candidate; resolve its own status explicitly')
        identifier='candidate-'+uuid.uuid4().hex[:16]
        payload=dict(candidate,id=identifier,source_url=canonical_url(candidate['source_url']),source_key=key,media_sha256=media_hash,state='rejected')
        c.execute('INSERT INTO candidates(id,source_key,media_sha256,category,state,payload,created_at,updated_at,reason) VALUES(?,?,?,?,?,?,?,?,?)',
            (identifier,key,media_hash,candidate.get('category',''),'rejected',json.dumps(payload,ensure_ascii=False),now(),now(),reason))
    return {'id':identifier,'state':'rejected','reason':reason}

def validate_receipt(receipt_path,video_path,category,subcategory):
    receipt_path=Path(receipt_path).expanduser().resolve();receipt=read(receipt_path)
    if receipt.get('schema_version')!=1 or receipt.get('status')!='admitted':raise ValueError('valid admission receipt required')
    if (receipt.get('category'),receipt.get('subcategory'))!=(category,subcategory):raise ValueError('admission category differs from job')
    db=(receipt_path.parent/receipt['db']).resolve()
    with connect(db,readonly=True) as c:
        require_initialized(c);row=c.execute('SELECT * FROM candidates WHERE id=?',(receipt.get('candidate_id'),)).fetchone()
    if row is None or row['state'] not in ACTIVE:raise ValueError('admission no longer reserved/produced; re-screen or reserve again')
    payload=json.loads(row['payload'])
    for key in ('source_url','category','subcategory','video_sha256','video_duration_sec','short_edge'):
        if receipt.get(key)!=payload.get(key):raise ValueError('admission receipt differs from shared catalog')
    if sha(video_path)!=receipt['video_sha256']:raise ValueError('admitted media hash differs')
    return dict(receipt,admitted_targets=payload.get('potential_targets',[]),screen=payload.get('screen',{}))

def initialize_empty(db):
    if Path(db).expanduser().exists():raise ValueError('catalog exists; inspect/sync it rather than replacing')
    with connect(db) as c:c.execute('INSERT INTO config VALUES(?,?)',('explicit_empty',now()))
    return {'initialized_empty_catalog':str(Path(db).expanduser().resolve())}

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',required=True,type=Path);sub=p.add_subparsers(dest='command',required=True)
    q=sub.add_parser('init');q.add_argument('--empty',required=True,action='store_true')
    q=sub.add_parser('sync');q.add_argument('--library',required=True,type=Path)
    q=sub.add_parser('plan');q.add_argument('--count',type=int,required=True);q.add_argument('--target-total',type=int,default=1000);q.add_argument('--category');q.add_argument('--theme',default='')
    q=sub.add_parser('check');q.add_argument('--candidate',required=True,type=Path)
    q=sub.add_parser('reserve');q.add_argument('--candidate',required=True,type=Path);q.add_argument('--video',required=True,type=Path);q.add_argument('--receipt',required=True,type=Path);q.add_argument('--target-total',type=int,default=1000)
    q=sub.add_parser('reject');q.add_argument('--candidate',required=True,type=Path);q.add_argument('--reason',required=True);q.add_argument('--video',type=Path)
    q=sub.add_parser('finish');q.add_argument('--id',required=True);q.add_argument('--status',choices=['rejected','released','produced'],required=True);q.add_argument('--reason',required=True)
    a=p.parse_args()
    try:
        if a.command=='init':out=initialize_empty(a.db)
        elif a.command=='sync':out=sync(a.db,a.library)
        elif a.command=='plan':out=plan(a.db,a.count,a.target_total,a.category,a.theme)
        elif a.command=='check':out=check(a.db,read(a.candidate))
        elif a.command=='reserve':out=reserve(a.db,read(a.candidate),a.video,a.receipt,a.target_total)
        elif a.command=='reject':out=reject(a.db,read(a.candidate),a.reason,a.video)
        else:out=finish(a.db,a.id,a.status,a.reason)
        print(json.dumps(out,ensure_ascii=False,indent=2))
    except (ValueError,OSError,KeyError,TypeError,sqlite3.Error,json.JSONDecodeError) as e:p.exit(2,f'{type(e).__name__}: {e}\n')
if __name__=='__main__':main()
