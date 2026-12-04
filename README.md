# 声伴 · Shengban

面向视障群体的三端辅助产品：浏览器插件、Windows 桌面应用与嵌入式终端。本仓库现阶段开发前两端，并为嵌入式终端预留独立位置与集成边界。

## 三端架构与当前范围

| 端 | 代码位置 | 职责 | 当前状态 |
| :--- | :--- | :--- | :--- |
| 浏览器插件 | `browser_ext/` | 读取网页 DOM、去噪、分区编号及执行网页操作 | 已有实现，继续开发与验收 |
| Windows 桌面应用 | `app/`、`run_shengban.bat` | 语音交互、任务调度、桌面操作、安全确认和反馈 | 已有实现，继续开发与验收 |
| 嵌入式终端 | `embedded/` | 预留独立硬件端及与桌面应用的集成入口 | 尚未实现，硬件、连接方式及协议待定 |

目前浏览器插件与桌面应用通过本机 WebSocket 通信（默认 `ws://127.0.0.1:18765`）。桌面应用内部的 MCP 子进程通过 Windows 命名管道通信；这不是嵌入式终端的通信协议。详见 [嵌入式端预留说明](embedded/README.md)。

[![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-181817)](#快速上手)
[![python](https://img.shields.io/badge/python-3.11%2B-4A5E52)](#快速上手)
[![protocol](https://img.shields.io/badge/MCP-5%20Servers%20%C2%B7%2044%20Tools-686864)](#核心要素)
[![brain](https://img.shields.io/badge/Cloud-Huawei%20CodeArts%20CLI-8C4E27)](#华为云配置)

---

## 核心要素

- **五拍声震与双耳方位**：以物理建模低频声波还原收声轻震、呼吸慢震、毫秒打断、敏感双震与核验单/长震五类反馈，配合等功率双耳声场定位，用听觉感知窗口左右结构。
- **协议、结构化控件与视觉协同**：对外暴露 5 组标准 stdio MCP 服务（44 项工具）与 7 套领域 `SKILL.md`；对内按软件开放程度执行四级自适应路径——能走明文/协议直达的不碰界面，封闭客户端优先走 Windows UIA 控件树与焦点回读键盘导航，全局看屏与自绘区域由 OCR / Computer Use 视觉协同核验与兜底，并加装 3 次盲操作硬熔断。
- **敏感操作语音警告与撤回**：敏感操作先暂停并发出双震，随后语音播报「敏感操作警告」、操作对象及已知细节。播报结束后按 `Enter` 确认，按 `Esc` 或超时取消。文档改写前自动保存快照，空闲时连按两下 `Esc` 可以撤回。
- **本地优先 + 华为云热大脑**：默认本机即可运行（`faster-whisper` 语音识别 + `Edge-TTS` 自然人声 + `RapidOCR`）；配置华为云凭证后可一键切入热常驻 `CodeArts CLI` 大脑、华为云 SIS 语音与华为云 OCR。

---

## 快速上手

### 1. 安装依赖

环境要求 Windows 10 / 11 x64、Python 3.11+：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 启动主程序与浏览器扩展

- **启动声伴主程序**：双击 `run_shengban.bat`，或终端运行：

```powershell
.\.venv\Scripts\python.exe -m app.main              # 标准启动（含桌面窗口）
.\.venv\Scripts\python.exe -m app.main --headless   # 纯后台无界面盲操
.\.venv\Scripts\python.exe -m app.main --demo-buzz  # 试听全部 6 种低频声震与双耳定位
```

- **安装网页去噪编号扩展**：双击 `scripts\install_browser_ext.bat`（或在 Chrome / Edge 扩展管理页开启「开发者模式」→「加载已解压的扩展程序」→ 选择 `browser_ext` 目录）。
- **免配网购演示页**：主程序运行后双击 `scripts\launch_demo_chrome.bat`。
- **运行预设场景**：监控台默认进入使用模式。点击「进入测试模式」后，点击对应场景即可测试。测试会执行对应的操作，退出测试模式后隐藏场景入口。

### 3. 核心盲操快捷键（默认空格 0 延迟接管）

| 快捷键 | 功能 |
| :--- | :--- |
| **按住 `Space`** | 轻震收音说话，松手确认并执行（不向输入框输出空格） |
| **`Ctrl + Alt + S`** | 暂停 / 恢复空格监听（正常打字时切换） |
| **`Esc` / 双击 `Esc`** | 运行或播报中单击毫秒急停；敏感确认时单击取消；空闲双击无损撤回上一步快照 |
| **`Enter`** | 仅在触发敏感动作双震拦截时确认放行 |
| **`Alt + ↑ / ↓`** | 切段重听历史播报 |
| **`Ctrl + ↑ / ↓`** | 加快 / 放慢播报语速 |
| **`Ctrl + Shift + H`** | 一键隐私打码脱敏截图求助（自动模糊密码框、手机号、身份证与银行卡） |
| **`Ctrl + Alt + H`** | 显示 / 隐藏底部监控浮条 |

---

## 华为云配置

CodeArts CLI 是独立程序，`pip install -r requirements.txt` 只安装 Python 依赖，不会安装它。程序会优先查找项目内 `.local-tools/codearts/bin/codearts.exe`，再查找常见用户目录和 PATH。未找到 CLI 时仍可使用本地任务流程。

要将 CLI 安装到本项目所在的 D 盘，可在 PowerShell 中运行 `./scripts/install_codearts_d.ps1`；随后重启声伴。该脚本从华为云官方发布地址下载 Windows x64 安装包，不改动 Python 虚拟环境。CLI 还需要有效的华为云授权和可用的云端服务。

1. 复制 `.env.example` 为 `.env`，填入 `CODEARTS_CLI_AK` / `CODEARTS_CLI_SK` 与华为云 `HUAWEI_CLOUD_AK` / `HUAWEI_CLOUD_SK` / `HUAWEI_CLOUD_PROJECT_ID`。
2. 首次接入 `CodeArts CLI` 时运行 `scripts\trust_codearts_folder.bat` 完成工作目录信任与账号校验。
3. 重启 `run_shengban.bat`，即可启用热常驻华为云大脑与云端 OCR / 语音服务。

---

## 验收与演示

- **真机八项实战测试（T1–T8 + T9 急停纠错护栏）**：关闭运行中的声伴主程序后，双击 `scripts\run_benchmark_8tasks.bat`（或运行 `python scripts\benchmark_live_tasks.py --only T2,T9` 单独抽测）。
- **全链路 MCP 与护栏自动化校验（V1–V11）**：`python scripts\verify_v6_mcp_constrained.py`。
- **内置演示资产**：`demo_files/` 包含报销表、月度汇总、报名表与本地网购测试页；`report/` 收录最新版项目汇报报告与原版批注方案。

---

## 目录结构

```text
├── run_shengban.bat          # 主程序一键启动
├── config.yaml               # 交互、语音、声场、大脑与安全词配置
├── .env.example              # 华为云与 CodeArts CLI 凭证模板
├── requirements.txt          # Python 运行依赖
├── app/                      # 主程序源码（core / input / feedback / safety / brain / mcp_hub / mcp_servers / actuators / ui）
├── embedded/                 # 嵌入式终端预留位置与集成边界（暂无固件实现）
├── skills/                   # 7 大领域标准作业规程 (SKILL.md)
├── browser_ext/              # Chrome / Edge Manifest V3 网页去噪编号扩展
├── demo_files/               # 办公核算、文档汇总与网购演示测试资产
├── scripts/                  # 扩展安装、目录信任、演示启动与自动化验收脚本
└── report/                   # 项目汇报报告与原版批注方案
```

---

## 使用边界与致谢

- 当前面向 Windows 桌面中文语音辅助操作，不替代专业级底层屏幕阅读器（如 NVDA / JAWS）的系统级安装与驱动接管；微信等封闭客户端对图片、表情包与中途状态续接仍在持续演进中。
- 基于 [MCP](https://modelcontextprotocol.io/)、[faster-whisper](https://github.com/SYSTRAN/faster-whisper)、[edge-tts](https://github.com/rany2/edge-tts)、[RapidOCR](https://github.com/RapidAI/RapidOCR)、[pywinauto](https://github.com/pywinauto/pywinauto) 与华为云 CodeArts CLI 构建。
