# 开发与验证

[← 返回首页](../README.md) · [数据迁移与备份](troubleshooting.md)

## 从哪里读代码

| 路径 | 职责 |
| --- | --- |
| `main.py`、`nexus/catalog.py` | 生命周期、群指令、权限、帮助和 LLM 查询工具 |
| `_conf_schema.json`、`nexus/settings.py`、`nexus/config.py` | 宿主分组、旧字段迁移、运行时配置 |
| `nexus/store.py`、`nexus/schema.py` | SQLite、群清单、订阅、同步关系和增量建表 |
| `nexus/journal.py`、`nexus/services/delivery.py` | 逐集事实、按目标去重、任务领取、发送与回执 |
| `nexus/services/tracking.py`、`personal.py` | 正片放送、本群今日表、个人进度快照与周报 |
| `nexus/services/feeds.py`、`subscriptions.py`、`picker.py` | 订阅、首轮起点、版本归并、并发选源 |
| `nexus/services/groups.py`、`nexus/web/groups.py` | 群名、按群选片、作品汇总、核验、预览和撤销 |
| `nexus/sources/`、`nexus/render/` | 上游接口适配、HTML 模板、独立主题结构和备用绘图 |
| `nexus/web/`、`pages/nexus/` | 插件扩展路由、独立 Webhook 监听与原生管理页 |

## 本地回归

目录名保持 `astrbot_plugin_bangumi_nexus`。在独立 Python 环境安装与目标宿主相符的 AstrBot SDK 和测试依赖。测试使用临时数据目录，勿指向正在运行的实例。

```bash
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m ruff check .
python -m ruff format --check .
python -m pytest
node --check pages/nexus/app.js
```

测试通过本地 SQLite 和模拟上游验证群隔离、首轮失败恢复、重复回调、切换来源、资料冲突、跨周同步、配置迁移和组件接线。修改发送流程时，分别覆盖平台成功、明确拒绝、超时与插件重载。修改群切换时，检查尚未返回的旧请求、未保存草稿、双群同名作品和手机屏幕。

## 维护约定

- 群作用域以完整会话 ID 为键，群名只展示。数据库里的进度、各源逐集事件和个人记录分开维护。
- 订阅采集结果与待发送记录一起提交，网络请求放在事务外。发送超时留给管理员核对。过期卡片不得覆盖换源后的新地址。
- 配置分组同步更新中英文翻译和 [配置参考](configuration.md)。隐藏字段用于接住旧配置。修改迁移逻辑时，用宿主真实的配置加载器验证首次保存和二次加载。
- 指令变更同步更新装饰器、目录、[指令参考](commands.md) 和帮助图。主题定义在 `nexus/render/themes.py`，独立结构在 `editions.py`。

```bash
python scripts/build_theme_css.py
python scripts/render_cards.py --no-logo
```

生成帮助图时需安装 Playwright 和 Chromium，运行期可使用 AstrBot 自带的绘图服务。上线前备份配置及 SQLite，在副本上跑迁移，确认清单、订阅、偏好和去重记录一致。重载后核对插件状态、管理页和后台任务，避免为验证而向真实群发送测试通知。
