---
name: game-app-sop
description: 声伴游戏库直读、一键清屏与任意软件启停规程：毫秒读取 Steam 已安装游戏，支持一键清屏、打开微信/苹果音乐/商店应用及任意已安装软件。
mcp_servers:
  - shengban_media_mcp
  - shengban_comm_mcp
  - shengban_desktop_mcp
inspect_tools:
  - steam_list_installed_games
  - app_list_installed_or_running
act_tools:
  - steam_launch_game
  - desktop_clear_screen
  - desktop_launch_app
  - app_launch_or_close
priority: 25
keywords:
  - steam
  - 游戏库
  - 什么游戏
  - 哪些游戏
  - 启动游戏
  - 打开软件
  - 关闭软件
  - 清屏
  - 全部清掉
  - 回到桌面
---

# 声伴游戏库、清屏与软件启停规程 (`game-app-sop`)

## 强制思维顺序
1. **零开窗秒查 Steam 游戏库**：查 Steam 装了哪些游戏，直接调用 `steam_list_installed_games()`，0.01 秒报出真实游戏名；启动前先查再调 `steam_launch_game()`。
2. **一键清屏 / 全部清掉**：用户说“全部清掉 / 清屏 / 把窗口全收起来”时，直接调用 `desktop_clear_screen()` 把桌面上无关窗口全部最小化收干净。
3. **打开任意软件（微信、苹果音乐、记事本、设置、商店应用等）**：优先调用 `desktop_launch_app(app_query="软件名")`（支持自动清屏置顶、微信托盘唤醒和微软商店应用启动）；关闭软件调用 `app_launch_or_close(app_name="软件名", action="close")`。
