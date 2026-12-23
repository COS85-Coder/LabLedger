"""Demo data: 12 realistic environmental-monitoring lab records, dates relative to today."""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from . import db


def _d(today: date, days: int) -> str:
    return (today + timedelta(days=days)).isoformat()


def demo_records(today: date | None = None) -> list[dict]:
    t = today or date.today()
    R = [
        # category, code, name, spec, issuer, last_offset, expiry_offset, location, owner, note
        ("instrument", "YQ-FG-003", "紫外可见分光光度计", "UV-2600i（岛津）", "浙江省计量科学研究院", -380, -12,
         "仪器室 A-03", "王丽", "已停用，等待送检"),
        ("instrument", "YQ-SP-001", "气相色谱仪", "GC-2030（FID/ECD）", "省计量科学研究院", -360, 5,
         "色谱室 B-01", "陈浩", "预约下周一上门检定"),
        ("instrument", "YQ-CY-007", "红外测油仪", "OIL-460 型", "市计量测试院", -348, 21,
         "仪器室 A-05", "王丽", "正常使用"),
        ("instrument", "YQ-PH-012", "便携式 pH 计", "PHBJ-260 型", "省计量科学研究院", -120, 240,
         "现场采样组设备柜", "赵磊", "每周用前两点校准"),
        ("instrument", "YQ-YZ-002", "原子吸收分光光度计", "AA-6880（石墨炉/火焰）", "中国计量科学研究院", -200, 165,
         "仪器室 A-01", "刘敏", "空心阴极灯状态良好"),
        ("material", "GSB 07-3161-2014 / 2036108", "COD 有证标准样品", "化学需氧量 150 mg/L", "生态环境部标准样品研究所",
         -740, -5, "试剂冷藏柜 C1", "李强", "已过期，待报废登记"),
        ("material", "GSB 07-3164-2014 / 2005142", "氨氮标准溶液", "500 mg/L", "生态环境部标准样品研究所",
         -363, 3, "试剂冷藏柜 C1", "李强", "4℃冷藏"),
        ("material", "BW-ZL-2025-09", "总磷标准储备液", "50.0 mg/L（自配）", "实验室自配（以有证标样标定）",
         -345, 18, "试剂冷藏柜 C2", "李强", "剩余约 200 mL"),
        ("material", "GSB 07-3174-2014 / 203355", "水中六价铬标样", "六价铬 0.400 mg/L", "生态环境部标准样品研究所",
         -90, 275, "试剂冷藏柜 C1", "李强", "未开封"),
        ("certificate", "SJ-2023-1182", "水环境检测员五级上岗证", "水和废水 监测项目 18 项", "省生态环境监测中心",
         -1068, 27, "综合室档案柜", "周婷", "需安排复审考核"),
        ("certificate", "QS-2025-0066", "室内空气检测授权签字人证书", "室内环境空气 / 授权签字", "省市场监督管理局",
         -410, 685, "质量负责人办公室", "孙建华", ""),
        ("certificate", "SG-2023-0317", "大气采样员上岗证", "环境空气与废气采样", "省生态环境监测中心",
         -1105, -9, "综合室档案柜", "张伟", "已暂停外出现场采样"),
    ]
    out = []
    for cat, code, name, spec, issuer, lo, eo, loc, owner, note in R:
        out.append({
            "category": cat, "code": code, "name": name, "model_spec": spec, "issuer": issuer,
            "last_date": _d(t, lo), "expiry_date": _d(t, eo), "location": loc, "owner": owner, "status_note": note,
        })
    return out


HISTORY = {
    "YQ-FG-003": [(-745, -380, "浙江省计量科学研究院", "检定合格")],
    "YQ-SP-001": [(-725, -360, "省计量科学研究院", "校准合格，FID 响应正常")],
    "SJ-2023-1182": [],
}


def seed_demo(conn: sqlite3.Connection, today: date | None = None, force: bool = False) -> int:
    if db.count_items(conn) > 0 and not force:
        return 0
    n = 0
    for rec in demo_records(today):
        item = db.create_item(conn, rec)
        n += 1
        if rec["last_date"]:
            db.add_calibration_log(conn, item["id"], rec["last_date"], rec["expiry_date"], rec["issuer"],
                                   "初始登记")
        for lo, eo, agency, note in HISTORY.get(rec["code"], []):
            t = today or date.today()
            db.add_calibration_log(conn, item["id"], _d(t, lo), _d(t, eo + 0), agency, note)
    conn.commit()
    return n
