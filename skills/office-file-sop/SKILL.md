---
name: office-file-sop
description: 声伴办公文档与极速搜文件规程：搜寻本机 Word/Excel/PDF、核算报销表格、合同找不同、以及先拆字核对中文姓名后排版生成或追加 Word 文档。
mcp_servers:
  - shengban_office_mcp
inspect_tools:
  - file_search
  - excel_inspect
  - doc_read
act_tools:
  - excel_calculate
  - doc_diff
  - doc_write
  - audio_file_transcribe
priority: 20
keywords:
  - excel
  - word
  - pdf
  - 表格
  - 报销
  - 差旅
  - 汇总
  - 文档
  - 合同
  - 对比
  - 找不同
  - 搜文件
  - 找文件
  - 报名表
  - 录音转文字
  - 转写录音
  - 音频转文字
---

# 声伴办公文档与表格标准作业规程 (`office-file-sop`)

## 强制思维顺序
1. **先摸底后动笔**：需要定位文件先调 `file_search`；算表格前必要时先调 `excel_inspect` 摸清列名，再调 `excel_calculate`。
2. **人名同音字硬拦截**：用户口述创建包含中文姓名（如“丘宏铭 / 邱鸿铭”）的 Word 文档前，若尚未通过偏旁或组词拆字明确写法，**必须先开口温柔逐字核对**，拿到明确拆字回复后再调 `doc_write(mode="create")`。
3. **写改必确认可撤回**：调用 `doc_write(mode="append")` 向已有文档末尾写入内容前，必须经过安全双震确认与快照备份，并重开核验正文落盘。
4. **朋友式人话汇报**：念出计算后的精确数字、命中条数及保存的文件名，不读路径符号或格式标记。
