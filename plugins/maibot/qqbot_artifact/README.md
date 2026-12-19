# QQBot 本地产物发布

MaiBot 插件，为本机发布产物到 QQ 群提供接口：

- `GET /healthz`
- `GET /admin/api/artifacts/group-files?group_id=<群号>&folder_id=<文件夹ID>`：读取目标目录的文件 ID、名称及大小，查询上限 30 秒，最多读取 10000 项，达到上限则报错，避免将截断列表当作完整结果。名称/大小相同不等于内容哈希相同。
- `POST /admin/api/artifacts/group-file-download`：仅接受本机 JSON `{"file_id": "最新目录返回的32位十六进制ID"}`，调用 NapCat 的 `get_file`，通过 QQ 原生文件下载进入本机缓存，不依赖 PacketBackend。成功返回 `file_id` 和 `file_path`；调用方复制到资料目录，并核对目录中的文件大小及本地 SHA-256。只接受目录ID，不接受路径或URL；ID已关联账号可访问的文件及所属会话，不另传群号。下载上限 900 秒，同时受 `publishing.api_timeout_seconds` 限制；客户端应留出额外超时余量。超时先核对缓存，失效ID重新查询列表。缓存路径不写日志，响应禁止缓存。
- `POST /admin/api/artifacts/publish-local`
- `POST /admin/api/artifacts/group-folders`：本机 JSON `{"group_id": 319567534, "folder_name": "目标目录"}` 显式创建或复用同名目录，返回该目录 ID 和名称；重名不能唯一匹配则失败。仅在用户指定目录需创建时调用，普通上传不会创建目录。超时或失败先 GET 查询结果，不盲目重试。
- `GET /admin/api/artifacts/group-folders?group_id=<群号>`：只返回群文件夹的 ID 和名称，不返回文件或成员资料；查询上限 30 秒。

接口只监听回环地址。`listener.account_self_id` 与 `listener.owner_self_id` 相同时才启动，从而让多 MaiBot 实例中只有指定账号占用 8080。端口被占用或监听失败会让插件加载失败，不会把失败误报为 ready。

## 正式命令

在 qqbot 仓库根目录执行一次 `uv tool install ./tools/qqbot-cli` 注册 `qqbot`。命令使用云栖的本机服务，从任意目录调用。业务项目只负责生成 ZIP 或 APK，统一使用正式命令，禁止自行编写上传脚本。

```powershell
qqbot publish A.zip B.zip --group 123456789 --folder "测试包"
qqbot publish app.apk --group 123456789 --folder / --message "本次更新说明"
```

每次必须明确填写一次 `--group` 和 `--folder`。文件夹接受已有名称、ID 或 `/`（群根目录）。空值、重名或查无目录都会停止。命令只查询已有目录，不创建目录，也不推断群号。按群号、目录 ID、文件名及 SHA-256 核对回执。请求超时后先检查群文件和通知。

`publish-local` 接收 `files`（非空路径列表或文件对象列表）、`group_id`、`folder_id` 和可选 `message`。文件支持 Windows 和 WSL 路径。保留旧客户端逐文件 `targets` 的请求格式；批次目标与文件目标互斥。服务端独立计算文件和内容哈希，校验传入的哈希及可选时间戳。

所有文件都通过校验后，服务在共享 `local_artifacts/.publish.lock` 上串行发布。内容 hash 与服务端状态一致时不删除、不上传、不发重复通知；新内容先完成最终文件哈希复核，再只删除同名且 uploader 等于当前 bot 的旧群文件。Windows 盘符路径直接交给 NapCat，WSL 下的 `/mnt/<drive>` 路径先转换为 Windows 盘符路径。其余可读路径通过 `base64://` 传递。全部文件处理完成后统一发送说明。上传成功但说明失败时保存 `notice_sent=false`，相同请求重试只补说明而不重复上传。状态继续兼容旧 `local_artifacts/<group>/<name-hash>.json`。

`--message` 非空时，每个目标群只发一次自定义内容。旧客户端的文件 `message` 也按整批处理，多份不同说明会被拒绝。未指定说明时，服务从文件所在目录向上寻找 `.git`，按群和工作树分组，每组引用一个文件、发送一条消息。各仓库分别读取本地最新提交，按 UTF-8 解码，显示分支、短提交号、标题和编号正文。客户端的 `commit_subject`、`commit_detail` 等 Git 字段不再作为文案来源。仓库读取异常时上传前报错；非仓库文件只上传。内容未变且没有待补通知时保持静默。

旧版 `targets` 文件条目可选 `folder_id` 字符串，省略、空白或 `/` 表示最外层，其余值为该群已有文件夹 ID。ID 可从 `get_group_root_files` 响应的 `folders[].folder_id` 取得；不同群的目录 ID 不通用，向不同目录发布时分别填写文件条目。插件在任何删除或上传前确认目标文件夹存在；错误时失败，不自动创建或回退根目录。上传和同名旧文件清理只作用于选定目录，切换目录不会搬迁或删除原目录文件。

服务端状态按群、目录和文件名隔离；根目录继续兼容旧路径，子目录增加 `folders/<folder-id-hash>/`。通知待发状态也携带目录，补发通知不会写入其他目录缓存。响应的 `uploaded`、`deleted`、`skipped` 均包含 `folder_id`（根目录为空字符串）；子目录上传未返回文件消息 ID 时不从同名历史消息推断引用。

zip 和 APK 均受文件大小、条目数和解压总量限制，不解压到磁盘，不接受加密归档。`publishing.api_timeout_seconds` 为 NapCat 群文件动作提供显式有限的插件 RPC 边界，默认 900 秒，用于大文件上传；HTTP 客户端仍应设置自己的有限超时。日志只记录动作与错误类型，不记录请求体、构建内容或凭据。插件不响应聊天命令，也不读取 QQ 登录态、私聊、token 或运行日志。

示例配置位于 `config.example.toml`。实际 `config.toml` 被 Git 忽略。本插件由云栖的 MaiBot 独占部署并监听 `127.0.0.1:8080`。

## 一代模组同步

`POST /admin/api/artifacts/shapez1-mods` 提供与 AstrBot 相同的本机合同：目标固定为群 `1163635014` 的现有文件夹 `s1-MOD-官方模组网站`，按名称唯一解析。当前包请求包含 `id`、`file_id`、`path`、`name`（模组名_版本.zip）、`sha256`；废弃请求为 `{"id": 模组ID, "retired": true}`。成功响应返回目标标识及 `uploaded`、`skipped`、`deleted` 数量。

`shapez_mods.ShapezModPublisher` 通过 SDK 的 NapCat 文件 API 调用协议端，仅接收 ShapezToolkit 模组 downloads 目录内不超过 64 MiB 的 ZIP，独立校验 SHA-256。运行态 `shapez1_mods` 按账号、群、目录和模组 ID 记录远端文件；列表最多读取 10000 项，达到上限则停止。NapCat 列表 ID 是临时值，长期记录使用名称、大小、上传时间和上传账号组成的唯一特征；上传前核对本地 SHA-256 并保存目录基线，取得成功上传回执后，新版须唯一匹配新增条目的名称、大小和上传账号，才使用当轮查询的 ID 删除已跟踪的旧版，再查目录确认删除结果。首次不接管人工文件。上传结果不确定时保留 pending：有成功回执时重跑继续确认，没有回执时须核对现场，不自动重传，删除失败保留待删记录，不额外发送公告。更新与仅发布入口由 ShapezToolkit 的 `mods update` / `mods publish` 提供。
