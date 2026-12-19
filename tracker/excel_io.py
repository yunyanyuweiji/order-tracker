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
# 与 Haloo POD 插件合并导出（单表）
#
# 前 9 列保持公司模板的列位（A 时间 … I 工厂），其中 H 物流类别与插件导出
# 一样写成公式；后面追加异常单的完整信息和 POD 查询标记。以物流单号左连接：
# POD 查到 1 个订单 → 1 行；查到多个 → 展开成多行；没查到 → 保留异常单行、
# POD 列留空并标「未查到」。
# ---------------------------------------------------------------------------
POD_TEMPLATE_COLUMNS = [
    "时间", "店铺名称", "小组", "运营人员", "创建时间",
    "商户订单号", "物流单号", "物流类别", "工厂",
]
POD_APPEND_COLUMNS = [
    "平台", "店铺名称(原订单)", "订单状态", "订单产品总数", "订单编号", "产品ID",
    "下单时间", "物流方式", "承运商", "查询结论", "轨迹条数", "最新轨迹",
    "轨迹摘要", "备注", "是否异常", "是否需复核", "查询用时(秒)", "POD查询",
]
POD_MERGED_COLUMNS = POD_TEMPLATE_COLUMNS + POD_APPEND_COLUMNS

# 原订单列 → 合并表里的列名；店铺名称与模板 B 列重名，故加后缀
_ORIG_ORDER_COLUMNS = [
    ("平台", "平台"),
    ("店铺名称", "店铺名称(原订单)"),
    ("订单状态", "订单状态"),
    ("订单产品总数", "订单产品总数"),
    ("订单编号", "订单编号"),
    ("产品ID", "产品ID"),
    ("下单时间", "下单时间"),
    ("物流方式", "物流方式"),
]

_POD_WIDTHS = {
    "时间": 7, "店铺名称": 28, "小组": 8, "运营人员": 10, "创建时间": 20,
    "商户订单号": 30, "物流单号": 24, "物流类别": 10, "工厂": 8,
    "平台": 10, "店铺名称(原订单)": 26, "订单状态": 10, "订单产品总数": 10,
    "订单编号": 30, "产品ID": 18, "下单时间": 20, "物流方式": 12,
    "承运商": 12, "查询结论": 28, "轨迹条数": 8, "最新轨迹": 44,
    "轨迹摘要": 52, "备注": 26, "是否异常": 8, "是否需复核": 10,
    "查询用时(秒)": 12, "POD查询": 10,
}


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


def build_pod_merged_records(outcomes: List[TrackOutcome], pod_rows,
                             day_stamp: str = "") -> List[dict]:
    """把异常单与 POD 返回的订单行按物流单号左连接，返回按列名组织的行。"""
    clean_rows = _clean_pod_rows(pod_rows)
    by_tracking: Dict[str, List[dict]] = {}
    for row in clean_rows:
        key = _norm_track(row["logisticsNo"])
        if key:
            by_tracking.setdefault(key, []).append(row)

    anomalies = [o for o in (outcomes or []) if getattr(o, "is_anomaly", False)]
    records: List[dict] = []
    for outcome in anomalies:
        job = outcome.job
        tracking = re.sub(r"\s+", "", str(job.tracking_no or "").strip())
        original = job.row if isinstance(job.row, dict) else {}

        anomaly_info = {"物流单号": tracking, "POD查询": ""}
        for src, dst in _ORIG_ORDER_COLUMNS:
            value = original.get(src, "")
            anomaly_info[dst] = "" if value is None else value
        anomaly_info.update({
            "承运商": outcome.carrier_label or "-",
            "查询结论": VERDICT_TEXT.get(outcome.verdict, outcome.verdict),
            "轨迹条数": len(outcome.events),
            "最新轨迹": outcome.latest,
            "轨迹摘要": outcome.digest,
            "备注": outcome.note,
            "是否异常": "是",
            "是否需复核": "是" if outcome.review else "否",
            "查询用时(秒)": round(outcome.elapsed, 1),
        })

        matched_rows = by_tracking.get(_norm_track(tracking), []) if tracking else []
        if matched_rows:
            for pod in matched_rows:
                rec = {
                    "时间": day_stamp,
                    "店铺名称": pod["shopName"],
                    "小组": "",
                    "运营人员": "",
                    "创建时间": pod["createTime"],
                    "商户订单号": pod["merchantOrderNo"],
                    "物流单号": tracking or pod["logisticsNo"],
                    "物流类别": "",
                    "工厂": _pod_center(pod["center"]),
                }
                rec.update(anomaly_info)
                rec["POD查询"] = "已查到"
                records.append(rec)
        else:
            rec = {
                "时间": day_stamp,
                "店铺名称": "",
                "小组": "",
                "运营人员": "",
                "创建时间": "",
                "商户订单号": "",
                "物流单号": tracking,
                "物流类别": "",
                "工厂": "",
            }
            rec.update(anomaly_info)
            rec["POD查询"] = "未查到"
            records.append(rec)
    return records


def export_pod_merged(outcomes: List[TrackOutcome], pod_rows, path: str,
                      now=None) -> Dict[str, int]:
    """导出 POD 合并结果（单表「合并结果」）。返回行数统计。"""
    import datetime as _dt

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    if not path.lower().endswith(".xlsx"):
        path += ".xlsx"
    now = now or _dt.datetime.now()
    day_stamp = f"{now.month}.{now.day}"
    records = build_pod_merged_records(outcomes, pod_rows, day_stamp)
    anomalies = [o for o in (outcomes or []) if getattr(o, "is_anomaly", False)]
    clean_rows = _clean_pod_rows(pod_rows)

    wb = Workbook()
    ws = wb.active
    ws.title = "合并结果"

    fonts = "微软雅黑"
    thin = Side(style="thin", color="DCE5EF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="3478D4")
    head_font = Font(name=fonts, color="FFFFFF", bold=True, size=10)
    body_font = Font(name=fonts, size=10)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)
    left_top = Alignment(horizontal="left", vertical="center", wrap_text=False)

    # 表头
    for idx, col in enumerate(POD_MERGED_COLUMNS, start=1):
        cell = ws.cell(row=1, column=idx, value=col)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = center
        cell.border = border
        ws.column_dimensions[get_column_letter(idx)].width = _POD_WIDTHS.get(col, 14)
    ws.row_dimensions[1].height = 26
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(POD_MERGED_COLUMNS))}{max(2, len(records) + 1)}"

    # 需要按文本存储的长编号列（防止 18 位单号变科学计数法）
    text_cols = {"商户订单号", "物流单号", "商户订单号", "订单编号", "产品ID"}
    template_cols = set(POD_TEMPLATE_COLUMNS)
    wrap_cols = {"最新轨迹", "轨迹摘要", "备注", "查询结论", "店铺名称(原订单)"}

    for r_idx, rec in enumerate(records, start=2):
        for c_idx, col in enumerate(POD_MERGED_COLUMNS, start=1):
            if col == "物流类别":
                value = _pod_formula(r_idx)
            else:
                value = rec.get(col, "")
            cell = ws.cell(row=r_idx, column=c_idx, value=value)
            cell.font = body_font
            cell.border = border
            if col in text_cols:
                cell.number_format = "@"
                cell.value = "" if value is None else str(value)
                cell.alignment = center if col in ("物流单号",) else left_top
            elif col in wrap_cols:
                cell.alignment = left_wrap
            elif col in template_cols:
                cell.alignment = center
            else:
                cell.alignment = left_top

    wb.save(path)
    matched_numbers = 0
    by_tracking = {_norm_track(r["logisticsNo"]) for r in clean_rows if r["logisticsNo"]}
    for outcome in anomalies:
        if _norm_track(outcome.job.tracking_no) in by_tracking:
            matched_numbers += 1
    return {
        "合并行": len(records),
        "异常单": len(anomalies),
        "匹配单号": matched_numbers,
        "未查到": len(anomalies) - matched_numbers,
        "POD订单": len(clean_rows),
    }
