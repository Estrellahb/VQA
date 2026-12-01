视频 QA 生产与质检工作流 v1

这是本机可复用的文件目录与程序，不靠聊天记录维持执行状态。
生成规则与角色提示词在项目 prompts/ 和 video-qa-hard-temporal skill；生产归档入口为 production/ingest.py；质检由现有 api/protocol_v3.py、api/eval_runner_v3.py 与 OFFICIAL_QC.md 独立管理。

A. 生产（终点：入库）
选片 → 核对素材 → 事件/时间证据表 → 10道双语题（三种形式）→ 内容自检及语言润色 → 冻结英文、双语题卡与证据 → 单视频审核页 → ZIP完整性验证 → 台账登记。
只在ZIP及视频实际存在、校验成功后计为“落袋”。入库不等待Gemini；不等于正式验收通过。现存素材待确认事项保留在审核记录。

B. 质检（输入：已入库的精确版本）
格式与素材检查 → 官方语言/逐题正确性检查 → Gemini独立难度测试 → 异常判分复核 → 人工交付决定。
四个历史视频只带入已有的测试证据，不补称已通过此前未运行的官方质检。
质检程序不得修改生产ZIP。结果/计划/回答/判分日志在 qc/ 下按视频、版本、运行及内容快照分别存放。
冻结计划中的题卡、视频、答案规范hash必须一致才能关联。新题卡必须新版本，不自动继承旧版结果。
不完整轮次、接口错误不能算模型答错。每个模型最多5轮，每轮10个计数题全对才算成功轮；两个完整失败轮可提前停止。三模型各自判断。多时点可能多次作答，日志实例数不等于题目数。

命名与目录
packages/VQA000001_r001.zip         每视频每版本一个独立包
videos/VQA000001/r001/             同内容展开版，可直接审核
qc/VQA000001/r001/运行ID/快照/     独立测试日志（不写入生产ZIP）
registry.sqlite                    台账与编辑历史，备份时需要一起复制
app/                               本机可编辑台账页面与服务
workflow/                          可复用入库程序、审核页生成器、此规则

ZIP内容
video.mp4；questions.json（英文）；questions.bilingual.json；review.html；manifest.json（文件hash与来源）；audit.production.json；language_review.json；可选poster/subtitles及说明。
这是生产归档包；正式供应商提交包仍只允许根目录video.mp4和questions.json，须另走官方准备/检查流程。

版本规则
原始video_id保留在题卡；台账另分配VQA六位稳定编号。题卡/视频/审核规范/英文题卡变化生成r002等新版本；完全相同的重入库不重复计数。旧版不覆盖、不删除。不要手动编辑已冻结目录；改题后重新入库。
如文件写入成功但登记中断，入口会拒绝覆盖未登记同名文件，须核对后恢复，不盲目覆盖。

编辑与备份
面板可以修改负责人、管理状态、备注、三模型人工标记。这些写入SQLite并保留修改历史；自动分数与日志不会被人工标记覆盖。
刷新会检查ZIP和日志文件是否还在；“存在”不是重新全文hash检查。入库时已有完整hash与ZIP CRC验证。
单视频review.html支持直接修改中英题干/答案、子类、时点、对话依赖和证据；可丢弃题目或在原题位重写。修改稿自动暂存在浏览器。审核员在 Chrome/Edge 中点击“保存到题卡文件”并选择已解压的审核副本文件夹，可核对版本、备份后直接覆盖该副本的 questions.bilingual.json、questions.json 和 review.html；有效题不足10或结构错误时不能保存。也可“导出修改稿”保存videoqa-review-edits.json并回传。总台账里的管理编辑另存于本机数据库。
冻结的生产ZIP与展开目录不被审核页覆盖。作者可用 workflow/review/import_edits.py 将审核员导出的JSON导入新的草稿目录，核对来源hash并得到双语草稿；结构完整时另得英文草稿。也可接收整份已保存审核副本，以新版本重新入库。无论哪种交接，旧内容/语言/难度/官方质检结果都不继承，须重新审核。
备份整份video_qa_library，数据库和qc目录也必须保留。JSON/CSV导出是便于查看的快照，不替代完整备份。

启动
macOS双击根目录“打开视频台账.command”；Windows安装Python 3.10或以上后双击“打开视频台账.bat”。
浏览器打开 http://127.0.0.1:18830 。这是本机服务，关闭终端后需重新启动；不能通过单击HTML文件把修改写回数据库。
单视频ZIP在Windows完整解压后可直接打开review.html播放，不依赖此服务。

审核修改稿导入示例：
python3 workflow/review/import_edits.py videoqa-review-edits.json --source videos/VQA000001/r001 --output work/reviewer_draft_001
这是草稿导入，不会覆盖原版，也不会直接生成正式供应商包。
旧版题包需要新版审核页时，可生成独立审核副本：
python3 workflow/review/package_editable.py --source videos/VQA000001/r001 --output handoff/VQA000001_r001_editable_review.zip
副本包含视频，原生产ZIP及版本目录保持原样。

批量入库（供维护工作流使用）
python3 workflow/ingest.py --root 库目录 --manifest 输入清单.json
生产输入清单videos数组每项要求：source_video_id,title,source_url,card_path,audit_path,video_path,english_card_path；可选label,production_date,paths.poster。
可用 --attach-existing-qc 关联已核实的旧日志（清单另含qc_runs），不启动模型。已有版本仅刷新质检：python3 workflow/ingest.py --root 库目录 --manifest 输入清单.json --qc-only。状态从原始records与plan重算，清单中的预填成绩不会被当成结果。
不得在本库或交付包放API密钥；不得因入库或人工编辑自动启动付费测试。
