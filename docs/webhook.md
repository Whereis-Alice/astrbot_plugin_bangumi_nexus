# 下载器 Webhook 接入与按群选片

[← 返回首页](../README.md) · [通知设置](notifications.md) · [ani-rss 同步](ani-rss.md)

## 先决定哪个群收哪几部

打开「我的番剧 → 群管理」，在顶部确认群名、群号和平台实例，进入「下载选片」。如果群里从未追过这部番，也可单独添加 Bangumi 编号、完整番名或「编号 番名」。保存前核对确认框内的群名和数量。

| 接收范围 | 适用情形 |
| --- | --- |
| 继承固定名单 | 仅 `webhook_targets` 中的群接收。名单为空时不继承全站日历目标 |
| 关闭 | 此群不收，即使在固定名单里也有效 |
| 全部 | 接收下载器的全部回调，仍受静默事件和提醒方式限制 |
| 仅本群在看 | 只接收本群在追的作品，需在全局开启 `webhook_notify_watchers` |
| 仅指定作品 | 按本群勾选的作品匹配，可收未加入群追番的作品 |

例如，甲群只勾选第一季，乙群只勾选第二季。回调和选片都带 Bangumi 编号时，编号不同就不会命中，哪怕番名相同。缺少编号时按规范化的完整番名和季度比对。单独填写编号的选片需要回调也能提供编号，建议同时给出名称并保留模板中的 `bgmUrl`。

## 启用接收

在「全局配置 → 下载与入库通知」打开 `webhook_enabled`，设置独立的 `webhook_token`。下载器的请求头使用同一令牌。不要把 AstrBot 管理密钥或 Bangumi 令牌当成 Webhook 令牌。

| 入口 | 用法 |
| --- | --- |
| 独立监听 | `webhook_port` 设为非零端口，下载器向 `http://主机:端口/bangumi_nexus/notify` 发送 POST。未设令牌会拒绝启动独立监听 |
| HTTPS 反向代理 | 将监听地址 `webhook_bind` 设为 `127.0.0.1`，用同机反向代理转发到独立监听端口 |
| AstrBot 面板路由 | `/api/plug/bangumi_nexus/notify` 还受面板身份验证保护，适合面板联调 |

自定义了 `webhook_path` 时，三个入口都要同步替换路径。只使用回调无需填写 ani-rss 的登录信息。独立监听示例端口为 9520。

```nginx
location = /bangumi_nexus/notify {
    client_max_body_size 256k;
    proxy_pass http://127.0.0.1:9520;
    proxy_read_timeout 60s;
}
```

## ani-rss 请求模板

在 ani-rss 新建 WebHook 通知，方法选 `POST`，例如 `https://example.org/bangumi_nexus/notify`。请求头每行一项。

```text
Content-Type: application/json
X-Webhook-Token: YOUR_WEBHOOK_TOKEN
```

请求体可直接使用下面的模板。保留引号，避免空集数字段导致 JSON 无法解析。

```json
{"event":"${action}","title":"${title}","season":"${season}","episode":"${episode}","currentEpisodeNumber":"${currentEpisodeNumber}","totalEpisodeNumber":"${totalEpisodeNumber}","poster_url":"${image}","url":"${bgmUrl}","subgroup":"${subgroup}","score":"${score}","message":"${message}"}
```

在下载器里明确勾选「下载完成」。`episode` 表示这次事件对应的集数，`currentEpisodeNumber` 是订阅统计，两者可以不同。连续编号有依据时会转换成季内编号，不能核实时保留原编号。小数集、特别篇和无法确定的编号不会推进正片进度。

## 下载和入库的区别

| 动作 | 事件 | 用途 |
| --- | --- | --- |
| 开始下载 | `download_start` | 已开始，尚不能确认完毕 |
| 下载完成 | `download_complete` | 记录下载完成的集数 |
| 整理完成 | `rename_complete` | 记录已整理入库的集数 |
| 缺少集数 | `episode_missing` | 提醒检查下载器 |
| 发生错误 | `download_error` | 下载器错误，与 RSS 拉取错误分开控制 |
| 订阅完结 | `series_completed` | 下载器标记完结 |
| 摸鱼检测 | `idle_warning` | 下载器提示 |

- `webhook_auto_progress` 控制下载、入库记录。它们不会改写群已看或个人周报。
- `webhook_auto_watch` 默认关闭。启用后只在固定名单里、选择继承或全部的目标补建缺失的追番。「仅指定作品」不会扩大清单。
- `webhook_silent_kinds` 接受中文动作名或内部标识。填入「开始下载」后，群里只会收到其它已选择的事件。想仅收到整理入库的通知，可在提醒设置中选择「只收入库」。
- 若下载器能传递唯一事件 ID，重试请选择同一 ID。群管理的「投递记录」可区分已接受、待重试和回执未知。

## 请求结果怎么查

独立端口的 GET 存活检查只返回服务可用情况。POST 返回 200 表示处理完成，请结合 `targets`、`delivered` 和 `silent` 查看匹配与发送结果。202 表示任务仍在后台处理，请勿立即重复发送。400 检查 JSON，401 检查令牌，404 检查路径，413 检查消息大小。验证真实发送前务必先核对目标群。
