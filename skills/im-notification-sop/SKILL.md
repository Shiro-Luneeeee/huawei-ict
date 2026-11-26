---
name: im-notification-sop
description: 声伴微信聊天与消息通知规程：明确区分“打开微信/看和某人历史聊天”与“查系统新通知”，操作遵循结构化优先、视觉全局核对气泡颜色，绝不拿空通知敷衍，发消息必双震确认。
mcp_servers:
  - shengban_comm_mcp
  - shengban_desktop_mcp
inspect_tools:
  - notification_list_recent
  - wechat_read_messages
  - desktop_structured_nav
act_tools:
  - desktop_launch_app
  - desktop_clear_screen
  - comm_send_message
  - desktop_send_chat_message
priority: 35
keywords:
  - 微信
  - 聊天
  - 消息
  - 通知
  - 谁发
  - 飞书
  - 钉钉
  - 发消息
  - 发信息
  - 回复
  - qq
---

# 声伴微信聊天与消息通知规程 (`im-notification-sop`)

## 强制分流规则（绝不敷衍用户！）
1. **用户说“打开微信”**：直接调用 `desktop_launch_app(app_query="微信")`，实实在在拉起微信窗口放到最前面（若同时说“全部清掉”，先调 `desktop_clear_screen()`）。
2. **用户说“打开微信看我和某人的聊天记录 / 看看我和某某聊了什么”**：
   - **必须直接调用 `wechat_read_messages(contact_query="某某")`**！它会自动拉起微信、在左侧列表按字面/同音找人、核对右上聊天标题并辨别绿白气泡分清“你说/对方说”。
   - 严禁只查空系统通知中心就敷衍，也严禁在没找到时乱点别人的聊天或进搜一搜网络结果；找不到或遇同音候选时老实汇报并温柔核对。
3. **用户只问“刚才有没有新通知/新消息”**：优先第 1 顺位调用 `notification_list_recent(app_filter, sender_filter)` 免打扰速查。
4. **对外发消息硬核对**：缺收件人或正文必先温柔追问；真正发送必须走双震确认让用户按回车放行。
