# CPA 会话透传

本地 Provider 插件通过 Planner、Replyer 的公开 Hook 取得真实会话 ID，并将其写入请求级 `x-opencode-session`，由 CPA 透传给 OpenCode Go。请求使用自身 UA，版本与插件发布版本一致。

启用 `config.toml` 的 `plugin.enabled`，把 `config/model_config.toml` 中指向 CPA 的生成 provider 的 `client_type` 改成 `cpa_responses`，然后重启 MaiBot。保留 provider 名称、地址、密钥及生成参数。发给 CPA 的模型标识使用 `qqbot-deepseek-flash`。夜凛启动允许表已包含本传输插件。

插件直接调用框架现有的 `OpenAIResponsesClient.get_response`，使用原生请求类型和序列化函数；工具、图像、推理、HTTP 重试与流式读取沿用该客户端。会话关联与原生回放项仅缓存在内存，卸载清空。没有聊天会话来源的独立辅助调用使用本次逻辑请求 ID。

首条公开回复送达前，Planner 按本轮源消息的发送者判断新补充，Replyer 按实际回复目标的发送者判断。其他群友的发言保留在完整上下文里，交给后续轮次。过期轮次合并约 0.4 秒内的连发，使用原生公开接口重新排队一次。`chat.reply_timing.planner_interrupt_max_consecutive_count` 设为 `0`，由插件统一处理打断。首条补等期间由 [`qqbot_reply_timing`](../qqbot_reply_timing/README.md) 核对实际回复目标。

带消息锚点的原生聊天答复在发送前再次检查是否过期。签到等插件指令答复走独立发送流程，也不计入普通聊天的首条送达。首条明确发送成功后，本轮后续分段和研究补充继续完成，新消息由下一轮处理。发送失败不关闭取消资格。已经提交到平台、结果未知的发送需要保留原状态。取消的模型请求返回 `cancelled`、空输出和未知用量。

RPC 和框架源码均无需修改。模型路由与 CPA 同名渠道兜底见根工作区 [模型 API 路由](../../../docs/model-routing.md#opencode-go)。

## 共享识图缓存

四台使用 `data/shared/vlm_cache.sqlite3` 复用识图与表情识别结果。缓存只覆盖无聊天会话、无工具且带图片的请求。缓存键包含模型、输出格式、按原顺序归一化的文本和每张图片的字节摘要。数据库保存结果文本及租约，结果保留七天。

同一缓存键由先认领的实例请求模型，其他实例最多等待约 25 秒，再沿用原生请求。认领有效期约 60 秒。请求失败、取消或返回空正文时释放自己的认领。缓存命中使用原生输出结构，新增模型用量记为零。
