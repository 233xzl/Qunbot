# 统一配置层

2026-11-17。配置入口为 `load_settings` / `load_bundle`，文件、CLI、回放和后续 Web 表单共用现有语义校验。`Settings` 是有效配置，内含不可变映射；`ConfigBundle` 保留配置源、内容摘要和解析结果。没有另建配置数据库。

## 配置来源与生效

优先级：内置默认 → TOML / 提示词资源 → 显式 CLI 覆盖。`config effective` 显示有效值和来源；未传 CLI 参数不覆盖文件。凭据按引用选取来源，不隐式用环境变量替代文件。

CLI 发布的版本在下次受控启动时采用。管理台支持在线应用，已入队的请求保留原有模型与提示词快照。暂停、撤权和发送前检查沿用现有实时控制。

三种版本含义：

- `schema_version`：文件格式版本，目前支持无版本的旧格式与版本 1。
- 发布修订号：版本目录 ID，用于并发发布和回滚。
- `config_revision`：有效配置与提示词内容的 SHA-256，记录在 run 诊断中；CLI 覆盖会改变该摘要。

## 字段与消费者

`group-agent config schema` 从现有 dataclass 和接受的字段集合生成字段清单，包含类型、默认值、生效方式和敏感标记。范围与跨字段约束由同一校验器执行。

| 配置域 | 内容与默认 | 实际消费者 |
| --- | --- | --- |
| `identity` | bot/owner、群与用户黑名单 | Admission / Intake / 发布前复查 |
| `automation` | 全局、插件、任务默认关闭。正式投递还要求 serve 和 automation 的 live_send 同时开启、任务 mode 为 live。`tasks.<id>.context_groups` 默认空，显式授权目标群的[群上下文](AUTOMATION.md#a7-群上下文)。[配置示例与时区](AUTOMATION.md#注册与配置) | ConfigService / AutomationHost，读取撤权发布后立即收紧，其余停启 Agent 后采用 |
| `agent` | 工具循环、必要判断、思考策略、同模型重试、`web_enabled=true` | `build_live_config`、LiveAgent、实时回放 |
| `connections` | 协议、地址、认证引用、Vertex 连接参数 | 合并到 ModelSpec，再交协议适配器 |
| `models` / `model_roles` | 型号、报价、超时、参数；answer/decision/fallback/memory | 生成、回退、熔断、记忆提炼、用量计价 |
| `web` | search/fetch 和备用；独立搜索、读取价格 | WebBackends / GeminiSearchClient |
| `prompts` | persona、evidence、reply_contract、decision、tool_decision、search 的文件路径 | `prompt_options`、模型调用、搜索客户端 |
| `budgets` | 总期限 120 秒、上下文上限 80 条、每日普通用户上限 ¥3 | Settings.limits / RunFlow / UsageLedger |
| `runtime` | 全局/用户并发 4/2、队列 32/4、3 搜 5 读 8 图、工具超时 25 秒、结束预留 30 秒、80%/100% 闸门；每群受理频率 `group_admit_max` / `group_admit_window_minutes`（默认不限、10 分钟，决定多少提问被回答）；发送限速 `group_min_interval_seconds` / `group_per_minute` / `account_per_minute`（同群间隔 2 秒、每群每分钟 10 条、账号所有群合计每分钟 20 条，只让已生成的消息排队顺延，不拒绝提问） | 调度、发送限速、工具预算、每日预算判断、受理频率 |
| `archive` | 群聊文字归档，默认关闭；保留 180 天，每次提问最多搜索 3 次、读取 5 次 | 消息入库、`archive.HistoryTools`、清理计划 |
| `memory` | 群背景画像、群成员画像与长期记忆，默认关闭；一次性群简介初始化、按需更新成员画像、`search_group_memory` 与 `get_member_profile` 检索 | `MemoryStore`、`MemoryExtractor`、LiveAgent 回答与管理台 |
| `session` | 群会话默认关闭。开启后默认以 10,000 token、闲置 20 分钟、段龄 120 分钟为换段条件。启用 recent 时热窗口内可到 16,000 token。每轮最多补入 40 条新群消息 | LiveAgent 回答请求、`session.SessionManager` |
| `collection` / `retention` | 采集、媒体下载；24 小时普通消息、7 天关联消息、2 GB 媒体 | MediaCollector / 清理计划与执行 |
| `serve` / `shadow` / `knowledge` | 数据路径、发送、自同步、失败回复、表情与主人控制 | 运行入口、各业务存储 |
| `billing` | 汇率、报价、免费查询周期、账号总账路径 | AccountBook / GoogleFreeQuota |
| `credentials` | file / env / managed 引用 | CredentialStore，仅在需要连接或显式管理时读取 |

预算达到 100% 后仍允许主人调用，故称普通用户预算上限。累计消费、预留、免费额度已用数、暂停与熔断状态属于运行状态，不参与配置发布或回滚。

### 工具预算

每次提问分别计算各项额度。查 2 次群历史、读 1 次命中前后文后，按默认值还可查历史 1 次、读历史 4 次，网页搜索仍有 3 次。随提问带入的近期群聊、引用、会话记录和群简介占用模型输入，不扣检索次数。

| 用途 | 配置与默认值 | 如何计数 |
| --- | --- | --- |
| 网页搜索 | `runtime.web_searches = 3` | 按后端尝试扣除。先用常规次数。常规次数刚好耗尽且主搜索失败或无来源时，`runtime.search_reserve = 1` 允许为同一问题多试一次备用后端。设为 0 关闭。一次 Flash 请求可能发起多条 Google 查询，查询费用单独核算。 |
| 网页读取 | `runtime.web_reads = 5` | 读取网页和 B 站视频资料共用。短链展开不另扣一次。 |
| 群聊历史 | `archive.searches = 3`、`archive.reads = 5` | `grep_group_history` 搜索归档，`read_group_history` 读取编号附近的原文。两项独立，搜索自带的邻句不扣读取次数。 |
| 记忆查阅 | `memory.searches = 3` | `get_member_profile` 和 `search_group_memory` 共用。更新已读成员画像另限每题成功 1 次。 |
| 工具读图 | `runtime.image_reads = 8` | `read_images` 每次最多指定 4 张，按成功加载的图片数扣除。首轮直附图片免扣，高清重读会扣。 |
| 长转发 | 代码固定 4 次 | `read_forward` 按成功读取的页数计。 |

**回答模型的共同上限。** 每次回答尝试最多 8 次模型请求、10 次函数调用。一次模型回复可以提出多个调用，最终回答占一次模型请求。前 3 轮各调用 2 次，随后 4 轮各调用 1 次，第 8 轮直接作答，正好用完 10 次。一次函数调用内部的后端回退和 Google 查询不额外扣函数次数，实际发生的请求分别计费。

第 8 轮、函数额度用完、工具全部耗尽或剩余时间不足时，当前模型用已有材料回答。整批调用超额时，程序拒绝整批并回填各调用的结果，避免执行一半写入。单项额度用尽只关闭对应工具。本地循环触限不会触发备用模型。供应商异常仍按配置回退，新尝试独立计算 8/10，继续使用本题可复用的证据、剩余额度、总期限和费用上限。

同轮互不依赖的网络操作默认最多并发 3 个，`runtime.tool_concurrency` 可设 1–6，设为 1 时串行。相同请求共用一次实际查询，缓存命中免扣后端次数。历史查阅在本地执行，返回文字计入后续模型输入。群聊归档和记忆默认关闭。

### 头像、搜图和附件权限

新建和升级实例默认允许查看提问人、明确 @ 的成员、Bot 和本群头像。两项头像权限可以单独关闭。其余新增媒体能力默认关闭。在“群个性化”中启用目标群覆盖，或在配置中填写下列字段。开关使用整数 0 和 1，省略的字段继承全局 `[runtime]`。以下示例只给一个群开启搜图、带图查证和语音理解，保留文字回复。

```toml
[group_profiles."123456"]
enabled = true

[group_profiles."123456".runtime]
image_searches = 2
visual_search = 1
media_audio = 1
```

| 字段 | 默认值 | 作用 |
| --- | --- | --- |
| `avatar_self` | 1 | 用户提及头像时，允许通过 QQ 头像服务取本人头像供回答模型查看，计入读图额度。 |
| `avatar_others` | 1 | 可查看本题明确 @ 的成员、Bot 或本群头像。 |
| `image_searches`、`image_search_results` | 0、5 | 每题搜图 0–5 次，每次取 1–10 个候选。按群启用时建议先用 2 次。候选编号免费，查看候选扣读图额度。 |
| `send_search_image` | 0 | 用户明确要求发图时，允许随最终回答发送一张已查看的检索候选。 |
| `visual_search` | 0 | 允许向独立 Gemini 网页搜索代理提交指定图片，使用网页搜索次数。 |
| `media_audio`、`media_video` | 0、0 | 允许 Gemini 查看语音、音频和短视频。QQ SILK 解码为 WAV。 |
| `media_documents`、`media_gif` | 0、0 | 允许提交 PDF、Word、Excel、PowerPoint 文件或 GIF 的时间序列帧。PDF 最多 100 页，GIF 最多抽取 6 帧，每个动图扣一次读图额度。 |
| `media_max_mb` | 20 | 单文件下载和本题附件合计分别受此上限约束，范围 1–50 MB。 |
| `media_video_seconds`、`media_audio_seconds` | 60、180 | 视频和动图 1–600 秒，音频 1–1800 秒。 |

**检索路径。** 总联网开关、回答工具、群采集权限和正常预算均须可用。查看头像本身无需开启搜图。用户要求找图或查出处时，`image_search` 把必要文字或本题选定图片提交给 `[web]` 的 `image_search = "deepseek"` 后端。设为空字符串可全局停用。区域坐标限定搜索焦点，仍提交整张缩放图。候选可能来自转载页，可继续看图和读来源页。单次按 `web.price_per_call` 预留费用，明确空结果或已知 HTTP 错误不计检索费，超时按预留额估算。失败也占检索次数。

用户要求核实截图里的新闻或商品时，`web_search` 可将图片和问题提交给配置的 Google 主搜索模型。文字查询继续使用原主备路由。带图查询失败时不会自动把图片交给另一家服务。查看图片和附件产生的模型输入按实际用量计费。

**取件范围。** 附件来自本题或直接引用，须由网关提供可用的 QQ 下载地址或可解析的资源编号。OneBot 语音也可读取网关通过 get_record 返回的本地 WAV 缓存。取件失败、链接过期、格式超限或模型不支持时，Bot 会说明缺少材料。音视频和办公文件由当前 Gemini 端点按其支持的格式处理。历史文字检索不会触发附件上传。使用新增媒体工具的轮次不写入后续模型会话。关闭群采集、撤回相关消息或撤销授权会阻止继续使用该材料。

### 提问频率与群会话

**本群回答频率。** `runtime.group_admit_max` 设置滚动窗口内最多受理的提问数，填 0 表示不限。`group_admit_window_minutes` 设置窗口分钟数。群个性化可在 `group_profiles.<群号>.runtime` 中逐项覆盖。计数按本群已受理的提问计算，重启后从消息库延续。

以 10 次/10 分钟为例，第 10 条照常受理。从第 11 条起，每条新提问均收到“当前回答次数已达上限，预计 HH:mm:ss 恢复。”提示。被限流的提问和重复投递不占名额。主人的普通提问使用同一额度，控制命令仍可用。主人在本群发送 `#状态` 可查看上限、已用次数和更新时间。窗口满时同时显示最早恢复时刻，北京时间跨日会带日期。

启用处理表情时，已受理的提问使用配置的处理表情，限流提问使用 QQ “闭嘴”（编号 8）；若处理表情已设为 8，则限流用“困”（编号 25）。

**群会话。** 开启后，同一群的连续提问接在同一段多轮对话里：每次提问追加一轮，内容是上一轮之后的新群消息和本次提问；模型上一轮的回复原样保留。群友标签和 `#m<n>` 编号在一段内固定。回答发出（或在仅记录模式下记录）后才接入会话；失败、取消、未发送和备用模型的回答不接入。同时进行的提问从同一轮继续，只有最先发出的接入。撤回段内消息、屏蔽段内发言人、更换回答模型、人设或工具时开新段。会话保存在内存中，重启后重新开始。群个性化可在 `group_profiles.<群号>.session` 中覆盖 `enabled`、`idle_minutes` 等字段。

会话让回答口径更一致，也让供应商的隐式前缀缓存可以命中；但请求比无状态请求长，总费用通常会增加。以 Gemini 4 Hydrogen 为例，续接时上一轮请求除最后约 2k token 外可以命中缓存，缓存约 2–3 分钟后失效。

**本轮群聊材料。** 策略 C 在首轮补入同群可见的近期文字。先取 15 分钟内最多 20 条，符合条件的背景少于 8 条时放宽到 30 分钟。背景间隔达到 5 分钟时标注时间断点。续轮沿用段内消息编号，已展示的相关消息按编号引用，另补上一轮之后的消息。`session.max_new_messages` 限制额外补入的条数，设为零仍保留直接引用等关联材料。其他在途请求不作为背景。

群聊材料按消息 ID 合并。每轮上限取 `budgets.context_messages` 与 40 的较小值，降级时还受降级条数限制。文本按每个渲染字符约 1 token 估算，消息行合计最多 5,000，背景占其中最多 1,500。优先保留直接引用、纠正、原问题、回答及当前对象。长消息保留来源编号、首尾及与提问字面匹配的片段，缺口用“原文有删节”标识。再次明确引用同一条消息并指明关键词，可从仍可见的原文重新选段。当前提问、固定说明、模型历史、图片和工具结果另计。

**跨成员追问。** 无明确引用和新附件时，`group_continues` 从近 3 分钟的机器人回答及对应提问中找候选。短句承接、共同词项和中途换题影响选择。多组问答交叉时，仅凭“那个”等弱指代不指定对象。材料标注关联理由，由回答模型判断指代，必要时可澄清。所有成员仍共享本群的一条会话。

**群聊归档。** `archive.enabled` 开启后，群里每条聊天消息的文字另存一份（图片、表情、卡片、转发只记占位，单条最多 500 字），保留 `retention_days` 天（默认 180），与 `retention` 的消息保留规则互不影响。屏蔽用户、屏蔽群和关闭普通采集的群不归档；撤回的消息从归档删除。关闭归档后停止记录和检索，已有内容按保留期在清理时删除；要立即清除指定成员或日期之后的内容，使用 `qunbot archive clear --instance <实例> --group <群号> --user <QQ号>` 或 `--since YYYY-MM-DD`。群个性化可在 `group_profiles.<群号>.archive` 中覆盖 `enabled` 和 `retention_days`。

**主动查群历史。** 本群旧事、称呼或约定缺少依据时，提示主回答模型自行选词搜索。直接引用已足够时直接答。两项工具都限定本群和提问之前的可见记录，按当前屏蔽名单及保留期过滤，遮盖账号数字，区分成员原话与机器人旧答。

- `grep_group_history` 接收 1～5 个关键词，每词至少 2 字，可限定发言人和日期。默认 `match="auto"` 按命中词数、短语和时间排序，默认最多展示 8 条命中。剩余篇幅补每条前后各 1 条邻句，邻句可来自其他成员。显式 `all` 要求全部命中，`any` 要求任一命中，两者均按新到旧排列。
- `read_group_history` 用结果中的编号读原文，前后各默认 5 条、最多 10 条。编号可在同段续聊时沿用，换段后需重新搜索。若已有依据被撤回、清除、屏蔽或过期，旧会话失效。
- 每次历史结果最多 2,600 字符。历史和网页的搜索、读取分别计数，详见[工具预算](#工具预算)。

已有的 SnowLuma 历史可一次导入：`qunbot archive import --instance <实例>`（加 `--dry-run` 只统计）。导入经 SQLite 备份接口复制 SnowLuma 的 `messages.db`，在副本上读取，按群号和消息号去重，跳过未开启归档的群、屏蔽成员、超过保留期的消息和消息库中已记录为撤回的消息，运行中的服务不受影响。SnowLuma 不记录群消息撤回，Qunbot 开始记录之前被撤回的消息无法识别，导入后可用 `archive clear` 删除。

**连续对话接续。** `session.compaction` 默认为 `off`。上一轮达到 `max_tokens`（默认 10,000）或段龄超过 `max_age_minutes`（默认 120 分钟）时，下一轮重开。启用 `recent` 后，距上一轮不超过 `hot_seconds`（默认 180 秒）时按 `hard_max_tokens`（默认 16,000）判断，超过热窗口后恢复软阈值。实际硬阈值至少等于软阈值。这些数值用于判断下一轮是否换段，单次请求含图片和工具结果时可能更大。

启用 `recent` 后，因用量或段龄换段时由程序带入最近 `carry_turns` 轮（默认 3 轮）的提问、已发出的回答、引用与可用图片，沿用群友称呼和消息编号，无需额外模型调用。闲置超过 `idle_minutes`（默认 20 分钟）、段内消息失效或会话配置改变时重新开始。实例和群配置中显式指定的参数继续生效。

**合并转发。** 浅层内容直接展开，标出嵌套位置和转发内发言人。每题共用 4 个资源、60 个节点和 12,000 个正文字符的上限，最多展开至根以下两层。长文本段在正常工具模式下先给预览和本题编号。模型可用 `read_forward` 分页读取已取得的正文，每页默认 1,500 字符、最多 2,000 字符，每题最多成功读取 4 次。资源缺失或超限时标明缺口。

**按需读图（`read_images`）。** 提问或直接引用包含 1–2 张普通图片时，首轮直接附带在用户消息中；合并转发多图、上下文附图及卡片封面图仅编入图片编号清单，由回答模型按需调用 `read_images` 工具批量查看，单次请求最多工具读图 `runtime.image_reads` 张（默认 8，填 `0` 关闭，可在 `group_profiles.<群号>.runtime` 覆盖）。超长截图或开启高清模式时自动分段或放大尺寸。

**卡片、B 站链接与实名上下文。** 分享卡片支持通用 JSON 与 XML 结构解析并在合并转发中展开；B 站视频链接补充标签、分 P 标题、封面图与置顶/高赞热评线索，B 站非视频链接自动回退到网页读取。消息与归档保存成员群名片/昵称快照，提示词中按群友实名展示并对同群重名附加后缀区分，回复继续禁止输出真实 QQ 号。

### 群画像与记忆

**长期记忆与群画像（`[memory]`）。** 默认关闭。开启后在独立数据库 `memory.db_path`（默认 `data/memory/memory.sqlite3`）按群保存群背景画像（主题、群内黑话、氛围与人工备注）、群成员画像（常用称呼、偏好与印象）和群长期记忆条目。群简介只自动初始化一次。对于已开启记忆、采集和文字归档且没有群画像或审核记录的群，后台按 `interval_minutes`（默认 240 分钟）检查本地样本。近 30 天实时归档达到去重有效文字 300 条、5 人、3 个自然日后，分层抽取最多 120 条调用 `model_roles.memory`，未设时回退 `decision` 或 `answer`。初始化受 `daily_cost_cny` 限制。调用失败后在管理台手动重试。`min_messages` 仅为兼容旧配置保留，群聊消息量不再触发周期性模型请求。回答时 `<memory>` 只带生效的审核简介或原群画像概述，最多 300 字。`get_member_profile` 按会话成员代号查摘要和标签，单次最多 3 人。`search_group_memory` 查主题事实和会话称呼候选。两者共用每次提问的 `searches` 上限，默认 3 次。群个性化可在 `group_profiles.<群号>.memory` 中覆盖 `enabled`、`interval_minutes` 和 `min_messages`。

**对话更新。** 本群开启记忆、采集和回答工具，且 `memory.searches` 大于 0 时，正常预算下的回答模型可以用 `get_member_profile` 查阅画像，再用 `update_member_profile` 根据互动形成或纠正印象。可更新当前提问人及会话保留的近期问答中的提问人，须引用该成员提问原话。每问至多保存一次，额外模型往返计入回答。设 `searches = 0` 关闭回答中的记忆读写，群简介仍可注入。锁定成员后只有管理员能改写。

<a id="memory-recovery"></a>

**记忆库路径与旧版本恢复。** 管理实例的旧发布版本缺少 `memory.db_path` 时，加载、重发和回滚统一使用 `<实例>/data/memory/memory.sqlite3`。配置校验仍按发布时的原始输入计算摘要。再次发布会把解析后的绝对路径写进新版本。显式路径、命令行覆盖和独立配置文件的路径规则保留。

升级前先核对旧库和备份。旧库可能位于 `config-history/versions/<版本>/data/memory/`、`config-history/versions/data/memory/` 或 `config-history/data/memory/`。发现旧库有记录、库无法读取或仅剩 WAL 时，隐式路径的配置会报错并停止加载。按以下步骤离线处理。

1. 停止实例和管理台写入。逐个记录来源版本、旧库与目标库路径，为每个现存库用 SQLite 备份接口生成单独的新文件。保留原库及同目录的 `-wal`、`-shm` 文件。遇到损坏或缺失的主库，先从可验证的备份恢复。
2. 对每份备份运行 `PRAGMA quick_check`，确认返回 `ok`。核对群画像、成员画像、事实、提炼进度四张表的行数和人工锁定记录。仅有一个有效来源且目标不存在时，从已核验的备份恢复至目标。目标已存在或有多个来源时，先比对各库内容，在副本上确认保留或合并方案，保留所有原件。
3. 核验目标库后，将旧库连同附属文件归档到上述路径之外。重载配置，核对管理台画像、人工备注和运行时路径。恢复时先停写，另存当前库，再从对应备份还原。配置回滚只切换配置版本，数据恢复单独处理。

**回答工具的可用范围。** `config prompts` 预览全局配置。回答时按本群配置、采集权限、预算和实际注册工具装配内置取证提示。查发言用 `grep_group_history`，读命中前后文用 `read_group_history`，查成员用 `get_member_profile`，查长期事实用 `search_group_memory`。归档搜索次数为零时，两个历史工具都关闭。读取次数为零时只保留搜索。记忆搜索次数为零时仍可带入群简介。停采后不注入简介，也不开放历史和记忆检索。预算降级时关闭回答工具。工具集合、采集权限、简介版本或已读取的档案内容变化会重建会话。自定义提示中的手写取证要求由配置者维护。

上下文方案 C 的规则集合、框架权限、工具 schema、模型工具循环的内部轮次上限仍由代码定义。`runtime` 不开放尚未接入在线行为的 `moderation_threshold`、`retention_days`；原文保留使用 `retention`。工具次数可设为 0，其余数量/期限为正数；工具执行同时受总期限和模型轮次上限约束。

### 实名上下文的身份边界（0.5.1）

群名片用于识别谁在说话、在对谁说话。判断和回答依据正文、引用与附图确定话题；只有正文明确谈到名字时，才解读昵称本身。记忆提炼依据实际发言，不从昵称推断偏好、职业或群话题。

例如，平台提供了两个真实的 @ 段，后接一句提问：

```text
[#1] [群友：RSI Gemini]（12:30）：我也想知道
当前提问 [群友：小明]（12:31）：@你 @[群友：RSI Gemini] 北京哪家包子好吃？
```

模型能识别被提及的人；知识匹配、记忆相关性和联网兜底搜索使用“北京哪家包子好吃？”。从消息段生成检索文本，跳过结构化 @ 和转发者，避免按空格截断名字。正文中手打的名字、邮箱和普通 `@文字` 保留，旧归档中缺少结构的提及也不猜测边界。

身份标记只在展示时生成。会话、归档检索和成员筛选沿用原有名字与重名后缀；`speaker` 参数传名字，如 `小明`。本次保留逐行标记，跨轮引用无需反查映射表。无需新增配置、迁移数据库或重写历史记录。

## 文件布局与兼容

版本 1 的 `instance_root` 相对设置文件解析，其他路径相对实例根解析。例如仓库内 `config/settings.example.toml` 使用 `instance_root=".."`。更换工作目录不改变已经指定的配置文件所指向的数据。

旧格式保持相对设置文件解析；旧的 secrets / SnowLuma 缺省位置按原目录的同级部署布局解析。新格式使用实例内 `private/credentials.env`，SnowLuma 自同步需显式配置 `serve.snowluma_db`。现有本机配置仍可加载。

迁移会固定原有数据与凭据路径，源文件保持原样；不会搬动数据库或读取密钥。旧 `endpoint`、`alternatives` 是未消费的示例字段，迁移时去除。搜索的旧配置模式保留原行为，新模式使用 search/fetch 绑定；两套键混用会报错，避免改变旧补充搜索语义。

```powershell
uv run qunbot config validate --settings config/settings.example.toml
uv run qunbot config effective --settings config/settings.example.toml
uv run qunbot config schema

# 仅预览；加 --output 才写新文件，目标存在时拒绝覆盖
uv run qunbot config migrate --settings config/settings.toml
uv run qunbot config migrate --settings config/settings.toml --output data/config-import/settings.toml
```

## 人设与模型连接

```toml
[prompts]
persona = "config/prompts.example/persona.md"
# evidence = "config/prompts/evidence.md"
# search = "config/prompts/search.md"

[connections.official]
protocol = "openai-compatible"
base_url = "https://example.invalid"
api_key_env = "ANSWER_KEY"

[models.answer]
connection = "official"
model = "example-model"
price_input = 1.0
price_output = 2.0

[model_roles]
answer = "answer"
decision = "answer"
fallback = "answer"
```

连接和模型同时声明同一字段时须一致。多个模型可引用同一连接，报价仍由各模型维护。原有 `[models.<alias>]` 内联连接写法继续支持。

未配置提示词的部分使用内置默认。自定义 persona 而未指定 reply_contract 时，末尾契约只要求聚焦本次问题、按人设格式回答，不再额外要求一两句。内置权限规则仍参与组装。search 模板只支持 `{query}`，其他资源按普通文本加载。

```powershell
uv run qunbot config prompts --settings config/settings.toml
```

该预览与模型调用共用组装函数。发布时提示词会复制进版本目录，后续编辑草稿文件不会改变已发布版本。

## QQ 网关

`serve.gateway_protocol` 可取 `onebot`（默认）或 `milky`，切换后需重新启动 Agent。Milky 使用本机 `MILKY_HTTP_URL` 和 `MILKY_ACCESS_TOKEN`。例如网关前缀为 `/qq` 时，填写 `http://127.0.0.1:3000/qq`。程序会按[协议](https://milky.ntqqrev.org/guide/communication)自动附加事件和 API 路径。机器人 QQ 号须与网关登录账号一致。

Milky 模式自动停用 SnowLuma 的 `self_sync`。发送回执与机器人自身消息按群号和群内序号去重。旧归档保留原 ID。跨协议引用需要事先核对本地历史映射，未匹配的旧 ID 不会作为 Milky 序号发送。

只收消息时可运行 `qunbot --shadow --settings <实例>/config-history --duration 60`。该命令会写入独立的影子消息库，不启动回答模型和发送通道。

## 凭据

原 `secrets_file` 与 `*_env` 字段继续工作。需要明确来源或通过面板管理时添加引用：

```toml
[credentials.ANSWER_KEY]
source = "managed"
# 默认写入实例的 private/credentials.env

[credentials.GEMINI_API_KEY]
source = "env"
key = "DEPLOYMENT_GEMINI_KEY"

[credentials.SNOWLUMA_WS_TOKEN]
source = "file"
path = "../secrets/group-agent.env"
```

`CredentialStore.update(name, action, value)` 仅写 managed 引用，action 为 keep/replace/clear；file/env 引用由外部维护。私有文件在写入内容前设置 Windows ACL 或 Unix 0600 权限，原子替换。删除 managed 值不会回退读取同名环境变量。

`config credential --settings ...` 仅输出配置状态；指定 `--name ANSWER_KEY --operation replace` 时从标准输入读取一行，密钥不放在命令参数中。可用占位文件为 `config/credentials.example.txt`。

## 草稿、发布和采用

TOML 文件就是可编辑草稿。程序调用可使用 `ConfigService.save_draft(data, expected)` 校验、保存；`expected` 为之前草稿的内容摘要，避免覆盖别人的编辑。配置发布需提供之前看到的发布修订号；首次发布不传。

```powershell
uv run qunbot config diff --settings config/settings.toml --store data/config
uv run qunbot config publish --settings config/settings.toml --store data/config
uv run qunbot config status --store data/config
# 后续发布：--expect 上一步返回的 revision
uv run qunbot config publish --settings config/settings.toml --store data/config --expect <当前修订号>
uv run qunbot config rollback --store data/config --revision <历史修订号> --expect <当前修订号>
```

服务将完整配置和提示词写入新版本，校验后原子切换 `active.json`；操作记录保存在版本的 `revision.json`。发布前检查当前版本是否被外部改写。未切换指针的中断产物不影响有效版本。

采用版本目录启动时使用 `--settings data/config`。运行入口完成组装后记录实际采用版本与 CLI 覆盖，退出或启动失败时记录状态。`config status` 的 `last_runtime` 是带时间的最近记录，不承担在线心跳检测；`pending` 表示目标发布版本是否尚未成功采用。日志与 run 诊断均包含有效配置摘要。

回滚创建新发布记录，重新检查显式凭据引用；不回滚凭据文件和业务账本。普通有效配置输出与差异会隐藏账号、私有端点及存储路径；版本存储本身包含完整非密钥配置，应放在本地忽略目录。原始凭据文件不复制进版本。


## Web 热更新

管理台使用同一 ConfigService 保存草稿和版本，经 RuntimeController 应用后确认实际采用。人格、模型、搜索、请求限制作用于新 run；预算、权限、调度和关闭发送/联网更新现有运行对象。网关、目录等维护项在停止引擎后重新启动采用。字段分类由 `config schema` 输出。

CLI `config publish` 只发布配置；正在运行的 Web 引擎需通过面板应用，或在下次受控启动时读取。具体入口、密钥登录与生效规则见 [本地管理台](ADMIN-UI.md)。
