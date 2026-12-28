# Qunbot

Qunbot 是一个 QQ 群聊机器人后端，支持 OneBot v11 和 Milky。Qunbot 负责群聊上下文、模型调用、搜索、显式教学和回复发送。每个群可以继承全局配置，也可以单独指定人设、模型和每日预算。

当前包版本为 **0.9.1**。运行 `uv run --locked qunbot --version` 可查看本地版本号。

[部署 WebUI](#一条命令部署-webui) · [接入 QQ](#接入-qq) · [后台升级](#后台部署与升级) · [更新日志](CHANGELOG.md)

| 想做什么 | 从哪里开始 |
| --- | --- |
| 调整模型、群权限和预算 | [管理台手册](docs/ADMIN-UI.md) · [配置说明](docs/CONFIGURATION.md) · [配置示例](config/settings.example.toml) |
| 了解 Bot 能看到哪些图片和文件 | [当前媒体输入能力](#媒体输入) |
| 管理群简介、近期话题和成员印象 | [记忆配置](docs/CONFIGURATION.md#群画像与记忆)，默认关闭 |
| 预览定时消息、授权插件和查看投递回执 | [自动化消息](docs/AUTOMATION.md)，默认关闭。手动预览不会发到群里 |
| 检查安装 | [离线验证](#离线验证) · [合成回放](docs/SYNTHETIC-CASES.md) |

## 一条命令部署 WebUI

安装 uv 和 Python 3.12 或更高版本，下载并解压源码，在含 `pyproject.toml` 的目录执行以下命令。

```sh
uv run --locked qunbot admin deploy --instance data/my-agent
```

首次执行会按锁文件安装依赖、初始化实例、在终端显示管理密钥并启动后台 WebUI。保存密钥并打开命令输出的本地地址。再次执行会使用原实例和密钥。要先体验演示，可使用 `--instance data/demo --demo`。接入真实 QQ 时，按下文“接入 QQ”配置网关和模型凭据，然后在管理台点击“启动 Agent”。

## 前台运行演示

准备 Python 3.12 或更新版本及 uv，在仓库根目录执行以下命令。首次初始化会显示管理密钥，请保存以便登录。

```sh
uv sync --locked
uv run qunbot admin init --instance data/demo
uv run qunbot admin serve --instance data/demo --demo
```

Windows 安装完成后，可用仓库内的 `.\qunbot.cmd` 代替 `uv run qunbot`。启动器会使用本仓库虚拟环境中的命令。

打开 `http://127.0.0.1:8765`，登录后点击“启动 Agent”，在总览发起模拟请求。演示使用本地假模型，运行数据保存在 `data/demo`。以后使用同一实例只需执行 `admin serve`。退出管理服务可按 Ctrl+C。

## 后台部署与升级

对已初始化的实例执行 `admin start`，管理台会在后台运行。第一次启动后，登录 WebUI 并点击“启动 Agent”。下面以 Windows 正式实例为例，在仓库目录执行。

```powershell
.\qunbot.cmd admin start --instance data/production
```

升级到 0.8.0 前，请先备份实例数据库和配置。若旧版本启用过长期记忆且没有显式设置 `memory.db_path`，请核对[旧记忆库位置与恢复步骤](docs/CONFIGURATION.md#memory-recovery)。

**当前开发版的记忆行为。** 群简介只自动初始化一次，后续由管理员维护。话题用本地统计，成员印象在实际问答中通过工具按需更新。日常群聊不再触发定时模型提炼。设置 `memory.searches = 0` 可关闭对话中的记忆读写并保留群简介。锁定单个成员可阻止 Bot 改写该画像。详见[配置说明](docs/CONFIGURATION.md)。

更新代码并执行 `uv sync --locked` 后，用一条命令重启该实例。

```powershell
.\qunbot.cmd admin restart --instance data/production
```

重启会关闭旧管理服务，再从当前安装加载新版。运行中的 Agent 会自动启动，暂停回复的群机器人继续暂停，已停止的 Agent 保持停止。刷新 WebUI 后需要重新登录。`admin status` 查看后台服务状态，`admin stop` 正常关闭服务，两者都接受同一个 `--instance` 参数。

其他平台可用 `uv run qunbot` 代替 `.\qunbot.cmd`。在 `admin start` 后加 `--port 8766` 可指定端口，加 `--demo` 可使用模拟环境。后续启动和重启沿用实例上次使用的端口和模式。后台日志位于实例内的 `private/background/service.log`。

从旧版 `admin serve` 迁移时，先在 WebUI 停止 Agent，再退出原管理服务，随后用 `admin start` 启动同一实例并在 WebUI 恢复 Agent。现有配置、管理密钥和消息库继续使用。已经由系统服务或容器托管的部署可沿用原有重启方式。更改监听端口、切换模拟环境和排查启动失败的步骤见[管理台手册](docs/ADMIN-UI.md#后台部署与升级)。

## 接入 QQ

在同一台机器上启动 QQ 网关并登录机器人账号。在“运行策略 → QQ 与发送策略”选择接入协议，在“系统设置”中更新对应的管理型凭据。旧配置默认使用 OneBot。

| 协议 | 地址 | 令牌 |
| --- | --- | --- |
| OneBot v11（SnowLuma） | `SNOWLUMA_WS_URL`，正向 WebSocket 地址，例如 `ws://127.0.0.1:3001` | `SNOWLUMA_WS_TOKEN` |
| Milky（Yogurt） | `MILKY_HTTP_URL`，HTTP 根地址，例如 `http://127.0.0.1:3000`，有前缀时保留前缀 | `MILKY_ACCESS_TOKEN` |

1. 在 Qunbot 目录执行 `uv run qunbot admin init --instance data/my-agent`，保存终端显示的管理密钥。执行 `uv run qunbot admin serve --instance data/my-agent`，登录本地管理台。连接真实 QQ 时省略 `--demo`。
2. 在首次配置中填写机器人和主人 QQ 号。网关令牌只填值。使用 Milky 时保存草稿后可在“系统设置”测试连接，核对登录账号。
3. 配置回答、判断和备用模型及其供应商凭据，并按需配置搜索。保存并应用配置，点击“启动 Agent”，在总览确认网关已连接。正式模式的作者预设启用“发送群聊回复”。启动前检查访问规则，启动后在允许的群里直接 @ 机器人。

正常接入只需网关连接。需要额外从 SnowLuma 的消息库同步机器人自己的历史时，再设置 `serve.snowluma_db` 并开启 `serve.self_sync`。

需要机器人记得更早的群聊时，在“运行策略 → 群聊归档”开启归档（默认关闭；开启前告知群成员，聊天文字会保存数月）。回答时它可以搜索本群更早的发言。已有的 SnowLuma 历史可以一次导入，`archive stats` 查看各群条数，`archive clear` 按成员或日期清除：

```powershell
.\qunbot.cmd archive import --instance data/production --dry-run
.\qunbot.cmd archive import --instance data/production
```
分群人设、模型和预算在“群个性化”配置。详见[管理台手册](docs/ADMIN-UI.md)和[配置说明](docs/CONFIGURATION.md)。

无人值守前台运行可使用 `uv run qunbot --serve --settings data/my-agent/config-history`，由宿主的服务管理器处理进程重启。管理台模式和前台模式一次只运行一个引擎。`group-agent` 保留为兼容命令，Python 导入名为 `group_agent`。

## 媒体输入

| 群里的内容 | Bot 当前能读取的内容 |
| --- | --- |
| 提问或直接引用中的普通图片 | 直接附上 1–2 张。多图、合并转发和上下文图片可通过 [`read_images`](docs/CONFIGURATION.md) 按需查看。动图默认取首帧，按群开启后可查看多帧。 |
| QQ 头像 | 默认可按需查看提问人、提问中明确 @ 的成员、Bot 和本群头像。 |
| 图片出处 | 按群启用 DeepSeek 文字搜图、以图搜图及来源核对。核实截图内容可启用 Gemini 带图联网。 |
| QQ 视频、语音和群文件 | 按群开启后，Gemini 可读取提问及直接引用中的短视频、语音、PDF 和 Office 文件。B 站链接另行读取标题、简介、封面等信息。 |

除头像查看外，新增媒体能力默认关闭。见[分群授权](docs/CONFIGURATION.md#头像搜图和附件权限)和[工具预算](docs/CONFIGURATION.md#工具预算)。

## 离线验证

```sh
uv run qunbot config validate --settings config/settings.example.toml
uv run pytest -q -p no:cacheprovider
uv run python scripts/replay/run_cases.py tests/replay/cases --check
```

[40 条合成回放](docs/SYNTHETIC-CASES.md)覆盖触发、上下文、权限、预算和发送行为。单元与集成测试使用虚构数据。公平调度、发送结果不确定时的核对和无头浏览器读取是现有的三个预期失败项。

## 许可

Qunbot 采用 [Apache-2.0](LICENSE)。第三方组件及设计参考见[致谢](ACKNOWLEDGEMENTS.md)。
