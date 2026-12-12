# QQBot 视频与历史阅读

四台 MaiBot 共用这套插件。普通图片和表情由 MaiBot 原生多模态接收、保存并交给模型。Planner 和 Replyer 的 `[visual]` 使用 `multimodal`，当前聊天模型须支持视觉。[消息完整性与按需触发](../../../docs/message-context.md)

| 工具 | 用途与范围 |
| --- | --- |
| `watch_video` | 在群聊和私聊中读取公网视频直链、常规公开视频网页、B 站视频、当前会话的 QQ 视频附件和合并转发，也可读取当前群的视频文件。 |
| `list_group_video_files` | 浏览当前群的根目录或子目录，按名称查找视频。 |
| `bilibili_search` | 在已绑定的主人私聊或小窝群（`qqbot_identity.intimate_group_ids`）中按关键词搜索 B 站公开视频，返回候选标题、BV号与链接。 |
| `watch_local_video` | 在已绑定的主人私聊或小窝群（`qqbot_identity.intimate_group_ids`）中读取主人指定的本机视频。`bilibili_watch` 保留为仅主人私聊的兼容入口。 |
| `read_chat_history` | 按需翻阅当前会话的原消息与原图。默认每页 30 条，`count` 可取 1–100，用 `next_before_message_id` 继续向前翻页。 |

视频在模型调用工具时读取。长视频默认先取全片时间轴，再根据问题精读片段。精读拼图进入模型上下文，只用于理解视频。需要向群聊或私聊展示画面时，选择总览取得的单张无标注原帧。时间清单、字幕和音频状态随工具结果返回。[视频研究、配置与处理边界](VIDEO.md)

历史工具保留说话者、时间、引用和来源树。同一时间的记录可以连续翻页。旧记录缺少原图时，通过公开 NapCat API 核对原消息及会话，再按原图片标识恢复。单张图片失败时标记未读取，其他消息和附件仍可用。
