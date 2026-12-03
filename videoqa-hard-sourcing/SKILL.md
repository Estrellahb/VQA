---
name: videoqa-hard-sourcing
description: >-
  Reverse-engineer high-difficulty VideoQA (Plan C+ temporal reasoning & silent-QA) requirements into concrete video crawling, keyword design, and automated pre-filtering rules across all 8 WorldSense-aligned categories and 67 subcategories (1,000-video quota). Use this skill whenever sourcing, crawling, selecting, or pre-screening candidate videos for VideoQA authoring, diagnosing high rejection / too-easy rates, or generating category-specific search queries and channel whitelists.
---

# 高难 VideoQA 反向选片与爬取筛选（Plan C+ 适配）

本 Skill 根据真实生产数据（方案 C+ 2,400 题次独立质检 + 68 套 Gemini `Argon/Carbon/Neon` 实测 + 1,019 条强模型错题），把**出题难度门槛反向映射为视频爬取与自动预筛标准**，用于在进入昂贵的人工/大模型出题前提前过滤 70%+ 废片与过易片。

## 何时读取哪个参考文件（渐进式按需加载）

- **理解为什么难、模型哪里翻车、哪些片必死**：读 [difficulty-dna.md](./references/difficulty-dna.md)
- **查硬性技术指标、水印、字幕平衡点、暴力/性化红线词**：读 [redlines-and-gates.md](./references/redlines-and-gates.md)
- **按大类/子类制定爬虫关键词、找破局载体（尤其表演/音乐/文化政治/游戏）**：读 [taxonomy-playbooks.md](./references/taxonomy-playbooks.md)
- **读取机器可读的 8 大类 / 67 小类精确配额与英文官方标签**：读 [quotas_subcategories.json](./resources/quotas_subcategories.json)
- **对已下载候选视频执行本地自动化初筛打分**：运行 [prefilter_video.py](./scripts/prefilter_video.py)
- **执行完整的 5 大数据源自动发现、字幕前置扫雷、Mihomo 住宅代理限速下载与 SQLite 四重防查重工程**：使用配套工程 `videoqa_sourcing_pipeline/cli.py`（路径 `<VQA_ROOT>/videoqa_sourcing_pipeline/cli.py`；默认读取 `YTDLP_PROXY` / `HTTP_PROXY` 环境变量）。

## 完整工程快速命令（`videoqa_sourcing_pipeline`）

```bash
# 1. 初始化 SQLite 四重防查重库并导入历史生产台账（防重复/防捞回历史拒片）
python3 cli.py init-db
python3 cli.py import-existing <VQA_ROOT>/vqa_master_registry.csv

# 2. 五大数据源发现（youtube / peertube / pbs / nasa / vimeo / archive / all）
python3 cli.py discover --source peertube --category "Tech & Science" --subcategory "Software" --limit 30
python3 cli.py discover --source youtube  --category "Daily Life" --subcategory "DIY & Crafts" --limit 50

# 3. 零视频流量字幕前置扫雷（youtube-transcript-api）& 仅放行前 10% 精品片
python3 cli.py screen-subs --source youtube --top-percent 10

# 4. 通过配置的代理（YTDLP_PROXY / --proxy）限速拉片 + 离线硬筛 + 导出出题队列
python3 cli.py download --limit 10 --rate-limit 2M
python3 cli.py prefilter --visual-check
python3 cli.py export-queue --out data/ready_for_authoring.json

# 5. 本机 RTX 4060 8GB 零废片预处理（强制单路续跑 --workers 1 + CUDA 硬解 + h264_nvenc）
python cli.py local-prepare --batch-name "本地预处理精品_YYYYMMDD" --limit 16 --whisper-model small
```

### 本机 RTX 4060 GPU 媒体预处理硬约束（防爆显存与 NVENC 会话上限）
- 所有本机视频压测/转码/SSIM 预处理必须强制 **RTX 4060 GPU（`-hwaccel cuda` 硬解 + `h264_nvenc` 硬编）+ 单路续跑（`--workers 1`）**，代码层由 `sourcing/local_prep.py:enforce_gpu_single_worker_policy()` 强制锁死 `workers=1`；
- 严禁把未经本机 SSIM ≥ 0.93 + 无损 `mov_text` 英文软字幕封轨 + `start_time=0` 对齐的原始废片直接上传出题服务器浪费 Codex Token。

---

## 核心铁律（先记这 5 条，再开始选片）

1. **静音可答红线**：即便视频必须以英语为主且合规带字幕，**任何必答点需要听原声（音高、音色、笑点、台词梗）都会被直接判废**。因此爬虫必须寻找**视觉自洽**的视频——静音拉进度条仍能看到密集、连续、可追踪的物理或界面状态变化。
2. **反两帧捷径 & 反字幕透题**：
   - 质检头号杀手是**两帧截图捷径（25.4%）**与**字幕/常识捷径（19.0%）**。
   - **黄金平衡**：必须有合规英语软字幕（CC/SRT/VTT，避免无字幕人声或非英烧录字幕），但**避开把操作步骤和结论用大字烧录字幕一字不漏写死**的教程片；优选**视觉动作细节远超口述内容**的实操片。
3. **独立事件段 ≥ 10**：每片要支撑 10 道证据互不重叠的高难题（普通 + 同题多时点 + 多轮对话），目标时长 **300–900s**，黄金甜蜜区 **330–660s（5.5–11 分钟）**。
4. **内容安全前置一票否决**：游戏类 83% 拒片死于写实血迹/砍杀与主播低俗性化解说；历史/影视类严禁战场死亡描绘。爬虫必须在**下载前通过标题黑名单**和**下载后扫描字幕文本**先斩后奏。
5. **绝对禁区（4 类毒药视频）**：
   - 固定机位单人口播（Talking Head > 40%）+ 静态 PPT/插图（表演/文化政治拒片与 0 错重灾区）；
   - 靠听觉/台词撑场的纯弹唱、纯听感混音、纯站桩脱口秀；
   - 跳剪省略中间过程、只展示 Before/After 成品的结果型教程；
   - 慢节奏聊天日常 Vlog、单面板循环播放/只剩电平表跳动的录屏。

---

## 四步反向爬取与初筛 SOP

### Step 1：对齐配额缺口，锁定子类破局载体
1. 读取 [quotas_subcategories.json](./resources/quotas_subcategories.json) 确认目标大类与英文官方子类标签（禁止为凑配额篡改真实类别）。
2. 在 [taxonomy-playbooks.md](./references/taxonomy-playbooks.md) 中查找对应子类的**高视觉密度载体 + 英文检索式 + 避坑黑词**，生成爬虫抓取队列。

### Step 2：元数据与红线零成本过滤（下载前）
在爬虫拉取列表阶段直接过滤：
- `300 <= duration_sec <= 900`（优先 `330 <= duration_sec <= 660`）；
- `min(width, height) >= 720`，优先 `h264` 源；
- 优先含**英文人工软字幕（`en` manual captions）**的候选；
- 标题/简介命中红线黑词（见 [redlines-and-gates.md](./references/redlines-and-gates.md)）直接丢弃。

### Step 3：本地脚本自动化硬筛（下载后、出题前）
对单条视频或整个下载目录运行离线预筛脚本（仅依赖 Python 3.10+、`ffprobe`、`ffmpeg`，零外部 API 费用）：

```bash
python3 scripts/prefilter_video.py "/path/to/video_or_dir" --out "prefilter_report.json"
```

脚本自动完成：
- **技术门禁**：时长（300–900s）、短边分辨率（≥ 720）、视频编码（标记是否 H.264/AV1）、音轨与内嵌/外挂字幕轨核查；
- **字幕扫雷**（自动读取同名 `.vtt/.srt` 或提取内嵌软字幕）：检测暴力/血腥/性化/粗口高频红线词，计算口播词速（WPM，预警 > 180 WPM 的纯密集说教口播）；
- **视觉动态粗检**（可选开启 `--visual-check`）：基于 `ffmpeg` 均匀抽样估算静态长段占比、场景切换频率（识别 0.5s 碎剪蒙太奇与纯静态 PPT）。

输出决策分三级：`PASS`（优先入出题池）、`REVIEW`（人工静音 30 秒快扫确认）、`REJECT`（直接淘汰并记录原因码）。

### Step 4：30 秒“静音拉条”快速复核与评分卡落盘
对通过 Step 3 的重点候选（尤其是 `表演 / 音乐 / 文化与政治 / 日常Vlog` 等高风险子类），按 [candidate_scorecard_template.json](./resources/candidate_scorecard_template.json) 做 30 秒快扫：
- **关闭声音 + 隐藏字幕**，快拖进度条检查是否满足 [difficulty-dna.md](./references/difficulty-dna.md) 中 **5 大视觉 DNA 至少 3 条**；
- 确认四角无常驻水印/台标/半透明软件底图 Logo（如 JOSM 的 Bing 标识）；
- 确认能否直观划出 **10–14 个彼此独立、内容不重复的视觉状态变化片段**；达标即转入 `video-qa-hard-temporal` 准入与出题流程。

---

## 验收与自查标准

执行完本 Skill 的选片/爬取方案设计或批筛任务后，必须向用户汇报：
1. 命中的目标大类/子类配额与英文检索策略（如涉及爬取规划）；
2. `PASS / REVIEW / REJECT` 数量分布及前 3 位淘汰原因（如执行了批量预筛）；
3. 高风险子类（`Performance`、`Music Videos/Covers`、`Politics/Talks`、`FPS/Boxing`）的专项红线与静音可答规避情况。
