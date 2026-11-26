---
name: music-playlist-sop
description: 声伴四级降级音乐点播规程：视觉只把握全局与核验，操作严格按「协议/SMTC → UIA结构化控件 → 键盘Tab/End/Ctrl+F聚焦 → 最后才像素点击」降级，严禁手滚死循环与造假。
mcp_servers:
  - shengban_media_mcp
  - shengban_desktop_mcp
inspect_tools:
  - media_transport_control
  - music_list_playlists
  - music_list_tracks
  - screen_inspect_current
act_tools:
  - music_play_control
  - desktop_structured_nav
  - media_transport_control
  - desktop_launch_app
priority: 30
keywords:
  - 音乐
  - 苹果音乐
  - apple music
  - 歌单
  - 放歌
  - 播歌
  - 播放
  - 最后一首
  - 第一首
  - 切歌
  - 下一首
  - 上一首
  - 暂停
  - 音量
---

# 声伴四级降级音乐点播规程 (`music-playlist-sop`)

## 四级操作顺位（严禁绕开整套工具自己在外面反复手滚！）
1. **点播苹果音乐歌单/最后一首/指定歌名（如“打开苹果音乐，播放 systemo 歌单的最后一首歌”或“播放加州旅馆”）**：
   - **一律直接调用 `music_play_control(goal, playlist_query, song_query, position)`**！该工具已内置完整四级顺位：
     - 🥇 明确单曲先走官方 `music://` 协议直达；
     - 🥈 进歌单优先 UIA 结构化选中左栏 + 原生 `ScrollPattern(100%)` 一步到底；
     - 🥉 降级用键盘焦点（`End` / `Ctrl+End` / `PageDown` / `Ctrl+F` 搜索）+ `Enter` 启播；
     - 🆘 最后才像素双击，并以 SMTC 系统正在播放状态核验真声。
   - **严禁**模型自己反复调用 `desktop_scroll` / `desktop_click_element` 手滚歌单！
2. **切歌、暂停、继续、调音量、查现在正在放什么歌**：直接走第 1 顺位 `media_transport_control(action=...)`。
3. **纠错三步人话**：如果用户说“好像不是这首 / 放错了”，立刻停手，对照系统当前正在放的真实曲目，用普通人听得懂的大白话说明**放成了哪首、原因是什么、接下来准备怎么改**，绝不犟着重复瞎滚。
