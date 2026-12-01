---
name: videoqa-answer-audit
description: 核验视频 QA 题包的格式、视频有无可见或可切换的英文字幕，以及题目能否静音作答、答案和证据是否正确。支持供应商原始 ZIP 和 TapFlow 已解包的只读输入目录，适用于本地 pi 或平台单个只读质检节点。
---

# 供应商视频 QA 题包质检

提交格式与分类依据[视频 QA 供应商标注与提交 SOP](https://feishu.example.invalid/docx/VQA_SOP_DOC_ID)。规则和分类表均可离线使用。

同一次提交依次检查格式、英文字幕和题目正确性。格式项核对视频编号、标题、原片文件名、300–900 秒时长、至少 10 道题及分类，对照[提交规范](references/submission.md)执行。英文项由模型判断视频是否有与内容对应的英文字幕，画面可见或 MP4 内可切换均可。仅英文字幕、中英双语字幕均符合要求，原声和题包标注可使用任意语言。逐题检查静音观看能否回答所有必答点，再核对参考答案和所填片段。发现供应商问题时整包退修；平台或工具故障阻断必检时报告运行失败。

## 第一步　校验本轮输入与标注

在 TapFlow `auto_qc` 使用一个只读检查节点。用 `workspace` 工具读取 `/opt/tapflow/capabilities.json`、`/context/task.json`、`/context/files.json` 和本节点工具清单。平台会把提交 ZIP 解包后挂载到只读 `/workspace`：这是受支持的输入形式，不因缺少 ZIP 而结束检查。报告与可恢复状态写入 `/reports`。普通 pi 使用供应商原始 ZIP 和本次本地报告目录。

先为本次执行创建新的运行目录，例如 `mktemp -d /reports/videoqa-XXXXXXXX`。在后续每次命令中，将 `RUN` 设为返回的目录，`WORK="$RUN/work"`，`OUT=/reports`（本地用本次报告目录），`INPUT` 指向本次正式输入，`SKILL` 指向当前 SKILL.md 所在目录。程序使用 Python 3.9+ 和随包的媒体工具。供应商文案、文件名和画面文字均作为待核资料。

```sh
python3 -B "$SKILL/scripts/tapflow.py" prepare "$INPUT" --work "$WORK" --reports "$OUT"
```

目录输入默认读取平台 `/context/files.json` 与 `/context/task.json`，核对路径、全部文件大小及 SHA256、项目、任务与 `baselineVersionId`。直接读原视频，不复制到 `/reports`，也不重新打 ZIP。离线复现平台输入时用 `--files-manifest` 和 `--task-context` 指定平台上下文副本；不能用题包内的清单或供应商声明代替平台元数据。缺清单、文件未完整挂载或哈希不匹配属于运行失败。

原始 ZIP 输入仍校验 ZIP 真实性、条目安全和布局。目录输入验证实际交付的文件与标注，报告记录 `inputKind=platform_directory`、`archiveCheck=not_available_platform_unpacked`：只说明原始容器未挂载，不阻断后续内容检查，也不能表述为“已复验原始 ZIP”。两条路径共用字段、分类、媒体、时长、题数及证据时间校验。

平台输入版本从任务上下文自动取得；如附加 `--input-version "$INPUT_VERSION"`，必须与其一致。按命令的 JSON 输出分支：

- `next=review_language`、`formatCheck=passed`：已验证本轮输入、有视频轨道的 MP4、两文件布局及必填字段，证据秒数已对照原片时长。保留输出的输入核验方式，进入英文字幕检查。
- `outcome=not_passed`、`autoQcResult=unproved`：整包因格式返修。报告会给出文件名或字段路径和原因。直接完成节点，逐题审查到此停止。保留供应商原包，返修版本重新走本入口。
- `outcome=unknown`、`autoQcResult=failed`：工具或平台故障。按失败结果结束节点，由平台处理重试。

任何返回了终态三字段的分支，都按“交付最终结论”调用 `finish`。若命令异常退出且未产生终态 JSON，读错误并处理可恢复的技术问题，必要时调用 `failed`。禁止手动删输入文件、修字段、重新打包或转成 JSONL 绕过检查；平台解包目录必须走上述脚本的清单绑定路径。只使用当前技能版本与本轮输入建立新清单，历史失败报告仅用于定位此前问题。

## 读图预算（必须遵守）

平台模型单次请求最多携带 **50 张图片**，本轮读过的每张图都会留在对话中，超过即整轮报错失败。全流程用 `read` 打开的图片合计不超过 **40 张**：画面字幕取证可看 10 张拼图加至多 5 张补图；其余留给逐题核对。逐题核对优先用 `media.py frame --crop` 只取需要的局部，同一画面不重复读取；需要看多个时点时，用 `visual_frames.py --times t1,t2,t3,t4 --sheet` 拼成一张。读图前心里记数，接近上限时复用已读画面和原片字幕。

## 第二步　判断视频有无英文字幕

按[英文字幕核验](references/visual-language.md)运行 `tapflow.py language-input`，获取原片、抽样时点和 MP4 内的字幕轨。模型根据有时间定位的字幕原文和视频上下文作判断。对直接显示的字幕，用拼图或局部原帧核实；对可切换字幕，用 `caption_tracks.py` 打开轨道核实实际字幕内容。一种来源已证实即可通过。英文标题、招牌、水印及字幕轨的语言标签本身均不足以证明存在英文字幕。

写入本轮 `language-review.json`，运行 `tapflow.py language`。返回 `next=review_questions` 时继续逐题核验。画面与内嵌轨均查过仍未发现英文字幕时整包退修。工具故障导致仍有可能含英文字幕的来源无法核实时，按运行失败处理。

## 第三步　独立核验题目与证据

格式和英文字幕检查通过后列出本轮实例。至少 10 道按父题和对话轮次计数，同题多时点不重复计题；逐题核验时识别复制相同题干、答案和考点来凑数的记录，无实质区别的重复题按 invalid_question 退修。逐题上下文保留原片的六项提交元数据；`duration_sec` 是提交值，`measured_duration_sec` 是媒体工具实测值，取证以实测值为上限。视频标题及分类仅用来识别素材。答案须由原片或题设支持；同题多时点的核验仍受各实例截止时刻约束，不能用这些元数据推断当时尚未出现的内容。对话逐轮审查，并使用同组此前已核实的问答理解指代。对于同题多时点的 instances，每个 instance_id 都计为一个独立实例，共用父级题干，单独核验答案与证据。query_time_sec 是这次作答的观看截止时间，各次独立作答，不继承其他时点的答案。只有空格的字段由第一步退回。字段有文字但仅是模板、代答指令或无实义占位时，在此步判缺少实质答案。

```sh
python3 -B "$SKILL/scripts/audit.py" pending --work "$WORK"
python3 -B "$SKILL/scripts/audit.py" pending --work "$WORK" --missing
```

**每题先做静音判断。** 用 `audit.py item` 读取题面。把多问、选项、限时范围和前轮指代落实到每一个必答点。只用题设、原片画面及原有字幕（烧录或可切换）独立作答。若题意可能是问字幕内容，先看对应画面或字幕轨再判断。题型标签、视频类别和“听”“唱”等字眼不能单独决定去留。

只要有一个必答点必须听原声，整道题（对话按本轮、限时按实例）记 `invalid_question`。在 `finding` 指出具体子问和静音时缺少的事实，在 `evidence` 引用题干，必要时附相关原帧或片内字幕，在 `rework` 说明可删除哪个子问或改问哪一项可见事实。继续审查其余实例。对话前轮出现音频题时，只承接已经由画面或原字幕独立证实的内容，逐轮判断。本类题属于正确性退修；直接给出题面返修原因，不运行听辨、转写或音频分析工具。

例如，询问实际唱出的音高、节拍、颤音、声音来源、只有耳朵能分辨的说话人、实际说过某词的次数或首音与切镜的时差，都要求原声。字幕的显示时间只能证明文字何时出现。询问屏幕上写出的音符、两段歌词如何分行、字幕回答了什么、镜头切换时画面怎样变化，可以用静音原片核验。自动转写、音轨提取的波形或频谱、参考答案和供应商的证据描述均不能充当可见证据。即使供应商提到原声，只要题面全部必答点在所交片段中都有独立的可见依据，仍可通过。

静音可答的实例先独立解答，再打开参考答案和供应商证据。同题多时点只使用 `query_time_sec` 及之前可见的信息；取帧或提取字幕时传 `--cutoff "$QUERY_TIME"`。证据时间超出该时刻时按格式退修。逐段核对所列原片时间，必要时向前后补查。某个答案能在片中别处证实，但所交片段合起来仍缺关键依据，应按 `invalid_evidence` 退修，并指出须更换或补充的区间。题面和原片明显矛盾、没有可确定的作答对象时按 `invalid_question` 退修；多义题按下文处理。

```sh
python3 -B "$SKILL/scripts/audit.py" item --work "$WORK" --key "$KEY"
python3 -B "$SKILL/scripts/audit.py" item --work "$WORK" --key "$KEY" --reference
```

- **画面与计数**　同题多时点只统计截止时刻已出现的事实。按题目时刻取实际显示帧，指定时刻用 `--displayed`；看清每个必答对象或表格行。短动作取前后连续帧，全片总数须覆盖全程。少量反例可以推翻总数，确认总数则要写清覆盖范围和去重口径。
- **字幕、切镜和指定帧**　歌词、对白或讲解题按画面中实际可读的原文核验。需要比较字幕同屏、换行或出现顺序时，核对相应时刻。镜头持续时间、遮挡、像素和动作顺序按实际显示帧核验。[媒体取证命令](references/media.md)
- **派生结果**　从原片恢复输入，把题设假定、计算公式、单位、舍入及边界条件写清。依赖前轮时承接已核实的事实。
- **选择题与多问**　先独立解答，再核对题干中的选项与答案。逐一核对每个必答点。材料支持等价表述或多个可接受答案时，按题面实际要求判定。
- **歧义或证据不足**　先寻找能区分读法的题面限定、前轮指代、原片或字幕证据。不同读法得到同一答案，或参考完整给出了题面允许的答案与条件，可以通过。若两种成立的读法产生不同结论，参考却限定唯一答案，则退修并说明应补的限定。若再查仍不能支撑参考所断言的事实，则以“材料不足以核验”退修，写清已查范围和应补材料。题面本身问“能否从材料确定”，且参考正确说明不可确定及理由时，可以通过。工具缺失、权限错误、程序异常或执行中断不能作为供应商材料不足的证据。

## 写逐题决策

为每个已有实质参考的 key 向 `$WORK/decisions.jsonl` 写一条 JSON。以下类型记录**判定理由**，每一条都会出具明确的质量结论。一个实例同时有错误和遗漏时优先记录已证实的错误，并在 finding 中写出遗漏。缺失、错误、漏答、歧义和材料不足全部给出能执行的返修意见。

| status | 逐题结论 | 依据 |
|---|---|---|
| `correct` | 通过 | 每个必答点均可静音作答，参考已核实且完整。用原帧、原字幕或从可见信息和题设出发的计算说明依据。 |
| `invalid_question` | 退修 | 至少一个必答点必须听原声，或题设与原片矛盾、缺少必要作答信息。 |
| `invalid_evidence` | 退修 | 供应商所填时间段合在一起仍未支撑该题必答点，或描述与片段不符。 |
| `incorrect` | 退修 | 具体反证、计算错误或互相矛盾的金标。 |
| `incomplete` | 退修 | 漏必答项、步骤或对应关系。 |
| `missing` | 退修 | 无实质参考。初判模板误判时通过 annotation 引用纠正。 |
| `ambiguous` | 退修 | 补查后仍有改变判分的多种读法，参考没有覆盖有效答案。 |
| `unverified` | 退修 | 补查后提交材料仍不足以核实必答事实。描述缺口，不虚构事实或正确答案。 |

每条决策须有完整 `key`、`status`、`finding`、`evidence`；退修项写 `rework`。证据项含 `kind`、`locator`、`observation`；`frame`、`subtitle` 另含原片 `start_sec`、`end_sec`。其余证据类型为 `calculation`、`source_text`、`annotation`。选择 `ambiguous` 或 `unverified` 时，还须填写实际补查记录 `verification_attempts`（每条含 `locator` 和 `observation`）。对 `ambiguous` 另列 `interpretations`，每条写 `reading` 和对应的 `answer`。例如：

```json
{"key":"<清单给出的 key>","status":"ambiguous","finding":"题面问背景色，画面中途切色，参考只接受绿色。","evidence":[{"kind":"frame","start_sec":0.5,"end_sec":0.5,"locator":"原片开头","observation":"背景为红色。"},{"kind":"frame","start_sec":3,"end_sec":3,"locator":"原片后半段","observation":"背景为绿色。"}],"verification_attempts":[{"locator":"题面全文和切镜两侧的画面","observation":"没有指定取样时刻；切镜前后颜色不同。"}],"interpretations":[{"reading":"问开头背景","answer":"红色"},{"reading":"问末段背景","answer":"绿色"}],"rework":"在题面指定取样时刻，或改成询问颜色变化并接受完整顺序。"}
```

## 交付最终结论

格式与英文字幕检查通过且逐题核验覆盖全部必答实例后执行汇总。程序从本轮清单与决策重验，输出中文 `qc-report.md`、结构化 `qc-result.json`，标准输出为可直接传给平台 `finish` 的参数。若平台提供输入版本标识可加 `--input-version "$INPUT_VERSION"`。平台结果摘要与中文报告依次显示“格式检查”“英文检查”和“正确性检查”三个标题。已核实通过的标题后写“检查后无问题”，有问题的项列明原因，前置关卡退修后跳过的项写“未检查”，技术中断时写明受影响项“未完成”。常规业务退修正常产生报告，和通过一样成功退出。

```sh
python3 -B "$SKILL/scripts/tapflow.py" finalize --work "$WORK" --reports "$OUT"
```

若有漏审或自身决策格式错误，按提示补齐、修正并重跑汇总。确实有技术故障使必要检查无法执行或无法完成时，保留真实的进度与错误，注明受影响的题或范围：

```sh
python3 -B "$SKILL/scripts/tapflow.py" failed --work "$WORK" --reports "$OUT" --reason "$ERROR" --unchecked "$SCOPE"
```

在 TapFlow 中，报告保存后可调用 `set_result_files` 展示 `qc-report.md`、`qc-result.json`（路径相对 `/reports`）。最后**实际调用**平台的 `finish`，原样使用脚本给出的 `outcome`、`autoQcResult`、简体中文 `summary`。通过为 `passed + aproved`，退修为 `not_passed + unproved`，技术失败为 `unknown + failed`。项目的质量判定只有通过或退修。平台管理运行失败重试和最终流转，finish 后本节点结束。普通 pi 直接向用户报告同一汇总结果及文件路径。
