Gemini 接口与当前协议

生成调用 api/gemini.py 必须先提供 sourcing 准入收据 --admission，与实际视频hash和元数据类别一致；--metadata提供已核实的视频标题/分类。客户端检查后才发模型请求，并把已准入的短考点传给作者复用。凭据从授权环境变量/私有配置读取，不放进审核包或工作包。--help列出参数。

完整生成流程见../prompts/README.md：作者→合并内容复核→润色及语义检查。单次生成API只产出草稿（题卡+审核侧文件），不是正式验收。选片与下载调配见../sourcing/README.md，直接给定视频也先比较库并准入。

当前验证用protocol_v3.py及eval_runner_v3.py；正式回传见../validation/README.md。旧evaluate.py/scoring.py/blind_trials.py含历史四轮逻辑，不用于当前验收。三模型各最多5轮，整轮所有作答实例全对才算成功；连续两个完整失败轮允许停止，完整五轮成功≤3才满足难度。threshold_only执行器在自动阈值确定后停止新增轮次，正式verified状态仍需异常复核和模型身份核实；full_five_rounds执行全部轮次。技术失败/不确定不能算错误答案。

多时点只提供物理截断前缀；对话只携带同模型同轮相关前文的实际问答；独立题清空上下文。不向求解者提供标准答案、中文或作者证据。计数题数与实际请求实例数不同，费用依据真实usage和供应商有效价格；上传一次不等于只计一次视频输入。

通用脚本入口：validation/run.py prepare/run/status；validation/deliver.py review-export/review-import/export/finalize。详见validation/README.md。主模型只启动并看短摘要，JSON/评分/Excel/打包由脚本生成。
