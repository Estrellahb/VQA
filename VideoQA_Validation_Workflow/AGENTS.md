# VideoQA validation 独立工作文件夹
先读 START_HERE.txt。只处理人工返还ZIP，不生成/替换视频或题目；保持用户最新指令优先。

## 操作入口
所有业务通过 workflow.py 和 validation/{run,deliver,receive}.py。不要重写批次驱动、逐题手抄请求或分数。
启动前 python3 workflow.py doctor；只读取指定输入ZIP和当前job状态，禁止遍历历史聊天寻找工作计划。
用户要求启动validation即授权本次三模型与judge请求，按config预算执行，不重复征求常规许可。
配置/额度不清晰或API不通，应说明具体阻塞，不把技术错误计错；不得切换未经授权的第三方渠道。
用户把一个ZIP放进inbox后，执行 start。已有同hash任务使用 resume，不能新建重复计费任务。
可先start --prepare-only，读取短摘要与异常，再resume；不要把整份records和视频Base64读入对话。

## 唯一题目源与版本
receive从已保存中英题卡重建内层ZIP，不复用包中旧嵌套ZIP。英文投影必须一致。
若语言/rubric绑定失效，在received中的review_folder实际逐项核对用户修订，更新必要事实规范；
只有完成对应语义审查后才更新绑定，不能只重写hash解锁。禁止自称已做人工审核。
如果规范/事实无法确定，列出具体题号交回，不猜金标准。需要实看视频才能判定时必须实看。
prepare后不得改冻结输入；任何改题新版本，不沿用旧成绩。

## 测试与交付
本包默认三模型各两轮，任一模型两轮达到难度要求即通过，结果自动归档到 results/。正式外部提交仍有独立要求。
请求模型名作为目录/Excel/汇总归属，保留原始response，不因返回别名不同暂停。
默认每视频六并发独立题，对话依赖真实前文，多时点真实视频前缀；参数由脚本冻结。
600 HTTP默认上限含judge，不能在用尽后自行提高。供方限流/超时停止，不盲目重发。
技术错误或遗留锁先查进程/记录/供应商状态，不能删除记录/锁后直接重跑。
完成后脚本导出review快照和decisions.csv；自动错误与不确定由真实审核员裁决，禁止冒充人工批量填0。
收到裁决后 workflow.py finish --decisions ... --reviewer ...，必要时resume继续轮次。
取得同版平台原始qc-report.md、明确核对来源版本后，finish --qc-report ... --qc-confirmed。
不要在未核对时自动加qc-confirmed；不能自己撰写平台QC报告。
只有ready的case ZIP是正式交付，jobs/review中的快照是工作材料。门槛未满足不手工绕过finalize。
最终简短告知：成功/阻塞，真实模型完成数，待复核数量，输出或状态页路径。

## 凭据和自测
真实key只读环境/.env.local或交互隐藏输入，绝不打印、写入请求、复制到ready或版本管理。
本文件夹不带真实key，未配置时告知用户配置方式；不要请求把key粘贴到共享报告。
离线测试：python3 -m unittest discover -s validation -p 'test_*.py' -q。
修改入口需补有意义的离线回归，尤其是最新题卡绑定、无重复调用、缺QC/待复核不能出ready。
不能把测试夹具、模拟响应或旧demo成绩作为实际交付。开始任务后不要移动本目录。
