# NapCat 账号项目

本目录由 qqbot 根仓库管理，负责账号清单中各 QQ 账号的 NapCat/OneBot 接入，不属于 AstrBot 或 MaiBot。

## 可提交内容

- `accounts.json`：账号名称、QQ、固定 OneBot 端口、连接方向和当前框架归属。
- `scripts/configure-account.ps1`：把账号清单落实到本机 OneBot 配置，并部署本地社交请求插件。
- `scripts/ensure-account.ps1`：按账号确保配置、内置插件、进程和端口 ready。
- `scripts/hide-account-windows.ps1`：连接完成后只隐藏精确账号进程树拥有的窗口。
- `scripts/start-account.ps1`：读取项目内选版清单，通过官方 NapCat 引导程序启动独立 QQ。
- `scripts/ensure-builtin-plugin.ps1`：校验或恢复官方内置插件。
- `scripts/ensure-social-plugin.ps1`：部署并启用 `plugins/napcat-plugin-qqbot-social/`，从账号清单生成仅使用 NapCat 的账号集合。
- `scripts/update.ps1`：更新 NapCat 最新稳定 Release，再选择该 Release 支持且能够取得的尽可能新 Windows x64 QQ 完整构建。
- `scripts/qq-runtime.ps1`、`scripts/update-qq.ps1`、`scripts/update-runtime.ps1`：共用的选版读取、QQ 安装包准备与更新事务支持。

## 本机运行态

`onekey/` 和 `data/` 被根 `.gitignore` 排除：

- `onekey/` 保存 NapCat 程序包、QQ 登录态、缓存和 `onebot11_<QQ>.json` 实际配置。
- `data/` 保存账号日志、快速登录标记、下载、归档和更新状态。

这些目录可能包含 token、登录态和日志，不得强制加入 Git。更新器替换 OneKey 包后会迁移已有账号配置，并重新按 `accounts.json` 校正连接方向和端口。

机器人使用 `onekey/napcat/` 和 `onekey/qq/<完整构建>-x64/` 中的官方程序包；`onekey/qq-runtime.json` 记录当前配对版本。`start-account.ps1` 只读取该清单，不再通过注册表查找桌面 QQ。桌面 QQ 的安装和自动升级与机器人选版分开。各账号仍使用原有登录态和独立进程，不复制其他账号的聊天数据。

启动前核对 QQ 的 `versions/config.json`、包内 `package.json` 和清单中的完整构建、架构、NapCat 版本；账号运行期间保持 QQ 选版文件的共享只读句柄，阻止内置热更新替换该文件。版本漂移或首次尚未准备独立 QQ 时停止启动，并提示执行配对更新。QQ 数字签名有效只证明文件签名通过，不能证明该构建支持 NapCat 协议 Hook。

## NapCat 与独立 QQ 更新

根 `scripts/update-all.ps1` 和自动计划均调用同一个 `napcat/scripts/update.ps1`。更新器查询 NapCat 最新稳定 Release，读取该 Release 的 `packages/napcat-core/external/napi2native.json`，在可取得的候选中按完整版本从新到旧准备，选择首个通过校验的受支持 Windows x64 QQ 构建。NapCat 已是最新时仍检查独立 QQ。

QQ 候选来自已有独立运行包、`data/downloads/QQ*.exe` 缓存、QQ 官网当前下载地址，以及同一 NapCat Release 的官方 OneKey 包提供的腾讯下载地址。OneKey 安装器只用于读取明确的下载地址，不执行安装器。官网当前包不受支持、较新候选无法取得或准备失败时，继续选择下一候选；已有可用版本可以复用。

先核验并准备两个程序包，再停止本项目所属账号进程，按 NapCat → 独立 QQ 选择的顺序激活。NapCat 归档校验官方 Release 的大小和 SHA-256；QQ 校验腾讯数字签名、完整版本、解包后构建与架构，仅解包到项目目录。解包器取自同一官方 OneKey Release 并核验归档。旧程序包、账号配置、插件和登录数据保留。

所有兼容候选均无法准备或发布元数据异常时，在停止机器人之前报错，保留当前组合。可以把未修改且带有效腾讯签名的 Windows x64 QQ 完整安装包放入 `napcat/data/downloads/`（文件名以 `QQ` 开头、扩展名 `.exe`），更新器会按实际完整构建参与选版。

手动更新：

```powershell
.\napcat\scripts\update.ps1 -AssumeYes
```

激活失败时先恢复 NapCat 和 QQ 选择，再按需恢复原有机器人；激活成功且需要生效时复用根入口恢复清单中 `autoStart=true` 的账号，保留健康 NapCat 登录态，并检查 ready、OneBot 连接及本轮原生协议 Hook 日志。一次启动失败后记录状态和日志，不反复重启。激活中断或失败时先核对 `data/updates/napcat.json` 与 `data/logs/updates/`，再手动重跑更新入口。

更新只在人工确认后执行，没有定时计划。替换 NapCat 或独立 QQ 会让所有账号重新登录，属于最容易触发 QQ 异常登录判定的操作，不做后台自动重试。

## 自动同意请求

现行账号的好友申请、机器人入群邀请和成员加群申请由各自 MaiBot 的 `napcat_adapter` 接入层处理。未绑定框架的账号才使用 `napcat-plugin-qqbot-social`。

`configure-account.ps1` 会把本地插件复制到实际 NapCat 插件目录并启用；账号启动和更新入口均调用该配置步骤。仅使用 NapCat 的账号在下一次启动时加载该插件；现有进程需要重新加载插件或重启对应 NapCat。申请处理不发送聊天消息，失败写入各自运行日志。

## 固定端口

- 云栖 `1443944862`：forward server `127.0.0.1:6201`，面板 6101
- 夜凛 `2629227874`：forward server `127.0.0.1:6202`，面板 6102
- 蓝铃 `3600812036`：forward server `127.0.0.1:6203`，面板 6103
- 风铃 `3056830689`：forward server `127.0.0.1:6204`，面板 6104

四个账号的面板端口由 `accounts.json` 的 `napcatWebuiPort` 维护，`configure-account.ps1` 在启动前写入共享 `webui.json`；不要手工改面板端口。NapCat 面板共用同一 token，按账号端口访问 `http://127.0.0.1:<面板端口>/webui`。

根入口日常使用 `all/yunqi/yelin/lanling/fengling`，`all` 自动管理清单中 `autoStart=true` 的账号。注销账号 `3109326090` 已移出清单。单独维护风铃的 NapCat 时可在 Windows PowerShell 中运行：

```powershell
.\scripts\ensure-account.ps1 -Target fengling
```

首次登录或登录态失效时，优先使用密码回退登录，未配置密码的账号仍回退到二维码登录。`ensure-account.ps1` 先读取当前账号运行日志；已在线且连接就绪的账号直接复用。其他账号进入共用登录队列，等待当前账号完成登录；已有进程需要重新登录时也会进入队列。检测到 QQ 离线、退出、登录错误，或二维码超过三分钟没有刷新时，只重建该账号一次。新实例再次失败时明确报错，不继续重启。OneBot 端口存在不能覆盖日志中明确的离线、登录失败或待扫码状态。快速登录成功标记位于 `data/quick-login/<QQ>.ready`，只属于本机。

### 密码登录配置

本机密码配置文件位于 `napcat/data/login-passwords.json`（在 `napcat/data/` 下，已被 `.gitignore` 忽略，**切勿提交到 Git**）。`start-account.ps1` 会在启动对应账号时读取该文件，在内存中计算 UTF-8 32 位小写 MD5，仅通过子进程环境变量 `NAPCAT_QUICK_PASSWORD_MD5` 传给 NapCat（不写入命令行参数，也不打印到日志）。

支持按 QQ 号或 `target` 名填写，空字符串表示该账号暂不启用密码登录：

```json
{
  "1443944862": "明文密码（启动时在内存中转 MD5）",
  "2629227874": { "password": "明文密码" },
  "3600812036": { "passwordMd5": "32位十六进制MD5" },
  "3056830689": ""
}
```

- **登录顺序**：先复用本地快速登录态；快速登录失败或无历史记录时，自动使用已配置的密码回退登录。
- **验证码 / 新设备验证**：若 QQ 要求滑块验证码或新设备/异常设备验证，`ensure-account.ps1` 会暂停超时计时并在窗口内打印该账号的 NapCat WebUI 地址（`http://127.0.0.1:<6101~6104>/webui`），在浏览器完成验证后自动继续启动。
- **扫码兜底**：若未配置密码或密码错误导致 NapCat 回退到二维码，仍严格遵守下述 1 张码风控限制。

扫码时请使用账号启动窗口里显示的二维码。每个账号只显示 1 张码：需要第二张码时，启动器立即停掉该账号并持续压住 NapCat 的自愈重启（连续 30 秒无进程才退出），同时写入 `data/login-pause/`，等人到齐后手动重新启动。`cache/qrcode.png` 由多个账号共用，已打开的图片不会自动更新，其他账号重新登录时也可能覆盖它。等待扫码期间不要重复启动。

日常使用根工作区的 [五个启动入口](../README.md#启动)。登录窗口在账号 OneBot 就绪后自动收起。NapCat 本体继续在后台运行，主控与账号窗口的启动日志见 `logs/startup/`，NapCat 原始日志见 `napcat/data/logs/accounts/<Target>/`。
