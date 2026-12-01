# 选片调配与准入

本模块离线运行，不搜索、不下载、不调用API。它把库内已产出和在制视频用于选片配额/多样性比对，并在生成十题前保存准入收据。screen与出题潜力需实际看视频判断，程序不替代内容判断。

各窗口必须传同一个明确的 `--db`。已有库先sync；只有确实没有历史素材的新项目才init --empty，不能把路径找不到当空库。

```text
python sourcing/catalog.py --db shared/catalog.sqlite sync --library LIBRARY_ROOT
python sourcing/catalog.py --db shared/catalog.sqlite plan --count 5 --theme "用户指定主题"
python sourcing/catalog.py --db shared/catalog.sqlite check --candidate candidate.json
python sourcing/catalog.py --db shared/catalog.sqlite reserve --candidate candidate.json --video video.mp4 --receipt admission.json
python workflow_cli.py init --video video.mp4 --admission admission.json --out jobs/name --title "English title" --category "Daily Life" --subcategory "Cooking"
```

新项目无已有库：`python sourcing/catalog.py --db shared/catalog.sqlite init --empty`。sync只读生产库，把最新版本摘要写进独立调配库；不会修改既有视频/题包/台账。每次新搜片前先sync，reserve还会自动刷新已配置的库。

配额取用户截图与原工具英文枚举：Daily Life 209、Tech & Science 150、Music 146、Sports 127、Film & TV 116、Culture & Politics 100、Performance 87、Games 65。plan按已有+预占后的累计比例逐个补缺；target-total不是1000时用最大余数法使总数精确。可用--category限制本批类别，theme只是搜索上下文，不能按主题硬改实际分类。现有和预占占用的是生产计划空间，绝不是已通过正式验收。

查重分两层：规范化YouTube ID/URL和视频SHA256精确拦截；标题词、子类、标签、作者、系列仅给相似提醒。不同编码、裁剪、转载若哈希不同，需要结合相似结果实际比对；本模块没有视觉指纹或语义嵌入模型，不能声称语义去重完成。plan最多返回12条多样性例子，check扫描整个库后返回前5相似候选。

候选JSON参考candidate.template.json。最低内容：
- source_url/title/category/subcategory。creator/series/tags在实际已知时填写，未知留空；tags用于对象、活动、场景、过程结构等比较，使用稳定词表，不堆任意同义词。
- screen：english/subtitles/watermark/content/visual_answerability全部实际为pass。英语检查包含完整音轨的非英语ASR文本长度与音频时长比例≤15%；字幕检查针对大量人声无字幕；content沿用项目红线；visual_answerability要求有不可替代视觉证据。
- observation_scope=full_video：表示实际观察覆盖全片；预览/稀疏帧不能冒称覆盖。
- potential_targets至少10条不同的短求解目标，含form及已观察intervals，三个form都出现。每条只写一句求解方向及区间，不提前写十道完整题。它不能保证最终十题合格，但可提前识别只会复述或两帧可解的弱素材。
- diversity_review：compared_ids覆盖当前check最近3条ID，difference用一句具体说明候选与这些视频的活动/对象/场景/过程差异；不是空泛“视频不同”。首次空库也记录选片理由。

reserve还会真实ffprobe检查300–900秒、短边≥720，并计算媒体hash；事务锁下重查精确重复与类别容量后才预占。它不会自动把未知screen改成pass，不会自动续期或销毁预占。

状态处理：
```text
python sourcing/catalog.py --db shared/catalog.sqlite reject --candidate candidate.json --reason "WATERMARK:画面持续带角标"
python sourcing/catalog.py --db shared/catalog.sqlite finish --id candidate-... --status produced --reason "十题审核包已落盘"
python sourcing/catalog.py --db shared/catalog.sqlite finish --id candidate-... --status rejected --reason "素材关键过程不可观察"
python sourcing/catalog.py --db shared/catalog.sqlite finish --id candidate-... --status released --reason "取消任务，释放预占"
```

reject可在预筛失败时直接保存拒片记忆，无需通过screen或写10目标；可选--video用于记录hash。produced仍不表示验收通过；rejected不占名额但拦截重搜，released不占名额且允许重新申请。显式把rejected改released代表解除拒片记忆，应有真实重新评估理由。不能用reject覆盖库内已产出视频状态。

收据的db路径相对于收据目录；validate_receipt还读取共享库确认状态未释放/拒绝，并核对视频hash和分类。迁移时收据与catalog相对关系须保持，否则重新sync/准入，不把丢失的库当放行。函数返回的admitted_targets供作者复用观察结果，不重复规划。

测试：`python -m unittest discover -s sourcing -p test_catalog.py`。单测中的视频probe是显式mock，仅验证调配逻辑；真实准入仍执行ffprobe和文件hash。
