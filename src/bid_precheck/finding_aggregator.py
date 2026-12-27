"""检查结果的只读投影。合并同一事实，折叠同类记录，保留每条记录的处置版本。"""

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher

LEVELS = ("red", "yellow", "need_human", "check_failed")
DOCUMENTS = {
    "business_license": ("营业执照",),
    "power_of_attorney": ("授权委托书",),
    "iso_27001": ("ISO 27001 证书", "iso27001", "信息安全管理体系"),
    "iso_9001": ("ISO 9001 证书", "iso9001", "质量管理体系"),
    "iso_20000": ("ISO 20000 证书", "iso20000", "信息技术服务管理体系"),
    "iso_14001": ("ISO 14001 证书", "iso14001", "环境管理体系"),
    "iso_45001": ("ISO 45001 证书", "iso45001", "职业健康安全管理体系"),
    "social_security": ("社保证明", "社会保障资金", "社保缴纳"),
    "tax_payment": ("完税证明", "税收缴纳", "纳税证明"),
    "financial_audit": ("财务审计报告", "审计报告", "财务状况报告"),
    "credit_record": ("信用记录", "信用查询", "失信记录"),
    "sme_decl": ("中小企业声明函",),
    "domestic_decl": ("本国产品声明函",),
    "energy_cert": ("节能产品认证证书", "节能产品认证", "节能环保认证"),
    "ccc_cert": ("CCC认证", "强制性产品认证"),
    "cybersec_cert": ("网络安全专用产品证明", "网络安全专用产品", "安全销售许可", "网络安全产品"),
    "value_added_telecom": ("增值电信业务经营许可证",),
    "basic_telecom": ("基础电信业务经营许可证",),
    "cloud_sec": ("网信办云安全评估",),
    "sec_reliable": ("安全可靠测评", "安可测评"),
}
TERMS = {
    "bid_validity": ("投标有效期",),
    "delivery_term": ("交货期", "履约工期", "实施工期", "服务期"),
    "warranty_term": ("质保期",),
}
MISSING = re.compile("未提供|缺失|未附|缺少|未见|未包含|仅承诺|后补")
EXPIRED = re.compile("(?<!未)过期|(?<!未)到期|(?<!未)失效|(?<!未)届满|早于开标")
CONFLICT = re.compile("冲突|不足|超期")
DEVICE_SLOT = re.compile(
    r"防火墙|服务器|存储|日志审计|数据库审计|运维安全管理系统|交换机|路由器|云主机"
    r"|工作站\s*[一二三\d]*|序号\s*\d+\s*设备|第\s*[一二三四五\d]+\s*包"
)
LOCATION_FIELDS = ("bid_doc_id", "bid_page", "page_content_sha256", "bbox_json")


def _normalize(text):
    compact = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text or "").casefold())
    return compact.replace("isoiec", "iso")


ENTITIES = {key: tuple(_normalize(name) for name in names) for key, names in (DOCUMENTS | TERMS).items()}


def _topic(row):
    if row.get("category") != "技术要求":
        return ""
    text = _normalize(row.get("checkpoint_snapshot_text"))
    match = DEVICE_SLOT.search(text, 0, 16)
    return match[0] if match else ""


def _locations(row):
    for ref in row.get("evidence_refs_json") or ():
        if isinstance(ref, dict) and isinstance(ref.get("bid_page"), int) and ref["bid_page"] > 0:
            yield (str(ref.get("bid_doc_id") or ""), ref["bid_page"]), ref


def _evidence(rows):
    pages = {}
    for row in rows:
        for key, ref in _locations(row):
            page = pages.setdefault(key, {k: ref[k] for k in LOCATION_FIELDS if k in ref and k != "bbox_json"})
            if not page.get("page_content_sha256") and ref.get("page_content_sha256"):
                page["page_content_sha256"] = ref["page_content_sha256"]
            boxes = ref.get("bbox_json")
            if isinstance(boxes, list) and boxes:
                merged = page.get("bbox_json") or []
                for box in boxes if isinstance(boxes[0], list) else [boxes]:
                    if (isinstance(box, list) and len(box) == 4 and all(isinstance(n, (int, float)) for n in box)
                            and box not in merged):
                        merged.append(box.copy())
                page["bbox_json"] = merged
            elif "bbox_json" in ref:
                page.setdefault("bbox_json", None)
    return [pages[k] for k in sorted(pages)]


def _level(row):
    return "check_failed" if row["finding_type"] == "check_failed" else row["level"]


def _group(kind, rows, title, purged):
    ordered = sorted(rows, key=lambda f: (f.get("code") or "", str(f["id"])))
    ids = [f["id"] for f in ordered]
    digest = hashlib.sha256(",".join(sorted(map(str, ids))).encode()).hexdigest()[:12]
    prefix = {"merged_issue": "mg", "rollup_group": "rg", "single": "sg"}[kind]
    level = min(map(_level, rows), key=LEVELS.index)
    states = Counter(f["disposition"] for f in rows)
    reason = None
    if purged:
        title = {"merged_issue": f"已清理的合并问题（{len(rows)} 处要求）",
                 "rollup_group": f"已清理的同类问题（{len(rows)} 项）", "single": "已清理的问题"}[kind]
    elif kind == "merged_issue":
        title = title or max((f["checkpoint_snapshot_text"] for f in ordered), key=len)
        example = next((f["diff_reason"] for f in ordered if f.get("diff_reason") and f["level"] == level), "")
        action = "处理一次将同步更新全部关联记录。" if len(rows) <= 100 else "请展开后逐条处理。"
        reason = f"同一问题对应招标文件 {len(rows)} 处要求，{action}" + example
    elif kind == "single":
        title = rows[0].get("checkpoint_snapshot_text") or rows[0].get("code") or "检查记录"
        reason = rows[0].get("diff_reason")
    return dict(
        group_kind=kind, group_id=f"{prefix}-{digest}", primary_level=level, title=title, summary_reason=reason,
        merged_evidence_refs=_evidence(ordered),
        source_checkpoints=[
            dict(finding_id=f["id"], code=f.get("code"), category=f.get("category"), level=f["level"],
                 checkpoint_snapshot_text=None if purged else f.get("checkpoint_snapshot_text"),
                 version=f["version"], disposition=f["disposition"]) for f in ordered
        ],
        member_finding_ids=ids, member_versions={str(f["id"]): f["version"] for f in ordered},
        combined_disposition=next(iter(states)) if len(states) == 1 else "mixed",
        open_count=states["open"], total_count=len(rows),
    )


def _common_pages(rows):
    """按共同页取组，避免 A/B、B/C 分别有交集却把没有共同页的三条合成一条。"""
    buckets = defaultdict(list)
    for row, pages in rows:
        for page in pages or {("", 0)}:
            buckets[page].append(row)
    used = set()
    for page in sorted(buckets, key=lambda p: (-len(buckets[p]), p)):
        members = [r for r in buckets[page] if r["id"] not in used]
        if len(members) >= 2:
            used.update(r["id"] for r in members)
            yield members


def _similar(left, right):
    if left == right:
        return True
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    return matcher.real_quick_ratio() >= 0.78 and matcher.quick_ratio() >= 0.78 and matcher.ratio() >= 0.78


def _similar_groups(rows):
    # 同组内两两达标，不能只靠中间一条串起不同要求。
    clusters = []
    for row, text in rows:
        for cluster in clusters:
            if all(_similar(other, text) for _, other in cluster):
                cluster.append((row, text))
                break
        else:
            clusters.append([(row, text)])
    for cluster in clusters:
        if len(cluster) >= 2:
            yield [r for r, _ in cluster]


def _merge_candidates(rows):
    documents, terms, similar = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in sorted(rows, key=lambda r: str(r["id"])):
        if row["level"] not in ("red", "yellow"):
            continue
        summary = _normalize(row.get("checkpoint_snapshot_text"))
        reason = _normalize(row.get("diff_reason"))
        entities = [k for k, names in ENTITIES.items() if any(name in summary for name in names)]
        missing, expired = bool(MISSING.search(reason)), bool(EXPIRED.search(reason))
        # 同页相似也不能绕过复合要点、互斥实体或相反动作。
        if len(entities) > 1 or (missing and expired):
            continue
        entity = entities[0] if entities else None
        device_slots = tuple(sorted(set(DEVICE_SLOT.findall(summary))))
        pages = frozenset(key for key, _ in _locations(row))
        if entity in DOCUMENTS and (missing or expired):
            documents[entity, missing, device_slots].append(row)
        elif entity in TERMS and CONFLICT.search(reason):
            terms[entity, device_slots].append((row, pages))
        elif pages and summary:
            similar[pages, entity, missing, expired, device_slots, _topic(row)].append((row, summary))

    for (entity, missing, _), members in documents.items():
        if len(members) >= 2:
            label = DOCUMENTS[entity][0]
            yield members, f"缺少{label}" if missing else f"{label}已过期"
    for (entity, _), items in terms.items():
        for members in _common_pages(items):
            title = TERMS[entity][0] if entity != "delivery_term" else "交付或服务期限"
            yield members, title + "不足或冲突"
    for items in similar.values():
        for members in _similar_groups(items):
            yield members, None


def _single_rank(row):
    if _level(row) == "check_failed":
        return 0
    if row["finding_type"] in ("ceiling_exceed", "quote_math"):
        return 1
    return 2 + LEVELS.index(row["level"])


def aggregate_findings(findings: list[dict], *, purged: bool = False) -> dict:
    eligible = [f for f in findings if f["finding_type"] == "compliance_gap" and f.get("checkpoint_id") is not None]
    positions = {f["id"]: i for i, f in enumerate(findings)}
    grouped = set()
    groups = []
    for members, title in _merge_candidates(eligible):
        grouped.update(f["id"] for f in members)
        groups.append(_group("merged_issue", members, title, purged))

    buckets = defaultdict(list)
    for row in eligible:
        if row["id"] not in grouped:
            buckets[row["level"], row.get("category"), _topic(row)].append(row)
    for (level, category, topic), members in buckets.items():
        if len(members) < (3 if level == "need_human" else 2):
            continue
        label = category or "其他要求"
        title = f"{label} · {topic + '相关问题' if topic else '其他缺漏项'}"
        if level == "need_human":
            title = f"待人工核对 · {label}" + (f" · {topic}" if topic else "")
        grouped.update(f["id"] for f in members)
        groups.append(_group("rollup_group", members, title, purged))

    singles = [f for f in findings if f["id"] not in grouped]
    singles.sort(key=_single_rank)
    groups.sort(key=lambda g: (LEVELS.index(g["primary_level"]), min(positions[i] for i in g["member_finding_ids"])))
    groups = [_group("single", [f], None, purged) for f in singles] + groups
    counts, raw = Counter(), Counter()
    levels = dict.fromkeys(LEVELS, 0)
    for group in groups:
        kind = group["group_kind"]
        counts[kind] += 1
        raw[kind] += group["total_count"]
        levels[group["primary_level"]] += 1 if kind == "merged_issue" else group["total_count"]
    return dict(finding_groups=groups, grouping_summary=dict(
        raw_finding_count=len(findings), effective_issue_count=sum(levels.values()), group_count=len(groups),
        merged_group_count=counts["merged_issue"], merged_raw_count=raw["merged_issue"],
        rollup_group_count=counts["rollup_group"], rollup_raw_count=raw["rollup_group"],
        single_count=counts["single"], by_level_effective=levels,
    ))
