# QQBot 公共能力

四台 MaiBot 共用本插件。固定指令先拦截机器人账号触发的命令，再根据 `@` 对象和群消息真实序号认领；同一群消息只由一个账号执行。群聊守卫根据提及、引用和已发送消息识别对话对象，并使用共享库协调自由接话和机器人间互动。

`routing.bot_account_ids` 列出参与账号，`routing.database_path` 指向四台共用的 `data/shared/command_claims.sqlite3`。`[chat_guard]` 控制群聊协调和冷却阈值。运行 `scripts/frameworks/sync_maibot_chat.py` 同步这些设置。

业务插件继续使用以下公开 API。

- `qqbot.route.claim` 仲裁业务命令。
- `qqbot.identity.display_name` 查询当前群的群名片或 QQ 昵称。
- `qqbot.storage.runtime_root` 查询业务数据根。`storage.legacy_runtime_root` 留空时使用宿主为本插件分配的数据目录。
