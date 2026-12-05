# CPA 会话透传

插件通过 Planner 和 Replyer 的公开 Hook 关联真实会话。发往 CPA 的请求带有按实例、会话、阶段和北京时间日期区分的 `X-Session-ID` 和 `prompt_cache_key`，同一天同一阶段的续轮与重试沿用该键。CPA 将键传给 WorkBuddy2API，用于账号粘性和前缀缓存。请求使用自己的 `User-Agent`，也保留已有 `x-opencode-session`。

启用 `config.toml` 的 `plugin.enabled`，把 `config/model_config.toml` 中指向 CPA 的生成 provider 的 `client_type` 改成 `cpa_responses`，然后重启 MaiBot。保留 provider 名称、地址、密钥及生成参数。发给 CPA 的模型标识使用 `qqbot-deepseek-flash`。夜凛启动允许表已包含本传输插件。

插件使用框架现有的 `OpenAIResponsesClient.get_response` 和原生序列化。插件按会话和阶段在内存中补回刚滚出窗口的聊天，每累计 96 条移除一批补回的旧消息。Replyer 同时保留这些消息之间已发送的机器人正文。已保留的历史和本轮原生历史在消息 ID、顺序和内容上衔接时才补回。收到历史修订或失去重叠时从本轮原生输入重建。最多保留 24 个窗口，每个窗口限 12 MiB，总计限 96 MiB，卸载时清空。独立辅助调用使用本次逻辑请求 ID。

Planner 将本轮原生的延迟工具提示放在固定规则后，提示随已授权工具变化而更新。Planner 的真实消息附带原始发送时间，尾部 `[消息时间]` 表里的 `=` 表示该行日期和时区见同 ID 的 `sent_at`，相隔秒数、未知时间及无法合并的完整时间照常保留。工具调用、推理和结果沿用本轮原生链路。Replyer 的引用和补充要求放在聊天历史之后。历史后的相邻同角色纯文本补充合并发送，混合媒体沿用原样。

`wire_response.raw_data.qqbot_prefix_diagnostic` 记录同会话及阶段相邻 CPA 请求的相同 Item 数、字节数和首个变化的 Item 类型。统计从原生 Responses 客户端生成的出站输入计算，只保存指标。WorkBuddy 的付费命中率仍从账单取得。

插件按名称排列本轮已核准的工具。工具权限、原生动态工具发现及请求中的真实参数仍由框架决定。

首条公开回复送达前，Planner 按本轮源消息的发送者判断新补充，Replyer 按实际回复目标的发送者判断。其他群友的发言保留在完整上下文里，交给后续轮次。过期轮次合并约 0.4 秒内的连发，使用原生公开接口重新排队一次。`chat.reply_timing.planner_interrupt_max_consecutive_count` 设为 `0`，由插件统一处理打断。首条补等期间由 [`qqbot_reply_timing`](../qqbot_reply_timing/README.md) 核对实际回复目标。

带消息锚点的原生聊天答复在发送前再次检查是否过期。签到等插件指令答复走独立发送流程，也不计入普通聊天的首条送达。首条明确发送成功后，本轮后续分段和研究补充继续完成，新消息由下一轮处理。发送失败不关闭取消资格。已经提交到平台、结果未知的发送需要保留原状态。取消的模型请求返回 `cancelled`、空输出和未知用量。

路由配置与验证方法见[模型 API 路由](../../../docs/model-routing.md#workbuddy2api)。

## 共享识图缓存

四台使用 `data/shared/vlm_cache.sqlite3` 复用识图与表情识别结果。缓存只覆盖无聊天会话、无工具且带图片的请求。缓存键包含模型、输出格式、按原顺序归一化的文本和每张图片的字节摘要。数据库保存结果文本及租约，结果保留七天。

同一缓存键由先认领的实例请求模型，其他实例最多等待约 25 秒，再沿用原生请求。认领有效期约 60 秒。请求失败、取消或返回空正文时释放自己的认领。缓存命中使用原生输出结构，新增模型用量记为零。
