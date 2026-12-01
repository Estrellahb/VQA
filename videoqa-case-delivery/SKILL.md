---
name: videoqa-case-delivery
description: 把用户提供的 VideoQA case、审阅素材包或 Gemini 结果 ZIP 整理为逐视频交付包。按项目群规命名并检查整包评分、难度与调用覆盖，保留现有实测记录，使用随包 pi 1.6.8 对最终内包做平台测试。
---

# VideoQA 交付整理

从用户给的一个文件开始工作。每个视频交付一个独立 ZIP，多个 ZIP 平铺在一个普通文件夹内。验收记录另存到目录外，列出每包的题库 ID、英文归档名、内包 SHA-256、平台结论、归档对数和实际存在的记录限制。

## 确定输入

查看 ZIP 成员，以正式视频的 SHA-256、题库字段、模型和轮次匹配材料。结果包仅含 Gemini 日志时，从用户给过的素材目录按 records/plan.json 的视频哈希查找原片和对应题库。同编号可以属于不同版本。多视频包逐视频拆分；两次实测共享题库时按计划和响应标识去重，记录原轮次与归档轮次。先自行做对应，只有授权范围内确实找不到所需原片、题库等材料时，告诉用户具体缺项。

## 平台测试

随包 runtime/pi-1.6.8 是平台测试引擎。只对最终的两文件内包运行。若已有来源明确的该引擎同版 JSON 和 Markdown 报告，核对内包指纹后可直接进入装包。仅有来件中的 Markdown 或来件自报“通过”，则实际运行检测。

1. 以 skill 目录为当前目录运行 `python -B scripts/deliver.py prepare INPUT.zip RUN`。RUN 使用新目录。脚本提取已有内包，或调用随包 v1.1.1 HTML 导出同目录中的 video.mp4 与 questions.json。收到仅含实测的 Gemini ZIP 时，给 prepare 追加 `--sources 素材目录`，脚本会按 plan 的视频 SHA-256 搜索独立 MP4、ZIP 中的 video.mp4 或 case 的内包，再用实测版题卡正式导出。素材目录优先使用已知项目目录或来件所在目录。可用 `--inner FINAL.zip` 指明已核对的正式内包。初次从审阅包取出历史内包时，先用 `scripts/check_export.py VIDEO QUESTIONS INNER` 对照用户选定的原片及题库，确认导出版本。保留 RUN/final.zip 的原字节。
2. 读取[随包 pi 审核流程](runtime/pi-1.6.8/audit-workflow.md)。引擎入口是 `runtime/pi-1.6.8/scripts/tapflow.py`。根据 prepare 输出依次执行 language-input、language、finalize，各步均传 `--work RUN/work --reports RUN/reports`。实际查看原片，写入 language-review.json 和 decisions.jsonl；复用已有观察或决策须核对相同媒体、题目、时点和证据。格式或画面语言退修时按 pi 的终态结束该版检查。
3. 以 pi 发布的 qc-result.json 和 qc-report.md 为准。脚本验证两份报告绑定最终内包 SHA-256，并检查终态 `passed / aproved`、各阶段和实例覆盖。由此记录“平台测试通过”。平台结论与整包验收分别写入回执。进程退出码 0、Gemini 难度判定或单独的 Markdown 均不足以得到此结论。实际退修或技术失败时报告原结论及原因。若修改了题库或原片，重新导出并测试，按影响范围处理旧分。

## 归档

现成 case 或有标准 rollout 的结果包运行：

```sh
python -B scripts/deliver.py pack INPUT.zip OUTPUT --inner RUN/final.zip --reports RUN/reports --title 中文短名 --archive-key english_video_026
```

pack 成功时输出 JSON 回执，把它保存在交付目录外。多来源或非标准布局走[原件映射入口](references/input-mapping.md)。负责匹配、导出、必要的修正和检测，不要求用户自行写映射或准备 pi 观察材料。Gemini 评分表若把文本公式缓存误标为数字，pack 会修正缓存类型，逐行回对 scores_input.csv 的实例、判定和分值。其他布局先核对原响应与轮次，可用 `--scores` 指定修复副本。实测题卡与修订卡有差异时，审核改动和关联评分后用显式映射。

- 群规外包名为 `视频类型_视频名称_MMDD.zip`，分别取题库 video_category 和 video_title，清理文件系统不支持的字符。使用本次交付日期，可传 --date YYYYMMDD。旧供应方命名仅可按需用 --naming supplier 输出复核副本。内包及 rollout 使用同一个英文归档名。有正式英文 ID 时保留，纯数字 ID 使用稳定英文短名加原编号。名称只用于外包成员路径，题库 video_id、模型的实际问题和已审核内包字节均保留。
- 内层 `英文归档名_VideoQA.zip` 只含 video.mp4、questions.json。外层有 qc-report.md，以及 rollout/英文归档名/ 下的原题副本、scores.xlsx 和按实际模型、round-01 等轮次、原实例 ID 成对归档的 .request.json 与 .response.json。
- 保留已提供的 Gemini 请求、响应、视频省略标记和已有工作簿还原标记。回执区分这些记录的来源。未实测轮次、缺失单侧、待复核分数等按实际记录披露；不补造请求、响应或分值。当前交付规则允许载荷省略件和有来源标记的历史请求，不把它们计作完整 API 原件。
- 装包脚本回读所有成员并核对字节指纹。多视频完成后复查独立外包数、名称唯一性、平台状态及回执链接，再向用户提供文件夹。

## 整包 SOP 验收

收到已有 case 要求检查时，先运行 `python -B scripts/deliver.py audit CASE.zip --reports REPORTS`，保存输出 JSON 到交付目录外。对原包名验收。pack 会按群规生成新名称，再用同一审核器检查实际拟发布文件，验收结论与 pi 平台结论分列。退出 3 表示整包有整改项或待确认项，默认停止发布。为调查或人工签核而需要副本时显式用 pack --partial，并将副本放入独立复核目录。此时成功写出文件也要向用户报告 case_acceptance。

核对证据评价四枚举、空分与正式判定、每轮缺响应和未评分的实例、各模型五轮整轮全对比例及相邻失败轮、汇总字段和数值、实际调用的截止秒及前轮真实回答。证据评价的“未提供”是允许的正式评价；空值和“待评价”仍须整改。汇总正确率按正确项数/已评分项数复算；无有效分时不填。在同一实测计划内，五轮全对不超过三轮，或连续两轮均已核定且未全对，可判该模型达标。三模型分别判。缺实例、待复核及残轮保留其状态，不充当失败轮。

画面水印/音轨语言、题面语言、实际输入是否按截止秒裁剪及评分裁定来源须独立核实。在审片、复评分和核查原始媒体后，可由审核者提供 `--manual review.json`。格式为对象，members_sha256 取 audit 回执；checks 以回执中的人工项目原名为键，值含 status（通过、整改或待确认）和 evidence（具体片段、源文件或裁定记录定位）。仅在查实后签核，勿使用供应商自报或演示数据替代。更换成员会使签核失效。使用同一份证据重新 audit 或 pack。技术或来源限制要如实报告。

运行环境见[依赖说明](references/environment.md)。旧配置的评分拆分逻辑见[历史评分入口](references/case-format.md)。
