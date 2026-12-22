# NegiQhook 离线审计与 OneBot 掉线告警

2026-12-22 检查 [negichan/NegiQhook 85269455](https://github.com/negichan/NegiQhook/tree/85269455)。云栖和蓝铃已部署 MaiBot 侧告警，继续使用 NapCat。NegiQhook 只做 JS 定制与离线验证，未构建原生组件，未安装或启动独立 QQ。现有 `napcat/` 和账号登录态原样保留。蓝铃实机测试仍需批准。

## 隐私与安全结论

源码归档 SHA-256 为 `cd04c758ab61174fb94138721fa6b11baf8f403e6578d668cd6a86dca529f807`。在 116 个文件中逐文件扫描了外部地址、网络调用、进程和主机标识、授权、日志和子进程调用，并针对下表路径复读关键代码。文件清单与命中行保存在本地 `.codex/tmp/negi-85269455/file-audit.json`。静态扫描无法覆盖所有间接调用、运行时配置、实际编译结果或腾讯客户端内部行为。

未在该快照发现强制第三方账号绑定、外部协议签名服务、未经授权向开发者上传消息或图片、向第三方发送主机或进程清单的明确实现。不能承诺零采集、零外传。尤其要注意本机日志会接触聊天正文和登录二维码。

| 源码位置 | 已核实的数据流及限制 |
|---|---|
| `src/headless/app.main.js` 第 320–326、560–616 行 | 主机名进入 QQ 的 `deviceInfo.devName` 和 `loginService.initConfig.hostName`。QQ 获取设备信息后的处理范围未知。未见独立遥测上传。未指定数据路径时可能回退用户目录。 |
| `src/injector/main.cpp` 第 96–112、581–607 行，`src/hook/dllmain.cpp` 第 137–142、247–251 行 | 本机进程、模块和线程枚举，事件服务绑定回环。调试工具具有执行脚本的能力，不应授予生产实例控制权。 |
| `src/boot/dllmain.cpp`、`src/common/pipe_protocol.h`、`HANDBOOK.md` | 包含客户端完整性检查绕过、进程内执行及本地控制能力。未构建或执行这些组件，不提供部署入口。 |
| `tools/record_session.py` 第 64–74 行 | 可选诊断工具枚举进程并汇总项目进程数量及内存，本轮未运行。 |
| `scripts/proto_bridge.js` 第 593、2821 行 | 回环连接，本机调用 QQ 的消息服务。源码没有提供 QQ 内部签名路径的完整证明。 |
| `scripts/qq_fetch_client.js` 第 58–63、326、371、603–636 行 | 腾讯版本、下载地址签发、可选 GitHub 镜像及 npm 元数据。安装包地址签发与聊天协议签名是两件事。未运行该下载器。 |
| `qqproto/lib/network-config.js`、`protocols/onebot11/network`、`protocols/satori` | 可主动向配置的 HTTP/WS 目标发送事件。本次生成的配置只含本机正向 WS，关闭 Satori，不含主动上报地址。正式启用前还须校验本机访问令牌、调试台与所有实际生效监听。 |
| `qqproto/lib/image-source.js`、`file-source.js`、`media-urls.js`、网页资源 | 支持本机路径、Base64、按输入地址获取媒体、腾讯图片与头像。动态 URL 不限于静态域名，不能把外部链接当可信本机路径。 |
| `qqproto/index.js` 第 1108–1117 行、`qqproto/lib/log.js` 第 3–34 行 | 调试输出包含发送者、群和原文，调试页监听器先于控制台级别过滤。仅降低日志级别不能保证不记录正文。 |
| `src/headless/app.main.js` 第 258–277、444–458 行 | 二维码图片和链接会进入本机文件或日志，扫码失败分支存在自动再取码。仅观察日志无法保证第二次取码前拦截。 |

## JS 定制与验证范围

上表记录原始快照。`negiqhook/customize.cjs` 从 `.codex/tmp/negi-85269455/NegiQhook-85269455/` 读取已审计快照，对四个改动文件核对原始 SHA-256，再在 `negiqhook/source/` 生成 JS 副本。该目录不进 Git，不包含完整发行包。遇到不同的已有文件时停止，避免覆盖本地修改。离线复核命令为 `node negiqhook/customize.cjs` 和 `node negiqhook/offline.test.cjs`。测试使用临时文件、模拟服务和抽取的登录回调，不加载 QQ 入口。

- `login-guard.cjs` 要求显式账号。取码前独占创建 `.pending`，重复请求、重复图片、超时或失败会停止当前 JS 宿主，在 `negiqhook/data/login-pause/` 写入 `<QQ>.txt`。15 分钟内拒绝启动，过期不会自动发起登录。异常退出遗留的额度在下次启动时触发暂停。账号不符、强制下线、受限和无法确认的快速登录失败另写 `.blocked`，需人工核查。普通断网仍由原客户端恢复。保护范围限于定制 JS 收到的事件，客户端内部行为和外部启动器尚未实测。
- 首张二维码 PNG 暂存于本机，成功或停止时清除。普通事件调试日志不再输出昵称、聊天正文或二维码链接。原始事件仍交给业务处理，调试页面及外层控制台仍需单独保护。
- `media.cjs` 只从当前消息缓存中匹配媒体，不按调用方传入的路径读取。图片复用上游原图恢复逻辑。缩略图、歧义、大小或摘要不符会报错。`get_record` 可返回已落盘的 WAV、AMR、SILK 原始数据，无法将 SILK 或 AMR 转成 MaiBot 默认要求的 WAV。两项均限制为 30 MiB。
- 私聊绝对路径 PDF 上限单独提高到 100 MiB。测试用模拟发送出口验证边界，未实际发送加密文档。群文件和其他文件仍受原有上限约束。

## 客户端与隔离

`qqproto/lib/compat.js` 第 18–30 行列出的 Windows x64 构建是 `9.9.36-53644` 和 `9.9.36-53489`。`9.9.37-54395` 只有部分样本，现有 `9.9.33-52230` 与腾讯 12 月 16 日发布的 `9.9.38` 均未列入默认已验证表。

仅接受[腾讯官方下载信息](https://qq-web.cdn-go.cn/im.qq.com_new/latest/rainbow/pcConfig.json)中的 Windows x64 包或具有可追溯腾讯来源的同构建本地包。验证 HTTPS 来源、Authenticode 有效链和腾讯发布者、SHA-256、PE x64、完整构建号与包内版本信息一致后才可评估。记录散列不能替代验证发行者。2026-12-22 腾讯下载主配置和备用配置均返回 HTTP 200，仅给出 Windows 9.9.38。该版 x64 官方链接签发后范围请求返回 HTTP 206，总大小 334965928 字节。`https://qqdl.gtimg.cn/qqfile/QQNTV2/9.9.36/release/` 目录返回 HTTP 403。两个旧构建均缺少具体发布路径和文件名，不能据目录响应断言下架，未取得目标安装包或执行验签。禁止使用桌面 QQ、复用旧登录态、放开未验证版本或修改现有 NapCat 目录。

`negiqhook/prepare.py` 只读 `napcat/accounts.json`，在被忽略的 `negiqhook/offline/` 生成四个规划文件。每个文件都标明 `loginEnabled=false`，只有 `network` 子对象属于上游网络配置。面板与 WS 按账号分别保留 6101–6104、6201–6204，profile、QQ 数据、用户数据和媒体目录各自独立。生成文件不产生监听，也不具有启动能力。

`negiqhook/login_policy.py` 将取码额度保存在独立 SQLite。短时网络中断允许恢复，取第二张码前返回停止决定，写入 15 分钟暂停标志，期满需要人工恢复。被踢或受限制后持续阻止恢复。此 Python 策略只用于独立模拟。JS 定制层使用自己的文件标志，与 Python 模拟库没有共享取码额度。

## 上游原版 OneBot 11 业务核对

依据 `qqproto/protocols/onebot11/{actions,events,segments}.js`、`qqproto/lib/{file-source,native-file}.js` 和本项目 `plugins/maibot` 调用点。表内的支持只表示有对应静态实现，不代表 QQ 已接受操作。

| 调用方 | 已有实现 | 差异与缺口 |
|---|---|---|
| `napcat_adapter` | 正向 WS、Bearer、echo、心跳、`get_status`、`get_login_info`、`get_version_info`、`get_stranger_info`、`get_friend_list`、`get_group_list`、`get_group_member_list`、`send_msg`、`send_group_msg`、`send_private_msg`、`delete_msg` | `offline` 与 `bot_offline` 都进入健康监控。新旧消息 ID 表不互通。群信息未见 `group_all_shut`，不能据此确认全体解禁。 |
| `qqbot_comic` | `get_friend_list`、`upload_private_file`、`send_private_msg` | 支持路径与文件名。默认文件上限 64 MiB，须核对分片大小。 |
| `qqbot_artifact` | `get_group_root_files`、`get_group_files_by_folder`、`create_group_file_folder`、`upload_group_file`、`get_file`、`get_group_msg_history`、`send_group_msg` | `delete_group_file` 对应 `del_group_file`。上传支持 `folder_id`，回执含文件及消息 ID，仍须验证非空。历史来自本地缓存。超过 64 MiB 的发布、同名旧件删除和缺回执重试均不能直接放行。 |
| `qqbot_poke` | `notify.poke`、`send_poke`、`group_poke`、`friend_poke`、`send_like`、`get_group_member_info`、`set_group_ban` | 成员禁言剩余秒数转为到期时间。 |
| `qqbot_visual`、`qqbot_draw` | `get_msg`、`get_file`、`get_group_file_url`、`get_private_file_url`、`get_forward_msg`、群文件目录 | `get_image`、`get_record` 无同名动作。图片 URL、语音、可靠媒体恢复和 64–150 MiB 视频尚未通过。不能以空占位替代。 |
| `qqbot_group` | `group_increase`、好友与群请求、`set_friend_add_request`、`set_group_add_request`、`get_group_info`、群文件清单、禁言与欢迎文本 | 保留 flag 与现有欢迎逻辑。仍需验证通知字段、群禁言事件、成员权限和群文件归属。 |
| `qqbot_meme`、`qqbot_lolicon`、`qqbot_reread` | 标准群聊与私聊消息、图片或纯文本段 | 保留现有复读规则及共享认领。图片、引用与自发消息去重需实机复核。 |
| 日记扩展 | 未确认 `get_cookies` 等价实现 | `fetch_cookie` 明确列入拒绝列表，不能视为兼容。 |

`napcat_server.provider` 默认 `napcat`，只在显式选择 `negiqhook` 时转换动作名、合并转发节点和成员禁言字段。`onebot.py` 集中定义映射。无自动重试写操作，无切换运行配置。

## 跨实例告警

部署后只有清单内实例、回环地址、匹配的端口和连接标识才启动监控。`health.py` 在消息过滤前读取在线心跳和下线通知。每 5 秒检查共享 `data/shared/bot_health.sqlite3` 及两套协议的 `data/login-pause/<QQ>.txt`，只接收 15 分钟内的有效暂停标志。失联 90 秒或连续离线达阈值才提醒，明确下线、被踢、受限或暂停在下一次轮询处理。框架消失时按最后在线时间标注，不推测封号。

幸存端只用本机 `qqbot_identity/config.toml` 的 `identity.owner_qq` 发送固定私聊，缺失或无效时不认领。使用 SQLite 写事务先认领，再发送。每轮只尝试一次，超时、进程崩溃或拒发可能漏报，避免盲发。收到稳定在线心跳 60 秒后重置，跨轮冷却 30 分钟。数据库仅保存目标、时间、状态分类、认领者和结果。没有健康发送端时不能即时送达。尚未部署过监控的实例无心跳基线，不能仅由旧暂停文件推断当前离线。超过阈值的计划停机也可能被识别为失联。

## 蓝铃审批前清单

1. 先解决可信 QQ 构建、语音转码、媒体恢复和群禁言缺口，核实单码保护与外层重启行为。当前禁止实机切换。
2. 后续单独批准后，先在隔离环境确认隐私与数据目录、账号身份、日志脱敏、每轮取码限制和停止条件，保留原协议回退路径。
3. 仅批准蓝铃后才考虑其专用窗口。核对 6103/6203 归属，同一账号不可双端并行。禁止全量启动，夜凛和风铃维持禁止登录，云栖保持原状。
4. 验收需单独确认真实私聊及测试群范围。先检查账号、心跳、断线与恢复，再核对原消息、图片、语音、转发、文件、回执、拍一拍、复读和欢迎。跨机器人告警至少需要一台已部署监控的在线同伴，仅测一台不能验证真实接力。
5. 身份异常、第二次取码、账户受限或回执不明时停止当次操作。不得自动重登或同时尝试旧协议登录。回退同样需确认。
