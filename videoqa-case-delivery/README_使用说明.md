# VideoQA 交付整理 skill 1.3.0 · 交接说明

这个压缩包是 **VideoQA 交付整理工作流**（`videoqa-case-delivery` 1.3.0），含随包的 **pi 1.6.8 平台测试引擎**。

## 不包含什么

按交接要求，包里**只有工具和流程**，没有任何实际业务数据：

- 没有视频（`video.mp4`）
- 没有题卡（`questions.json` / `questions.bilingual.json`）
- 没有评分表（`scores.xlsx` / `scores_input.csv`）
- 没有运行记录（`runs/`、`work/`、`decisions.jsonl`）
- 没有平台报告（`qc-report.md` / `qc-result.json`）
- 没有密钥、账号、内网地址
- 没有已生成的交付 ZIP

## 环境要求

| 用途 | 依赖 |
|---|---|
| 主流程 | Python **3.11+**（实测 3.12.10），openpyxl 3.1.5 |
| 从 HTML 导出内包 | Node.js（实测 24.21）+ playwright（实测 1.62.1）+ Edge/Chrome |
| 平台测试（pi） | 随包 `runtime/pi-1.6.8/vendor/bin` 自带 ffmpeg/ffprobe 与 whisper，Windows 可直接用 |

openpyxl 缺失时可离线装：

```powershell
python -m pip install --no-index --find-links runtime/wheels openpyxl==3.1.5 et-xmlfile==2.0.0
```

> 如果只能用 Python 3.10，需要补一个 `hashlib.file_digest` 兼容（3.11 才有）。可以放一个 `sitecustomize.py`，内容见文末附录。

## 目录结构

```
videoqa-case-delivery/
├─ SKILL.md                  ← 流程总说明，先读这个
├─ manifest.json             ← 包清单与版本
├─ references/
│   ├─ case-format.md        ← 历史评分拆分入口
│   ├─ environment.md        ← 环境与依赖
│   └─ input-mapping.md      ← 单视频输入映射（多来源/非标准布局用）
├─ scripts/
│   ├─ deliver.py            ← 主入口：prepare / pack / audit
│   ├─ format_case.py        ← 组装交付 ZIP
│   ├─ sop_audit.py          ← 整包 SOP 验收
│   ├─ scores.py             ← 评分表读取/生成
│   ├─ case.py               ← case 导出与校验
│   ├─ check_export.py       ← 内包版本检查
│   ├─ find_media.py         ← 按视频哈希找原片
│   ├─ materials.py          ← ZIP 成员读取
│   ├─ delivery_rules.py     ← 命名规则、pi 报告校验
│   └─ *.cjs                 ← HTML 导出与评分转换（Node）
├─ assets/
│   └─ videoqa-v1.1.1.html   ← 官方导出页
└─ runtime/pi-1.6.8/         ← 平台测试引擎
    ├─ audit-workflow.md     ← pi 审核流程（prepare→language→逐题→finalize）
    ├─ scripts/tapflow.py    ← 引擎入口
    ├─ scripts/audit.py      ← 逐题核验
    ├─ scripts/visual_frames.py / visual_language.py
    └─ vendor/               ← ffmpeg、ffprobe、whisper 模型
```

## 最小可用流程

在 `videoqa-case-delivery/` 目录下执行：

```powershell
# 1) 准备：校验格式，取出两文件内包
python -B scripts/deliver.py prepare <reviewer.zip> runs\<id>

# 2) 画面英文核验
python -B runtime/pi-1.6.8/scripts/tapflow.py language-input --work runs\<id>\work --reports runs\<id>\reports
#    按 10 秒窗口逐秒取帧、记录画面文字，写入 runs\<id>\work\language-review.json
python -B runtime/pi-1.6.8/scripts/tapflow.py language       --work runs\<id>\work --reports runs\<id>\reports

# 3) 逐题核验：每个实例写一条 decisions.jsonl
python -B runtime/pi-1.6.8/scripts/audit.py pending --work runs\<id>\work
python -B runtime/pi-1.6.8/scripts/audit.py item --work runs\<id>\work --key "<实例 key>"
python -B runtime/pi-1.6.8/scripts/tapflow.py finalize --work runs\<id>\work --reports runs\<id>\reports

# 4) 装包（需要 pi 报告 + 评分表）
python -B scripts/deliver.py pack <reviewer.zip> <输出目录> `
    --inner runs\<id>\final.zip --reports runs\<id>\reports `
    --title "<中文短名>" --archive-key <english_key>

# 5) 整包验收（独立于 pi）
python -B scripts/deliver.py audit <交付.zip> --reports runs\<id>\reports
```

## 必须遵守的几条

1. **pi 报告必须绑定最终内包**：`qc-result.json` 的 `inputVersion` 与 `qc-report.md` 里的「输入版本」都要等于内包 SHA-256；改过题卡/视频后必须重跑。
2. **不能伪造通过**：只有 `outcome=passed` 且 `autoQcResult=aproved`、语言与内容检查都 complete 才算平台通过；退出码 0 或单份 Markdown 都不算。
3. **实例编号必须唯一**：题卡里 `instance_id` 同片内不能重名（多时点建议 `q05__t1` 这种带父题前缀的写法），否则 `pack` 会报「同一视频存在重复实例编号」。
4. **证据评价只接受** `充分 / 部分支持 / 不支持 / 未提供`；空值和「待评价」会被验收判整改。
5. **难度按轮次判**：5 轮内全对 ≤3，或连续两轮「未全对」才算达标；只有 2 轮全对会一直「未能判定」。
6. 人工签核 4 项（水印/音轨/时长、英文要求、评分可追溯、截断方式）需要审核者提供 `--manual review.json`，不能自动填。

## 附录：Python 3.10 兼容

```python
# sitecustomize.py（放在 PYTHONPATH 里）
import hashlib, os

def _file_digest(fileobj, digest, /, *, _bufsize=2**18):
    digestobj = hashlib.new(digest)
    for chunk in iter(lambda: fileobj.read(_bufsize), b""):
        digestobj.update(chunk)
    fileobj.seek(0)
    return digestobj

if not hasattr(hashlib, "file_digest"):
    hashlib.file_digest = _file_digest
```

另外 3.10 的 `tempfile.SpooledTemporaryFile` 缺 `seekable()`，openpyxl 只读模式会报错，需要补一个子类；建议直接用 Python 3.11+。
