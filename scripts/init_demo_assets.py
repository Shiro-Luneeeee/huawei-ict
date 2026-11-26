"""生成与方案第五章完全对齐的三大测试演示资产：
1. demo_files/3月份报销表.xlsx  —— 42 行明细，第 4 列“金额(元)”，其中“差旅费”精确合计 3,860 元
2. demo_files/月度汇总.docx     —— 3 月度行政汇总报告底稿，供实测双震写入、核验与快照撤回
3. demo_files/培训报名表.xlsx   —— 包含姓名、电话、岗位 3 列，供场景三附件定位与结构播报实测
"""
from __future__ import annotations

from pathlib import Path
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from docx import Document

ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = ROOT / "demo_files"
DEMO_DIR.mkdir(parents=True, exist_ok=True)


def build_expense_excel() -> Path:
    path = DEMO_DIR / "3月份报销表.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "3月报销明细"

    headers = ["日期", "报销人", "费用类别", "金额(元)", "备注说明"]
    ws.append(headers)

    header_fill = PatternFill("solid", fgColor="14635C")
    header_font = Font(bold=True, color="F7F7F5")
    for col in range(1, 6):
        cell = ws.cell(row=1, column=col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    # 精心构造 42 行：其中 14 笔“差旅费”精确求和 = 3,860 元，其余 28 笔为日常办公/通讯/印刷费
    travel_items = [
        ("2026-03-02", "张明", "差旅费", 420, "高铁往返市郊调研"),
        ("2026-03-04", "李敏", "差旅费", 310, "客户现场实施住宿"),
        ("2026-03-06", "王强", "差旅费", 280, "机场快线及市内交通"),
        ("2026-03-08", "陈婷", "差旅费", 360, "省内交流会住宿"),
        ("2026-03-11", "张明", "差旅费", 240, "动车二等座票款"),
        ("2026-03-13", "赵磊", "差旅费", 350, "项目验收差旅住宿"),
        ("2026-03-15", "李敏", "差旅费", 190, "调研打车票"),
        ("2026-03-17", "周洁", "差旅费", 270, "外地联调高铁票"),
        ("2026-03-19", "王强", "差旅费", 320, "合作方拜访住宿"),
        ("2026-03-21", "陈婷", "差旅费", 210, "城际交通补贴"),
        ("2026-03-24", "赵磊", "差旅费", 260, "复盘会议高铁票"),
        ("2026-03-26", "周洁", "差旅费", 290, "用户访谈差旅住宿"),
        ("2026-03-28", "张明", "差旅费", 180, "机场大巴及地铁"),
        ("2026-03-30", "李敏", "差旅费", 180, "月底汇报城际交通"),
    ]
    assert sum(x[3] for x in travel_items) == 3860

    other_categories = [
        ("办公用品", 85, "A4 复印纸与文件夹"),
        ("印刷装订", 120, "盲文与大字版手册打样"),
        ("通讯网络", 68, "测试机流量包"),
        ("设备耗材", 145, "耳机替换海绵套"),
    ]

    all_rows = []
    t_idx = 0
    for i in range(42):
        if i % 3 == 0 and t_idx < len(travel_items):
            all_rows.append(travel_items[t_idx])
            t_idx += 1
        else:
            cat, amt, note = other_categories[i % len(other_categories)]
            day = (i % 28) + 1
            person = ["张明", "李敏", "王强", "陈婷", "赵磊", "周洁"][i % 6]
            all_rows.append((f"2026-03-{day:02d}", person, cat, amt, note))

    for row in all_rows:
        ws.append(list(row))

    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 10
    ws.column_dimensions["C"].width = 14
    ws.column_dimensions["D"].width = 12
    ws.column_dimensions["E"].width = 28

    wb.save(path)
    return path


def build_monthly_summary_docx() -> Path:
    path = DEMO_DIR / "月度汇总.docx"
    doc = Document()
    doc.add_heading("2026年3月项目行政与费用月度汇总", level=1)
    doc.add_paragraph("一、本月进展概述：顺利完成声伴电脑端本地主程序核心闭环搭建，并通过三类高频无障碍场景实测。")
    doc.add_paragraph("二、设备与耗材支出：本月常规办公用品、手册打样与耳机耗材支出均在预算范围内，票据已归档。")
    doc.add_paragraph("三、差旅费专项核对（待补充）：")
    doc.save(path)
    return path


def build_signup_excel() -> Path:
    path = DEMO_DIR / "培训报名表.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "报名名单"
    ws.append(["姓名", "电话", "岗位"])
    ws.append(["林晓峰", "13800138001", "无障碍体验评测员"])
    ws.append(["陈思语", "13900139002", "前端交互设计师"])
    ws.append(["周文博", "13700137003", "语音算法工程师"])
    ws.append(["赵佳宁", "13600136004", "客服与用户支持"])
    wb.save(path)
    return path


if __name__ == "__main__":
    p1 = build_expense_excel()
    p2 = build_monthly_summary_docx()
    p3 = build_signup_excel()
    print("演示资产已生成：")
    print(" -", p1)
    print(" -", p2)
    print(" -", p3)
