import unittest,tempfile,sqlite3,json,subprocess,socket,time,urllib.request,urllib.error,sys
from contextlib import closing
from pathlib import Path
from server import init_db,edit,safe
class Tests(unittest.TestCase):
 def test_persistence_conflict_boundary(self):
  with tempfile.TemporaryDirectory() as t:
   r=Path(t);init_db(r)
   with closing(sqlite3.connect(r/'registry.sqlite')) as c, c:c.execute("INSERT INTO entries(video_id,revision,manual_json,edit_version) VALUES('VQA000001',1,'{}',0)")
   d={'video_id':'VQA000001','revision':1,'edit_version':0,'manual':{'workflow_state':'ready','owner':'test','models':{}}};edit(r,d)
   with closing(sqlite3.connect(r/'registry.sqlite')) as c, c:self.assertEqual(json.loads(c.execute('SELECT manual_json FROM entries').fetchone()[0])['owner'],'test');self.assertEqual(c.execute('SELECT count(*) FROM edit_events').fetchone()[0],1)
   with self.assertRaises(RuntimeError):edit(r,d)
   with self.assertRaises(ValueError):safe(r,'../secret')
   d['manual']['computed']='pass'
   with self.assertRaises(ValueError):edit(r,d)
 def test_http_security_and_range(self):
  with tempfile.TemporaryDirectory() as t:
   r=Path(t);(r/'videos').mkdir();(r/'videos'/'clip.mp4').write_bytes(b'0123456789');(r/'secret.txt').write_text('private')
   with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
   p=subprocess.Popen([sys.executable,str(Path(__file__).with_name('server.py')),'--root',t,'--port',str(port)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
   try:
    url=f'http://127.0.0.1:{port}'
    for _ in range(50):
     try:
      with urllib.request.urlopen(url+'/api/entries') as response:j=json.load(response)
      break
     except urllib.error.URLError:time.sleep(.05)
    else:self.fail('Server did not start')
    with urllib.request.urlopen(urllib.request.Request(url+'/files/videos/clip.mp4',headers={'Range':'bytes=2-5'})) as response:self.assertEqual(response.status,206);self.assertEqual(response.read(),b'2345')
    for path in ['/files/secret.txt','/files/../secret.txt']:
     with self.assertRaises(urllib.error.HTTPError):urllib.request.urlopen(url+path)
    req=urllib.request.Request(url+'/api/edit',data=b'{}',headers={'Origin':'https://example.com','X-CSRF-Token':j['csrf']})
    with self.assertRaises(urllib.error.HTTPError) as ctx:urllib.request.urlopen(req)
    self.assertEqual(ctx.exception.code,403)
   finally:p.terminate();p.wait(timeout=5)
if __name__=='__main__':unittest.main()
