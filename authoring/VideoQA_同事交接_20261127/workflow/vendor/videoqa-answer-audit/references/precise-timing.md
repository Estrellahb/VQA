# 切镜与指定帧取证

题目要求测量画面时，先确定可见的定位标记、允许的误差和截止时间。限时实例给两个测量脚本加 `--cutoff "$QUERY_TIME"`。

```sh
python3 -B "$SKILL/scripts/edit_timeline.py" "$VIDEO" --start "$LEFT" --end "$RIGHT"
python3 -B "$SKILL/scripts/edit_timeline.py" "$VIDEO" --start "$LEFT" --end "$RIGHT" --confirmed-pts "$CUT_PTS" --at "$VISIBLE_EVENT"
```

先用第一个命令获取实际显示帧的时间戳（PTS）和候选切点，再看两侧原帧确认构图或动作是否真正换镜。漏切可降低 `--threshold`，大幅运动与遮挡造成的假切应剔除。用已确认的切点重跑第二个命令，读出该时刻的前、当前及后一镜，再按各镜头的原帧确认内容。若扫描窗口截断了所问镜头，扩大窗口至所需的可见边界。保留题面规定的舍入和容差。

## 核对同题中的画面测量

按题面取镜头中间帧或指定的相对帧。用 `middle_frame_half_up` 取首末显示帧序号中点并按半帧向上舍入；若题目指定按秒求中点，则根据 `midpoint_sec` 及题设的取帧方向选帧。可用 `view_at_sec` 打开对应帧，看手、容器、遮挡或动作。连续遮挡检查指定窗口内的每帧，可分批拼图，按题意合并短间隙和处理边界。

```sh
python3 -B "$SKILL/scripts/frame_patches.py" "$VIDEO" --shot-pts "$IN_PTS" --frames "$FRAME_OFFSETS" --point A=53,3 --point B=60,6 --size 9
```

用已确认的入切作为第 0 帧，核对所取帧仍在题定镜头内。重复 `--point` 指定各点，坐标从全画面左上角起算，0% 和 100% 对应首末像素中心。脚本给出原生像素中心、原片 PTS 和全范围 8 位灰度的方块均值；按题面容许的亮度差比较排序和并列。物体或皮肤的身份要看同一原帧，不能仅凭灰度识别。逐题取图沿用全轮 40 张读图预算。
