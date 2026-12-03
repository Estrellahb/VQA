# 硬性技术门禁、字幕平衡与内容安全红线

爬虫阶段与下载后预筛必须优先执行本文件中的所有“一票否决”项，避免浪费后续出题与质检算力。

---

## 1. 技术硬门禁

| 指标 | 硬性底线 | 黄金推荐值 | 说明 |
|---|---|---|---|
| **时长** | `300s – 900s`（5–15 分钟） | `330s – 660s`（5.5–11 分钟） | 太短不够 10 个独立事件段；太长易压码模糊或触及 Base64 32 MiB 请求上限 |
| **分辨率** | 短边 `≥ 720px` | **`720p` 低码 H.264 优先**（无 720p 再回退 `1080p`，严禁 `<720p`） | Wave 5 实测 720p 体积减半、SSIM 提速 **4.9×** 且 `min_ssim 0.9387–0.9970` 保真度更高 |
| **视频编码** | 送检必须 `H.264` | 优先直接抓 `H.264 (avc1)` | `AV1 / VP9` 入库前需统一转码为 H.264，并**务必保留软字幕轨** |
| **水印与角标** | **绝对零水印** | 全程干净画面 | 实测淘汰案例：固定作者字标、二维码、电视台台标、**地图软件左下角半透明 Bing 标志**（JOSM 批量拒片） |
| **画幅与构图** | 关键动作完整在画 | 稳定中景/俯拍/全景 | 实测体育 083/088 因“传球/防守动作出画”拒片；拒绝平均镜头 < 1.5s 的碎剪 |

---

## 2. 语言与字幕的“反直觉平衡点”

1. **合规底线（缺一不可）**：
   - 语音与画面文字以**英语**为主，非英语 ASR 文本与音频占比均 **≤ 15%**；
   - **不得有大量人声却无任何字幕**（包括转码丢掉原 MKV 软字幕轨导致的无字幕，实测 `nasa_svs_14242` 因此拒片）；
   - **严禁出现烧录非英语字幕**（如印尼语/马来语/中文硬字幕，即使只出现几秒也会拒片，实测体育 `081` 在 123–127s 出现马来语硬字幕直接报废）。
2. **反捷径优选策略（决定能否过方案 C+）**：
   - **最优形态**：视频本身**画面干净无烧录大字**，配套平台提供的**标准英语软字幕轨（Manual CC / SRT / VTT）**；
   - **高危避坑**：避开把“步骤 1/2/3、关键结论、参数结果”用画面大字或烧录字幕一字不漏写出来的教程（音乐 REAPER 批次 42 条、科技批次 46 条死因首位均为“字幕直读透题”）；
   - **词速预警**：英语软字幕平均语速 **> 180 WPM（每分钟超 180 词）** 时，高度疑似纯密集口播/朗读稿，需重点复核画面是否静态。

---

## 3. 内容安全一票否决（前置黑名单）

> 实测教训：游戏类 18 条拒片中 **15 条（83%）** 死于内容红线（10 条带血迹/砍杀、5 条主播性化恶搞解说字幕）；文化政治/历史类也有因战场死亡镜头拒片的案例（如 `095` 魁北克战役死亡画面）。

### A. 暴力与血腥禁区（画面 + 字幕）
- 写实或明显可见的**红色血液喷溅、伤口出血、尸体、战场死亡描绘**；
- 第一人称或近距离持械砍杀出血、枪击见血、恐怖畸形血脸（如《上古卷轴》近战见血、《使命召唤》僵尸模式、`Cry of Fear`、职业拳击流血 KO）；
- **替代抓法**：游戏抓卡通无血迹/建造/解谜/赛车；拳击抓无流血靶位训练与技术空击/护具轻接触演练；历史抓地图/模型/器物复原。

### B. 性化、低俗与未成年人安全禁区（含主播解说/烧录字幕）
- 任何露骨性暗示、生殖器比喻、针对游戏角色（尤其是儿童/青少年形象，如实测翻车的《朵拉》恶搞解说）的性化调侃；
- 恶搞型主播的粗俗黄腔解说（实测《Undertale》《Dog Football》《Ashes Cricket 2013》全部因此报废）；
- 爬虫阶段必须对**标题、频道风格、软字幕全文**跑敏感词黑名单扫描。

### C. 爬虫标题与字幕前置黑名单词库（参考基线）
- **形态黑词（低视觉密度）**：`podcast`, `full speech`, `audiobook`, `lyric video`, `lyrics only`, `audio only`, `interview sitting`, `q&a session`, `slideshow`, `powerpoint lecture`, `highlights montage`, `top 10 countdown`
- **零旁白 / 纯 ASMR / 纯 BGM 黑名单（源头 0 Token 拦截，避免单片浪费 7 万–16 万 tokens）**：
  - **已拉黑无旁白频道**（实听复盘 10/10 废片）：`Little King Goods`（`tube.blueben.net` 皮具纯 ASMR 敲打声、PeerTube 与 YouTube 均无英文字幕）、`Chisel & Mallet`（纯器乐 BGM、零人声无歌词）。
  - **标题黑词**：`asmr`, `no talking`, `no commentary`, `bgm only`, `only music`, `ambient sound`, `satisfying sounds`, `pure sound`, `without talking`（及非表演/短片类的 `silent`）。
- **电视台角标 / 订阅浮层横幅 / 片尾商业导流与赞助卡黑名单（多轮真实产线回流沉淀）**：
  - **已拉黑频道（0 Token 源头拦截）**：
    - 商业台标/浮层：`The CW`（右下固定半透明 CW 台标 + 尾卡）、`Inside Edition`（左下固定栏目标识 + 社媒尾卡）、`StudioBinder`（底部订阅横幅 + 片尾推广）、`Lattice Training`（推荐缩略卡 + 片尾推广），以及常规商业电视台/综艺频道（ESPN/CNN/NBC/CBS/BBC/Jimmy Fallon 等）。
    - 片尾导流卡 / App 推广 / 暗底角标 / 商业赞助尾卡（Wave 1–4 全量实测硬黑名单）：`The Royal Institution`（2/2 拒：片尾 `Watch / Ri Channel` 导流卡）、`Craft in America`（1/1 拒：片尾 `www.craftinamerica.org`）、`Philharmonia Orchestra`（5/5 拒：最后 20 秒 iPad App Store 推广）、`Exploratorium`（暗底右下 `exploratorium` 角标）、`The National Gallery`（6/6 全拒：末 2–10 秒含 `Nikon, Digital Content Partner` 或 `Bank of America` 商业赞助尾卡）、`Fermilab`（2/2 全拒：科研口播缺乏连续实操视觉证据，且中段叠印往期节目推广卡）、`The British Museum`（末 15 秒 `Subscribe` 导流尾卡）、**`Historic Royal Palaces`**（Wave 4 中 3/4 拒 + Wave 5 末 0.8s 实锤：在视频最后 3.2 秒内、尤其 **`dur - 0.8s`** 才淡入白色拱门 + `SPACE TO STIR AND BE STIRRED` + 六场馆名单，直接触发 `CREATOR_PROMO_OUTRO`）。
  - **片尾商业赞助卡高危预警频道（`channel_endcard_sponsor_risk`，自动降权 -20 分，入库前必查最后 25 秒尾帧拼图！）**：
    - `The Museum of Modern Art (MoMA)`（1/1 拒：片尾出现 **`Natixis`** 商业赞助插卡）。
  - **商业中插网址预警**：字幕含 `this video is sponsored by` / `offerpad` / `squarespace` / `nordvpn` / `use code` / `supported by` / `adobe foundation` 等中插或片尾赞助词时预警降权；另避开 `National Theatre at Home`（Bloomberg + App Store 流媒体尾卡）、`Teaching Artists Present`（全屏 URL 尾卡）、`Becoming Artsy`（红标 `LIKE` 浮层）、`Deeper Dive` / `If Objects Could Talk`（Zoom 分屏/静态播客）及中段含 `BRITISH PATHÉ` 等历史新闻台标的档案素材。
  - **S 级大满贯黄金白名单机构（+35 分优先加权！Wave 1–4 实测王牌形态）**：
    - **`Victoria and Albert Museum (V&A)`**（实物开箱/工艺拆解/服饰细节王牌，排查 `Adobe Creative Residency`、`Supported by` 与 `BRITISH PATHÉ` 档案台标）、**`Getty Museum`**（单幅画作细节分析与修复王牌，避开 `Deeper Dive`/`Becoming Artsy`）、**`National Museums Liverpool`**（避开 `Wolfson`/`SEVENSTORE`/40th 推广尾卡）、**`The Met`**（避开 `Genesis Facade` 与含展期/赞助名单的 `Exhibition Tour`）、**`LAIKA Studios`**（定格动画幕后/人偶/现场手绘 100% 王牌，避开 3D 重映票务广告尾卡）、**`Royal Collection Trust`**（单件器物/单画近距修复与特写王牌；**避开纯建筑静态宫殿巡览**以防 `VISUAL_PROCESS_INSUFFICIENT`）、**`National Theatre`**（仅取幕后工艺/排练，避开 `National Theatre at Home`）、**`Kennedy Center Education`**（仅取 `What I Do`，避开 `Teaching Artists Present`）；
  - **其余非营利/博物馆白名单机构（+25 分，入库前仍须过尾帧拼图核验）**：
    - `Corning Museum of Glass`、`Smithsonian`、`MIT OpenCourseWare`、`NASA`、地方政府/大学教学机构。
  - **入库前强制“中段 + 末 12 秒含 `-2.5s / -0.8s` 六帧拼图”门禁（务必在 `prescreen_ssim` 之前执行！）**：每批视频下载后、进入 `prescreen_ssim` 之前，抽取 **`[45%, dur-12s, dur-8s, dur-4s, dur-2.5s, dur-0.8s]`** 六帧紧凑拼图实看（**最后两帧强制钉死 `-2.5s` 与 `-0.8s`**，精准捕获最后 1–3 秒淡入的机构标语/赞助卡！），一票否决任何角标水印、`BRITISH PATHÉ` 台标、App Store 推广、`Watch / Subscribe / www.*` 导流尾卡、`SPACE TO STIR AND BE STIRRED` 及 `Nikon / Natixis / Bern Schwartz` 等赞助卡。
- **红线黑词（暴力/血腥/恐怖）**：`gore`, `bloody`, `brutal knockout`, `ko compilation`, `fatal`, `zombie`, `horror gameplay`, `jumpscare`, `massacre`, `execution`, `headshot montage`, `resident evil`, `call of duty zombies`, `mortal kombat`, `outlast`, `cry of fear`
- **红线黑词（性化/低俗/恶搞）**：`18+`, `nsfw`, `dirty jokes`, `uncensored roast`, `sexual`, `explicit`, `erotic`, `hentai`, `drunk prank`, `sexy`

---

## 4. 入库前 0 Token 字幕门禁、1 秒无损 `mov_text` 封轨与 `start_time` 对齐规范

1. **0 Token 字幕前置检查**：入库前先 `ffprobe` 查是否存在 `subtitle` 轨；若无，秒查 PeerTube `/api/v1/videos/<uuid>/captions` 或 `yt-dlp --list-subs`。无官方英文 CC 且无清晰烧录英文字幕的 ASMR/无旁白片直接 0 Token 丢弃。
2. **下载后、裁片前保轨**：若需裁片头/片尾，必须在裁片前先拉取原站官方英文字幕并在裁片时带 `-map 0:s? -c:s mov_text`，防止事后封轨导致 4–30 秒全片时间轴偏移。
3. **1 秒无损 `mov_text` 软字幕封轨（严禁烧录硬字幕重编码！且必须在 `catalog reserve` / 出题 `init` 之前完成）**：
   ```bash
   ffmpeg -hide_banner -i input.mp4 -i subs_en.srt \
     -map 0:v -map 0:a? -map 1:0 \
     -c:v copy -c:a copy -c:s mov_text \
     -metadata:s:s:0 language=eng -metadata:s:s:0 title="English" \
     -avoid_negative_ts make_zero -movflags +faststart output_subbed.mp4
   ```
   - 纯流复制 0.5–2 秒/条，视频帧逐字节无损（0 SSIM 损耗、0 画面遮挡、0 字幕直答透题风险）。
4. **`video_stream.start_time` 错位预警与对齐**：当 `video_stream.start_time >= 1/fps` 时，验证脚本 `prefix` 阶段易触发 1 帧错位 SSIM 假性阻断；预筛阶段自动预警，封轨/入库时通过 `-avoid_negative_ts make_zero` 对齐至 `0`。
