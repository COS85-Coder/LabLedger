"""Optional AI smart entry: LLM (OpenAI-compatible) with a local regex fallback."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

import httpx

from . import config

FIELDS = ["category", "code", "name", "model_spec", "issuer", "last_date", "expiry_date", "location", "owner"]

SAMPLE_TEXTS = {
    "certificate_doc": (
        "检定证书\n证书编号：JD2026-04518\n器具名称：紫外可见分光光度计\n型号/规格：UV-2600i\n"
        "制造单位：岛津企业管理（中国）有限公司\n检定单位：浙江省计量科学研究院\n"
        "检定日期：2026年11月20日\n有效期至：2027年11月19日\n"
        "送检单位：市生态环境监测站\n存放地点：仪器室 A-03\n设备管理员：王丽"
    ),
    "label": (
        "标准物质标签\n名称：水中氨氮溶液标准样品\n批号：GSB 07-3164-2014 / 2005138\n"
        "浓度：(0.500 ± 0.023) mg/L\n生产单位：生态环境部标准样品研究所\n"
        "定值日期：2026-03-15\n有效期至：2027-03-14\n储存：4℃冷藏\n存放位置：试剂柜 B2\n保管人：李强"
    ),
    "chat": (
        "小张的大气采样员上岗证快到期了，证书编号 SG-2024-0317，浙江省生态环境监测中心发的，"
        "2024.01.10 发证，有效期到 2027年1月9日，在综合室档案柜。"
    ),
}


# ---------------------------------------------------------------- helpers
def _norm_digits(s: str) -> str:
    return s.translate(str.maketrans("０１２３４５６７８９", "0123456789"))


DATE_RE = re.compile(
    r"(\d{4})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})\s*日?"
    r"|(\d{4})\s*年\s*(\d{1,2})\s*月(?!\s*\d)"
)


def _find_dates(text: str) -> list[tuple[int, int, date, bool]]:
    """Return (start, end, date, month_only)."""
    out = []
    for m in DATE_RE.finditer(text):
        try:
            if m.group(1):
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                out.append((m.start(), m.end(), d, False))
            else:
                d = date(int(m.group(4)), int(m.group(5)), 1)
                out.append((m.start(), m.end(), d, True))
        except ValueError:
            continue
    return out


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    m += 1
    import calendar
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


LAST_LABELS = ["检定日期", "校准日期", "校验日期", "测试日期", "发证日期", "签发日期", "批准日期", "定值日期",
               "生产日期", "配制日期", "开封日期", "上次检定", "上次校准", "最近检定", "检定时间", "校准时间"]
EXPIRY_LABELS = ["有效期至", "有效日期至", "有效期到", "有效期截止", "有效截至", "有效截止", "失效日期", "到期日期",
                 "到期日", "下次检定日期", "下次校准日期", "建议复校日期", "复校日期", "截止日期", "复审日期",
                 "有效期", "到期", "失效", "下次检定", "下次校准"]


def _label_before(text: str, start: int, window: int = 14) -> str:
    seg = text[max(0, start - window):start]
    # only look at the current line / clause
    seg = re.split(r"[\n。；;，,]", seg)[-1]
    return seg


def _extract_dates(text: str) -> tuple[str | None, str | None, list[str]]:
    notes: list[str] = []
    dates = _find_dates(text)
    last, expiry = None, None
    unassigned = []
    for start, end, d, month_only in dates:
        label = _label_before(text, start)
        if any(k in label for k in EXPIRY_LABELS) and expiry is None:
            if month_only:
                import calendar
                d = d.replace(day=calendar.monthrange(d.year, d.month)[1])
            expiry = d
        elif any(k in label for k in LAST_LABELS) and last is None:
            last = d
        else:
            unassigned.append((start, d, label))
    if expiry is None:
        # "有效期：12个月" / "有效期 1 年" / "有效期两年"
        m = re.search(r"(?:有效期|保质期|检定周期|校准周期)[为是:：\s]*([0-9一二两三四五六七八九十]+)\s*(个月|月|年)", text)
        if m and last:
            cn = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
            n = int(m.group(1)) if m.group(1).isdigit() else cn.get(m.group(1), 0)
            months = n * 12 if m.group(2) == "年" else n
            if months:
                expiry = _add_months(last, months) - timedelta(days=1)
                notes.append(f"有效期至由「{m.group(0)}」推算得出，请核对")
    if last is None and expiry is None and len(unassigned) >= 2:
        ds = sorted(d for _, d, _ in unassigned)
        last, expiry = ds[0], ds[-1]
        notes.append("日期未带标签，按先后顺序推断，请核对")
    elif expiry is None and unassigned:
        cand = [d for _, d, _ in unassigned if last is None or d > last]
        if cand:
            expiry = max(cand)
            notes.append("有效期至为推断值，请核对")
    elif last is None and unassigned:
        cand = [d for _, d, _ in unassigned if expiry is None or d < expiry]
        if cand:
            last = min(cand)
    return (last.isoformat() if last else None, expiry.isoformat() if expiry else None, notes)


def _clean_value(v: str) -> str:
    v = v.strip().strip(":： \t")
    v = re.split(r"[\n\r]", v)[0]
    v = re.split(r"[，,；;。]", v)[0]
    return v.strip(" ,，;；。")


def _field(text: str, labels: list[str], stop_labels: list[str] | None = None) -> str | None:
    for lab in labels:
        # label followed by colon or spaces, value until end of line
        pat = re.compile(re.escape(lab) + r"\s*[:：]?\s*([^\n\r]+)")
        for m in pat.finditer(text):
            # avoid matching inside longer labels, e.g. "证书编号" when searching "编号" after 证书
            val = m.group(1)
            if stop_labels:
                cut = len(val)
                for sl in stop_labels:
                    idx = val.find(sl)
                    if 0 < idx < cut:
                        cut = idx
                val = val[:cut]
            val = _clean_value(val)
            if val:
                return val
    return None


ALL_LABELS = ["证书编号", "器具编号", "设备编号", "管理编号", "出厂编号", "批号", "批次", "编号", "器具名称", "仪器名称",
              "设备名称", "样品名称", "产品名称", "标准物质名称", "名称", "型号/规格", "型号规格", "规格型号", "型号",
              "规格", "浓度", "制造单位", "生产单位", "生产厂家", "检定单位", "校准单位", "发证机关", "发证单位",
              "签发单位", "检定日期", "校准日期", "有效期至", "有效期", "存放地点", "存放位置", "储存位置", "保管人",
              "负责人", "持证人", "管理员"]


def _category(text: str) -> str:
    cert_kw = ["上岗证", "考核合格证", "合格证持有", "授权签字人", "持证人", "人员", "资格证", "发证机关", "复审"]
    mat_kw = ["标准物质", "标准样品", "标准溶液", "标准储备液", "标样", "试剂", "批号", "浓度", "定值", "纯度", "标液", "溶液"]
    inst_kw = ["检定证书", "校准证书", "器具", "仪器", "设备", "型号", "出厂编号", "分光光度计", "色谱", "测定仪", "采样器", "天平", "计"]
    score = {"certificate": 0, "material": 0, "instrument": 0}
    for k in cert_kw:
        if k in text:
            score["certificate"] += 2
    for k in mat_kw:
        if k in text:
            score["material"] += 2
    for k in inst_kw:
        if k in text:
            score["instrument"] += 1
    if "上岗证" in text or "授权签字人" in text:
        score["certificate"] += 5
    best = max(score, key=lambda k: score[k])
    return best if score[best] > 0 else "instrument"


def local_parse(text: str) -> dict:
    text = _norm_digits(text or "")
    result: dict = {k: "" for k in FIELDS}
    notes: list[str] = []
    result["category"] = _category(text)
    cat = result["category"]

    result["code"] = _field(text, ["证书编号", "批号", "批次号", "批次", "器具编号", "设备编号", "管理编号", "编号", "出厂编号"],
                            ALL_LABELS) or ""
    if not result["code"]:
        m = re.search(r"编号\s*(?:为|是)\s*([A-Za-z0-9\-_/（）()]+)", text)
        if m:
            result["code"] = m.group(1)

    name = _field(text, ["器具名称", "仪器名称", "设备名称", "标准物质名称", "样品名称", "产品名称", "计量器具名称", "名称"],
                  ALL_LABELS)
    if not name:
        # free text: "小张的大气采样员上岗证" / "紫外可见分光光度计 UV-2600i"
        m = re.search(r"([\u4e00-\u9fa5A-Za-z0-9（）()\-]+?(?:上岗证|合格证|资格证|授权签字人证书|证书))", text)
        if cat == "certificate" and m:
            name = m.group(1)
            name = re.sub(r"^.*的", "", name)
        else:
            m = re.search(r"([\u4e00-\u9fa5]{2,}(?:分光光度计|色谱仪|色谱-质谱联用仪|测定仪|分析仪|采样器|采样仪|天平|酸度计|pH\s*计|电导率仪|浊度仪|溶解氧仪|流量计|温度计|湿度计|声级计|烟尘仪|测油仪|消解仪|培养箱|干燥箱|离心机|标准样品|标准溶液|标准储备液|标准物质|标样))", text, re.I)
            if m:
                name = m.group(1)
    result["name"] = name or ""

    spec = _field(text, ["型号/规格", "型号规格", "规格型号", "规格/型号", "型号", "规格", "浓度", "标准值", "监测项目"], ALL_LABELS)
    if not spec and result["name"]:
        m = re.search(re.escape(result["name"]) + r"\s+([A-Za-z]{1,6}[\- ]?\d[\w\-./]*)", text)
        if m:
            spec = m.group(1)
    result["model_spec"] = spec or ""

    issuer_labels = (["发证机关", "发证单位", "签发单位", "考核单位", "颁发单位"] if cat == "certificate"
                     else ["检定单位", "校准单位", "检定机构", "校准机构", "生产单位", "生产厂家", "制造单位", "研制单位", "厂家"])
    issuer = _field(text, issuer_labels + ["生产单位", "制造单位", "检定单位", "发证机关"], ALL_LABELS)
    if not issuer:
        m = re.search(r"([\u4e00-\u9fa5（）()]{3,}?(?:研究院|研究所|计量院|监测中心|检测中心|检定所|有限公司|生态环境局|环境监测站))(?:发的|出具|检定|校准|生产|颁发)?", text)
        if m and m.group(1) != result["name"]:
            issuer = m.group(1)
    result["issuer"] = issuer or ""

    last, expiry, dnotes = _extract_dates(text)
    notes += dnotes
    result["last_date"] = last or ""
    result["expiry_date"] = expiry or ""

    loc = _field(text, ["存放地点", "存放位置", "储存位置", "放置位置", "安装位置", "所在位置", "存放", "位置", "科室"], ALL_LABELS)
    if not loc:
        m = re.search(r"在\s*([\u4e00-\u9fa5A-Za-z0-9\-]+?(?:室|柜|库|房|区|架)[\u4e00-\u9fa5A-Za-z0-9\-]*)", text)
        if m:
            loc = m.group(1)
    result["location"] = loc or ""

    owner = _field(text, ["设备管理员", "仪器管理员", "保管人", "负责人", "持证人", "管理员", "责任人", "使用人", "姓名"], ALL_LABELS)
    if not owner and cat == "certificate":
        m = re.search(r"(?:持证人|姓名)\s*[:：]?\s*([\u4e00-\u9fa5]{2,4})", text)
        if m:
            owner = m.group(1)
        else:
            m = re.search(r"(小[\u4e00-\u9fa5]|[\u4e00-\u9fa5]{1,3}(?:工|老师))的", text)
            if m:
                owner = m.group(1)
            else:
                m = re.search(r"([\u4e00-\u9fa5]{2,3})的[^，。]*?(?:上岗证|合格证|证书)", text)
                if m:
                    owner = m.group(1)
    result["owner"] = owner or ""

    missing = [k for k in ("name", "expiry_date") if not result[k]]
    if missing:
        notes.append("未能识别：" + "、".join({"name": "名称", "expiry_date": "有效期至"}[k] for k in missing) + "，请手动补充")
    found = sum(1 for k in FIELDS if result[k])
    result.update({
        "mode": "local_rules",
        "notes": notes,
        "confidence": round(found / len(FIELDS), 2),
    })
    return result


# ---------------------------------------------------------------- LLM
SYSTEM_PROMPT = """你是实验室台账信息抽取助手。从用户粘贴的检定/校准证书、标准物质标签或聊天文字中提取字段，只输出一个 JSON 对象，不要输出任何解释或 Markdown。
字段：
- category: 只能是 instrument(仪器设备)、material(标准物质/试剂)、certificate(人员上岗证) 之一
- code: 编号/证书编号/批号
- name: 名称
- model_spec: 规格型号/浓度/监测项目
- issuer: 检定机构/厂家/发证机关
- last_date: 上次检定/校准/定值/发证日期，格式 YYYY-MM-DD
- expiry_date: 有效期至，格式 YYYY-MM-DD
- location: 存放位置/科室
- owner: 负责人/持证人
找不到的字段用空字符串。"""


def _coerce(data: dict) -> dict:
    out = {k: ("" if data.get(k) is None else str(data.get(k)).strip()) for k in FIELDS}
    if out["category"] not in ("instrument", "material", "certificate"):
        zh = out["category"]
        out["category"] = ("certificate" if any(x in zh for x in ("证", "人员")) else
                           "material" if any(x in zh for x in ("标", "试剂")) else "instrument")
    for k in ("last_date", "expiry_date"):
        if out[k]:
            ds = _find_dates(_norm_digits(out[k]))
            out[k] = ds[0][2].isoformat() if ds else ""
    return out


def llm_parse(text: str, cfg: dict) -> dict:
    payload = {
        "model": cfg["model"],
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}
    r = httpx.post(f"{cfg['base_url']}/chat/completions", json=payload, headers=headers, timeout=cfg["timeout"])
    if r.status_code == 400:  # some providers don't support response_format
        payload.pop("response_format", None)
        r = httpx.post(f"{cfg['base_url']}/chat/completions", json=payload, headers=headers, timeout=cfg["timeout"])
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    m = re.search(r"\{.*\}", content, re.S)
    data = json.loads(m.group(0) if m else content)
    out = _coerce(data)
    out.update({"mode": "llm", "notes": [], "confidence": round(sum(1 for k in FIELDS if out[k]) / len(FIELDS), 2)})
    return out


def parse_text(text: str) -> dict:
    cfg = config.llm_config()
    if cfg["api_key"]:
        try:
            return llm_parse(text, cfg)
        except Exception as e:
            res = local_parse(text)
            res["notes"].insert(0, f"AI 接口调用失败（{type(e).__name__}），已自动改用本地规则识别")
            res["llm_error"] = f"{type(e).__name__}"
            return res
    return local_parse(text)
