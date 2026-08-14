# 国内通知渠道与 AI 接口调研

## 结论

本项目已将原企业微信发送入口扩展为统一国内通知服务。调度器仍调用现有 `wecom_bot` 公共函数，因此旧的企业微信配置和调用路径保持兼容；实际发送由 `notification_service.py` 根据配置并发分发到多个国内渠道。

第一阶段支持：企业微信、钉钉、飞书、WxPusher、Server酱、Qmsg、QQ/163 邮箱。SMTP 是 QQ/163 等邮箱的发送底层，不单独作为界面渠道展示。

明确排除：Telegram、Discord Bot、Discord Webhook、通用 Webhook。OneBot 暂不接入统一发送流程，仅作为 MFAAvalonia 的待验证项记录。

## MFAAvalonia 外部通知模块调研

参考了 `auto_mobilegame/MFABD2` 发布目录中的 MFAAvalonia 程序集和公开源码。MFAAvalonia 的统一外部通知入口会遍历启用的 Provider，并按 Provider 分发消息；公开实现位于 [`ExternalNotificationHelper.cs`](https://raw.githubusercontent.com/MaaXYZ/MFAAvalonia/master/MFAAvalonia/Helper/ExternalNotificationHelper.cs)，配置说明位于[外部通知文档](https://github.com/MaaXYZ/MFAAvalonia/blob/master/docs/zh/%E5%A4%96%E9%83%A8%E9%80%9A%E7%9F%A5.md)。

源码中已观察到以下国内协议实现，可作为独立适配器的协议参考：

| 渠道 | MFAAvalonia 参考协议 | 本项目第一阶段 | 关键配置 |
| --- | --- | --- | --- |
| 企业微信 | Markdown Bot Webhook | 保留 | `wecom_webhook` |
| 钉钉 | Robot Webhook，Token + 可选加签 Secret | 支持 | `dingtalk_token`、`dingtalk_secret` |
| 飞书 | Bot Webhook，文本消息，可选签名 | 支持 | `feishu_webhook`、`feishu_secret` |
| WxPusher | AppToken + UID，或 SPT 简易推送 | 支持 | `wxpusher_app_token`、`wxpusher_uids`、`wxpusher_spt` |
| Server酱 | `SendKey` HTTP 接口 | 支持 | `serverchan_sendkey` |
| Qmsg | 服务地址 + Key + QQ + 机器人 QQ | 支持 | `qmsg_server`、`qmsg_key`、`qmsg_qq`、`qmsg_bot_qq` |
| QQ/163 邮箱 | MailKit SMTP，按域名自动选择 SMTP | 支持 | 邮箱、接收地址、授权码 |
| SMTP | SSL 或 STARTTLS 发送 | 仅邮箱底层 | `smtp_host`、`smtp_port` 等 |

QQ/163 不填写 SMTP 主机时会分别使用 `smtp.qq.com` 和 `smtp.163.com`；465 端口走 SSL，587 端口走 STARTTLS。自定义 SMTP 仅用于兼容其他国内邮箱，不会作为独立通知渠道出现在 `notification_channels` 中。

MFAAvalonia 的外部通知源码还包含 Telegram、Discord、Discord Webhook、OneBot 和 Custom Webhook。它们不属于本次实现范围。OneBot 在公开文档中也明确说明当前未接入统一发送流程，因此不作为第一阶段渠道。

## 本项目通知实现

### 统一接口

`NotificationProvider` 接收统一的 `NotificationMessage`：

- `title`：通知标题；
- `content`：正文；
- `status`：任务状态；
- `ai_summary`：AI 摘要或失败诊断。

`NotificationService` 根据 `scheduler.notification_channels` 创建启用的国内 Provider。每个 Provider 独立发送，某个渠道超时、鉴权失败或网络异常不会阻止其他渠道发送；发送结果记录为成功渠道和失败原因，不记录凭据。

企业微信适配器继续使用 Markdown，并保留原有约 4000 字节截断、10 秒超时和 2 次重试行为。由于现有 `wecom_bot.push_*` 函数未改变，旧企业微信配置无需迁移。默认渠道为 `wecom`，因此升级后不会自动向新渠道发消息。

### 凭据和配置

界面中每个渠道都有独立开关和独立凭据行，不再要求用户编辑逗号分隔字符串。配置层仍将开关结果写入 `config/scheduler.json` 的 `notification_channels`，例如：

```json
{
  "notification_channels": ["wecom", "dingtalk", "feishu", "email"]
}
```

Webhook、Token、SendKey、Qmsg Key、邮箱授权码和 API Key 通过 `CredentialStore` 写入 Windows Credential Manager，不写入 JSON。现有的 `deepseek_api_key` 和 `wecom_webhook` 名称继续有效；新 AI Key 使用 `ai_api_key_<provider>`，DeepSeek 同时保留旧名称兼容。

实现不直接依赖 MFAAvalonia 二进制，只复用公开协议形态和接口约定。这样脚本调度项目可以独立控制超时、重试、脱敏和多渠道失败隔离。

## AI API 调研与实现

### 选型

AI 仍采用 OpenAI-compatible `chat/completions` 优先。DeepSeek 保持默认；当前预置供应商包括：

| Provider | 默认 Base URL | 示例模型 |
| --- | --- | --- |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| 智谱 | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` |
| Moonshot | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| 硅基流动 | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-72B-Instruct` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| Ollama | `http://127.0.0.1:11434/v1` | `llama3.2` |

DeepSeek 官方文档说明其 API 兼容 OpenAI 风格调用，具体模型能力仍以各供应商文档为准：[DeepSeek Function Calling](https://api-docs.deepseek.com/guides/function_calling/)、[OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat)。

### 兼容边界

供应商设置与通知渠道设置分离。界面只展示供应商下拉和该供应商对应的模型下拉，Base URL 由代码内置预设管理，不对普通用户暴露编辑入口。现有 `analyze_timeout`、`analyze_completion`、`analyze_failure_report`、`summarize_updates` 和 `enrich_events` 的函数签名不变，只把底层 URL、模型和 Key 改为按 Provider 路由。调用仍发送 `messages`、`temperature`、`max_tokens`，并读取标准 `choices[0].message.content`。

如果供应商的 OpenAI-compatible 层不支持某项高级能力，应由供应商适配层或调用方在后续增加能力探测；本阶段不改变日志分析、失败诊断、日历摘要和结构化事件分析的业务协议。

### 日历卡池与攻略图检索

日历通知摘要和攻略检索对象分开保存。`ai_summary` 继续服务于人类可读的通知正文；`ai_subjects` 保存原文中明确出现、适合攻略搜索的具体对象，结构为 `{name, kind, rank, is_up, evidence}`。`kind` 不限定为角色或武器，可按游戏实际使用干员、卡牌、装备、技能、召唤物等自然表达；`is_up` 只有在原文明确表达主推/UP/限定/概率提升关系时才为真。

攻略图模块优先使用 `ai_subjects`，按对象分别生成查询，例如“游戏名 + 对象名 + 攻略”。不会把版本号、期数、活动类型或卡池宣传名与对象拼成一个查询。旧缓存没有 `ai_subjects` 时，只接受带有明确命名上下文的原文名称；混合卡池公告若只有宣传标题而没有具体对象，则跳过本条泛关键词搜索，等待具体卡池公告或用户手动查询。

这种策略不依赖某一个游戏的卡池命名规则：AI 负责理解游戏语义，攻略层只负责保存和验证“可检索对象”，规则提取仅作为旧数据和 AI 失败时的保守兜底。

## 测试覆盖

已补充 Mock/单元测试，覆盖：

- 企业微信、钉钉、飞书、WxPusher、Server酱、Qmsg 的请求构造和成功响应；
- WxPusher AppToken + UID 与 SPT 两种模式；
- 多渠道发送时单渠道异常隔离；
- QQ 邮箱 SSL 和 163 邮箱 STARTTLS；
- AI 摘要进入统一通知正文；
- 混合卡池、具体对象公告和跨游戏对象类型的攻略检索关键词提取；
- OpenAI-compatible 通义路由、Base URL、模型和标准响应解析；
- 旧企业微信凭据名称和旧 DeepSeek 凭据名称兼容；
- 凭据只进入 Windows Credential Manager，配置 JSON 不保存授权码或 API Key。

测试中不包含 Telegram、Discord、通用 Webhook 和 OneBot 的启用路径，以确保第一阶段实现范围不会意外扩展到境外或未统一接入渠道。
