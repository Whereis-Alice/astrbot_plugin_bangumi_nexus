# 管理页与卡片主题

[← 返回首页](../README.md) · [群通知与日程](notifications.md) · [按群选择下载通知](webhook.md)

## 群管理

在 AstrBot 仪表盘打开「我的番剧」。顶部用**群名（群号）**选择目标，旁边显示平台实例和清单数量。可刷新群名，平台不提供群名时也能填本群别名。切换群会提示处理未保存的群设置和表单。

![群管理的作品总览](../assets/webui/group.webp)

| 页面 | 常用操作 |
| --- | --- |
| 群管理 | 查一部番的放送、资源、下载、入库和群进度，查看逐集缺口，核对同名异季和越界数字 |
| 追番 | 搜索条目加入本群，编辑群进度、总数、状态和备注，修改不影响个人周报 |
| 订阅 | 管理发布组和订阅开关，设置排除词，预览导入冲突 |
| 播报 | 分开维护全站日历和 Webhook 的固定名单，按当前群手动播报 |
| 同步 | 看下载器公共订阅和本群认领记录，执行单群同步或离线导入 |
| 全局配置 | 在折叠分组中搜索配置名称、说明和字段，调整人格与翻译的回退顺序 |
| 全局概览、数据源 | 查看运行状态、缓存、日志和数据源体检 |
| 卡片、指令、关于 | 预览主题、查指令与别名、查看项目信息 |

「核验蜜柑」对照订阅地址对应的番组与 Bangumi 条目。改绑前请对照标题、类型、年份和总集数。改绑只修改资料关联，固定发布组在订阅页单独选择。展开作品列表下方的「可撤销的修改」可恢复未被再次改写的字段。

| 按群设置日程和免打扰 | 选择下载通知作品 |
| --- | --- |
| ![提醒设置](../assets/webui/alerts.webp) | ![下载选片](../assets/webui/downloads.webp) |

| 切换发布组 | 调整模型供应商顺序 |
| --- | --- |
| ![切换来源](../assets/webui/picker.webp) | ![模型顺序](../assets/webui/providers.webp) |

## 卡片主题

群里发 `/番剧中枢 书影` 可预览帮助卡。单群切换可在「提醒设置」里选择，或由管理员发 `/sub_profile set folio`。发 `/sub_profile set reset` 恢复跟随全局配置。管理页自身的主题单独选择。进入「卡片」可切换帮助、搜索、追番清单、更新通知、订阅选源、今日追番表与个人周报，使用示例数据预览和下载，不会向群里发消息。

| 书影 `folio` | 银幕 `cinema` | 站台 `transit` |
| --- | --- | --- |
| 书页边距、双栏索引、细线分节 | 电影票根、海报墙、胶片分隔 | 线路图、站点时间轴、分段进度 |
| ![书影追番卡](../assets/cards/watch_folio.webp) | ![银幕追番卡](../assets/cards/watch_cinema.webp) | ![站台追番卡](../assets/cards/watch_transit.webp) |
| [完整帮助卡](../assets/cards/help_folio.webp) | [完整帮助卡](../assets/cards/help_cinema.webp) | [完整帮助卡](../assets/cards/help_transit.webp) |

保留原有的六套主题，可以点击下面的名称查看整张帮助卡。

| 经典主题 | 经典主题 |
| --- | --- |
| [午夜霓虹 midnight](../assets/cards/help_midnight.webp) | [樱绯 sakura](../assets/cards/help_sakura.webp) |
| [极光 aurora](../assets/cards/help_aurora.webp) | [素笺 paper](../assets/cards/help_paper.webp) |
| [蓝图 blueprint](../assets/cards/help_blueprint.webp) | [落日 sunset](../assets/cards/help_sunset.webp) |

## 渲染与回退

默认 `auto` 优先使用宿主 HTML 渲染，失败时依次尝试 Pillow 本地绘制、宿主文字转图和纯文本。备用绘制简化图片与版式。设置 `card_renderer` 为 `text` 可直接使用文字。预渲染帮助卡会根据主题和前缀选择是否复用。
