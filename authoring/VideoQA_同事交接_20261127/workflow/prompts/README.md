# 默认生产流程

只加载当前阶段prompt，不拼接所有角色文件。generator → reviewer → polisher；规范源为便携skill中 generate/review/polish.md；generator.md另内嵌数据结构、选择表及分类枚举供无文件读取能力的单次API使用。不要再重复附加同一份材料。通用选择表见 skill/video-qa-hard-temporal/references/decisions.md，结构见data-contract.md。旧screener/observer/planner/form_reviewer/shortcut_reviewer/semantic_reviewer供专项使用，不要求逐个调用。

作者在同一上下文完成观察、候选规划和10题双语草稿；内容复核一次合并事实、L3、题型与反捷径，但保留盲答后再看gold的隔离；润色一次覆盖全部中英题干/实例答案并做前后语义核对。修订只重审受影响题及依赖，模型难度须在人工修订后的新冻结版实测。

正常题的审核用compact-v1选项，异常才写明细；只维护questions.bilingual.json与audit.production.json，英文卡/HTML/ZIP/汇总交脚本生成。不写重复core_answer、五段L3自证、全量事件流水账和逐项成功日志。已有运行的真实请求/响应和平台原始报告按validation要求保留。

生成终点：每视频完整10题、三类真实形式、可编辑审核包及case骨架。人工审核后更新受影响判分规范与内容复核，重建新版本；平台原始qc-report.md和真实Gemini rollout到齐再正式打包。
