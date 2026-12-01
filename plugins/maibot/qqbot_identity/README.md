# QQBot 受信身份

`qqbot_identity` 给 Planner 和 Replyer 提供会话关系与真实发言者身份。称呼由 QQ 适配器提供的真实账号决定。只有 `is_owner=true` 的对话对象可称为“主人”。其他人和身份未知的发言者使用昵称、“你”或省略称呼。业务权限仍由框架和各业务插件处理。

将 `config.example.toml` 复制为本机 `config.toml`，在 `[identity].owner_qq` 填写真实主人 QQ，在 `intimate_group_ids` 填写专属小窝群号。两个字段的示例均留空。

| 会话 | 关系规则 |
| --- | --- |
| 普通公开群 | `owner_affection_in_groups=true` 时，可自然表达对已核验主人的喜欢与亲近，私人互动留在原会话。 |
| 主人私聊 | `owner_partner=true` 时，对匹配主人账号的私聊提供非露骨的亲近互动指引，普通话题按原话题回答。 |
| 专属小窝 | 群号命中 `intimate_group_ids` 且启用 `owner_partner` 时，使用和主人私聊同级的亲近指引。对象仅限已核验主人，其他人按普通群友相处。 |

两端通过 `chat.get_all_streams` 按实际 `session_id` 匹配 QQ 会话。没有回复目标时仍可核验会话关系。Planner 查询同会话最近 40 条非机器人消息，并按本轮已有的消息 ID 建立身份表。Replyer 按回复目标 ID 查询同会话原消息。查询失败或身份字段缺失时，发言者按未知身份处理。

Planner 的 `maisaka.planner.before_request` 和 Replyer 的 `maisaka.replyer.before_model_request` 都将身份规则和会话关系作为历史之前的独立系统项，便于复用稳定前缀。每轮变化的发送者事实放在请求尾部。配置重载后，请求直接读取新值。
