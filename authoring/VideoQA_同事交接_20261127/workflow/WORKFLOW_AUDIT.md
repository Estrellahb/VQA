# VideoQA 工作流成本审计与日志清单

范围：v4 生成、审核、Gemini validation、PI质检及交付。v5调整默认执行方式；旧题包、历史日志及原版官方skill不改写。统计是文件/流程体量，不是已测API费用；视频输入、实际调用和重试才决定最终账单。

发现：默认链至少10次角色经过，form_reviewer还重复运行；角色说明同时存在于skill和prompts。单题审核模板有80个叶字段（数组算一项、实例未展开）。乐高可编辑示例审核文件56,417字符，双语题卡18,268字符，约3倍。多份字段都在复述同一个“为什么题目难”。

v5默认三段：作者（观察+候选设计+出题）→内容复核（隔离盲答后，对照答案一次核查事实/题型/L3/捷径）→润色（编辑后核对语义和非文本字段）。职责合并不等于保证仅3次模型请求。常规题选检查项并写一句basis；只对异常写定位、原因及修法。完整基线一次复核，返修只复核变更题/实例及依赖闭包。正式模型成绩仍对应修订后的精确新版本。

通用Runner原先只计算早停而没有在轮次循环中使用。v5的threshold_only模式在完成整轮后按模型判断是否停止新增轮次；自动阈值确定可先停止花费，自动错答仍待复核，verified状态不升级。技术失败/不确定不当失败，full_five_rounds仍跑完整五轮。

v8验证由固定脚本编排：`validation/run.py`处理冻结/实测/并发/早停/状态；`validation/deliver.py`处理异常复核导入/有效得分投影/Excel/打包。正常项不进入主模型上下文。run.json和budget.json为机器状态；status.html与summary为派生视图；异常CSV只供实际人工判断。请求+响应、judge与必要复核仍完整留存；交付格式要求的文件由代码生成，不让模型重复写一份。

## 现有日志、侧文件与产物

“派生”表示可以由代码重建，不表示现在删除；“仅异常”表示停止要求模型为成功项重复作文。供应商必需重复仍保留。

| 文件或记录 | 内容 | 依赖/用途 | v5处理 |
|---|---|---|---|
| 素材潜力卡 | 来源、资格、观察范围、实体/事件、候选结构、缺口、决策 | skill，未被程序强消费 | 按需；一个短观察表即可，不逐维度长文 |
| job.json | 来源、源视频路径、ffprobe、状态、质量契约 | CLI init/check/build | 保留，程序生成 |
| 十题蓝图 | 目标、答案空间、关系、core_answer、形式、事件 | 旧planner→form_reviewer→author | 合入作者选择步骤，不单独复制答案 |
| questions.bilingual.json | 双语题干答案、类别、证据、时点、依赖 | 审核与验证核心 | 保留唯一编辑源 |
| questions.json | 英文白名单投影 | 平台、内层ZIP、验证 | 程序生成，不让模型再写一份 |
| audit.production.json | 逐题判分规范、质量复核、语言及状态 | CLI、审核页、judge、台账 | 新任务compact-v1，旧格式继续兼容 |
| language_review.json | audit内语言记录副本 | ingest写出；无独立强消费 | 暂保留旧归档格式，新便携流程不单独写 |
| review_manifest.json | 文件路径、视频来源、契约版本 | 页面构建/返修重建 | 保留，程序生成 |
| review.html | 题卡和audit的可视编辑页 | 人工审核 | 派生；不当另一份真相 |
| localStorage草稿/marks/notes | 当前编辑、处置、意见、保存hash | 页面恢复 | 保留浏览器恢复，不灌入模型上下文 |
| videoqa-review-edits.json | 草稿/有效卡、丢弃重写、意见、来源hash | 编辑页→import_edits | 保留；未来可改补丁，当前不破坏兼容 |
| reviewer_edits.json | 上述包的单视频记录副本 | import_edits输出 | 待后续合并；不是新审核步骤 |
| import_report.json | 变更ID、丢弃、校验、就绪状态 | import_edits | 简版机器结果 |
| questions.*.draft.json | 导入后的新稿 | 返修 | 双语新稿保留，英文派生 |
| *.before-review-*备份 | 保存前题卡/HTML | 本地回滚 | 保留恢复；不附带进正式case/模型上下文 |
| manifest.json | 文件hash/大小、来源、版本、题数 | 生产归档/台账 | 保留，机器生成 |
| registry.sqlite / edit_events | 台账条目、管理标记、前后修改 | 可选管理界面 | 保留，不强制每视频启用台账 |
| 入库输入清单 | 路径、来源、已有QC位置 | ingest | 路径配置，机器生成 |
| plan.json | 输入hash、题/实例/调用ID、模型、轮次协议、prompt/媒体前缀 | protocol→Runner→导出/汇总 | 保留冻结绑定 |
| records.json | 调用状态/时间/模型/实例、答案、身份、实际request/raw response、usage、judge及人工复核 | Runner→汇总/回传/台账 | 保留原始事实，不能重构冒充真实记录 |
| summary.json | 实例/父题/轮/模型结论、issues及答案副本 | 面板/台账 | 可重算缓存，默认模型只看异常和汇总 |
| recomputed_summary.json | 台账重算结果 | ingest | 派生缓存，暂保留兼容；不重复读 |
| Runner events/stdout | 时间/级别/任务事件/用量 | 运行面板 | 用户进度只报轮次/异常；无需模型逐条阅读 |
| *.request.json/*.response.json | 同次成功调用的真实请求与完整返回 | exporter→供应商 | 必需；Base64可省、密钥脱敏，其他原始字段保留 |
| scores_input.csv | 模型/轮/实例、判定、1/0、证据评价、理由、自动建议 | 人工评分→工作簿 | 保留评分源；正确项短理由，异常详细 |
| scores.xlsx | 逐题结果+汇总 | 正式case | 必需，程序生成 |
| rollout/VIDEO_ID/questions.json | 与内层题卡逐字节一致的副本 | 正式case | 必需重复，不能删 |
| 平台qc-report.md | 对最终题包的原始正确性质检报告 | 正式case | 必需；内部报告不可替代 |
| 生成API metadata/run/upload/raw/generated.json | 源参数、运行状态、上传句柄、原始响应、解析内容 | gemini.py | 原始结果保留；状态/句柄是机器记录，不让agent抄写 |
| release-manifest.json | 工作包版本和工具文件hash | 迁移发布 | 保留；与逐题API成本无关 |

## audit旧80字段的合并去向

| 旧字段组 | 包含内容 | 新处理 |
|---|---|---|
| 身份/版本 | video_id/question_id/card/video hash/schema/form/primary_capability | ID保留，hash程序算，形式/分类从题卡派生 |
| L3八项 | level/subcategory/reasoning_operation/decisive_evidence/lower_level_shortcut/ambiguity_check/exception_reason/verdict | quality_check选择项+一句basis；非L3例外记issues |
| 难度/事件/证据 | difficulty_source/event_chain/essential_evidence/minimum_visual_coverage/why_two_frames... | 复用题卡evidence；basis只写必要关系 |
| shortcut_audit | best_frames/full_answer_recoverable/missing_information/order_test/results | temporal/visual实际检查后选pass；失败才记具体帧/区间 |
| answer_rubric | required_claims/acceptable_variants/key_contradictions/rejected_alternatives | required_claims必需，其余确有判分需要时加 |
| 多时点6项 | instance_reviews/future_leakage/and_effect/shared_target/answer_updates/description_growth | 每实例covered_ids+form检查；异常才展开 |
| 对话8项 | dependency_ids/substantive/cascade/group/turn/consumed_results/new_inference/masked_context | 依赖/组轮从卡派生；form检查，异常才说明 |
| 独立复核 | independent_reviews/unresolved_disagreements | 真实reviewer_type/覆盖；分歧进issues |
| 八个gates | material/structure/problem_solving/form_semantics/correctness/temporal_necessity/language/difficulty | 保留必要总状态，不逐题再写8段pass说明 |
| problem_solving五项 | solve_target/answer_space/decisive_relation/descriptive_task/review_reason | pattern/task检查+basis，必要时才展开 |
| core_answer / audit_explanation | 重复中英答案与长说明 | 答案引用题卡，说明合为basis |
| form_review五项 | structural/semantic form、label、verdict、reason | 结构派生+form检查；不重复标签 |
| instances | 各实例答案/规则 | 保留instance_id及实例rubric，不重复答案 |
| language_review十项 | 前后hash、覆盖、角色、逐项比较、完成、问题、verdict、card/rubric hash | 一份覆盖+角色+结果+异常；hash程序绑定，保留编辑前卡 |
| model_results/final_decision | 生产audit中的模型成绩副本及决定 | 模型记录从冻结validation读取，不拷回生成audit |

## 官方PI记录

这些属于官方harness协议，未擅自修改。生产内审与正式平台质检职责不同，后者仍须最终版本执行。

| 文件 | 内容/依赖 | 处理 |
|---|---|---|
| work/inventory.json | 来源/媒体/队列hash、覆盖、提交格式 | 官方内部必需 |
| work/queue.jsonl | 展开回答实例、题干、参考、前文、证据、定位 | 官方内部必需 |
| work/decisions.jsonl | key/status/finding/evidence及观察定位 | 官方审核证据，保留 |
| work/language-review.json | 文本字段/音轨语言判定、计数及绑定 | 官方审核证据，保留 |
| reports/qc-result.json | 机读完整结论、语言/内容、未完成 | 保留 |
| reports/qc-report.md | 本地人读报告 | 保留，但不是平台原始报告 |
| prepare.stdout.json/stderr.txt | 格式准备输出/错误 | 机器排错；只读取失败部分 |
| pi.stdout.txt/stderr.txt | PI运行输出/错误 | 机器排错；只读状态及异常 |
| 媒体/ASR/字幕缓存 | 可重算观察材料 | 工作缓存，正式case不必带 |

## 暂不删除的项目

真实API/判分/人工复核、平台报告和已冻结版本保留。旧页面保存备份、编辑包双卡、台账summary副本虽可进一步减磁盘，当前存在兼容/回滚用途；本轮不删除历史文件。若后续清理，先按版本保留唯一事实源，再验证可重建文件。

## 验证与限制

新提示词没有真实新片成本A/B测试，因此不声称API费下降某个百分比。可直接确认的是：默认角色经过减少、正常题重复长文不再必填、hash/结构由代码处理、通用阈值运行执行早停。视频必须看充分，独立盲答仍要隔离，语义审核和官方/模型关卡不能靠选框伪造。
