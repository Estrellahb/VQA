# Gemini validation：脚本执行，模型只作答和判分

与数据生成分开：人工修订完成 → 冻结最终题包与判分规范 → 脚本实测 → 处理异常 → 脚本交付。主对话模型只选择已授权的配置、启动命令和读取简短汇总；不要逐题调用工具、抄写响应、手填 JSON、计算轮次或重写评分理由。无需把整份 records.json 读进聊天上下文。

## 输入与职责

输入为同版 `case/VIDEO_ID_VideoQA.zip`（根目录只有 video.mp4、questions.json），审核文件夹的 `questions.bilingual.json`、`audit.production.json`，以及平台提供的原始 `qc-report.md`。生成端已按此目录结构交接；内部两文件题包不强制经原版 HTML 点击导出。平台报告须对应修订后的最终版本，不能用模型编写的整理稿替代。

- **Python**：校验与冻结输入、真实视频前缀、并发和依赖排序、API 请求、原样保存返回、调用 judge、早停、断点状态、评分投影、Excel、HTML 状态页、完整 case ZIP。
- **求解模型**：只看视频、当前英文题干及必要的实际前轮问答，返回答案。不给参考答案、中文或作者证据。
- **Judge 模型**：读当前题目、参考答案、必要事实规范和候选回答，返回简短语义判定。每个成功答案一次 judge 调用；不让 judge 写文件、汇总轮次或决定打包。
- **人工**：确认平台报告版本、复核自动判错及争议。正常自动判对由脚本填分；技术失败不当答错，未确定证据支持程度不虚填“充分”。

## 通用执行入口

以下路径仅为示例。`prepare` 不联网；`run` 才消耗 API 额度。模型和额度应是本次明确授权的配置；不用主模型到历史文件里找密钥。环境变量 `GEMINI_API_KEY`，或 `run --env-file 本机私有配置`；密钥不可写进工作包。judge 必须是该端点实际支持的模型名。

```sh
python validation/run.py prepare --case-dir dist/name-r002/case --review-folder reviewed/name-r002 --run-dir validation_runs/name-r002 --base-url https://api.example.invalid --judge-model JUDGE_MODEL --workers 4
python validation/run.py run --run-dir validation_runs/name-r002
python validation/run.py status --run-dir validation_runs/name-r002
```

默认三模型最多各五轮，独立题真正并发4项；对话等同模型、同轮的必要前文完成后才运行。多时点实际截取片头到截止时刻，不能只靠文字要求模型忽略后文。默认保留源视频尺寸，接口抽帧率4 FPS写入冻结计划；快速动作仍需检查实际输入是否足以辨认。`--transcode` 才显式压到短边720；超媒体上限会在付费前停止。输入损失造成的错答不是有效难度证据。

`--models gemini-4-argon gemini-4-carbon` 可显式只测部分模型，状态保持不完整；不会冒充全三模型验收。`--max-requests` 限定**包括 judge 的累计 HTTP 次数**，跨恢复继续计数；不等于金额预算。10题可能包含12个作答实例，此时3模型×2轮＝72次求解，另有72次judge，共144次请求；实际金额取决于用量与供应商价格。

脚本输出 `run.json`、冻结 `source/` 与 `media/`、`results/VIDEO_ID/{plan,records,summary}.json`、累计 `budget.json`、根目录 `summary.json` 和 `status.html`。主对话默认只读取 `status` 返回的短摘要；需要复核时读取对应异常。HTML和summary均是可重算的机器视图。

两个连续完整未全对轮次可停止后续花费；自动结果和正式复核结果分开。每轮必须完成所有作答实例；API失败、不确定判分不得充当失败轮。所有正常成功调用不会在恢复时重复发送；未知中断、技术失败或残留锁会暂停，必须查明后再恢复，不自动重试造成重复计费。对题卡、规范、媒体或prompt的变化拒绝续跑旧计划。

请求名称和返回别名一致仍不证明中转后端身份。没有独立身份依据时可运行诊断，正式状态保持未确定。确有依据时在prepare传入 `--identity-evidence 文件.json`：键为三个模型别名，值为 `{"status":"verified","verified":true,"evidence":"实际核实依据"}`；不能为解锁状态而虚填。

## 异常复核和交付也由脚本衔接

不需要人工逐行搬全部得分。先导出异常CSV，审核员只填写 verdict、reason，必要时填 evidence；保留自动带出的题干、答案、绑定字段。verdict可填correct/incorrect/uncertain/invalid_reference。不要由主模型冒充人工审核员。

```sh
python validation/deliver.py review-export --run-dir validation_runs/name-r002 --output review-exceptions.csv
python validation/deliver.py review-import --run-dir validation_runs/name-r002 --csv review-exceptions.csv --reviewer 审核员姓名
python validation/deliver.py export --run-dir validation_runs/name-r002 --case-dir dist/name-r002/case --output delivery/name-r002-reviewed
python validation/deliver.py finalize --run-dir validation_runs/name-r002 --case-dir delivery/name-r002-reviewed --output delivery/name-r002-case.zip --platform-report-confirmed
```

自动判对填1；有有效人工确认的错答填0；待复核、待评分、技术未完成留空。人工改判保留机器原判，脚本按回答hash关联，重新计算结果。`review-export --all-answers` 可抽查或修正判对项。改判导致需继续测试时重新运行 `run`，脚本基于有效人工更正决定是否继续。每次export用新输出目录，自动产出成对调用文件、CSV和两表 `scores.xlsx`，不改旧版本。平台报告尚缺时可导出中间评分，但不能finalize。

finalize核验三模型正式状态、导出成绩和原始调用与当前冻结记录一致，并检查最终case结构。用户/审核员核实报告确实来自平台且对应此题包后才使用 `--platform-report-confirmed`；该参数不会自行证明报告来源。原始平台报告的获取不在本机脚本中伪造或替代。

最终外层ZIP只包含题包ZIP、qc-report.md、rollout/VIDEO_ID/（逐字节一致的questions.json、scores.xlsx、真实成对请求响应）。运行计划、judge内部日志、异常CSV和状态面板留在本机，不混入正式case。旧任务缺失的真实请求不能事后补造；SIMULATED示例只用于结构说明。

底层单步工具 `export_rollout.py`、`score_workbook.py`、`case_pack.py` 仍可用于检查和兼容旧记录；正常新任务走上述固定入口，不再临时生成批次驱动脚本。
