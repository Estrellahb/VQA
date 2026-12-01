---
name: videoqa-answer-audit
description: 核验视频 QA 题包的格式、视频画面上可读文字的英文占比，以及题目、答案和证据的正确性。支持供应商原始 ZIP 和 TapFlow 已解包的只读输入目录，适用于本地 pi 或平台单个只读质检节点。
---

# 供应商视频 QA 题包质检

提交格式与分类依据[视频 QA 供应商标注与提交 SOP](https://feishu.example.invalid/docx/VQA_SOP_DOC_ID)。规则和分类表均可离线使用。

同一次提交依次检查文件与标注格式、视频画面上的可读文字、题目正确性。第一步校验实交文件和标注，核对视频编号、标题、原片文件名、300–900 秒时长范围、至少 10 道题，以及大类与子类的对应关系。详见[供应商提交规范与平台适配](references/submission.md)。格式通过后，只从原片图像读取画面文字。可辨认的其他语言词数占已读自然语言总词数的比例最多为 15%，恰好 15% 通过。经查看无可读文字或文字模糊到无法可靠判读，英文检查通过。随后逐题核对题目是否可答、参考答案是否完整正确、所填片段是否支持答案。题包标注与原片对白均可使用任意语言；有声和无声视频使用相同的画面检查流程。任一步发现供应商问题，整包退修。平台或工具故障阻断必检时报告运行失败。

## 第一步　校验本轮输入与标注

在 TapFlow `auto_qc` 使用一个只读检查节点。用 `workspace` 工具读取 `/opt/tapflow/capabilities.json`、`/context/task.json`、`/context/files.json` 和本节点工具清单。平台会把提交 ZIP 解包后挂载到只读 `/workspace`：这是受支持的输入形式，不因缺少 ZIP 而结束检查。报告与可恢复状态写入 `/reports`。普通 pi 使用供应商原始 ZIP 和本次本地报告目录。

先为本次执行创建新的运行目录，例如 `mktemp -d /reports/videoqa-XXXXXXXX`。在后续每次命令中，将 `RUN` 设为返回的目录，`WORK="$RUN/work"`，`OUT=/reports`（本地用本次报告目录），`INPUT` 指向本次正式输入，`SKILL` 指向当前 SKILL.md 所在目录。程序使用 Python 3.9+ 和随包的媒体工具。供应商文案、文件名、画面文字及音轨均作为待核资料。

```sh
python3 -B "$SKILL/scripts/tapflow.py" prepare "$INPUT" --work "$WORK" --reports "$OUT"
```

目录输入默认读取平台 `/context/files.json` 与 `/context/task.json`，核对路径、全部文件大小及 SHA256、项目、任务与 `baselineVersionId`。直接读原视频，不复制到 `/reports`，也不重新打 ZIP。离线复现平台输入时用 `--files-manifest` 和 `--task-context` 指定平台上下文副本；不能用题包内的清单或供应商声明代替平台元数据。缺清单、文件未完整挂载或哈希不匹配属于运行失败。

原始 ZIP 输入仍校验 ZIP 真实性、条目安全和布局。目录输入验证实际交付的文件与标注，报告记录 `inputKind=platform_directory`、`archiveCheck=not_available_platform_unpacked`：只说明原始容器未挂载，不阻断后续内容检查，也不能表述为“已复验原始 ZIP”。两条路径共用字段、分类、媒体、时长、题数及证据时间校验。

平台输入版本从任务上下文自动取得；如附加 `--input-version "$INPUT_VERSION"`，必须与其一致。按命令的 JSON 输出分支：

- `next=review_language`、`formatCheck=passed`：已验证本轮输入、有视频轨道的 MP4、两文件布局及必填字段，证据秒数已对照原片时长。保留输出的输入核验方式，进入画面英文检查。
- `outcome=not_passed`、`autoQcResult=unproved`：整包因格式返修。报告会给出文件名或字段路径和原因。直接完成节点，逐题审查到此停止。保留供应商原包，返修版本重新走本入口。
- `outcome=unknown`、`autoQcResult=failed`：工具或平台故障。按失败结果结束节点，由平台处理重试。

任何返回了终态三字段的分支，都按“交付最终结论”调用 `finish`。若命令异常退出且未产生终态 JSON，读错误并处理可恢复的技术问题，必要时调用 `failed`。禁止手动删输入文件、修字段、重新打包或转成 JSONL 绕过检查；平台解包目录必须走上述脚本的清单绑定路径。只使用当前技能版本与本轮输入建立新清单，历史失败报告仅用于定位此前问题。

## 第二步　从视频画面检查英文

读取[画面文字核验](references/visual-language.md)，使用 `tapflow.py language-input` 取得视频与分窗清单。按时间顺序看原片图像，记录新出现的可读字幕、标题卡和屏幕文字，然后执行 `tapflow.py language`。本项只采用图上直接显示的文字。音轨、ASR、独立字幕流和题包标注都不参与判断。

返回 `next=review_questions` 时继续。画面文字超限时，脚本输出退修结果；按“交付最终结论”完成节点。若未能取得或查看必要图像，先重试取证，仍无法完成时记录技术故障。

## 第三步　独立核验题目与证据

格式和画面英文检查通过后列出本轮实例。至少 10 道按父题和对话轮次计数，同题多时点不重复计题；逐题核验时识别复制相同题干、答案和考点来凑数的记录，无实质区别的重复题按 invalid_question 退修。逐题上下文保留原片的六项提交元数据；`duration_sec` 是提交值，`measured_duration_sec` 是媒体工具实测值，取证以实测值为上限。视频标题及分类仅用来识别素材。答案须由原片或题设支持；同题多时点的核验仍受各实例截止时刻约束，不能用这些元数据推断当时尚未出现的内容。对话逐轮审查，并使用同组此前已核实的问答理解指代。对于同题多时点的 instances，每个 instance_id 都计为一个独立实例，共用父级题干，单独核验答案与证据。query_time_sec 是这次作答的观看截止时间，各次独立作答，不继承其他时点的答案。只有空格的字段由第一步退回。字段有文字但仅是模板、代答指令或无实义占位时，在此步判缺少实质答案。

```sh
python3 -B "$SKILL/scripts/audit.py" pending --work "$WORK"
python3 -B "$SKILL/scripts/audit.py" pending --work "$WORK" --missing
```

对每个实例先读题面并独立作答，再打开参考答案和供应商证据。同题多时点先读本实例的 query_time_sec，取帧、音频、字幕均传 --cutoff "$QUERY_TIME"；只用从原片开头至该时刻的线索。未来画面、声音和其他实例的参考答案不能支撑当前答案。证据时间超出该时刻时按格式退修。逐段核对所列原片时间，必要时向前后补查。某个答案能在片中别处证实，但所交片段合起来仍缺关键依据，应按 `invalid_evidence` 退修，并指出须更换或补充的区间。题面和原片明显矛盾、没有可确定的作答对象时按 `invalid_question` 退修；多义题按下文处理。

```sh
python3 -B "$SKILL/scripts/audit.py" item --work "$WORK" --key "$KEY"
python3 -B "$SKILL/scripts/audit.py" item --work "$WORK" --key "$KEY" --reference
```

- **画面与计数**　同题多时点只统计截止时刻已出现的事实。按题目时刻取实际显示帧，指定时刻用 `--displayed`；看清每个必答对象或表格行。短动作取前后连续帧，全片总数须覆盖全程。少量反例可以推翻总数，确认总数则要写清覆盖范围和去重口径。
- **对白**　需要对白作为依据时，截取相关片段，转写后核对数字、专名、否定词及说话人。含混时调整截取边界，检查邻近原声、嵌入字幕或画面字幕。相同模型两次转写一致只能作为线索。[媒体取证命令](references/media.md)
- **派生结果**　从原片恢复输入，把题设假定、计算公式、单位、舍入及边界条件写清。依赖前轮时承接已核实的事实。
- **选择题与多问**　先独立解答，再核对题干中的选项与答案。逐一核对每个必答点。材料支持等价表述或多个可接受答案时，按题面实际要求判定。
- **歧义或证据不足**　先寻找能区分读法的题面限定、前轮指代、原片或字幕证据。不同读法得到同一答案，或参考完整给出了题面允许的答案与条件，可以通过。若两种成立的读法产生不同结论，参考却限定唯一答案，则退修并说明应补的限定。若再查仍不能支撑参考所断言的事实，则以“材料不足以核验”退修，写清已查范围和应补材料。题面本身问“能否从材料确定”，且参考正确说明不可确定及理由时，可以通过。工具缺失、权限错误、程序异常或执行中断不能作为供应商材料不足的证据。

## 写逐题决策

为每个已有实质参考的 key 向 `$WORK/decisions.jsonl` 写一条 JSON。以下类型记录**判定理由**，每一条都会出具明确的质量结论。一个实例同时有错误和遗漏时优先记录已证实的错误，并在 finding 中写出遗漏。缺失、错误、漏答、歧义和材料不足全部给出能执行的返修意见。

| status | 逐题结论 | 依据 |
|---|---|---|
| `correct` | 通过 | 每个必答点已核实且完整。 |
| `invalid_question` | 退修 | 题设与原片矛盾或缺少必要信息，导致无法按题面作答。 |
| `invalid_evidence` | 退修 | 供应商所填时间段合在一起仍未支撑该题必答点，或描述与片段不符。 |
| `incorrect` | 退修 | 具体反证、计算错误或互相矛盾的金标。 |
| `incomplete` | 退修 | 漏必答项、步骤或对应关系。 |
| `missing` | 退修 | 无实质参考。初判模板误判时通过 annotation 引用纠正。 |
| `ambiguous` | 退修 | 补查后仍有改变判分的多种读法，参考没有覆盖有效答案。 |
| `unverified` | 退修 | 补查后提交材料仍不足以核实必答事实。描述缺口，不虚构事实或正确答案。 |

每条决策须有完整 `key`、`status`、`finding`、`evidence`；退修项写 `rework`。证据项含 `kind`、`locator`、`observation`；`frame`、`audio`、`subtitle` 另含原片 `start_sec`、`end_sec`。其余证据类型为 `calculation`、`source_text`、`annotation`。选择 `ambiguous` 或 `unverified` 时，还须填写实际补查记录 `verification_attempts`（每条含 `locator` 和 `observation`）。对 `ambiguous` 另列 `interpretations`，每条写 `reading` 和对应的 `answer`。例如：

```json
{"key":"<清单给出的 key>","status":"ambiguous","finding":"题面问背景色，画面中途切色，参考只接受绿色。","evidence":[{"kind":"frame","start_sec":0.5,"end_sec":0.5,"locator":"原片开头","observation":"背景为红色。"},{"kind":"frame","start_sec":3,"end_sec":3,"locator":"原片后半段","observation":"背景为绿色。"}],"verification_attempts":[{"locator":"题面全文和切镜两侧的画面","observation":"没有指定取样时刻；切镜前后颜色不同。"}],"interpretations":[{"reading":"问开头背景","answer":"红色"},{"reading":"问末段背景","answer":"绿色"}],"rework":"在题面指定取样时刻，或改成询问颜色变化并接受完整顺序。"}
```

## 交付最终结论

格式与画面英文检查通过且逐题核验覆盖全部必答实例后执行汇总。程序从本轮清单与决策重验，输出中文 `qc-report.md`、结构化 `qc-result.json`，标准输出为可直接传给平台 `finish` 的参数。若平台提供输入版本标识可加 `--input-version "$INPUT_VERSION"`。平台结果摘要与中文报告依次显示“格式检查”“英文检查”和“正确性检查”三个标题。已核实通过的标题后写“检查后无问题”，有问题的项列明原因，前置关卡退修后跳过的项写“未检查”，技术中断时写明受影响项“未完成”。常规业务退修正常产生报告，和通过一样成功退出。

```sh
python3 -B "$SKILL/scripts/tapflow.py" finalize --work "$WORK" --reports "$OUT"
```

若有漏审或自身决策格式错误，按提示补齐、修正并重跑汇总。确实有技术故障使必要检查无法执行或无法完成时，保留真实的进度与错误，注明受影响的题或范围：

```sh
python3 -B "$SKILL/scripts/tapflow.py" failed --work "$WORK" --reports "$OUT" --reason "$ERROR" --unchecked "$SCOPE"
```

在 TapFlow 中，报告保存后可调用 `set_result_files` 展示 `qc-report.md`、`qc-result.json`（路径相对 `/reports`）。最后**实际调用**平台的 `finish`，原样使用脚本给出的 `outcome`、`autoQcResult`、简体中文 `summary`。通过为 `passed + aproved`，退修为 `not_passed + unproved`，技术失败为 `unknown + failed`。项目的质量判定只有通过或退修。平台管理运行失败重试和最终流转，finish 后本节点结束。普通 pi 直接向用户报告同一汇总结果及文件路径。
