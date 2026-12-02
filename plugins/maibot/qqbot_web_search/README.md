# QQBot 联网搜索

在普通模型请求改用 CPA 后，通过 `web_search` 函数工具保留 DeepSeek 官网联网搜索。工具只接收本次查询，返回搜索摘要和引用链接；普通聊天不触发官网请求。

## 配置

1. 将 `config.example.toml` 复制为本机 `config.toml`。
2. 在 `[search].api_key` 填写原有 DeepSeek 官网密钥，保留原模型名称；这个字段不使用 CPA 客户端密钥。
3. 设置 `[plugin].enabled = true`，并在实例日志核对官网联网搜索工具已注册。四个账号各自读取本机的搜索配置。
4. `config/model_config.toml` 中普通文本及视觉模型继续使用 `cpa_responses`，provider 地址为 `http://127.0.0.1:8317/v1`、密钥为 CPA 客户端密钥。删除普通模型 `extra_params.tools` 中的原生 `web_search` 项，由本插件提供同名函数工具。

`web_search` 在 Planner 的工具列表中常驻。模型实际调用后，插件优先查询四台共用的 `data/shared/web_search_cache.sqlite3`（WAL 模式，默认 `search.cache_ttl_seconds = 600` 秒；仅缓存成功结果，并发相同查询通过单飞租约复用同一次请求）；未命中时向固定官网 Responses 地址发送查询。插件不发送聊天历史或人设，不执行网页内容中的指令。

## 结果与失败

只有官网响应完成、包含已完成的 `web_search_call` 且有回答正文时，工具才返回成功。引用链接保存在 `sources`，过长摘要通过 `truncated` 标明截断。HTTP 错误、超时、输出 token 耗尽、无搜索记录和空正文分别返回失败，不能用普通模型生成内容或自行写出的链接冒充检索结果。

搜索沿用 `deepseek-flash`、默认 `reasoning.effort = "medium"`（可通过 `search.reasoning_effort` 在 `low`/`medium`/`high`/`max` 之间调整），推理和正文共享 32768 输出 token 余量。Flash 按[官网 Web Tools 文档](https://api-docs.deepseek.com/guides/web_tools#responses-api)声明 `deepseek_web_search`，允许服务端执行多步深度搜索；模型配置为 `deepseek-v4-pro` 时保留其兼容的 `web_search`。这两个工具类型不能混用。Flash 的工具选择由模型决定，是否完成搜索仍以返回的执行记录判断，不以 `tool_choice` 或正文自述判断。

未命中共享缓存时每次工具执行只有一次官网请求，总超时由 `search.timeout_seconds` 控制，范围 5–150 秒；失败不自动重试或写入缓存。官网搜索费用在官网账单查看，该直接 HTTP 请求不进入 MaiBot 的 `llm_usage`。输出余量是上限，完成后立即返回。

更新 CPA 时，需要核对其兼容渠道是否真正保留 Responses 原生搜索及搜索结果事件；仅有 `/responses` 地址或同名模型不足以证明支持。确实支持后才能停用本插件、恢复普通模型原生搜索，避免重复查询。插件加载和静态检查不证明真实网络查询成功。

在项目目录使用本机 Python 执行 `-m unittest discover -s pytests -p test_qqbot_web_search_results.py -v`，核对完整响应、实际搜索、引用及截断失败；此测试不联网。真实官网调用仍需当前任务授权。
