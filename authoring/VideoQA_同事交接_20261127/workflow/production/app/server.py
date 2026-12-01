import argparse,json,sqlite3,secrets,time,mimetypes,csv,io
from contextlib import closing
from pathlib import Path
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import unquote,urlsplit
MODELS=['argon','carbon','neon']
def init_db(root):
 root=Path(root);root.mkdir(parents=True,exist_ok=True)
 with closing(sqlite3.connect(root/'registry.sqlite')) as c, c:
  c.execute('CREATE TABLE IF NOT EXISTS entries(video_id TEXT, revision INTEGER,title TEXT,source_url TEXT,question_count INTEGER,instance_count INTEGER,package_path TEXT,package_sha256 TEXT,package_bytes INTEGER,card_sha256 TEXT,media_sha256 TEXT,created_at TEXT,meta_json TEXT,manual_json TEXT,edit_version INTEGER DEFAULT 0,PRIMARY KEY(video_id,revision))')
  c.execute('CREATE TABLE IF NOT EXISTS edit_events(id INTEGER PRIMARY KEY,video_id TEXT,revision INTEGER,at TEXT,before_json TEXT,after_json TEXT)')
def safe(root,name):
 p=(root/name).resolve()
 if not p.is_relative_to(root.resolve()):raise ValueError('非法路径')
 return p

def edit(root,data):
 m=data['manual'];allowed={'owner','note','workflow_state','models','official_qc_manual'}
 if set(m)-allowed:raise ValueError('不允许修改自动记录')
 if m.get('workflow_state') not in ['draft','ready','rework','hold','delivered']:raise ValueError('状态无效')
 for k in ['owner','note','official_qc_manual']:
  if not isinstance(m.get(k,''),str) or len(m.get(k,''))>10000:raise ValueError('文本无效')
 for k,v in m.get('models',{}).items():
  if k not in MODELS or set(v)-{'status','note'} or v.get('status') not in ['unreviewed','pass','fail','hold'] or not isinstance(v.get('note',''),str):raise ValueError('模型标记无效')
 with closing(sqlite3.connect(root/'registry.sqlite')) as c, c:
  c.execute('BEGIN IMMEDIATE');old=c.execute('SELECT manual_json,edit_version FROM entries WHERE video_id=? AND revision=?',(data['video_id'],data['revision'])).fetchone()
  if not old:raise ValueError('记录不存在')
  if old[1]!=data['edit_version']:raise RuntimeError('记录已更新，请刷新后重试')
  new=json.dumps(m,ensure_ascii=False);c.execute('UPDATE entries SET manual_json=?,edit_version=edit_version+1 WHERE video_id=? AND revision=?',(new,data['video_id'],data['revision']))
  c.execute('INSERT INTO edit_events(video_id,revision,at,before_json,after_json) VALUES(?,?,?,?,?)',(data['video_id'],data['revision'],time.strftime('%Y-%m-%d %H:%M:%S'),old[0],new))
 return {'saved':True}
def run(root,port):
 root=Path(root).resolve();init_db(root);token=secrets.token_urlsafe(32)
 class H(BaseHTTPRequestHandler):
  def send(self,value,status=200):
   b=json.dumps(value,ensure_ascii=False).encode();self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
  def do_GET(self):
   if self.headers.get('Host') not in [f'127.0.0.1:{port}',f'localhost:{port}']:return self.send({'error':'来源校验失败'},403)
   path=unquote(urlsplit(self.path).path)
   if path=='/api/entries':
    with closing(sqlite3.connect(root/'registry.sqlite')) as c, c:
     c.row_factory=sqlite3.Row;rows=[dict(x) for x in c.execute('SELECT * FROM entries ORDER BY video_id,revision DESC')]
    for r in rows:
     r['meta']=json.loads(r.pop('meta_json') or '{}');r['manual']=json.loads(r.pop('manual_json') or '{}');r['package_exists']=safe(root,r['package_path']).is_file()
     for m in r['meta'].get('models',{}).values():
      for l in m.get('logs',[]):l['exists']=safe(root,l['path']).is_file()
    return self.send({'entries':rows,'csrf':token})
   if path=='/':p=Path(__file__).with_name('index.html')
   elif path.startswith('/files/'):
    try:p=safe(root,path[7:])
    except ValueError:return self.send({'error':'非法路径'},403)
    if not p.is_file() or not any(p.is_relative_to(root/d) for d in ['packages','videos','qc']):return self.send({'error':'不存在'},404)
   else:return self.send({'error':'不存在'},404)
   size=p.stat().st_size;start=0;end=size-1;status=200
   if self.headers.get('Range','').startswith('bytes='):
    try:
     a,b=self.headers['Range'][6:].split('-');start=int(a);end=min(int(b) if b else end,end);assert 0<=start<=end;status=206
    except Exception:return self.send({'error':'range'},416)
   self.send_response(status);self.send_header('Content-Type',mimetypes.guess_type(p)[0] or 'application/octet-stream');self.send_header('Content-Length',str(end-start+1));self.send_header('Accept-Ranges','bytes')
   if status==206:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
   self.end_headers()
   with p.open('rb') as f:
    f.seek(start);left=end-start+1
    while left:
     b=f.read(min(left,1048576));self.wfile.write(b);left-=len(b)
  def do_POST(self):
   if self.path!='/api/edit':return self.send({'error':'不存在'},404)
   if self.headers.get('X-CSRF-Token')!=token or self.headers.get('Origin') not in [f'http://127.0.0.1:{port}',f'http://localhost:{port}']:return self.send({'error':'来源校验失败'},403)
   try:
    n=int(self.headers.get('Content-Length','0'));assert 0<n<100000
    return self.send(edit(root,json.loads(self.rfile.read(n))))
   except RuntimeError as e:return self.send({'error':str(e)},409)
   except Exception as e:return self.send({'error':str(e)},400)
 ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--root',required=True);p.add_argument('--port',type=int,default=18830);a=p.parse_args();print(f'http://127.0.0.1:{a.port}',flush=True);run(a.root,a.port)
