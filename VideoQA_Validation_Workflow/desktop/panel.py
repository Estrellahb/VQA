"""Loopback desktop console for the portable validation workflow."""
import argparse
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
from urllib.parse import unquote, urlsplit
import webbrowser

BASE = Path(__file__).resolve().parents[1]
ASSETS = Path(__file__).resolve().parent
MODELS = ('gemini-4-argon', 'gemini-4-carbon', 'gemini-4-neon')
KEYS = ('GEMINI_API_KEY', 'NEON_API_KEY')
WINDOWS = sys.platform == 'win32'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def choose(kind):
    if WINDOWS:
        code = {
            'directory': '$d=New-Object System.Windows.Forms.FolderBrowserDialog;$d.Description="Choose the folder containing ZIP files";if($d.ShowDialog() -eq "OK"){$d.SelectedPath}',
            'report': '$d=New-Object System.Windows.Forms.OpenFileDialog;$d.Filter="Markdown (*.md)|*.md";if($d.ShowDialog() -eq "OK"){$d.FileName}',
            'decisions': '$d=New-Object System.Windows.Forms.OpenFileDialog;$d.Filter="CSV (*.csv)|*.csv";if($d.ShowDialog() -eq "OK"){$d.FileName}',
        }[kind]
        command = ['powershell.exe', '-NoProfile', '-STA', '-Command',
                   '[Console]::OutputEncoding=[Text.UTF8Encoding]::new();Add-Type -AssemblyName System.Windows.Forms;' + code]
    elif sys.platform == 'darwin':
        noun = 'folder' if kind == 'directory' else 'file'
        command = ['osascript', '-e', f'POSIX path of (choose {noun})']
    else:
        raise ValueError('请手动填写路径。')
    result = subprocess.run(command, capture_output=True, encoding='utf-8', errors='replace')
    return result.stdout.strip() if result.returncode == 0 else ''


def reveal(path):
    if not path.exists():
        raise ValueError('文件尚未生成。')
    if WINDOWS:
        cmd = ['explorer.exe', '/select,' + str(path)] if path.is_file() else ['explorer.exe', str(path)]
    elif sys.platform == 'darwin':
        cmd = ['open', '-R', str(path)] if path.is_file() else ['open', str(path)]
    else:
        cmd = ['xdg-open', str(path.parent if path.is_file() else path)]
    subprocess.Popen(cmd)


def round_progress(detail):
    """Project saved scoring results without exposing answers or judge records."""
    result = {}
    for model in detail['models']:
        rounds = []
        for rnd in model['rounds']:
            instances = [item for unit in rnd['units'] for item in unit['instances']]
            rounds.append(dict(
                round=rnd['round'], total=len(instances), attempted=rnd['attempted'],
                graded=sum('grade' in item or 'human_review' in item for item in instances),
                pending=sum(item['human_review_required'] for item in instances),
                auto=rnd['auto_outcome'], verified=rnd['verified_outcome'],
            ))
        result[model['model']] = rounds
    return result


class Panel:
    def __init__(self):
        self.lock = threading.RLock()
        self.directory = BASE / 'inbox'
        self.queue = []
        self.pending = []
        self.worker_count = 0
        self.running = False
        local = BASE / '.env.local'
        env_names = {
            *KEYS, 'GEMINI_BASE_URL', 'NEON_BASE_URL', 'ALT_GATEWAY_API_KEY',
            *{f'{p}_{s}' for p in ('ARGON', 'CARBON', 'NEON', 'JUDGE')
              for s in ('BASE_URL', 'API_KEY', 'BACKUP_BASE_URL', 'BACKUP_API_KEY')},
        }
        if local.is_file():
            for line in local.read_text(encoding='utf-8').splitlines():
                name, sep, value = line.strip().removeprefix('export ').partition('=')
                if sep and name in env_names:
                    os.environ.setdefault(name, value.strip().strip(chr(34) + chr(39)))
        self.keys = {
            'GEMINI_API_KEY': os.environ.get('GEMINI_API_KEY', '') or os.environ.get('JUDGE_API_KEY', '') or os.environ.get('CARBON_API_KEY', ''),
            'NEON_API_KEY': os.environ.get('NEON_API_KEY', '') or os.environ.get('ARGON_API_KEY', ''),
        }
        self._redact_values = [os.environ.get(k, '') for k in env_names if k.endswith('_API_KEY') and os.environ.get(k, '')]
        self._redact_values = [os.environ.get(k, '') for k in env_names if k.endswith('_API_KEY') and os.environ.get(k, '')]
        self.journal = BASE / 'jobs' / 'terminal.jsonl'
        for name in ('inbox', 'jobs', 'ready'):
            (BASE / name).mkdir(exist_ok=True)
        self.preset = read(BASE / 'config' / 'routes.team.json')
        self.log('系统', '面板已启动。选择目录后勾选要评估的 ZIP。')

    def log(self, source, message):
        with self.lock:
            for value in (*self.keys.values(), *getattr(self, '_redact_values', ())):
                if value:
                    message = message.replace(value, '[REDACTED]')
            event = dict(time=datetime.datetime.now().strftime('%m-%d %H:%M:%S'), source=source, text=message)
            with self.journal.open('a', encoding='utf-8') as target:
                target.write(json.dumps(event, ensure_ascii=False) + '\n')

    def logs(self, offset):
        with self.lock, self.journal.open('rb') as source:
            source.seek(min(max(0, offset), self.journal.stat().st_size))
            lines = []
            for _ in range(500):
                line = source.readline()
                if not line:
                    break
                lines.append(json.loads(line))
            return dict(offset=source.tell(), events=lines)

    def files(self, directory=None):
        directory = self.directory if directory is None else directory
        if not directory.is_dir():
            return []
        archives = (path for path in directory.iterdir() if path.is_file() and path.suffix.lower() == '.zip')
        return [dict(name=path.name, size=path.stat().st_size) for path in sorted(archives)]

    def job(self, name):
        if Path(name).name != name or not name or name in ('.', '..'):
            raise ValueError('任务 ID 无效。')
        path = BASE / 'jobs' / name
        return path, read(path / 'job.json')

    def state(self):
        jobs = []
        for path in sorted((BASE / 'jobs').glob('*/job.json'), reverse=True):
            data = read(path)
            run = path.parent / data.get('run_directory', 'run')
            if (run / 'summary.json').is_file():
                data['validation'] = read(run / 'summary.json')
                manifest = read(run / 'run.json')
                detail = run / manifest['result_dir'] / 'summary.json'
                if detail.is_file():
                    rounds = round_progress(read(detail))
                    for model in data['validation']['models']:
                        model['rounds'] = rounds.get(model['model'], [])
            if (run / 'budget.json').is_file():
                data['budget'] = read(run / 'budget.json')
            jobs.append(data)
        with self.lock:
            queue = [item.copy() for item in self.queue]
            running = self.running
        return dict(directory=str(self.directory), files=self.files(), jobs=jobs,
                    queue=queue, running=running,
                    tools=all(shutil.which(name) for name in ('ffmpeg', 'ffprobe')),
                    routes=read(BASE / 'config' / 'routes.json'),
                    judge=read(BASE / 'config' / 'settings.json')['base_url'],
                    workers=read(BASE / 'config' / 'settings.json')['workers'],
                    video_workers=read(BASE / 'config' / 'settings.json').get('video_workers', 2),
                    preset=self.preset, key_status={k:bool(v) for k,v in self.keys.items()})

    def probe_neon(self):
        with self.lock:
            if self.running:
                raise ValueError('请在队列空闲时测试 Neon。')
            key = self.keys['NEON_API_KEY']
        if not key:
            raise ValueError('请先应用团队网关 API Key。')
        route_file = BASE/'config'/'routes.json'
        route = read(route_file)['gemini-4-neon']
        required = dict(base_url='http://gateway.example.invalid:18620/v1beta', protocol='gemini_native',
                        key_env='NEON_API_KEY', auth_mode='bearer', allow_http=True, use_proxy=False)
        if any(route.get(field) != value for field, value in required.items()):
            raise ValueError('Neon 路由与团队网关方案不一致。')
        output = BASE/'jobs'/'gateway-probes'/('neon-'+secrets.token_hex(8))
        env = {**os.environ, 'NEON_API_KEY': key, 'PYTHONIOENCODING': 'utf-8'}
        try:
            result = subprocess.run([sys.executable, '-X', 'utf8', str(BASE/'validation'/'probe_gateway.py'),
                                     '--routes', str(route_file), '--output', str(output)],
                                    cwd=BASE, env=env, capture_output=True, encoding='utf-8', timeout=60,
                                    creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0)
        except subprocess.TimeoutExpired:
            raise ValueError('Neon 文本探测 60 秒未返回。') from None
        if result.returncode:
            raise ValueError('Neon 文本探测未完成。')
        summary = read(output/'summary.json')
        return {key: summary.get(key) for key in ('status', 'error', 'http_status', 'request_id', 'elapsed_sec')}

    def set_workers(self, workers, video_workers=None):
        if type(workers) is not int or not 1 <= workers <= 16:
            raise ValueError('并发数必须为 1–16 的整数。')
        if video_workers is not None and (type(video_workers) is not int or not 1 <= video_workers <= 3):
            raise ValueError('视频并发必须为 1–3 的整数。')
        with self.lock:
            if self.running:
                raise ValueError('当前队列结束后可修改并发。')
            path = BASE / 'config' / 'settings.json'
            settings = read(path)
            settings['workers'] = workers
            if video_workers is not None:
                settings['video_workers'] = video_workers
            write(path, settings)

    def configure(self, data):
        if self.running:
            raise ValueError('当前队列结束后可修改配置。')
        # Import the workflow's existing URL/protocol validation.
        sys.path[:0] = [str(BASE / 'api'), str(BASE / 'validation')]
        from routes import validate_routes
        routes = read(BASE / 'config' / 'routes.json')
        for model in MODELS:
            routes[model]['base_url'] = str(data['urls'][model]).strip()
            routes[model]['allow_http'] = routes[model]['base_url'].startswith('http://')
        validate_routes(routes)
        settings = read(BASE / 'config' / 'settings.json')
        judge = str(data['judge']).strip()
        validate_routes({MODELS[0]: {**routes[MODELS[0]], 'base_url':judge, 'allow_http':False}})
        if urlsplit(judge).path.rstrip('/') not in ('', '/v1'):
            raise ValueError('Judge URL 填服务地址或以 /v1 结尾。')
        settings['base_url'] = judge
        write(BASE/'config'/'routes.json', routes)
        write(BASE/'config'/'settings.json', settings)
        for key in KEYS:
            value = str(data.get('keys', {}).get(key, '')).strip()
            if value:
                self.keys[key] = value
        self.log('配置', '已应用网关配置。密钥仅保留在当前面板进程。')

    def submit(self, items, require_keys, append=False):
        with self.lock:
            if self.running and not append:
                raise ValueError('当前队列正在运行。')
            if require_keys:
                if not all(self.keys.values()):
                    raise ValueError('请先配置 Judge 旧网关与三模型团队网关的 API Key。')
                if not all(shutil.which(tool) for tool in ('ffmpeg','ffprobe')):
                    raise ValueError('未找到 FFmpeg 和 ffprobe，请使用对应平台的启动入口。')
            if not self.running:
                self.queue.clear()
            active = {row['name'] for row in self.queue if row['status'] in ('排队', '运行中', '正在终止')}
            if any(name in active for name, _ in items):
                raise ValueError('所选视频已在队列中。')
            for name, args in items:
                row = dict(id=secrets.token_hex(12), name=name, status='排队', can_stop=args[0] in ('start', 'resume'))
                self.queue.append(row)
                self.pending.append((row, args))
            configured = read(BASE / 'config' / 'settings.json').get('video_workers', 2)
            while self.pending and self.worker_count < configured and self.worker_count < sum(
                row['status'] in ('排队', '运行中', '正在终止') for row in self.queue
            ):
                self.running = True
                self.worker_count += 1
                threading.Thread(target=self.worker, daemon=True).start()

    @staticmethod
    def stop_path(queue_id):
        return BASE/'jobs'/'.stop-requests'/queue_id

    def stop(self, queue_id):
        with self.lock:
            row = next((item for item in self.queue if item.get('id') == queue_id), None)
            if not row or not row.get('can_stop') or row['status'] not in ('运行中', '正在终止'):
                raise ValueError('此任务已不在运行。')
            if row['status'] == '正在终止':
                return
            marker = self.stop_path(row['id'])
            marker.parent.mkdir(exist_ok=True)
            marker.touch()
            row['status'] = '正在终止'
        self.log(row['name'], '已请求终止。停止派发新请求，等待已发出的请求返回并保存。')

    def worker(self):
        env = {**os.environ, **{k:v for k,v in self.keys.items() if v}, 'PYTHONIOENCODING':'utf-8'}
        while True:
            with self.lock:
                if not self.pending:
                    self.worker_count -= 1
                    self.running = self.worker_count > 0
                    return
                row, args = self.pending.pop(0)
                row['status'] = '运行中'
            name = row['name']
            marker = self.stop_path(row['id']) if row['can_stop'] else None
            stop_args = ['--stop-file', str(marker)] if marker else []
            self.log(name, '开始 ' + {'start':'接收返修包并评估','resume':'继续评估','finish':'核对复核及打包'}[args[0]])
            code = None
            try:
                with subprocess.Popen(
                    [sys.executable, '-X', 'utf8', '-u', str(BASE/'workflow.py'), '--panel-log', *stop_args, *args],
                    cwd=BASE, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding='utf-8', errors='replace',
                    creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0,
                ) as process:
                    for line in process.stdout:
                        self.log(name, line.rstrip())
                    code = process.wait()
                status = '已处理' if code == 0 else '需要处理'
                self.log(name, f'本次操作结束，退出码 {code}。请查看任务状态。')
            except OSError as error:
                status = '启动失败'
                self.log(name, str(error))
            with self.lock:
                row['status'] = '已终止' if code == 0 and marker and marker.exists() else status
                if marker:
                    marker.unlink(missing_ok=True)

    def action(self, action, data):
        if action == 'choose':
            return {'path':choose(data['kind'])}
        if action == 'directory':
            folder = Path(data['path']).expanduser().resolve()
            if not folder.is_dir():
                raise ValueError('找不到待审核目录。')
            self.directory = folder
        elif action == 'stop':
            self.stop(data['id'])
        elif action == 'probe-neon':
            return self.probe_neon()
        elif action == 'workers':
            self.set_workers(data.get('workers'), data.get('video_workers'))
        elif action == 'config':
            with self.lock:
                self.configure(data)
        elif action == 'start':
            directory = self.directory
            available = {entry['name'] for entry in self.files(directory)}
            names = list(dict.fromkeys(data['names']))
            if not names or any(name not in available for name in names):
                raise ValueError('请选择当前目录中的 ZIP。')
            confirm = ['--qc-confirmed'] if data.get('confirmed') else []
            self.submit([(name, ['start', str(directory/name), *confirm]) for name in names], True, append=True)
        elif action in ('resume', 'finish', 'open'):
            folder, job = self.job(data['id'])
            if action == 'resume':
                self.submit([(job['input_filename'], ['resume', job['id']])], True, append=True)
            elif action == 'finish':
                args = ['finish', job['id']]
                if data.get('report'):
                    args += ['--qc-report', str(Path(data['report']).resolve())]
                if data.get('confirmed'):
                    args += ['--qc-confirmed']
                if data.get('decisions'):
                    if not data.get('reviewer','').strip():
                        raise ValueError('导入评分表需要填写实际审核员姓名。')
                    args += ['--decisions',str(Path(data['decisions']).resolve()),'--reviewer',data['reviewer'].strip()]
                self.submit([(job['input_filename'], args)], False, append=True)
            else:
                target = BASE/job['output'] if data.get('target')=='zip' and job.get('output') else folder
                if data.get('target')=='review' and job.get('snapshot'):
                    target = folder/job['snapshot']/'decisions.csv'
                    if not WINDOWS:
                        subprocess.Popen(['open' if sys.platform=='darwin' else 'xdg-open',str(target)])
                        return {'ok':True}
                    os.startfile(target)
                    return {'ok':True}
                reveal(target)
        elif action == 'ready':
            reveal(BASE/'ready')
        else:
            raise ValueError('未知操作。')
        return {'ok':True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    runtime = BASE/'runtime'/'ffmpeg' if WINDOWS else None
    if runtime and runtime.is_dir():
        os.environ['PATH'] = str(runtime) + os.pathsep + os.environ.get('PATH','')
    if sys.platform == 'darwin':
        os.environ['PATH'] += os.pathsep + '/opt/homebrew/bin:/usr/local/bin'
    os.environ['PYTHONIOENCODING'] = 'utf-8'
    panel = Panel()
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, body, kind='application/json; charset=utf-8', status=200):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type',kind)
            self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Content-Security-Policy',"default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header('Referrer-Policy','no-referrer')
            self.end_headers()
            self.wfile.write(body)

        def permitted(self, api=False):
            return self.headers.get('Host') == origin.removeprefix('http://') and (
                not api or secrets.compare_digest(self.headers.get('X-Panel-Token',''), token))

        def do_GET(self):
            path = urlsplit(self.path)
            if not self.permitted(path.path.startswith('/api/')):
                return self.send({'error':'访问受限'},status=403)
            try:
                if path.path == '/':
                    body = (ASSETS/'index.html').read_text(encoding='utf-8').replace('__PANEL_TOKEN__',token)
                    return self.send(body.encode(), 'text/html; charset=utf-8')
                if path.path in ('/panel.js','/panel.css'):
                    kind = 'text/javascript' if path.path.endswith('.js') else 'text/css'
                    return self.send((ASSETS/path.path[1:]).read_bytes(),kind+'; charset=utf-8')
                if path.path == '/api/state':
                    return self.send(panel.state())
                if path.path == '/api/log':
                    return self.send(panel.logs(int(path.query or '0')))
                self.send({'error':'页面不存在'},status=404)
            except (ValueError,OSError) as error:
                self.send({'error':str(error)},status=400)

        def do_POST(self):
            if not self.permitted(True) or self.headers.get('Origin') != origin:
                return self.send({'error':'访问受限'},status=403)
            try:
                size = int(self.headers.get('Content-Length',0))
                if not 0 < size <= 65536:
                    raise ValueError('请求大小无效。')
                data = json.loads(self.rfile.read(size))
                return self.send(panel.action(self.path.removeprefix('/api/'), data))
            except (ValueError,OSError,KeyError) as error:
                self.send({'error':str(error)},status=400)

    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as server:
        origin = f'http://127.0.0.1:{server.server_port}'
        print(origin,flush=True)
        if not args.no_browser:
            threading.Timer(.35,webbrowser.open,args=(origin,)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
