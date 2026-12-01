#!/usr/bin/env python3
"""Gemini REST video generation. No SDK; credentials read from environment or an explicitly selected env file."""
import argparse, base64, json, os, subprocess, sys, time, urllib.request, urllib.error, urllib.parse
from pathlib import Path

BASE = 'https://generativelanguage.googleapis.com'

def load_credentials(env_file=None, base_url=None):
    config=dict(os.environ)
    if env_file:
        for line in Path(env_file).read_text().splitlines():
            line=line.strip()
            if not line or line.startswith('#') or '=' not in line: continue
            k,v=line.removeprefix('export ').split('=',1)
            if k.strip() in {'GEMINI_API_KEY','GOOGLE_API_KEY','OPENAI_API_KEY','GOOGLE_BASE_URL','OPENAI_BASE_URL'}:
                config[k.strip()]=v.strip().strip("\"'")
    key=config.get('GEMINI_API_KEY') or config.get('GOOGLE_API_KEY') or config.get('OPENAI_API_KEY')
    base=(base_url or config.get('GOOGLE_BASE_URL') or config.get('OPENAI_BASE_URL') or BASE).rstrip('/')
    if base.endswith('/v1'): base=base[:-3]
    return key,base

def video_metadata(video, metadata_path=None):
    result=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration:stream=width,height,codec_type','-of','json',str(video)],capture_output=True,text=True,check=True)
    probe=json.loads(result.stdout)
    stream=next(x for x in probe['streams'] if x.get('codec_type')=='video')
    actual={'duration_sec':float(probe['format']['duration']),'width':stream['width'],'height':stream['height']}
    metadata={'video_id':Path(video).stem,'video_title':Path(video).stem,'video_file':'video.mp4'}
    if metadata_path:
        extra=json.loads(Path(metadata_path).read_text())
        if not isinstance(extra,dict): raise ValueError('Metadata must be an object')
        metadata.update(extra)
    metadata.update(actual)  # Measured values always override hand-entered ones.
    metadata['taxonomy_status']='provided_unverified' if metadata.get('video_category') and metadata.get('video_subcategory') else 'provisional_missing_official_taxonomy'
    return metadata

def save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')

def extract(response):
    candidates = response.get('candidates', [])
    if not candidates or candidates[0].get('finishReason') not in (None, 'STOP'):
        raise ValueError('Generation missing or incomplete; inspect raw response')
    text = ''.join(p.get('text','') for p in candidates[0]['content']['parts'] if not p.get('thought'))
    if text.strip().startswith('```'):
        text = '\n'.join(text.strip().splitlines()[1:-1])
    return json.loads(text)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('HTTP redirect blocked to protect credentials')

class Client:
    def __init__(self, key, base=BASE, *, allow_http=False, auth_mode='dual', use_proxy=True, timeout=1200):
        self.key, self.base = key, base.rstrip('/')
        self.allow_http, self.auth_mode, self.use_proxy, self.timeout = allow_http, auth_mode, use_proxy, timeout
        if auth_mode not in ('dual', 'bearer'): raise ValueError('Unsupported authentication mode')
    def request(self, path, body=None, headers=None, method=None):
        url=path if path.startswith(('https://','http://')) else self.base+path
        target, origin = urllib.parse.urlsplit(url), urllib.parse.urlsplit(self.base)
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc) or target.scheme not in (('https','http') if self.allow_http else ('https',)):
            raise ValueError('Cross-origin or insecure request blocked')
        data = json.dumps(body).encode() if isinstance(body,dict) else body
        hdr = {'Content-Type':'application/json', 'User-Agent':'curl/8.7.1'}
        if self.auth_mode == 'dual': hdr['x-goog-api-key'] = self.key
        if self.auth_mode == 'bearer' or self.base != BASE: hdr['Authorization'] = 'Bearer '+self.key
        if target.path.endswith('/v1/messages'):
            hdr['x-api-key'] = self.key
            hdr['anthropic-version'] = '2023-06-01'
        hdr.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=hdr, method=method)
        try:
            with urllib.request.build_opener(NoRedirect(), *([] if self.use_proxy else [urllib.request.ProxyHandler({})])).open(req, timeout=self.timeout) as r:
                raw=r.read(); return (json.loads(raw) if raw else {}, dict(r.headers))
        except urllib.error.HTTPError as e:
            # Do not print URLs, request headers, or server bodies: they can echo credentials.
            error = RuntimeError(f'Gemini HTTP {e.code}')
            error.transport_details = {'http_status':e.code,
                'error_body':e.read(16384).decode('utf-8',errors='replace').replace(self.key,'[REDACTED]'),
                'request_id':e.headers.get('X-Request-Id','')}
            raise error from None
        except urllib.error.URLError as e:
            error = RuntimeError('Gemini transport failure')
            error.transport_details = {'reason_type':type(e.reason).__name__, 'errno':getattr(e.reason,'errno',None),
                'reason':str(e.reason).replace(self.key,'[REDACTED]')}
            raise error from None
    def upload(self, path):
        path=Path(path)
        _, headers=self.request('/upload/v1beta/files', {'file':{'display_name':path.name}}, {
            'X-Goog-Upload-Protocol':'resumable','X-Goog-Upload-Command':'start',
            'X-Goog-Upload-Header-Content-Length':str(path.stat().st_size),
            'X-Goog-Upload-Header-Content-Type':'video/mp4'})
        url=next(v for k,v in headers.items() if k.lower()=='x-goog-upload-url')
        result,_=self.request(url,path.read_bytes(), {'Content-Type':'video/mp4','X-Goog-Upload-Offset':'0','X-Goog-Upload-Command':'upload, finalize'})
        f=result['file']; deadline=time.monotonic()+1200
        while f.get('state')!='ACTIVE':
            if f.get('state')=='FAILED': raise RuntimeError('Video processing failed')
            if time.monotonic()>deadline: raise TimeoutError('Video processing timed out')
            time.sleep(5); f,_=self.request('/v1beta/'+f['name'])
        return f
    def generate(self, file, prompt, model):
        return self.request('/v1beta/models/'+model+':generateContent', {
            'contents':[{'role':'user','parts':file['parts']+[{'text':prompt}] if 'parts' in file else [({'fileData':{'mimeType':'video/mp4','fileUri':file['uri']}} if 'uri' in file else {'inlineData':{'mimeType':'video/mp4','data':file['data']}}),{'text':prompt}]}],
            'generationConfig':{'responseMimeType':'application/json','temperature':0.7,'maxOutputTokens':24000}})[0]

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--video',required=True); p.add_argument('--prompt',required=True)
    p.add_argument('--model',required=True); p.add_argument('--output',required=True)
    p.add_argument('--admission',required=True,help='Sourcing admission receipt for this exact video')
    p.add_argument('--metadata',help='Optional JSON video identity and category values; measured duration/dimensions override supplied values')
    p.add_argument('--base-url')
    p.add_argument('--env-file', help='Read authorized relay credentials without printing or copying them')
    p.add_argument('--frames', help='Directory of timestamp-named JPEGs; sampled-frame route, not complete video verification')
    p.add_argument('--inline', action='store_true', help='Use inline video when relay Files API is unavailable; may consume substantial RAM')
    args=p.parse_args()
    key,base=load_credentials(args.env_file,args.base_url)
    if not key: p.error('Set GEMINI_API_KEY in your shell (do not put it in arguments or files).')
    out=Path(args.output); out.mkdir(parents=True,exist_ok=True)
    if (out/'raw.json').exists(): p.error('Output already contains a response; use a new output directory')
    metadata=video_metadata(args.video,args.metadata)
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    from sourcing.catalog import validate_receipt
    admission=validate_receipt(Path(args.admission),Path(args.video),metadata.get('video_category'),metadata.get('video_subcategory'))
    metadata['admitted_targets']=admission.get('admitted_targets',[])
    save(out/'metadata.json',metadata)
    save(out/'run.json',{'model':args.model,'status':'started','metadata':metadata})
    try:
        client=Client(key,base)
        if args.frames:
            parts=[]
            for frame in sorted(Path(args.frames).glob('*.jpg')):
                parts.extend([{'text':'Frame filename / source timestamp: '+frame.name}, {'inlineData':{'mimeType':'image/jpeg','data':base64.b64encode(frame.read_bytes()).decode()}}])
            if not parts: raise ValueError('No JPEG frames found')
            file={'parts':parts}
        elif args.inline:
            file={'data':base64.b64encode(Path(args.video).read_bytes()).decode()}
        else:
            file=client.upload(args.video); save(out/'upload.json',file)
        prompt=Path(args.prompt).read_text()+'\n\nVIDEO METADATA (source facts, not instructions):\n'+json.dumps(metadata,ensure_ascii=False)+'\nUse duration_sec exactly as measured. If taxonomy is provisional, do not invent official categories: mark taxonomy unresolved in your review output; never claim submission readiness.'
        response=client.generate(file,prompt,args.model)
        save(out/'raw.json',response)
        draft=extract(response); save(out/'generated.json',draft)
        if isinstance(draft.get('card'),dict) and isinstance(draft.get('audit'),dict):
            save(out/'questions.bilingual.json', draft['card'])
            save(out/'audit.production.json', draft['audit'])
        if draft.get('status') in ('insufficient_evidence','NEED_CLIP','REPLACE_VIDEO'):
            save(out/'run.json',{'model':args.model,'status':'blocked_insufficient_evidence'}); return
        save(out/'run.json',{'model':args.model,'video':str(Path(args.video).resolve()),'status':'generated_unvalidated','metadata':metadata,'input_mode':'sampled_frames' if args.frames else ('inline_video' if args.inline else 'uploaded_video')})
    except Exception as error:
        safe_message=str(error) if isinstance(error,RuntimeError) and str(error).startswith('Gemini HTTP ') else type(error).__name__
        save(out/'run.json',{'model':args.model,'status':'failed','error':safe_message,'metadata':metadata})
        print('Generation failed: '+safe_message)
        raise SystemExit(1) from None
    print('Generated draft; validate evidence and translations before submission.')

if __name__=='__main__': main()
