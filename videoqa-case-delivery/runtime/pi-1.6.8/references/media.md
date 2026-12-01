# 从原片取证

`SKILL` 指向当前 `SKILL.md` 所在目录，`VIDEO` 取自本轮清单的 `video` 字段。在 TapFlow 使用 `workspace` 工具运行命令，读取本轮通过格式校验后定位到的 `video.mp4`，在本轮 `/reports` 下创建存证目录 `WORK`。时间均从原片开头计，单位为秒。取证之前读取 `/opt/tapflow/capabilities.json`，检查本节点模型是否具有看图能力，并验证所需媒体命令可以执行。

## 画面

```sh
python3 -B "$SKILL/scripts/media.py" frame "$VIDEO" --at 142.25 --displayed --out "$WORK/frame-142.25.jpg"
```

用 `read` 打开 JPEG，以工具给出的 `frame_sec` 记录实际帧时间。`--displayed` 取指定时刻正在显示的帧，省略时取时间戳等于或晚于指定时刻的第一帧。动作顺序、镜头边界和快速变化的数字用相邻多个采样点确认。对于限时实例，取帧、音频和字幕命令都加 `--cutoff "$CUTOFF"`。

每张导出的 JPEG 最大为 600,000 字节。命令优先保留原分辨率，必要时调整质量及尺寸以满足 `read` 的限制，输出含 `image_bytes`、原画面大小 `source_size` 和实际输出大小 `image_size`。表盘、小字号、边缘物体等在全景预览中不够清楚时，从同一原帧裁取细节后重查。裁剪框依次为原画面左上角像素 X、Y、宽、高。选点来自缩放后的预览时，先按原画面与预览的尺寸比例换算。

```sh
python3 -B "$SKILL/scripts/media.py" frame "$VIDEO" --at 142.25 --displayed --crop 120,220,780,360 --out "$WORK/detail-142.25.jpg"
```

给出证据时写明原片文件、实际帧时间、已看见的文字或动作及细节框位置。

## 正确性检查中的对白取证

画面英文检查采用[画面文字核验](visual-language.md)规定的图像证据。以下音频、转写和独立字幕仅用于逐题核对答案。题目的必答点涉及说话内容或说话人时，按相应时间和音轨截取原声。

```sh
python3 -B "$SKILL/scripts/media.py" audio "$VIDEO" --start 193 --end 211 --out "$WORK/dialogue-193.wav"
python3 -B "$SKILL/scripts/speech.py" "$WORK/dialogue-193.wav" --offset 193 --language auto > "$WORK/dialogue-193.json"
```

音频为 16 kHz 单声道 PCM16，每分钟约 1.92 MB。优先提取争议语句和邻近上下文（通常 10–30 秒），需要覆盖更长时间时分段处理。转写时将 `--offset` 设为截取起点，使用 `--language auto` 可自动识别该片段的语种。结果同时给出片段内和原片时间。提取嵌入式文本字幕的例子如下。

```sh
python3 -B "$SKILL/scripts/media.py" subtitles "$VIDEO" --track 0 --out "$WORK/subtitles.srt"
```

逐段核对自动转写和其他独立证据。难辨的数字、专名或否定词可换相邻音频区间，也可检查片内字幕、屏幕文字及说话人镜头。说明哪些复查实际成功，以及每种材料支持哪个结论。已检查素材仍不能支撑参考答案时，写清退修需要补什么证据或澄清哪处表述；核心工具故障导致必要检查无法执行时，记录错误和未查范围，由节点提交运行失败。

## 空间与程序

- TapFlow 的 `/reports` 默认 32 MB，命令日志也会占用空间。全片直接从题源路径读取。临时取证文件放在本轮专用子目录，长片按窗口处理，只保留报告明细实际引用的关键帧、音频摘录和转写。已核对但无需交付的中间样本可依次复用同一个临时输出名，避免积累整段的逐帧图片。需保留的证据使用独立文件名。
- 平台已解包输入由 `prepare` 原位读取 `/workspace` 的媒体，`/reports` 只保存小型清单、核验记录和报告。不要复制视频或为了取得 ZIP 再打包。以本轮能力清单中的实际容量为准；本地原始 ZIP 路径仍需要足够的解包空间。
- `/skills` 只读。取帧工具按 CPU 架构查找 `vendor/bin/<系统>-<架构>/ffmpeg` 和 `ffprobe`，也支持经确认兼容的系统命令或显式 `VIDEOQA_FFMPEG`、`VIDEOQA_FFPROBE`。ZIP 解压丢失执行位时，会将所需可执行文件临时复制到可写的临时目录，在副本上恢复执行权限，并于命令结束后清理；`/tmp` 默认 64 MB。运行节点使用已经部署的程序。
- FFmpeg 和 FFprobe 的完整源代码、许可和离线构建脚本随包提供，供构建环境使用。whisper.cpp 与 ggml 的源代码、许可和多语言 Whisper base Q5_1 权重位于 `vendor/whisper/`。ASR 从随包权重本地生成转写，全流程使用 Python 3.9+ 标准库。
- Linux x86_64 在所有 CPU 均支持所需 AVX2/FMA/F16C 等指令时使用随包优化程序，否则使用原基线程序。两者使用同一版 whisper.cpp 与同一模型权重，仍执行 SHA256 校验；转写输出的 `engine_binary` 记录实际程序。构建环境可用 `scripts/build_whisper_avx2.py --zig <Zig 0.13.0 路径> --out <输出文件>` 复现，运行节点无需编译或联网下载。
