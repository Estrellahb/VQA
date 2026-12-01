# 题卡与轻量审核侧文件

正式v7结构：顶层 video_id/video_title/video_file="video.mp4"/duration_sec/video_category/video_subcategory/questions/dialogues。分类用实际taxonomy的英文值，不猜枚举。

普通题：question_id/question_subcategory/question_text/answer_text/evidence。证据为start_sec/end_sec及选填英文evidence_text。多时点父题共享ID/子类/题干，以instances存instance_id/query_time_sec/answer_text/evidence，无父答案；至少2实例，提问秒数严格递增，证据不晚于该前缀。dialogues是组数组，每组为轮数组；各轮用普通题字段加depends_on_question_ids，仅依赖同组前轮。

审核题卡在题干处加question_text_zh，在每个答案处加answer_text_zh。计题=len(questions)+各对话轮数=10，三种真实形式都要有。字段/ID/有限数字/时间范围/依赖由CLI检查；中文字段与内部审核不进入正式JSON。

## 新工作单 compact-v1

只维护 questions.bilingual.json 与 audit.production.json。job.json、英文卡、页面、ZIP和hash交给程序。审核侧顶层 video_id/reviewer_type/questions/language_review；gates只记录实际已完成状态，未知不标pass。

每题保留：
- question_id。
- answer_rubric.required_claims：必要答案事实。acceptable_variants/key_contradictions/rejected_alternatives只在确有判分必要时加。多时点rubric在instances[{instance_id,answer_rubric}]逐实例保存，父题不用重复答案。
- quality_check：pattern（decisions.md中的值，可other）、covered_ids（普通/对话为题ID，多时点为题ID/实例ID）、passed（实际通过的task/temporal/visual/unique/form/l3）、issues（正常为空）、basis（一句证据关系和两帧仍缺什么）。正常记录不写六段pass说明。
- issues只在异常展开：unit_id/code/detail/action/可选interval。非L3保留题必须有L3_FALLBACK及原因，不填写l3通过。其余未决问题不能build。

quality_check仅在内容复核后填写；字段齐不代表事实已核实。level/subcategory/form/答案不在侧文件重复，直接从题卡取。新工作单init自动标记quality_contract=compact-v1；旧v4工作单仍按l3_contract=v1读取，不强行迁移历史记录。

## 固定字段自动生成，关键内容完整保存

新任务先写完整题卡，再运行 `python workflow_cli.py prepare-audit --job jobs/name`。命令自动生成10题和所有作答实例的ID、覆盖列表与待审状态，不把参考答案自动抄成rubric，也不填pass。已有工作记录时拒绝覆盖，可用--output另存草稿。

生成阶段不再写逐阶段成功日志或重复蓝图。正常题由作者填写必要事实、pattern和一句basis；复核者补选择项；有异常才写位置/原因/动作。不对必要事实数量设压缩配额。

不可精简的字段：视频ID/英文标题/文件名/时长/大类子类；每题ID/官方题目子类/中英题干答案；每个多时点实例ID/提问时刻/中英答案；每个答案完整证据起止及已有说明；对话真实前轮依赖；所有实例的required_claims及确有判分作用的其它rubric。CLI会拒绝漏实例、重复实例或把必要事实写成非列表。与旧版做兼容试验时，rubric对象原样保留，避免改变判分hash。

## 润色与绑定

全部题干和答案实例润色后，在唯一language_review保存covered_ids、editor、semantic_reviewer、all_en_zh_checked、verdict、unresolved_issues；没有异常不写逐题等义报告。先保留原题卡，核对改写前后事实和非文本字段。相同角色编辑/复核须如实记录。

真实完成后运行 `python workflow_cli.py stamp-language --job jobs/name`，程序写当前题卡与rubric hash及language gate，供台账消费；这一步不代替语义检查。内容/题卡变化则重新核查受影响项、汇总覆盖并重新绑定，不继承旧模型成绩。

## 产物

build自动输出reviewer.zip与case/VIDEO_ID_VideoQA.zip（只有video.mp4/questions.json），并预置rollout/VIDEO_ID/questions.json的字节相同副本。审核修改回来后更新受影响rubric/复核记录，建新版本。平台原始报告与真实Gemini记录/评分最后填入case。官方原工具仅在平台要求时使用。

正式验证输入保持版本绑定，不能用内部审核说明替代平台原始报告。缺视频、关键观察或必要事实时报告具体缺口，不填占位答案或假pass。
