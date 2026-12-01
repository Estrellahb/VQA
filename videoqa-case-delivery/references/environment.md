# 提交整理运行环境

将解压出的 videoqa-case-delivery 文件夹放入 Codex 的 skills 目录。也可以在该文件夹下直接运行脚本。以下依赖按需加载，无需平台账号或模型 API 密钥。

| 任务 | 环境 |
|---|---|
| 正式导出 | 内置 2026-11-24 的 v1.1.1 HTML。主机提供 Node.js（实测 24.21）、playwright（实测 1.62.1）及可解码原始 MP4 的 Edge/Chrome。Windows 默认 msedge，其他平台默认 chrome，也可设置 VIDEOQA_BROWSER |
| 版本与完整性检查 | Python 3.11+，实测 3.12.10。check_export.py 仅用标准库 |
| 评分读取、Excel 写入和回读 | Python 的 openpyxl 3.1.5；Node 的 @oai/artifact-tool 2.8.194。case.py 写表时优先使用 VIDEOQA_NODE，否则从 PATH 找 node |
| 双语明细格式 | 按原表列名读取，模型名和轮次按配置传入。新表结构需显式映射，见 case-format.md |

在 Codex 桌面端，可用 load_workspace_dependencies 找到当前会话可用的 Node、Python、node_modules 路径。使用包含 openpyxl 的 Python。Node 脚本支持用 NODE_PATH 指向已有依赖。PowerShell 可按实际路径设置：

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:NODE_PATH = '本机的 node_modules 目录'
$env:VIDEOQA_NODE = '本机的 node.exe 完整路径'
$env:VIDEOQA_BROWSER = 'msedge'
& $env:VIDEOQA_NODE -p "require.resolve('playwright')"
& $env:VIDEOQA_NODE -p "require.resolve('@oai/artifact-tool')"
python -c "import openpyxl; print(openpyxl.__version__)"
```

包内附原导出工具与执行脚本。Node、Python、浏览器和 npm 依赖由主机提供。已有内包与成品评分表时，format_case.py 只需 Python 和 openpyxl。新版入口优先使用环境中的 openpyxl；环境缺包时可直接从随包 wheels 加载。也可从包根目录离线安装 Excel 依赖： `python -m pip install --no-index --find-links runtime/wheels openpyxl==3.1.5 et-xmlfile==2.0.0`。导出使用本地视频和离线浏览器上下文；两个脚本均不会调用模型重测。Windows 已用乐高越障与烹饪接力两部原片验证。

## 随包 pi 引擎

runtime/pi-1.6.8 含上游 1.6.8 审核流程、脚本、媒体工具和许可。Windows 使用本机可运行的 ffmpeg.exe 和 ffprobe.exe，优先放入 PATH。Unix 解包程序未保留执行位时，给当前平台所用的 vendor/bin 下 ffmpeg、ffprobe 加执行权限。Windows 发布报告时使用 msvcrt 文件锁；审核规则沿用上游版本。平台回执与装包记录分别保存。
