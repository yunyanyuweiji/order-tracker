# -*- coding: utf-8 -*-
"""Excel 读入、筛选、导出。

读入时统一用 dtype=str：订单号动辄 18 位，用数字读会被 Excel/pandas
改成浮点数丢掉末尾几位，导出后单号就废了。
"""
from __future__ import annotations

import os
import re
from typing import Dict, List

import pandas as pd

from .models import OrderJob, TrackOutcome, VERDICT_TEXT

# 表格列名（严格按需求）
CANONICAL_COLUMNS = [
    "平台",
    "店铺名称",
    "订单状态",
    "订单产品总数",
    "订单编号",
    "产品ID",
    "下单时间",
    "物流方式",
    "跟踪号",
]

TRACKING_ALIASES = ["跟踪号", "追踪号", "运单号", "物流单号", "trackingnumber", "trackingno"]
CARRIER_ALIASES = ["物流方式", "物流公司", "承运商", "配送方式", "派送方式"]
STATUS_ALIASES = ["订单状态", "状态"]

SHIPPED_MARK = "已发货"

# 物流方式列里的关键字 -> 承运商 key
CARRIER_KEYWORDS = {
    "gofo": ["gofo", "gofo express", "狗佛"],
    "usps": ["usps", "united states postal", "美国邮政"],
    "yanwen": ["yanwen", "yw56", "燕文"],
    "speedx": ["speedx", "speed x", "spx"],
    "swiftx": ["swiftx", "swift x", "迅捷", "swift"],
    "ups": ["ups", "联合包裹"],
    "fedex": ["fedex", "联邦快递"],
}

EXTRA_COLUMNS = [
    "承运商",
    "查询结论",
    "轨迹条数",
    "最新轨迹",
    "轨迹摘要",
    "备注",
    "是否异常",
    "是否需复核",
    "查询用时(秒)",
]


def _clean_name(name) -> str:
    s = str(name).replace("\ufeff", "").replace("\u3000", " ")
    s = re.sub(r"\s+", "", s)
    return s.strip()


def _normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    """把“追踪号”“运单号”等别名统一成“跟踪号”，列名去空格。"""
    alias_map: Dict[str, str] = {}
    for canonical, aliases in (
        ("跟踪号", TRACKING_ALIASES),
        ("物流方式", CARRIER_ALIASES),
        ("订单状态", STATUS_ALIASES),
    ):
        for a in aliases:
            alias_map[_clean_name(a).lower()] = canonical

    renamed = {}
    for col in df.columns:
        key = _clean_name(col).lower()
        renamed[col] = alias_map.get(key, str(col).strip())
    df = df.rename(columns=renamed)
    return _merge_duplicate_columns(df)


def _merge_duplicate_columns(df: pd.DataFrame) -> pd.DataFrame:
    """同一张表里同时出现“跟踪号”和“追踪号”时，把两列合成一列。

    不合并的话 pandas 会出现同名列，to_dict / to_excel 都会静默丢数据。
    取值规则：先看第一列，空的值用后面同名列补上。
    """
    if not df.columns.duplicated().any():
        return df

    merged = {}
    for name in dict.fromkeys(df.columns):
        block = df.loc[:, df.columns == name]
        series = block.iloc[:, 0]
        for j in range(1, block.shape[1]):
            blank = series.astype(str).str.strip() == ""
            series = series.where(~blank, block.iloc[:, j])
        merged[name] = series
    return pd.DataFrame(merged, index=df.index)


def read_orders(path: str) -> pd.DataFrame:
    """读整张表，全部按字符串处理，去掉每个单元格首尾空白。"""
    if not os.path.exists(path):
        raise FileNotFoundError(f"文件不存在：{path}")
    df = pd.read_excel(path, dtype=str, keep_default_na=False)
    df = _normalize_columns(df)

    strip = lambda v: v.strip() if isinstance(v, str) else v  # noqa: E731
    if hasattr(df, "map"):          # pandas >= 2.1
        df = df.map(strip)
    else:                            # pandas 1.x / 2.0
        df = df.applymap(strip)

    if "订单状态" not in df.columns:
        raise ValueError("表格里找不到「订单状态」列，请检查表头是否与模板一致。")
    if "跟踪号" not in df.columns:
        raise ValueError("表格里找不到「跟踪号」（或「追踪号」）列，请检查表头。")
    return df


def filter_shipped(df: pd.DataFrame) -> pd.DataFrame:
    mask = df["订单状态"].astype(str).str.contains(SHIPPED_MARK, na=False)
    return df.loc[mask].copy()


def guess_carrier(logistics: str, tracking_no: str) -> str:
    """先看“物流方式”列，认不出来再按单号格式兜底。"""
    text = (logistics or "").lower()
    for key, words in CARRIER_KEYWORDS.items():
        if any(w in text for w in words):
            return key

    no = (tracking_no or "").strip().upper()
    if no.startswith("GFUS"):
        return "gofo"
    if no.startswith("YWE"):
        return "yanwen"
    if no.startswith("SWX"):
        return "swiftx"
    if no.startswith("SPXM"):
        return "speedx"
    if re.fullmatch(r"(94|93|92|95)\d{18,22}", no):
        return "usps"
    if re.fullmatch(r"[A-Z]{2}\d{9}US", no):
        return "usps"
    if re.fullmatch(r"1Z[0-9A-Z]{16}", no):
        return "ups"
    if re.fullmatch(r"\d{12}|\d{15}", no):
        return "fedex"
    return ""


def build_jobs(df: pd.DataFrame) -> List[OrderJob]:
    jobs: List[OrderJob] = []
    for i, row in enumerate(df.to_dict("records"), start=2):  # 从第 2 行开始（1 是表头）
        no = str(row.get("跟踪号", "") or "").strip()
        no = re.sub(r"\s+", "", no)          # 单号里夹空格是人手复制常见的坑
        way = str(row.get("物流方式", "") or "").strip()
        jobs.append(
            OrderJob(index=i, row=row, tracking_no=no, carrier=guess_carrier(way, no))
        )
    return jobs


def _build_frame(outcomes: List[TrackOutcome]) -> pd.DataFrame:
    records = []
    for o in outcomes:
        rec = dict(o.job.row)
        rec.update(
            {
                "承运商": o.carrier_label or "-",
                "查询结论": VERDICT_TEXT.get(o.verdict, o.verdict),
                "轨迹条数": len(o.events),
                "最新轨迹": o.latest,
                "轨迹摘要": o.digest,
                "备注": o.note,
                "是否异常": "是" if o.is_anomaly else "否",
                "是否需复核": "是" if o.review else "否",
                "查询用时(秒)": round(o.elapsed, 1),
            }
        )
        records.append(rec)

    df = pd.DataFrame(records)
    if df.empty:
        return pd.DataFrame(columns=CANONICAL_COLUMNS + EXTRA_COLUMNS)

    ordered = [c for c in CANONICAL_COLUMNS if c in df.columns]
    ordered += [c for c in EXTRA_COLUMNS if c in df.columns]
    ordered += [c for c in df.columns if c not in ordered]
    return df[ordered]


def _style_sheet(ws, df: pd.DataFrame, highlight_col: str = "是否异常"):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill("solid", fgColor="2563EB")
    head_font = Font(color="FFFFFF", bold=True, size=11)
    thin = Side(style="thin", color="DBEAFE")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    warn_fill = PatternFill("solid", fgColor="FEF3C7")

    for idx, col in enumerate(df.columns, start=1):
        cell = ws.cell(row=1, column=idx)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

        width = max([len(str(col))] + [len(str(v)) for v in df[col].head(200).tolist()])
        ws.column_dimensions[get_column_letter(idx)].width = min(max(10, width + 2), 46)

    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 24
    if df.empty:
        return

    try:
        flag_col = list(df.columns).index(highlight_col) + 1
    except ValueError:
        flag_col = 0

    for r in range(2, len(df) + 2):
        for c in range(1, len(df.columns) + 1):
            ws.cell(row=r, column=c).border = border
        if flag_col and ws.cell(row=r, column=flag_col).value == "是":
            for c in range(1, len(df.columns) + 1):
                ws.cell(row=r, column=c).fill = warn_fill


def export_results(outcomes: List[TrackOutcome], path: str) -> Dict[str, int]:
    """导出三张表：异常单 / 待复核 / 全部结果。返回每张表的行数。"""
    df = _build_frame(outcomes)
    anomaly = df[df["是否异常"] == "是"] if not df.empty else df
    review = df[df["是否需复核"] == "是"] if not df.empty else df

    if not path.lower().endswith(".xlsx"):
        path += ".xlsx"

    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        anomaly.to_excel(writer, sheet_name="异常单", index=False)
        review.to_excel(writer, sheet_name="待复核", index=False)
        df.to_excel(writer, sheet_name="全部结果", index=False)

        wb = writer.book
        for sheet_name, frame in (("异常单", anomaly), ("待复核", review), ("全部结果", df)):
            _style_sheet(wb[sheet_name], frame)

    return {"异常单": len(anomaly), "待复核": len(review), "全部结果": len(df)}


# ---------------------------------------------------------------------------
# 与 Haloo POD 插件联动导出：原三张表 + 插件同款「订单」分表
#
# 异常单/待复核/全部结果 与普通导出一致；「订单」分表只放插件实际查到的订单，
# 列顺序、H 列公式、字体/配色/边框/冻结/筛选/列宽与 HalooPOD订单查询助手
# v1.8.0 的 exportExcel() 保持一致。
# ---------------------------------------------------------------------------
POD_SHEET_NAME = "订单"
POD_TEMPLATE_COLUMNS = [
    "时间", "店铺名称", "小组", "运营人员", "创建时间",
    "商户订单号", "物流单号", "物流类别", "工厂",
]


def _pod_formula(row_no: int) -> str:
    return (
        f'=IF(LEFT(G{row_no},2)="92","USPS",IF(LEFT(G{row_no},2)="GF","GOFO",'
        f'IF(LEFT(G{row_no},2)="SW","SwiftX",IF(LEFT(G{row_no},2)="93","USPS",""))))'
    )


def _norm_track(value) -> str:
    return re.sub(r"\s+", "", str(value or "").strip()).upper()


def _clean_pod_rows(pod_rows) -> List[dict]:
    clean: List[dict] = []
    for row in pod_rows or []:
        if not isinstance(row, dict):
            continue
        clean.append({
            "logisticsNo": str(row.get("logisticsNo") or "").strip(),
            "merchantOrderNo": str(row.get("merchantOrderNo") or "").strip(),
            "createTime": str(row.get("createTime") or "").strip(),
            "shopName": str(row.get("shopName") or "").strip(),
            "center": str(row.get("center") or "").strip(),
        })
    return clean


def _pod_center(value: str) -> str:
    text = str(value or "").strip()
    if "美西" in text:
        return "美西"
    if "美东" in text:
        return "美东"
    return text


def _pod_visual_len(value) -> int:
    if isinstance(value, dict):
        return 0
    text = "" if value is None else str(value)
    return sum(2 if ord(ch) > 255 else 1 for ch in text)


def _pod_auto_widths(headers, rows, cap: int = 40) -> List[int]:
    widths: List[int] = []
    for i, header in enumerate(headers):
        best = _pod_visual_len(header)
        for row in rows:
            length = _pod_visual_len(row[i] if i < len(row) else "")
            if length > best:
                best = length
        widths.append(min(cap, max(8, best + 4)))
    return widths


def export_pod_merged(outcomes: List[TrackOutcome], pod_rows, path: str,
                      now=None) -> Dict[str, int]:
    """导出：异常单 / 待复核 / 全部结果 + 插件同款「订单」分表。

    「订单」分表只写插件实际查到的订单（未查到的异常单只留在异常单里）。
    """
    import datetime as _dt

    from openpyxl import load_workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    if not path.lower().endswith(".xlsx"):
        path += ".xlsx"
    now = now or _dt.datetime.now()
    day_stamp = f"{now.month}.{now.day}"

    stats = export_results(outcomes, path)
    wb = load_workbook(path)
    ws = wb.create_sheet(POD_SHEET_NAME)

    orders = [
        row for row in _clean_pod_rows(pod_rows)
        if row["logisticsNo"] or row["merchantOrderNo"] or row["createTime"] or row["shopName"]
    ]

    thin = Side(style="thin", color="D8E6FF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="1266E8")
    head_font = Font(name="宋体", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="宋体", size=11)
    center = Alignment(horizontal="center", vertical="center")

    # 表头
    for c_idx, col in enumerate(POD_TEMPLATE_COLUMNS, start=1):
        cell = ws.cell(row=1, column=c_idx, value=col)
        cell.font = head_font
        cell.fill = head_fill
        cell.border = border
        cell.alignment = center
    ws.row_dimensions[1].height = 24

    width_rows = []
    for r_idx, row in enumerate(orders, start=2):
        values = [
            day_stamp,
            row["shopName"],
            "",
            "",
            row["createTime"],
            row["merchantOrderNo"],
            row["logisticsNo"],
            _pod_formula(r_idx),
            _pod_center(row["center"]),
        ]
        width_rows.append([values[0], values[1], "", "", values[4], values[5], values[6], None, values[8]])
        for c_idx, value in enumerate(values, start=1):
            cell = ws.cell(row=r_idx, column=c_idx, value=value)
            cell.font = body_font
            cell.border = border
            cell.alignment = center
            if c_idx != 8:
                cell.number_format = "@"

    widths = _pod_auto_widths(POD_TEMPLATE_COLUMNS, width_rows, cap=40)
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:I1"
    ws.sheet_format.defaultRowHeight = 18
    try:
        wb.calculation.fullCalcOnLoad = True
    except Exception:  # noqa: BLE001
        pass
    wb.save(path)

    by_tracking = {_norm_track(row["logisticsNo"]) for row in orders if row["logisticsNo"]}
    anomalies = [o for o in (outcomes or []) if getattr(o, "is_anomaly", False)]
    anomaly_numbers = {_norm_track(o.job.tracking_no) for o in anomalies if _norm_track(o.job.tracking_no)}
    matched = len(anomaly_numbers & by_tracking)
    return {
        **stats,
        "订单": len(orders),
        "匹配单号": matched,
        "未查到": len(anomaly_numbers) - matched,
    }
