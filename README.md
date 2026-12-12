# Chrome Drop Watcher

用 Telegram 或 Discord 接收 Chrome Hearts 官网 Shop 菜单上新、分类回归和新品提醒。Python 3.9+，只用标准库。程序在你的电脑上运行，无需部署服务器。

[English quick start](#english-quick-start) · [配置选项](#配置选项) · [常见问题](#常见问题)

## 快速开始

下载仓库 ZIP 并解压，在包含本文件的目录打开终端。macOS 和 Linux 使用 `python3`，Windows 可以将命令开头改成 `py -3`。

**1. 创建自己的配置。** 首次运行下面的向导，按提示选择一种通知方式。粘贴凭据时终端不会显示字符。

```sh
python3 chrome_drop_watcher.py --setup
```

| 选项 | 需要准备 | 操作 |
| --- | --- | --- |
| 1 · Telegram | 自己的 [BotFather](https://t.me/BotFather) 机器人令牌 | 输入令牌后，两分钟内将终端生成的整条 `/start …` 命令私发给自己的机器人。向导会自动识别你的私聊，无需查 ID。 |
| 2 · Discord Webhook | [频道 Webhook](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks) 的完整网址 | 在目标频道的设置中创建 Webhook，复制网址，粘贴一次即可。 |
| 3 · Discord Bot | 自己的机器人令牌及频道 ID | 将机器人加入服务器，给它查看频道、发送消息和嵌入链接的权限。输入原始令牌和目标文字频道的数字 ID。 |

**2. 测试并启动。** 第一条命令会向所选目标发一条测试消息。确认收到后再执行第二条。运行期间保持终端打开，按 Ctrl+C 停止。

```sh
python3 chrome_drop_watcher.py --test
python3 chrome_drop_watcher.py
```

**保护凭据。** 向导只在本地新建 `.env`，已有文件不会被覆盖。令牌和完整 Webhook 网址都应保密。分发程序请使用仓库的源码 ZIP，避免把自己配置过的目录打包。不要公开 `.env`、`state/`、`logs/`、终端截图或配对码。

## 监控规则

- 默认每 60 秒检查一次，加 0～3 秒随机延迟。扫描耗时计入间隔，失败后通常等 30 秒重试。轮询之间短暂出现的商品仍有可能错过。
- 新分类先发入口，再优先推送商品。如果分类页明确显示空目录，最多再复查三轮。暂时打不开或解析失败会保留任务。
- 分类连续两次在完整菜单中缺席，再次出现时提醒一次。常驻分类第一次成功扫描只建立基线，之后按分类和商品 ID 去重。已见商品不会因分类回归重发。当前不追踪同款补货或尺码库存变化。
- 消息先写入本地队列，逐条确认。关机后重新启动可接续未完成任务。若平台已收件但网络响应丢失，重试可能产生重复提醒。
- Telegram 私聊可发送 `/check` 查看运行状态。Discord 只接收通知。程序不会购买商品。

## 配置选项

手动配置时，把 `.env.example` 复制为 `.env`，只填写其中一组凭据。已有配置可以直接编辑，保存后重新启动。命令行参数优先于环境变量，环境变量优先于文件。

| 用途 | 配置项 |
| --- | --- |
| Telegram 手动指定收件人 | `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID` |
| Discord Webhook | `DISCORD_WEBHOOK_URL` |
| Discord Bot | `DISCORD_BOT_TOKEN` 和 `DISCORD_CHANNEL_ID` |
| 只关注菜单入口及其首次商品 | 将 `MONITOR_BASELINE_PRODUCTS` 设为 `false`。向导和示例默认开启分类内商品监控。 |
| 更改检查频率 | `CHECK_INTERVAL_SECONDS` 和 `CHECK_JITTER_SECONDS` |
| 调整通知详情 | `FETCH_PRODUCT_DETAILS`、`SEND_PRODUCT_PHOTOS`、`MAX_ALERT_PRODUCTS`。超出卡片数量的商品用文字汇总。 |

常用命令如下。

```sh
# 验证配置和网页解析，不验证通知权限
python3 chrome_drop_watcher.py --health-check

# 预览一轮，不发送消息、不改通知历史，无需凭据
python3 chrome_drop_watcher.py --once --dry-run

# 只运行一轮并正常推送
python3 chrome_drop_watcher.py --once

# 离线测试，无需凭据
python3 -m unittest discover -s tests -q
```

## 常见问题

**Telegram 配对超时？** 请用专用机器人，在私聊里发送完整的随机命令。不要让多个程序同时读取同一个机器人的消息。已设置 Telegram Webhook 的机器人无法同时使用 [getUpdates](https://core.telegram.org/bots/api#getupdates)。

**Discord 没收到消息？** 用 `--test` 检查。Webhook 方式需要完整的 HTTPS 网址。Bot 方式需要机器人令牌及正确的频道 ID。不要填入个人账号凭据。

**如何升级？** 先停止程序，更新代码，保留自己的 `.env` 和 `state/`。同一份状态只允许一个实例使用。更换收件人时先处理待发消息，或者为新收件人使用新的解压目录。请勿删除正在使用的锁文件。

**数据保存在哪里？** 默认配置、状态和日志都在脚本目录内。状态文件是 `state/chrome_drop_watcher_state.json`，单文件日志是 `logs/chrome-drop-watcher.log`。程序会访问商品网站和所选通知平台。请遵守相关服务的使用规则。

## English quick start

Download and unzip the source. Open a terminal in the project folder. Use Python 3.9 or newer. No third-party libraries are needed. On Windows, replace `python3` with `py -3`.

```sh
python3 chrome_drop_watcher.py --setup
python3 chrome_drop_watcher.py --test
python3 chrome_drop_watcher.py
```

Choose **one** destination. For Telegram, paste your own bot token and send the generated pairing command to your bot in a private chat within two minutes. For Discord, paste a complete incoming webhook URL, or use a bot token and a text channel ID. The test sends a real message to that destination.

The watcher checks roughly once a minute while running. It alerts on new and returning categories and new product IDs. It does not monitor restocks. Press Ctrl+C to stop. Keep your `.env`, `state/` and `logs/` private. Share a clean source download. Use `--once --dry-run` for a preview without sending alerts.
