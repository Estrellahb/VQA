# VideoQA Hard Sourcing Pipeline (Plan C+ 高难视频采集与防查重工程)

面向 **Plan C+ 高难时序 VideoQA（8 大类 / 67 小类 / 1,000 条配额）** 的端到端视频发现、字幕前置扫雷、住宅代理限速下载、视觉动态硬筛与 SQLite 四重防查重登记系统。

---

## 核心流水线架构

```text
[5 大数据源发现]                  [零视频流量前置过滤]            [精准拉片]                     [离线硬筛 & 入池]
1. YouTube Data API v3       ──▶  SQLite 四重防查重登记     ──▶  yt-dlp 住宅代理 + 限速     ──▶  ffprobe/ffmpeg 视觉硬筛
2. PeerTube (Sepia API)           (ID / URL / 标题 / SHA256      仅下载过筛前 10% 精品片        (时长/720p/H.264/静态冻结/
3. PBS 公共广播开放片库            + 导入历史拒片/已出题台账)     自动保软字幕 + SHA256 回写      硬切率) ──▶ 导出出题队列
4. NASA SVS / Images API     ──▶  youtube-transcript-api
5. Vimeo CC & Archive.org         先审英文字幕红线 & WPM
```

---

## 快速开始

### 1. 安装依赖
系统需具备 `Python 3.10+`、`ffmpeg`、`ffprobe`：
```bash
cd videoqa_sourcing_pipeline
pip install -r requirements.txt
cp .env.example .env.local
# 在 .env.local 中按需填写 YOUTUBE_API_KEY、YTDLP_PROXY 等（切勿提交到版本库）
```

### 2. 初始化防查重数据库 & 导入历史生产台账（防重抓/防捞回历史拒片）
```bash
python3 cli.py init-db
# 可选：导入现有生产库台账，把已做过和已拒片的视频全部加入防重黑名单
python3 cli.py import-existing <VQA_ROOT>/vqa_master_registry.csv
```

### 3. 按大类 / 子类执行 5 大源视频发现
```bash
# 查看配额缺口与内置英文检索词
python3 cli.py status

# 源 1：YouTube Data API v3 发现（只查元数据与 ID，不下载视频）
python3 cli.py discover --source youtube --category "Daily Life" --subcategory "DIY & Crafts" --limit 50

# 源 2：PeerTube Sepia Search 全网聚合（免费、零反爬、自带 300-900s/英语/字幕过滤）
python3 cli.py discover --source peertube --category "Tech & Science" --subcategory "Software" --limit 40

# 源 3：PBS 公共广播开放短片库（自动排除纯口播黑名单节目）
python3 cli.py discover --source pbs --category "Film & TV" --subcategory "Short Films" --limit 30

# 源 4：NASA SVS / NASA Images & Video 官方免费 API（公有领域、零水印）
python3 cli.py discover --source nasa --category "Tech & Science" --subcategory "Space Missions" --limit 30

# 源 5a：Vimeo Creative Commons 公开检索
python3 cli.py discover --source vimeo --category "Music" --subcategory "Music Videos" --limit 30

# 源 5b：Internet Archive 开放视频库（免 Key）
python3 cli.py discover --source archive --category "Performance" --subcategory "Sketches" --limit 30
```

### 4. 零视频流量字幕前置扫雷 & 只放行前 10% 精品片
```bash
# 对 YouTube 候选调用 youtube-transcript-api 先审字幕（红线词 + WPM 语速 + 视觉/过程信号打分）
# 对其他源按元数据/字幕二次评分，仅将综合得分前 10% 标记为 approved_for_download
python3 cli.py screen-subs --source youtube --top-percent 10

# PeerTube / NASA / PBS / Archive / Vimeo 也可走同一评分放行（按需调整 --top-percent）
python3 cli.py screen-subs --source all --top-percent 25
```

### 5. 住宅代理 + 限速下载（仅拉取已放行的精品片）
```bash
# 支持 .env.local 中的 YTDLP_PROXY 或 --proxy / --proxy-file（代理池轮换）
python3 cli.py download --limit 20 --rate-limit 2M --sleep-min 3 --sleep-max 8
```

### 6. 本地离线硬筛（ffprobe + ffmpeg 静态/碎剪检测）& 导出出题队列
```bash
python3 cli.py prefilter --visual-check
python3 cli.py export-queue --out data/ready_for_authoring.json
```

---

## 离线测试
```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
```
