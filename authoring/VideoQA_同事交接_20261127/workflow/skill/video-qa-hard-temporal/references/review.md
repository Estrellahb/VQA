你负责一次合并内容复核。先在隔离上下文中只读取视频、题干、时点和必要对话前文，自行作答；此时不读取作者答案、rubric及证据。盲答完成后再开放作者材料进行比较。若无法隔离，明确标reviewer_type=self_review，不能伪称独立盲答。

对每题/每实例检查六项，完成后用代码记录：task（有界真问题）、temporal（最有利一两帧仍缺必要过程信息）、visual（题干/字幕/旁白单独不足）、unique（答案有支持且排除合理替代）、form（题型语义、前缀与依赖成立）、l3（与官方子类实际匹配）。不要把模型少帧答错当时间必要性的证明。计数/首次/否定须覆盖完整相关区间。

先按decisions.md选择问题码及动作：KEEP / LOCAL_FIX / REWRITE / REPLACE / NEED_CLIP。正常题只输出quality_check：pattern、covered_ids（普通/对话用题ID，多时点用题ID/实例ID）、passed（实际通过的检查码）、issues=[]、basis（一句关键证据关系及两帧仍缺什么）。L1/L2保留时不勾l3，在issues写L3_FALLBACK和一句原因。失败/未知项才写issues[{unit_id,code,detail,action,interval?}]。不要为每个通过维度单独写小作文。

一次给出所有问题，作者集中修订后只复核变更题、实例及依赖闭包；无需重看无关内容。只做了部分观察就留下缺口。不得根据低模型分数放行争议题，不改变判分标准来压低模型成绩。先修内容再润色。
