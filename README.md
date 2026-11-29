# 声伴 · Shengban

面向视障群体的 Windows 本地优先语音交互与桌面操作助手。

[![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-181817)](#快速上手)
[![python](https://img.shields.io/badge/python-3.11%2B-4A5E52)](#快速上手)
[![protocol](https://img.shields.io/badge/MCP-5%20Servers%20%C2%B7%2044%20Tools-686864)](#核心要素)
[![brain](https://img.shields.io/badge/Cloud-Huawei%20CodeArts%20CLI-8C4E27)](#华为云配置)

---

## 核心要素

- **五拍声震与双耳方位**：以物理建模低频声波还原收声轻震、呼吸慢震、毫秒打断、敏感双震与核验单/长震五类反馈，配合等功率双耳声场定位，用听觉感知窗口左右结构。
- **协议、结构化控件与视觉协同**：对外暴露 5 组标准 stdio MCP 服务（44 项工具）与 7 套领域 `SKILL.md`；对内按软件开放程度执行四级自适应路径——能走明文/协议直达的不碰界面，封闭客户端优先走 Windows UIA 控件树与焦点回读键盘导航，全局看屏与自绘区域由 OCR / Computer Use 视觉协同核验与兜底，并加装 3 次盲操作硬熔断。
- **代码级安全门与一键反悔**：付款结算、改写/删除文件、对外发消息等敏感操作在本地命名管道层硬拦截，逐项念清并双震待确认后方才放行；文档改写前自动保存快照，空闲连按两下 `Esc` 按字节还原。
- **本地优先 + 华为云热大脑**：默认本机即可运行（`faster-whisper` 语音识别 + `Edge-TTS` 自然人声 + `RapidOCR`）；配置华为云凭证后可一键切入热常驻 `CodeArts CLI` 大脑、华为云 SIS 语音与华为云 OCR。

---

## 快速上手

### 1. 安装依赖

环境要求 Windows 10 / 11 x64、Python 3.11+：

```powershell
pip install -r requirements.txt
```

### 2. 启动主程序与浏览器扩展

- **启动声伴主程序**：双击 `run_shengban.bat`，或终端运行：

```powershell
python -m app.main              # 标准启动（含监控浮条）
python -m app.main --headless   # 纯后台无界面盲操
python -m app.main --demo-buzz  # 试听全部 6 种低频声震与双耳定位
```

- **安装网页去噪编号扩展**：双击 `scripts\install_browser_ext.bat`（或在 Chrome / Edge 扩展管理页开启「开发者模式」→「加载已解压的扩展程序」→ 选择 `browser_ext` 目录）。
- **免配网购演示页**：主程序运行后双击 `scripts\launch_demo_chrome.bat`。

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
