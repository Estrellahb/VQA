# 可迁移完整执行

解压后的工作包根目录有 `AGENTS.md`、`START_HERE.md`、`workflow_cli.py`、`prompts/`、`review/`、`validation/`、`api/` 和本 skill。若当前在原项目源码根目录，可进入 `video_qa_pipeline/outputs/VideoQA_Workflow_Portable_v8/`；若该目录不存在，请定位用户提供的便携包，不能假定固定机器路径。先运行 `python workflow_cli.py doctor`，仅报告工具就绪状态，不发付费请求。脚本使用相对位置，不依赖原作者电脑路径。

用户提供视频时，先核实来源、可播放、300–900 秒、短边 ≥720、英语及水印情况。CLI 只能机器检查时长与像素；视觉和音轨合规由 agent/人工实际核查。用户要求选片时，先做选片潜力卡，选有状态变化、反复尝试、跨时点关系和可判定结果的素材。不要仅靠若干静帧生成十题。

先按[sourcing](sourcing.md)取得准入收据。初始化：`python workflow_cli.py init --admission admission.json --video /path/to/video.mp4 --out jobs/name --title 'English title' --category 'English category' --subcategory 'English subcategory'`。它复制视频，写出带媒体参数的题卡骨架与待审核规范。按 `prompts/README.md` 的角色顺序建立完整观察、十题蓝图、双语题卡、逐题事实与反捷径检查、强制润色和语义复核。完整题卡后先用prepare-audit自动生成审核骨架，再按compact-v1填一份quality_check，正常题选择通过项并写一句basis，异常才展开；语言审核完成后用stamp-language绑定hash。`questions.bilingual.json` 只放标准字段；`audit.production.json` 每题要有 `answer_rubric.required_claims`，多时点每实例也要有判分规范。评估脚本将读取这些规范。

完成后运行 `python workflow_cli.py check --job jobs/name`，再运行 `python workflow_cli.py build --job jobs/name --output dist/name-r001`。后者输出离线 `review.html`、`reviewer.zip` 与 `case/VIDEO_ID_VideoQA.zip`，内层 ZIP 仅有 `video.mp4` + `questions.json`；`case/rollout/VIDEO_ID/questions.json` 与其逐字节一致。审核员直接保存修改后，先据修订题卡重审并更新 audit.production.json 的判分、证据及 内容选择式复核记录，再使用审核员解压文件夹作为 `--job` 再建 `dist/name-r002`，同样生成对齐结构。旧模型成绩不能继承。

人工审核后，上传**修订版** `case/VIDEO_ID_VideoQA.zip` 取得项目平台原始 `qc-report.md` 并放进 `case/`，再按工作包 `validation/README.md` 运行三模型，将真实请求响应和评分直接填入现有 `case/rollout/`，由 `validation/run.py` 编排实测、`validation/deliver.py` 自动评分导出并finalize，不让主对话逐条写JSON和算分。`python workflow_cli.py qc-prepare --zip 该两文件ZIP --out qc/name-r002-format` 仅做本地确定性格式检查，不等于平台报告。PI 语言和逐题正确性审核另需登录及可用 GPT-6 Astra；若环境未配置，记为未运行。三模型难度评估采用 `evaluation.md` 与 `api/protocol_v3.py`、`api/eval_runner_v3.py`；旧四轮脚本不能作为正式验收。运行任何付费请求前核对用户授权、模型身份和额度。报告各环节实际状态。

如果用户只给一句“按此 skill 完整生成”，默认执行上述整条生产路线，不要求对方再指定字段或提示词；仅在缺少视频且未授权选片、素材权利不明、或外部登录必需时询问。
