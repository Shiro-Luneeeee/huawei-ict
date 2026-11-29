---
name: desktop-screen-sop
description: 声伴全局态势感知与四级降级桌面操控规程：视觉截屏只负责把握全局与校验结果，实际操作按「MCP协议 → UIA结构化控件 → 键盘Tab/方向键焦点切换 → 最后才像素点击」层层降级。
mcp_servers:
  - shengban_desktop_mcp
  - shengban_web_mcp
  - shengban_comm_mcp
inspect_tools:
  - screen_inspect_current
  - desktop_structured_nav
  - desktop_inspect_ui
  - browser_scan_current_page
  - desktop_find_wechat_file
act_tools:
  - screen_continue_reading
  - desktop_clear_screen
  - desktop_structured_nav
  - desktop_launch_app
  - desktop_focus_and_scale
  - desktop_send_chat_message
  - wechat_read_messages
  - music_play_control
  - desktop_click_element
  - desktop_scroll
  - desktop_type_text
  - desktop_press_keys
priority: 32
keywords:
  - 桌面
  - 桌面上
  - 电脑桌面
  - 现在有什么
  - 当前有什么
  - 开着什么
  - 页面
  - 界面
  - 屏幕
  - 屏幕上
  - 当前页
  - 这页
  - 窗口里
  - 上面有什么
  - 写的什么
  - 有啥
  - 接着念
  - 继续念
  - 继续往下念
  - 往下翻
  - 放大窗口
  - 微信附件
---

# 声伴全局看屏与四级降级桌面操控规程 (`desktop-screen-sop`)

## 核心原则（眼睛看全局，动手按四级顺位！）
1. **👀 视觉用来把握全局与核验**：用户问“现在页面/桌面/屏幕上有什么”或需要确认当前窗口现状时，调用 `screen_inspect_current(target_hint, sweep_scroll=True)`，用普通盲人听得懂的大白话交代全部可见窗口、左栏与当前内容（严禁 `cmd`、`文件资源管理器`、`Explorer`、`UIA`、`OCR`、`MCP`、`路径`、`__pycache__` 等术语）。
2. **🥈🥉 操作优先结构化控件与键盘焦点**：在没有现成数据协议的软件里要找按钮、跳底、搜索时，优先调用 `desktop_structured_nav(action="select|invoke|tab_find|jump_bottom|search")` 通过 UIA 控件树或带焦点朗读的 `Tab`/`End`/`Ctrl+F` 完成。
3. **🆘 像素点击/滚轮排最后并受熔断保护**：只有前三级全不通时才用 `desktop_click_element`/`desktop_scroll`，绝不连续盲滚；受阻或被用户纠错时立刻停手，用大白话讲清没干好的地方、原因和下一步怎么改。
