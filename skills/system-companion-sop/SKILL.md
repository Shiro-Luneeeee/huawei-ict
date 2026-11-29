---
name: system-companion-sop
description: 声伴贴身系统管家与安全守卫规程：查询时间电量网络、剪贴板记忆、语音定时备忘、连招宏、快照双击撤回以及隐私自动打码求助截图。
mcp_servers:
  - shengban_comm_mcp
  - shengban_media_mcp
inspect_tools:
  - system_health_and_status
  - clipboard_and_reminder
  - media_transport_control
  - voice_manage
act_tools:
  - system_health_and_status
  - clipboard_and_reminder
  - safety_undo_or_privacy_capture
  - voice_manage
priority: 15
keywords:
  - 几点
  - 电量
  - 充电
  - 网络
  - wifi
  - 卡死
  - 未响应
  - 锁屏
  - 剪贴板
  - 备忘
  - 提醒
  - 撤回
  - 撤销
  - 隐私
  - 打码
  - 截图求助
  - 盯梢
  - 连招
  - 换声音
  - 换音色
  - 华小美
  - 华小蕊
  - 华小飞
  - 声音复刻
  - 什么语音
---

# 声伴贴身系统管家与安全护栏规程 (`system-companion-sop`)

## 强制思维顺序
1. **秒级诊断**：时间、电量、Wi-Fi、卡死软件检查全部直接调用 `system_health_and_status(check_type)`。
2. **提醒与剪贴板**：记忆或检索剪贴板/待办提醒/盯梢/连招统一调用 `clipboard_and_reminder(...)`。
3. **后悔药与求助保护**：撤回上次文件或网页改写以及生成隐私脱敏截图调用 `safety_undo_or_privacy_capture(...)`，绝不让隐私信息外泄。
