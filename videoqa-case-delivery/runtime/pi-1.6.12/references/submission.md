# 供应商视频 QA 题包格式 v6 与平台输入适配 v6.1

每次提交一个 ZIP，每包对应一条完整视频。包名自定，推荐直接将以下两个文件放在 ZIP 根目录。也接受两个文件放在同一个一级目录下。系统生成的 `.DS_Store` 和 `__MACOSX/` 不计入交付内容。

```text
video.mp4
questions.json
```

`video.mp4` 是有视频轨道、可读取时长的 MP4 原片。`questions.json` 是 UTF-8 JSON 对象。使用 `questions` 存普通题和同题多时点题，`dialogues` 存多轮对话。只交一种题型时可省略另一项。每包至少 10 道题，每组多轮对话至少两轮，按对话顺序排列。题数等于 questions 的父记录数加 dialogues 内全部轮次数；同题的多个 instances 只算一道题。

## 平台已解包输入

供应商仍提交上述 ZIP。TapFlow 的质检环境可只挂载平台解包后的文件；此时传 `/workspace` 给 `tapflow.py prepare`，脚本默认读取只读 `/context/files.json` 和 `/context/task.json`。先核对完整文件清单、真实路径、大小、SHA256、项目、任务与正式输入版本，然后原位检查同一份视频及标注。根目录或同一个一级目录中仍须恰有上述两个业务文件。

清单外文件、清单漏挂、哈希不符、版本不符或非普通文件属于平台输入完整性故障；经清单确认的交付文件布局或标注不合规属于供应商格式退修。不存在原始 ZIP 时不重打包，不伪造容器校验结果；报告保留 `archiveCheck=not_available_platform_unpacked` 和平台输入绑定。两种输入方式采用相同的媒体、题数、答案及证据要求。

最终汇总会复核这份绑定，不能拿上一轮记录替换。平台上下文文件必须在供应商输入目录之外。只有原始 ZIP 输入路径才执行压缩条目、加密、重复条目和 CRC 等容器级检查。

## 视频时长与题数

原片实测时长须在 **300–900 秒（5–15 分钟，含两端）**，优先选用 **300–600 秒（5–10 分钟）**。申报时长与实测值允许的 0.1 秒误差只用于元数据一致性检查，不能用来放宽这两个时长边界。不得通过循环、静帧或空白凑足时长。

每包至少 **10 道题**。普通题一条算一道；同题多时点无论有多少实例均算一道；多轮对话每轮算一道。例如 8 条普通题加 2 轮对话共 10 道，1 条题的 10 个时点仍为 1 道。`question_record_count` 表示题数，原有 `question_count` 继续表示需要分别核验的作答实例数。

不足 10 道或视频时长越界属于格式退回，后续英文检查与正确性检查标为“未检查”。不能复制相同题干、答案和考点凑数；无实质区别的重复题在内容检查时退修。

## 视频元数据

在 `questions.json` 顶层填写以下六项，同一原片的普通题、对话轮次和多时点实例共用一份视频元数据。

| 字段 | 填写方式 |
|---|---|
| `video_id` | 标注工具为原片自动生成的非空字符串编号。 |
| `video_title` | 使用非空的原片标题，或准确概括视频内容的标题。 |
| `video_file` | 固定填写 `video.mp4`，对应 ZIP 内的原片。 |
| `duration_sec` | 完整原片的时长，单位为秒，填写大于 0 的有限数值。与实际容器时长的绝对误差最多为 0.1 秒。 |
| `video_category` | 从项目的 8 个大类中选择一项，填写英文 `value`。 |
| `video_subcategory` | 从所选大类的子类中选择一项，填写英文 `value`。分类表共收录 67 个子类。 |

本包的提交格式与分类以新版[视频 QA 供应商标注与提交 SOP](https://feishu.example.invalid/docx/VQA_SOP_DOC_ID)为唯一规范来源。执行时使用本页及包内同版校验规则、[视频分类表及中文定义](video-taxonomy.json)和[题目分类表](question-taxonomy.json)，支持离线运行。参考证据和提问时刻的上限取原片实测时长。

平台按[英文字幕核验](visual-language.md)核实原片画面或 MP4 内可切换的英文字幕。标注正文可使用任意语言。JSON 字段名使用表中给定的键，视频类别和题型采用分类表中的枚举值。视频、题目与实例编号使用 `[A-Za-z0-9][A-Za-z0-9._:-]*`。

## 题目字段

| 字段 | 填写方式 |
|---|---|
| `question_id` | 非空字符串，全包唯一，用来定位退回的问题。 |
| `question_subcategory` | 从[32 个规范题型](question-taxonomy.json)中单选，存储完整英文 `value`。普通题和同题多时点父记录各填一次；每轮对话分别填写。L1/L2/L3 只用于界面分组，不输出 `question_category`。 |
| `question_text` | 非空字符串，写出这一题或这一轮的完整题干。全部必答点须能静音作答。 |
| `answer_text` | 非空字符串，写出实质参考答案。数字或是非题的答案也写成文本。 |
| `evidence` | 至少一个参考证据片段。每段用数值 `start_sec` 和 `end_sec` 指向包内原片，单位为秒，可带小数。起止时间从原片开头算，满足 0 ≤ 开始 ≤ 结束 ≤ 原片时长。静态细节可用同一秒值，跨片段作答可列多段。 |
| `evidence_text` | 片段内的选填字符串，说明该时间段中支持答案的画面或原片字幕。 |
| `depends_on_question_ids` | 仅对话轮次可选，列出本轮实际依赖的同组前轮 ID。首轮若填写则为 `[]`。 |

按表和示例填写。题包接收上述两个业务文件及定义的字段；参考证据使用原片时间段。

```json
{
  "video_id": "vid_91dbf2",
  "video_title": "A Visit to the Local Shop",
  "video_file": "video.mp4",
  "duration_sec": 480,
  "video_category": "Daily Life",
  "video_subcategory": "Daily Vlogs",
  "questions": [
    {
      "question_id": "q01",
      "question_subcategory": "Visual Recognition",
      "question_text": "What word appears on the door sign?",
      "answer_text": "OPEN.",
      "evidence": [
        {"start_sec": 12.2, "end_sec": 14.0, "evidence_text": "The door sign reads OPEN."}
      ]
    }
  ]
}
```

上例只展示字段片段，不是可以直接提交的完整题包。正式提交须补足至少 10 道题，时间和内容须对应本包视频。缺少视频、标注、答案或证据，类型错误、题号重复、时间越界等属于格式退回。字段齐全但题意不清、答案错误、片段指错等，进入逐题质检后按内容退回。

## 同题多时点

同一道题可在 `questions` 中以父记录保存一次 `question_id`、`question_text` 和 `question_subcategory`，在 `instances` 数组中保存一个或多个提问时点。父记录使用 `instances` 时，答案和证据全部填在各次实例内。

每次实例字段为 `instance_id`、`query_time_sec`、`answer_text`、`evidence`。实例编号须为同题内唯一的非空字符串。提问秒数按严格递增排列，须位于视频时长内。该时点只允许观看从原片开头到 `query_time_sec`，证据起止须不晚于此时刻。每次作答独立，可使用同一个题干得到不同答案。

```json
{
  "video_id": "demo_exit_strategy_internal",
  "video_title": "Exit Strategy",
  "video_file": "video.mp4",
  "duration_sec": 899.523625,
  "video_category": "Film & TV",
  "video_subcategory": "Short Films",
  "questions": [
    {
      "question_id": "q08",
      "question_subcategory": "Visual Recognition",
      "question_text": "Describe the setting around the young man in the red-and-gray shirt in the current shot.",
      "instances": [
        {
          "instance_id": "t01",
          "query_time_sec": 60,
          "answer_text": "He is inside a diner, beside a window with blinds.",
          "evidence": [
            {
              "start_sec": 48.7,
              "end_sec": 60
            }
          ]
        },
        {
          "instance_id": "t02",
          "query_time_sec": 600,
          "answer_text": "He is outdoors in a wooded area.",
          "evidence": [
            {
              "start_sec": 600,
              "end_sec": 600
            }
          ]
        }
      ]
    }
  ]
}
```

该字段片段来自内部 MME 题包所用《Exit Strategy》的两个画面；完整 Demo 另含其他题目以满足至少 10 道的要求。普通题和多轮对话内部字段保持原有写法；提交 v6 题包时，顶层必须补齐上述六项视频元数据，并为每道题、每轮对话补齐英文 `question_subcategory`。同题多时点和普通题可一起出现在 `questions` 中，多轮对话保持 `dialogues` 写法。
