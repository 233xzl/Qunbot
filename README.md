# Qunbot

Qunbot 是一个 QQ 群聊机器人后端，支持 OneBot v11 和 Milky。Qunbot 负责群聊上下文、模型调用、搜索、显式教学和回复发送。每个群可以继承全局配置，也可以单独指定人设、模型和每日预算。

当前包版本为 **0.8.1**。下载和升级步骤见下文，各版本变化见[更新日志](CHANGELOG.md)。运行 `uv run --locked qunbot --version` 可查看本地版本号。

- **[自动化消息](docs/AUTOMATION.md)** 默认关闭。管理台可编辑定时文字和插件任务，按群管理运行授权、查看筛选结果与投递回执。手动预览不会发到群里。正式任务可发送文字和图片，需分别开启 Agent 发送、自动化发送和任务正式模式。
- **[群画像与记忆](docs/GROUP-MEMORY.md)** 默认关闭。支持一次性生成群背景、管理员主动维护、近期话题、成员画像按需读取和本人即时纠错。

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

**已开启记忆的实例请留意行为变化。** 群背景首次生成后由管理员主动维护。回答模型可在本人明确自述或纠正时按需查档并更新画像。设置 `memory.searches = 0` 可关闭对话中的记忆读写，保留群简介和后台提炼。锁定单个成员可阻止后台和对话改写该画像。详见[配置说明](docs/CONFIGURATION.md)。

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

## 离线验证

```sh
uv run qunbot config validate --settings config/settings.example.toml
uv run pytest -q -p no:cacheprovider
uv run python scripts/replay/run_cases.py tests/replay/cases --check
```

[40 条合成回放](docs/SYNTHETIC-CASES.md)覆盖触发、上下文、权限、预算和发送行为。单元与集成测试使用虚构数据。公平调度、发送结果不确定时的核对和无头浏览器读取是现有的三个预期失败项。

## 许可

Qunbot 采用 [Apache-2.0](LICENSE)。第三方组件及设计参考见[致谢](ACKNOWLEDGEMENTS.md)。
