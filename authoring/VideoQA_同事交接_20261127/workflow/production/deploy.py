from pathlib import Path
import shutil,sys
src=Path(__file__).parent;root=Path(sys.argv[1]);root.mkdir(parents=True,exist_ok=True)
for name in ['app','review']:
 shutil.copytree(src/name,root/('app' if name=='app' else 'workflow/review'),dirs_exist_ok=True,ignore=shutil.ignore_patterns('__pycache__'))
shutil.copytree(src/'app',root/'workflow/app',dirs_exist_ok=True,ignore=shutil.ignore_patterns('__pycache__'))
for name in ['ingest.py','protocol_v3.py','README.txt']:shutil.copyfile(src/name,root/'workflow'/name)
shutil.copyfile(src/'README.txt',root/'使用说明.txt')
(root/'打开视频台账.command').write_text('#!/bin/zsh\ncd "$(dirname "$0")"\n(sleep 2; open http://127.0.0.1:18830) &\npython3 app/server.py --root "$PWD" --port 18830\n',encoding='utf-8')
(root/'打开视频台账.command').chmod(0o755)
(root/'打开视频台账.bat').write_text('@echo off\r\ncd /d "%~dp0"\r\nstart "" http://127.0.0.1:18830\r\npy -3 app\\server.py --root "%CD%" --port 18830\r\npause\r\n',encoding='utf-8')
print(root)
