# 视频研究

在聊天里发送公网视频直链、公开视频网页、B 站播放页、BV 号、QQ 视频附件或含视频的合并转发。模型在需要画面或对白证据时调用 `watch_video`，选择一种来源。

| 来源 | 用法 |
| --- | --- |
| 公网链接 | 传 `url`。支持 HTTP／HTTPS 视频文件直链、普通公开视频网页（例如 YouTube、X、HTML5 视频页）、HLS／DASH 地址，以及 B 站播放页、短链与 BV 号。yt-dlp 提取网页中的视频和可用字幕，具体取决于站点提供的媒体和访问条件。 |
| QQ 消息 | 传当前会话的 `message_id`。可读取视频段、带视频后缀的 `[文件]` 或合并转发中的视频。 |
| QQ 群文件 | 先用 `list_group_video_files(folder_id, query)` 浏览根目录、子目录或筛选文件名，再将 `file_id` 交给 `watch_video`。可传 `busid`，也可用唯一的 `file_name`。两者同时提供时以 `file_id` 为准。群号来自实际会话。 |
| 主人本机视频 | 在已绑定的主人私聊或小窝群中指定 Windows 本机绝对路径，由 `watch_local_video` 读取。`bilibili_search` 同样在主人私聊与小窝群中可用。 |

## 总览与精读

- `mode=auto` 时，10 分钟以内直接精读，长视频的首次调用先取全片总览。用户明确指定短片段时可以直接精读。
- `mode=overview` 返回覆盖指定范围（默认全片）的时间轴原图、抽样时刻和已有字幕。取得画面后，可沿着用户的问题挑选关键片段。需要在 QQ 聊天里展示原画面时，按时间清单选取一张独立原帧，用 `send_image` 或 `reply.attach_pic` 发送。也可以用较短的总览范围定位所需画面。
- `mode=detail` 每次精读最多 600 秒。传 `start_seconds` 和 `end_seconds` 可继续读取任意片段，返回分镜、已有字幕或画面 OCR，以及音频转写状态。抽样时间和未取得的内容以工具结果为准。带编号和音量条的分镜只进入当前会话的模型上下文，不分配发送索引。QQ 发送 Hook 也会拦截当次插件运行中识别到的分析图，包括嵌在合并转发中的图片。

公网及 QQ 下载限制为单文件 150 MiB、视频最长两小时。QQ 文件解析共用 90 秒预算，视频工具总预算 410 秒。每台实例的 `videos/cache/` 最多保留 4 个视频源和配套字幕，总量约 400 MiB，保留 30 分钟。总览后的精读复用已下载的视频文件。QQ 附件直链和每次重定向都校验公网目标，允许合法公网域名解析出的本机 TUN Fake-IP。普通网页先核对入口域名的解析结果，再由 yt-dlp 通过系统代理设置提取。B 站提取使用直连。

## 音频转写与配置

本机配置从 [config.example.toml](config.example.toml) 开始。默认开启 `video_enabled` 和 `[asr].enabled`。Node.js 20+ 用于 DSH 分镜，FFmpeg 和 ffprobe 可由 `ffmpeg-binaries`、插件 `tools/ffmpeg/bin/` 或系统 PATH 提供。[DSH 分镜来源与许可证](vendor/NOTICE.md)

精读默认提取 16 kHz 单声道 16-bit PCM，最多 7 段，每段最长 90 秒、7.8 MiB。每段按原视频时间范围标注。转写时间预算是 150 秒，到时会注明剩余未转写区间。四台通过 `data/shared/asr_cache.sqlite3` 按 WAV 内容复用七天内的结果。需要只读画面和字幕时可传 `transcribe_audio=false`。总览会标记是否有音轨，并将音频转写留给选定的精读片段。

缺少音轨、服务失败、禁用或缺少官网密钥时，工具仍返回取得的画面与字幕，并列出音频状态。有音轨且开启 ASR 的精读会将选定片段的音频交给官网识别，主人私聊中的本机视频也遵循这项配置。[DeepSeek ASR 路由与密钥](../../../docs/model-routing.md)
