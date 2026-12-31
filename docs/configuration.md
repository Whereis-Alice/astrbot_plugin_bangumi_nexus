# 安装与配置参考

[← 返回首页](../README.md) · [通知与日程](notifications.md) · [迁移前后核对](troubleshooting.md)

## 安装与环境

在 AstrBot 插件市场搜索「我的番剧」，也可从 [GitHub 仓库](https://github.com/Whereis-Alice/astrbot_plugin_bangumi_nexus) 链接安装。兼容范围以 [插件元数据](../metadata.yaml) 为准。如有同名指令冲突，先停用重复提供指令的插件。

手动安装请将仓库放在 `data/plugins/astrbot_plugin_bangumi_nexus`，在 AstrBot 使用的 Python 环境中安装 [运行依赖](../requirements.txt)，再通过插件管理页加载。HTML 卡片使用宿主的绘图能力，Pillow 提供本地备用方案。只发文字可将渲染方式设为 `text`。

## 先改哪几项

- 只在群里查番、追番和订阅时可以直接用默认值。今日追番表、提醒方式和下载选片在「群管理」按群设置。
- 两个 LLM 供应商列表分别用于人格和翻译。留空跟随会话，需要回退时多选后在插件管理页调整顺序。
- 只接收下载通知时，配置「下载与入库通知」即可。想导入下载器清单时再配置「ani-rss 同步」。
- 插件管理页支持按名称、配置键和说明搜索。密钥只显示是否已配置，保存时留空保留原值。分组默认折叠，旧的平铺配置会在首次加载时迁入对应分组。

## 怎样填写通知目标

优先使用管理页的群选择器。完整会话 ID 的形式是 `平台实例ID:GroupMessage:群号`，例如 `default:GroupMessage:123456`。相同群号属于不同实例时需要分开选择。多个目标各占一行。全站日历、Webhook 固定名单和自动同步名单互相独立。

## 配置索引

[群追番与个人记录](#群追番与个人记录) · [资源订阅](#资源订阅) · [下载与入库通知](#下载与入库通知) · [全站放送日历](#全站放送日历) · [卡片与管理页](#卡片与管理页) · [人格与翻译](#人格与翻译) · [条目与站点](#条目与站点) · [ani-rss 同步](#ani-rss-同步) · [消息投递与重试](#消息投递与重试) · [网络与缓存](#网络与缓存)

## 群追番与个人记录

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `watch_updates_enabled` | bool | 开 | 群追番更新提醒。按 Bangumi 正片放送记录核对新集。首次只建立基线，可在管理页为各群单独关掉。 |
| `watch_interval_minutes` | int | 30 | 放送检查间隔（分钟）。范围 10–1440。各群共享相同条目的查询结果。 |
| `sequel_enabled` | bool | 关 | 续季提醒。仅提醒有明确续集关系的 TV 动画，确认后才加入追番。 |
| `personal_sync_minutes` | int | 60 | 个人 Bangumi 同步间隔（分钟）。仅同步已绑定用户的公开动画收藏。0 表示只手动同步。 |
| `weekly_time` | string | 20:00 | 个人周报时间（周一）。按北京时间推送上个自然周，仅发到本人明确开启的会话。 |

## 资源订阅

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `rss_enabled` | bool | 开 | 启用 RSS 订阅轮询 |
| `rss_interval_minutes` | int | 15 | RSS 轮询间隔（分钟）。最小 5 分钟。Mikan / RSSHub 都不喜欢被高频打，15~30 分钟足够。 |
| `rss_pick_source` | bool | 开 | 订阅后列出字幕组与压制组。番名订阅立即生效，默认全部源。发起人在 3 分钟内回序号可固定一个组。 |
| `rss_first_poll_silent` | bool | 开 | 新订阅首次轮询不推送历史。强烈建议开启，否则刚订阅就会把整个 RSS 历史全推一遍。 |
| `rss_error_notify` | bool | 关 | 向群发送订阅故障提示。默认只在管理页记下失败，仍会自动重试。关闭时不会发文字、卡片、地址或人格转述。 |
| `rss_max_items_per_poll` | int | 5 | 单次轮询每个订阅最多推送条数。防止某个源一次吐出几十条时刷屏，超出的只记录不推送。 |
| `global_excludes` | list | 空 | 全局排除项（所有会话生效）。所有订阅共用的排除词，可选简体、繁体、合集、生肉、分辨率、片源或自定义关键词。双语字幕单独用「简繁」。群排除词与订阅规则叠加生效。 |
| `rss_episode_dedup` | bool | 开 | 同一集只推一条（合并简繁 / 画质 / 片源）。同一订阅中同集的多个版本合并提醒。选择全部源仍会收集各组发布，想逐条提醒可关闭。 |
| `rss_episode_prefer` | list | 简体、1080p、Baha、MKV、外挂 | 同集优选顺序。同一轮命中多个版本时优先保留排在前面的特征。跨轮次以先到为准。 |
| `rss_episode_dedup_window_hours` | int | 48 | 同集归并的跨轮次时间窗（小时）。时间窗内相同作品同一集不重复提醒，更高修订版可再推。填 0 只合并同次抓取的发布。 |
| `rss_history_days` | int | 14 | 推送去重记录保留天数 |
| `rss_auto_progress` | bool | 开 | 记录资源发布进度。保存在订阅所属群的资源记录中，不更改群清单或个人已看。 |
| `mikan_base` | string | https://mikanani.me | Mikan Project 地址。用于生成单番 RSS。国内访问不畅时可改成镜像域名。 |
| `rsshub_base` | string | https://rsshub.app | RSSHub 实例地址。用于把 /rsshub 路由补全成完整地址。自建实例更稳定。 |

## 下载与入库通知

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `webhook_enabled` | bool | 关 | 启用下载器 Webhook 接收。开启后暴露一个 HTTP 接口，ani-rss、AutoBangumi 等下载器可以把「开始下载 / 下载完成 / 缺集 / 订阅完结」等事件推过来。ani-rss 的中文动作名与 emoji 都能识别。 |
| `webhook_targets` | list | 空 | Webhook 专用推送目标（UMO）。独立固定名单，建议填完整会话 ID。留空时只按各群在「下载选片」中明确设置的范围接收，不继承日历目标。 |
| `webhook_notify_watchers` | bool | 关 | 允许按追番清单筛选下载通知。在管理页按群选择接收范围。只追番的群默认不接收下载通知。 |
| `webhook_auto_watch` | bool | 关 | 为固定目标补建群追番。仅在启用该联动的固定目标中生效。指定作品模式不会扩大清单。 |
| `webhook_auto_progress` | bool | 开 | 记录下载与入库进度。分别保留下载与入库状态，不计入个人周报。 |
| `webhook_silent_kinds` | list | 空 | 静默事件（只记账不发卡片）。填动作名或事件标识，如「开始下载」或 download_start。静默事件按设置记录下载或入库，不发卡片，不改已看集数。 |
| `webhook_path` | string | bangumi_nexus/notify | Webhook 路径。默认路径为 bangumi_nexus/notify。独立端口使用此路径，面板路由需加 /api/plug/ 前缀。 |
| `webhook_token` | string | 空 | Webhook 校验令牌。独立端口必须设置令牌。下载器需用 X-Webhook-Token 请求头发送相同的值。 |
| `webhook_port` | int | 0 | Webhook 独立监听端口。0 关闭独立监听。设置非零端口时请同时填写令牌和监听地址。 |
| `webhook_bind` | string | 0.0.0.0 | Webhook 监听地址。独立监听端口绑定的网卡。与下载器同机时建议改成 127.0.0.1，仅本机可访问。 |
| `dedup_window_seconds` | int | 300 | 通知去重时间窗（秒）。同一条通知在窗口内重复到达只发一次。 |

## 全站放送日历

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `push_enabled` | bool | 关 | 启用每日新番播报。每天定时把「今日放送」卡片推给下面配置的目标会话。 |
| `push_time` | string | 08:30 | 每日播报时间。24 小时制 HH:MM，可用英文逗号写多个时间点，例如 08:30,20:00。按 Bot 所在机器的本地时区。 |
| `push_targets` | list | 空 | 播报目标会话（UMO）。填写完整会话标识，形如 aiocqhttp:GroupMessage:123456。也可以直接在群里发「日历订阅 开」让本群自助订阅。 |
| `push_only_watchlist` | bool | 关 | 全站日历只列群追番。保留原日历筛选规则。独立的今日追番表请在群管理里设置。 |
| `push_max_items` | int | 12 | 播报卡片最多列出的番剧数 |
| `push_sort_by` | string | score | 播报排序依据可选 score、doing、time、name。 |
| `push_sort_order` | string | desc | 播报排序方向可选 desc、asc。 |
| `push_min_score` | float | 0 | 播报评分下限。低于该评分的番剧不进播报，0 表示不过滤。新番前期常常没有评分，设太高会漏。 |
| `push_min_doing` | int | 0 | 播报在看人数下限。0 表示不过滤。 |

## 卡片与管理页

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `card_theme` | string | midnight | 卡片默认主题。保留经典主题，书影、银幕与站台另有独立排版。可在管理页按群覆盖。可选 midnight、aurora、sakura、blueprint、paper、sunset、folio、cinema、transit。 |
| `card_renderer` | string | auto | 卡片渲染方式。auto = AstrBot 无头浏览器 → Pillow 本地绘制 → t2i 文字转图 → 纯文本，逐级兜底，选 text 表示永远只发文字。可选 auto、html、raster、t2i、text。 |
| `card_width` | int | 860 | 卡片渲染宽度（像素）。760~1200。太窄会挤，太宽在手机上要缩放。 |
| `compact_notices` | bool | 开 | 精简通知。更新通知优先展示作品和集数，省略剧情、角色与制作信息。查番详情不受影响。 |
| `notify_character_limit` | int | 3 | 推送卡片主角人数上限。关闭精简通知后，作品详情最多显示的主角人数。可填 0–6，0 不显示主角。 |
| `show_watch_text` | bool | 开 | 附带文本链接。在卡片外附上可点击的观看入口、Bangumi 条目及资源详情。适用于查番、加入追番、抽番和更新通知，图片内不显示网址。关闭后不自动附带链接，仍可用 /在线观看 主动查询。 |
| `long_reply_as_card` | bool | 开 | 长文本回复自动转成卡片。超过 200 字或含多行的回复改用图片发送，避免刷屏。 |
| `webui_enabled` | bool | 开 | 启用 Dashboard 管理页面。关闭后不注册任何 Web 路由，聊天指令不受影响。 |
| `webui_theme` | string | midnight | WebUI 默认主题。首次打开页面时使用，之后以页面里选择的主题为准。可选 midnight、aurora、sakura、blueprint、paper、sunset、folio、cinema、transit。 |

## 人格与翻译

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `persona_reply_enabled` | bool | 开 | 通知走 AstrBot 人格转述。开启后新番播报 / RSS 更新 / Webhook 通知会先让当前人格用自己的口吻说一句，再附上卡片一起发送。插件只提供任务指令，人格由 AstrBot 自身配置决定。 |
| `persona_id` | string | 空 | 转述用的人格。指定用哪个人格转述新番通知。留空则跟随目标会话当前的默认人格，两者都取不到时只发卡片。 |
| `persona_provider_id` | list | 空 | 人格转述供应商（按顺序回退）。多选，按列表顺序尝试。留空跟随会话，可在插件管理页调整顺序。 |
| `persona_instruction` | text | 内置提示词 | 人格转述任务指令。只写「要做什么」，不要在这里定义人格 —— 语气与人设由 AstrBot 的人格设置决定。 |
| `persona_max_chars` | int | 180 | 人格转述最长字数。超出会截断，防止人格发挥过头把卡片挤到看不见。 |
| `persona_fallback_line` | bool | 开 | 转述失败时用兜底文案填「播报」位。人格调用会重试一次，两次都失败（模型限流、网关抖动）时用一句固定文案顶上，保证卡片版式一致。关闭则失败时那一段留空。 |
| `translate_summary` | bool | 关 | 日文简介自动翻译成中文。借用 AstrBot 已配置的 LLM 供应商翻译，会消耗 token。 |
| `translate_provider_id` | list | 空 | 简介翻译供应商（按顺序回退）。多选，按列表顺序尝试。全部失败时保留原文。 |
| `llm_timeout_seconds` | int | 20 | 单个供应商等待时间（秒）。超时、异常、空回复或集数不符时依次尝试下一家。 |

## 条目与站点

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `bangumi_access_token` | string | 空 | Bangumi Access Token。留空也能用（只读接口不强制）。在 https://next.bgm.tv/demo/access-token 生成后填入可提高配额、减少 429。 |
| `search_max_results` | int | 5 | 搜索最多返回条数 |
| `enable_cross_match` | bool | 开 | 启用跨源信息聚合。开启后一张卡里同时给出 Bangumi 评分、放送时间、anime1 在线观看、長門番堂 制作组与声优、Mikan RSS 地址。关闭则只查 Bangumi，更快。 |
| `gacha_source` | string | auto | 抽番数据来源。bangumi = Bangumi 每日放送，稳定且带评分，yuc = 長門番堂季度新番表，多了制作组 / 声优 / 题材，但部分机房连不上，auto = 先 bangumi，拿不到再回落 yuc。可选 auto、yuc、bangumi。 |
| `anime1_enabled` | bool | 开 | 启用 anime1.me 在线观看索引。提供「在线看」链接与番剧列表。该站为第三方聚合站，链接仅作索引。 |
| `anime1_refresh_hours` | string | 1,13,22 | anime1 列表刷新时刻。整点小时数，英文逗号分隔，例如 1,13,22。留空表示不自动刷新。 |

## ani-rss 同步

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `anirss_enabled` | bool | 关 | 启用 ani-rss 同步。定时只读获取 ani-rss 的订阅和下载记录。目标按下方名单配置，手动同步仅作用于当前群。 |
| `anirss_base` | string | 空 | ani-rss 地址。形如 http://192.168.1.10:7789 或 http://127.0.0.1:7789，默认端口 7789。末尾的 /api 可省略，会自动补。AstrBot 与 ani-rss 不在同一台机器时要填局域网/公网可达地址。 |
| `anirss_api_key` | string | 空 | ani-rss API Key。ani-rss 设置页里的 API Key，优先使用。填了它就不用填账号密码。 |
| `anirss_username` | string | 空 | ani-rss 用户名。没有 API Key 时的退路，用账号密码登录换 token。 |
| `anirss_password` | string | 空 | ani-rss 密码。与用户名配套。ani-rss 的登录接口是明文提交，公网暴露时请优先用 API Key 并套 HTTPS。 |
| `anirss_sync_interval_minutes` | int | 60 | 自动同步间隔（分钟）。0 表示不自动同步，只在发「anirss sync」或在 WebUI 点按钮时同步。默认 60 分钟，上限 1440。 |
| `anirss_sync_targets` | list | 空 | 同步到哪些会话。追番表是按会话分开存的，所以必须指明同步进哪个会话，形如 aiocqhttp:GroupMessage:123456。同步结果播报也只发这些会话，不会混进 RSS 更新推送。留空则自动同步不会执行。 |
| `anirss_sync_watchlist` | bool | 开 | 同步成追番记录。补建本群缺少的作品，单独记录下载进度。已有群进度、个人已看和弃坑状态均保留。 |
| `anirss_sync_subscriptions` | bool | 关 | 同时建立 RSS 订阅。默认关闭。ani-rss 自己已经在轮询这些 RSS 了，再让插件订阅一遍会收到重复通知，只有在「下载归 ani-rss、通知归 AstrBot」时才建议开。 |
| `anirss_notify_on_change` | bool | 开 | 同步有变化时播报。本群新增作品、建订阅或下载记录变化时发送汇总。 |
| `anirss_verify_tls` | bool | 开 | 校验 ani-rss 的 HTTPS 证书。只有在用自签证书的反代时才需要关掉。走 http:// 时此项无影响。 |

## 消息投递与重试

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `default_platform_id` | string | 空 | 默认平台实例 ID。留空＝自动识别（推荐）。只给群号 / QQ 号时用它拼出完整会话标识。注意要填「实例 ID」（AstrBot 平台页每个适配器的唯一名字，如 default），不是适配器类型 aiocqhttp，填错会自动纠正并在活动日志里提示。 |
| `send_max_retries` | int | 3 | 推送失败重试次数 |
| `send_retry_delay_seconds` | float | 2 | 推送重试基础延迟（秒）。指数退避，第 N 次等待 延迟 × 2^(N-1)。 |
| `send_concurrency` | int | 3 | 推送并发上限。同时最多给几个会话发消息，太高容易触发平台风控。 |

## 网络与缓存

| 配置项 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `user_agent` | string | 空 | 自定义 User-Agent。留空使用插件内置 UA。Bangumi 官方要求 UA 里带上应用标识。 |
| `proxy` | string | 空 | HTTP / SOCKS 代理。形如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080。留空表示直连。 |
| `http_timeout_seconds` | int | 20 | 单次网络请求超时（秒） |
| `http_max_retries` | int | 3 | 网络请求重试次数。指数退避重试，只对超时 / 5xx / 429 生效。 |
| `cache_ttl_minutes` | int | 30 | 数据源缓存时长（分钟）。日历、季度表、番剧列表等慢变数据的内存缓存时长，0 表示不缓存。 |
| `max_concurrency` | int | 5 | 并发请求上限。抓封面、批量查条目时同时最多几个请求，调太高容易被限流。 |
