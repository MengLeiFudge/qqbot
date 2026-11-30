# QQBot 公共能力

这是拆分式 QQBot -> MaiBot 功能源码的公共插件，不直接提供聊天命令。四台 MaiBot 实例均已启用本插件并接入固定命令与共享协调能力。

代码提供的内部能力包括：

- 阻止已配置机器人账号触发固定命令（普通聊天消息保留进入各实例上下文，由路由守卫控制避免普通互回）。
- 规范 SDK 2.7 的跨插件 API 返回值并统一处理 Host / OneBot 动作错误。
- 为多个 MaiBot 实例提供固定命令唯一执行 claim。
- 按当前群保存群名片和 QQ 昵称。
- 向其他 `qqbot_*` 插件公开统一业务数据根。

`storage.legacy_runtime_root` 留空时使用当前 MaiBot 插件数据目录，不读取 qqbot 根目录或 AstrBot 运行态。

公开 API：

- `qqbot.route.claim`
- `qqbot.identity.display_name`
- `qqbot.storage.runtime_root`
