"""CSV template, export and batch import (UTF-8 with BOM for Excel compatibility)."""
from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime

from . import db

BOM = "\ufeff"

COLUMNS = [
    ("category", "类别"),
    ("code", "编号/批号"),
    ("name", "名称"),
    ("model_spec", "规格型号"),
    ("issuer", "检定机构/厂家/发证机关"),
    ("last_date", "上次日期"),
    ("expiry_date", "有效期至"),
    ("location", "存放位置"),
    ("owner", "负责人"),
    ("status_note", "备注"),
]
HEADER = [zh for _, zh in COLUMNS]
KEYS = [k for k, _ in COLUMNS]

CATEGORY_ALIASES = {
    "instrument": "instrument", "仪器设备": "instrument", "仪器": "instrument", "设备": "instrument",
    "material": "material", "标准物质/试剂": "material", "标准物质": "material", "试剂": "material", "标物": "material",
    "certificate": "certificate", "人员上岗证": "certificate", "上岗证": "certificate", "证书": "certificate", "人员": "certificate",
}

EXAMPLES = {
    "instrument": ["仪器设备", "YQ-2026-001", "紫外可见分光光度计", "UV-2600i", "省计量科学研究院",
                   "2026-01-10", "2027-01-09", "仪器室 A-03", "王丽", "正常使用"],
    "material": ["标准物质/试剂", "GSB 07-3164-2014", "水中氨氮溶液标准样品", "0.500 mg/L", "生态环境部标准样品研究所",
                 "2026-03-15", "2027-03-14", "试剂柜 B2", "李强", "4℃冷藏"],
    "certificate": ["人员上岗证", "SG-2024-0317", "大气采样员上岗证", "环境空气采样", "省生态环境监测中心",
                    "2024-01-10", "2027-01-09", "综合室档案柜", "张伟", ""],
}


def _write(rows: list[list[str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    for r in rows:
        w.writerow(r)
    return BOM + buf.getvalue()


def template_csv(category: str | None = None) -> str:
    rows = [HEADER + ["说明：类别可填 仪器设备 / 标准物质/试剂 / 人员上岗证；日期格式 YYYY-MM-DD；名称、有效期至必填"]]
    if category in EXAMPLES:
        rows.append(EXAMPLES[category])
    else:
        rows.extend(EXAMPLES.values())
    return _write(rows)


def export_csv(items: list[dict]) -> str:
    rows = [HEADER + ["状态", "剩余天数"]]
    for it in items:
        row = []
        for k in KEYS:
            v = it.get(k) or ""
            if k == "category":
                v = db.CATEGORIES.get(v, v)
            row.append(str(v))
        rows.append(row + [it.get("status_label", ""), "" if it.get("days_left") is None else str(it["days_left"])])
    return _write(rows)


def normalize_date(s: str) -> str | None:
    s = (s or "").strip()
    if not s:
        return None
    s = s.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"日期格式无法识别：{s}（应为 YYYY-MM-DD）")


def decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _map_header(header: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    zh_to_key = {zh: k for k, zh in COLUMNS}
    aliases = {"类别": "category", "编号": "code", "批号": "code", "编号/批号": "code", "证书编号": "code",
               "名称": "name", "规格型号": "model_spec", "型号": "model_spec", "规格": "model_spec",
               "检定机构": "issuer", "厂家": "issuer", "发证机关": "issuer", "上次日期": "last_date",
               "检定日期": "last_date", "有效期至": "expiry_date", "有效期": "expiry_date", "存放位置": "location",
               "位置": "location", "负责人": "owner", "持证人": "owner", "备注": "status_note", "状态备注": "status_note"}
    for idx, h in enumerate(header):
        h = (h or "").strip().lstrip(BOM)
        key = zh_to_key.get(h) or aliases.get(h) or (h if h in KEYS else None)
        if key and key not in mapping:
            mapping[key] = idx
    return mapping


def import_csv(conn: sqlite3.Connection, raw: bytes, default_category: str | None = None,
               update_existing: bool = True) -> dict:
    text = decode_bytes(raw).lstrip(BOM)
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    result = {"total": 0, "created": 0, "updated": 0, "skipped": 0, "failed": 0, "errors": []}
    if not rows:
        result["errors"].append({"row": 0, "error": "文件为空"})
        return result
    mapping = _map_header(rows[0])
    if "name" not in mapping or "expiry_date" not in mapping:
        result["errors"].append({"row": 1, "error": "表头缺少必填列「名称」或「有效期至」，请使用下载的模板"})
        result["failed"] = 1
        return result
    for n, row in enumerate(rows[1:], start=2):
        if not any((c or "").strip() for c in row):
            continue
        result["total"] += 1
        rec = {k: (row[i].strip() if i < len(row) else "") for k, i in mapping.items()}
        try:
            cat_raw = rec.get("category", "")
            if cat_raw:
                cat = CATEGORY_ALIASES.get(cat_raw)
                if not cat:
                    raise ValueError(f"类别无法识别：{cat_raw}")
            elif default_category in db.CATEGORIES:
                cat = default_category
            else:
                raise ValueError("缺少类别")
            if not rec.get("name"):
                raise ValueError("名称不能为空")
            expiry = normalize_date(rec.get("expiry_date", ""))
            if not expiry:
                raise ValueError("有效期至不能为空")
            last = normalize_date(rec.get("last_date", ""))
            data = {k: rec.get(k, "") for k in KEYS}
            data.update({"category": cat, "expiry_date": expiry, "last_date": last})
            dup = db.find_duplicate(conn, cat, data.get("code", ""), data["name"])
            if dup:
                if update_existing:
                    db.update_item(conn, dup["id"], data)
                    result["updated"] += 1
                else:
                    result["skipped"] += 1
            else:
                db.create_item(conn, data)
                result["created"] += 1
        except ValueError as e:
            result["failed"] += 1
            result["errors"].append({"row": n, "error": str(e)})
    conn.commit()
    return result
