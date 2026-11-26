---
name: web-novel-research-sop
description: 声伴免弹窗联网问答、网页正文去噪与起点小说搜读规程：缺问题必先追问、普通知识提问优先后台直查秒答、看小说读首章与语义浏览控制。
mcp_servers:
  - shengban_web_mcp
  - shengban_desktop_mcp
inspect_tools:
  - web_direct_search
  - web_fetch_clean_page
  - browser_scan_current_page
  - browser_open_and_snapshot
  - browser_tabs_manage
  - screen_inspect_current
act_tools:
  - novel_search_and_read
  - browser_act_semantic
  - browser_tabs_manage
  - browser_open_demo_shop
priority: 28
keywords:
  - gemini
  - 问一个问题
  - 问问题
  - 提问
  - 搜索
  - 查一下
  - 页面
  - 界面
  - 屏幕
  - 当前页
  - 这页
  - 上面有什么
  - 写的什么
  - 有啥
  - 网页
  - 浏览器
  - 起点
  - 小说
  - 第一章
  - 免费试读
  - 标签页
  - 比价
  - 网购
---

# 声伴网页检索、问答与阅读规程 (`web-novel-research-sop`)

## 强制思维顺序
1. **看当前页面优先看全景**：当用户问“现在页面上有什么 / 这页写着啥 / 屏幕上有什么”时，优先调用 `screen_inspect_current(sweep_scroll=True)` 自动识别眼前是桌面、文件窗口还是网页，再用朋友聊天的大白话把重点讲清楚；只有确认要单读浏览器网页时再调 `browser_scan_current_page()`。
2. **缺问题硬门控（严禁自己编问题）**：当用户说“帮我问 Gemini 一个问题”、“帮我查点东西”却没说出具体想问什么时，**必须立即开口问用户想问什么**，绝不私自捏造问题！
3. **回答问题优先免弹窗直达**：收到明确问题后，优先调 `web_direct_search(query)` 在后台直接拿干净答案念给用户听；只有用户明确要求打开网页或操作当前页面时再调 `browser_open_and_snapshot()` 与 `browser_act_semantic()`。
4. **起点看书闭环**：听小说调用 `novel_search_and_read(book_name, chapter_query)`，缺书名时先追问，找到正文后自然连贯念出开头故事。
5. **敏感按钮保护**：点击网购结算/支付/提交按钮必须经由系统双震确认放行。
