# VideoQA 可迁移工作包

解压后的 `VideoQA_Workflow_Portable_v8` 目录同时是 Codex/ChatGPT Work 的工作区。让模型以此目录为工作目录，或在消息中给出本目录绝对路径。目录内的 `AGENTS.md` 与 skill 会指导完整流程；`workflow_cli.py` 负责可重复的初始化、结构检查与交付打包。若从原项目源码读到本文件，应先使用 `outputs/VideoQA_Workflow_Portable_v8/` 的已构建工作包。

## 一句话启动

已有视频：

> 使用这个目录的 `video-qa-hard-temporal` 数据生成流程，对 `videos/片名.mp4` 完整生成 10 道双语高难 VideoQA，交付可编辑人工审核包和与最终 case 同结构的两文件题包；等人工修订回来后再启动 Gemini validation。

让模型选片：

> 使用这个目录的 `video-qa-hard-temporal` 数据生成流程，先选一条合规、过程丰富的视频，再完整生成 10 道双语高难题并交付人工审核包；等人工修订回来后再启动 Gemini validation。

若新窗口没有自动读取工作区，把本目录的绝对路径补在句末。直接点名 `$video-qa-hard-temporal` 也可触发已安装的 skill。视频、素材来源及 API 权限由执行窗口提供；此包不带视频或凭据。

## 同事部署

1. 解压到任意路径，不要在压缩包预览中运行。安装 Python 3.10+、FFmpeg/ffprobe；Chrome 或 Edge 用于离线审核。Windows 可用 `py -3` 代替 `python`；官方 PI 质检建议在 macOS/Linux/WSL 运行。
2. 在本目录运行 `python workflow_cli.py doctor`。再运行 `python install_skill.py` 安装到当前用户的 Codex skill 目录；新开 Codex/ChatGPT Work 窗口，以本目录为工作区。安装脚本遇到同名不同内容的 skill 会拒绝覆盖。
3. 搜片前按 `sourcing/README.md` 同步共享候选库并运行plan/check；新项目须显式声明空库。对选定视频完成素材准入、10条短考点和近邻区别记录，reserve取得收据。再用 `python workflow_cli.py init --admission 收据.json --video 视频路径 --out jobs/名称 --title "English title" --category "English category" --subcategory "English subcategory"` 初始化。作者复用前置观察，完成题卡后运行prepare-audit、三段复核、check和build。类别配额和去重由共享catalog管理，主题用prompt控制。
4. `build` 直接产出独立 `reviewer.zip` 和与最终格式对齐的 `case/VIDEO_ID_VideoQA.zip`；`case/rollout/VIDEO_ID/questions.json` 与内层题包逐字节一致。审核员解压 `reviewer.zip`，在 Chrome/Edge 打开 `review.html`，直接修改并保存到解压文件夹。
5. 人工审核完成后，先据修订题卡更新审核侧判分规范、证据及 内容选择式复核记录，再以**审核员保存的解压文件夹**为 `--job` 再次 `build --output 新版本目录`，得到同结构的最终题包与 case 骨架。上传该两文件 ZIP 到平台，取得同版原始 `qc-report.md`，放进 `case/`；Gemini validation 直接在现有 `case/rollout/` 填充真实调用和评分。使用 `validation/run.py` 负责准备/实测/状态，`validation/deliver.py` 负责复核导入/评分表/交付；命令见 `validation/README.md`，不要让主模型逐条整理调用文件。若平台要求通过原版 HTML 导出，可使用附带的 `annotation_tool/`，但不要把该来源当作结构校验之外的必然条件。

需要持续管理多视频版本、历史和质检记录时，可运行 `python production/deploy.py 库目录` 建立独立台账库，再按 `production/README.txt` 用 `production/ingest.py` 入库。入库要求语言审核记录与当前题卡/判分规范哈希绑定；便携 CLI 的 `build` 不会虚构这份通过记录。台账是可选的组织层，单视频交付包不依赖它。

## 质检边界

`check` 核验时长、短边像素、10 题结构、证据时间、题型字段及答题规范。水印、英语音轨、视频过程与答案事实仍须实际观看。`build` 不是正式验收。

`python workflow_cli.py qc-prepare --zip case/VIDEO_ID_VideoQA.zip --out qc/run001` 可运行随包提供的官方质检 skill 的确定性格式准备，但不能代替项目平台生成的原始报告。后续 PI 语言/逐题事实检查需单独安装、登录并选择可用的 GPT-6 Astra；无授权或网络不通时保持未完成。Gemini 难度测试代码在 `api/`，交付验证在 `validation/`；模型身份、预算和凭据需在本机配置。不要使用旧四轮脚本结果充当现行验收。

所有路径相对于此包解析；不依赖原作者电脑上的目录。密钥只放本机环境变量/私有配置，绝不可加入审核包、提交包或工作包。
