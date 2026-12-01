# authoring 出题工作区操作规范

本目录（`<VQA_ROOT>/authoring`）为视频出题专属工作区。

## 目录约定
- **视频来源（只读）**：待出题视频统一从 `<VQA_ROOT>/raw_video/` 读取，严禁修改、移动或删除 `<VQA_ROOT>/raw_video/` 中的原始视频文件。
- **出题产物**：所有题目 JSON、草稿、抽帧/切片缓存、打包文件及脚本统一存放在 `<VQA_ROOT>/authoring/`（建议按视频/批次建子目录），不要把大文件写入系统盘（`/` 或 `/tmp`）。

## 运行建议
- 长耗时批处理任务请放入 `tmux` 会话运行并留存日志。
- 若需抽帧或转码，尽量优先 `ffmpeg -c copy` 或加 `nice -n 10 ionice -c2 -n7` 并限制 `-threads 4`。
