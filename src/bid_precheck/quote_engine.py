"""报价页提取与分包全候选核验。评标修正优先级不参与限价判定。"""

import re
import unicodedata
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal, localcontext
from itertools import combinations, groupby
from typing import Literal
from uuid import UUID

from .llm_client import ModelClient, ModelOutputError, ModelRequest, wrap_untrusted_document
from .stage1_prompts import UnitPriceLimitDraft
from .stage3_prompts import STAGE3_QUOTE_EXTRACT_SYSTEM_PROMPT, QuoteExtractOutput
from .worker import CHECK_FAILED_REASON, FindingDraft, QuoteItemDraft

_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_PLACES = {"仟": 1000, "佰": 100, "拾": 10, "": 1}
_TOTALS = ("grand_total", "lot_total")
_INCLUDED_SUBTABLE_RE = re.compile(
    r"已包含|已含于|包含于|包含在|含在.{0,8}费用|不另计(?:价|费)?|不另行计(?:价|费)|随设备交付|不计入总价|仅供参考"
)
_BUNDLE_ROW_RE = re.compile(r"^(?:其余|其他)|(?:共|等)\s*\d+\s*项|打包|一揽子|序号\s*\d+\s*[-–—~至]\s*\d+")
_LOT_LABEL = r"(?:分包|标段|标包|包)"
_LOT_NUMERALS = str.maketrans("一二三四五六七八九十", "壹贰叁肆伍陆柒捌玖拾")
QuoteRequirement = Literal["required", "not_applicable", "unknown"]
_KEYWORDS = re.compile("开标一览表|报价一览表|总报价|投标总价|分项报价|报价明细|投标报价|单价|合价|大写|小写")


def _integer(s: str) -> int | None:
    if s == "零":
        return 0
    # 按亿、万、元从高到低分组，组内数位严格递减，拒绝壹佰贰等歧义简写。
    groups = re.fullmatch(r"([^亿万]+亿)?([^亿万]+万)?([^亿万]+)?", s)
    if not s or not groups:
        return None
    total = 0
    for part, factor in zip(groups.groups(), (10**8, 10**4, 1)):
        if not part:
            continue
        part = part[:-1] if factor > 1 else part
        if part.startswith("零") and total:
            part = part[1:]
        if part.startswith("拾"):
            part = "壹" + part
        if not part or part.startswith("零"):
            return None
        last = 10000
        while part:
            m = re.match(r"(零?)([壹贰叁肆伍陆柒捌玖])([仟佰拾]?)", part)
            if not m:
                return None
            zero, digit, unit = m.groups()
            place = _PLACES[unit]
            if place >= last or (last != 10000 and bool(zero) != (last > place * 10)):
                return None
            total += _DIGITS.index(digit) * place * factor
            last = place
            part = part[m.end():]
    return total


def normalize_lot_code(code: str | None) -> str:
    raw = re.sub(r"\s+", "", unicodedata.normalize("NFKC", code or "")).upper()
    if not raw or raw == "DEFAULT":
        return "DEFAULT"
    # 只剥一层包号标识，剩余内容必须完整匹配，避免从自定义名称中截取编号。
    if match := re.fullmatch(rf"第?(.+?){_LOT_LABEL}", raw):
        token = match[1]
    else:
        token = re.sub(rf"^(?:LOT-?|{_LOT_LABEL})", "", raw)
    if re.fullmatch(r"[0-9]+", token):
        return "LOT-" + (token.lstrip("0") or "0")
    if re.fullmatch(r"[A-Z]", token):
        return "LOT-" + token
    numeral = token.translate(_LOT_NUMERALS)
    if re.fullmatch(r"[壹贰叁肆伍陆柒捌玖拾]{1,3}", numeral):
        number = _integer(numeral)
        if number is not None:
            return f"LOT-{number}"
    return raw


def resolve_lot_codes(items: list[QuoteItemDraft], lot_limits: list[dict]) -> tuple[list[str], dict[str, dict]]:
    """以限价表原包号为准。多个原包号归一后相同时，只允许原文精确命中。"""
    limits_by_code = {limit["lot_code"]: limit for limit in lot_limits}
    groups = defaultdict(list)
    for code in limits_by_code:
        groups[normalize_lot_code(code)].append(code)
    aliases = {key: codes[0] for key, codes in groups.items() if len(codes) == 1}

    keys = [normalize_lot_code(item.lot_code) for item in items]
    if len(lot_limits) == 1 and len(set(keys)) == 1 and keys[0] not in groups:
        aliases[keys[0]] = lot_limits[0]["lot_code"]
    resolved = [
        item.lot_code if item.lot_code in limits_by_code else aliases.get(key, item.lot_code)
        for item, key in zip(items, keys, strict=True)
    ]
    return resolved, limits_by_code


def parse_chinese_amount(text: str | None) -> Decimal | None:
    s = re.sub(r"\s+", "", text or "").removeprefix("人民币").replace("圆", "元")
    whole, sep, fraction = s.partition("元")
    if not sep:
        whole, fraction = "零", s
    value = _integer(whole)
    if value is None:
        return None
    if sep and fraction in ("", "整", "正"):
        return Decimal(value).quantize(Decimal("0.01"))
    m = re.fullmatch(rf"([{_DIGITS}])角(?:([{_DIGITS}])分|[整正]?)", fraction)
    if m:
        jiao, fen = (_DIGITS.index(t or "零") for t in m.groups())
    elif m := re.fullmatch(rf"(?:零?([{_DIGITS[1:]}])|零)分", fraction):
        jiao, fen = 0, _DIGITS.index(m[1] or "零")
    else:
        return None
    return Decimal(value * 100 + jiao * 10 + fen).scaleb(-2)


def _refs(rows, hashes):
    keys = dict.fromkeys((r.bid_doc_id, r.page_no) for r in rows)
    return [
        {"bid_doc_id": str(doc), "bid_page": page, "page_content_sha256": hashes[doc, page]}
        for doc, page in keys if (doc, page) in hashes
    ]


def _shifted(a, b):
    if a <= 0 or b <= 0:
        return False
    return any(abs(a - b * ratio) <= b * ratio * Decimal(".02")
               for ratio in map(Decimal, ("10", "100", ".1", ".01")))


_CENT = Decimal("0.01")


def _row_runs(rows, kinds):
    """同文件、同表、同行类型的连续段可跨页。"""
    def key(row):
        return row.bid_doc_id, row.source_table_type, row.row_type

    start = 0
    for (_, _, kind), group in groupby(rows, key):
        segment = list(group)
        end = start + len(segment)
        if kind in kinds:
            yield start, end, segment
        start = end


def _category_indices(rows):
    indices = set()
    for start, end, segment in _row_runs(rows, ("detail", "subtotal")):
        if segment[0].source_table_type == "bid_summary":
            if segment[0].row_type == "detail":
                indices.update(i for i, r in enumerate(segment, start)
                               if r.unit_price is None and r.quantity is None and r.line_total is not None)
            continue
        if end == len(rows):
            continue
        total = rows[end]
        if (total.row_type in _TOTALS and total.source_table_type == "price_breakdown"
                and total.bid_doc_id == segment[0].bid_doc_id
                and total.extract_status == "ok" and total.line_total is not None
                and all(r.extract_status == "ok" and r.unit_price is None and r.quantity is None
                        and r.line_total is not None for r in segment)
                and abs(sum(r.line_total for r in segment) - total.line_total) <= _CENT):
            indices.update(range(start, end))
    return indices


def _closed_section_parents(section, total):
    """只有同文件内与总价对平的主表段，才能为尾部拆解提供父金额。"""
    if (total.extract_status != "ok" or total.line_total is None or not section
            or any(r.bid_doc_id != total.bid_doc_id for r in section)):
        return set()
    subtotals = [r for r in section if r.row_type == "subtotal"]
    if subtotals:
        # 小计行可能同时列出总件数。先尝试并列小计，再排除税前合计等中间累计。
        if any(r.extract_status != "ok" or r.line_total is None for r in subtotals):
            return set()
        if abs(sum(r.line_total for r in subtotals) - total.line_total) > _CENT:
            intermediate, _ = _subtotal_nodes(section, set())
            effective = [r for i, r in enumerate(section) if r.row_type == "subtotal" and i not in intermediate]
            if abs(sum(r.line_total for r in effective) - total.line_total) > _CENT:
                return set()
        return {v for v in (*(r.line_total for r in subtotals), total.line_total) if v > 0}
    details = [r for r in section if r.row_type == "detail"]
    if (details and total.line_total > 0
            and all(r.extract_status == "ok" and r.line_total is not None for r in details)
            and abs(sum(r.line_total for r in details) - total.line_total) <= _CENT):
        return {total.line_total}
    return set()


def _split_subtables(rows):
    """一览表、分类段和已对平的主表段提供父金额，子表的小计不能匹配自己。"""
    categories = _category_indices(rows)
    parents = {r.line_total for i, r in enumerate(rows)
               if r.extract_status == "ok" and r.line_total is not None
               and (i in categories or (r.source_table_type == "bid_summary" and r.row_type == "subtotal"))}
    last_total = {r.bid_doc_id: i for i, r in enumerate(rows)
                  if r.source_table_type == "price_breakdown" and r.row_type in _TOTALS}
    closed_parents = defaultdict(set)
    section_rows = []
    auxiliary = []
    start = 0
    has_main = bool(parents)
    for index, row in enumerate(rows):
        if row.source_table_type == "bid_summary":
            section_rows.clear()
            has_main |= row.row_type in _TOTALS
            start = index + 1
            continue
        if index and row.bid_doc_id != rows[index - 1].bid_doc_id:
            section_rows.clear()
            start = index
        if row.row_type == "detail":
            continue
        is_auxiliary = False
        if row.row_type == "subtotal" and index not in categories:
            is_auxiliary = bool(_INCLUDED_SUBTABLE_RE.search(row.item_name or ""))
            if not is_auxiliary and row.extract_status == "ok" and row.line_total is not None:
                is_auxiliary = any(abs(row.line_total - parent) <= _CENT for parent in parents)
                # 新增的父金额只匹配同文件最后一个总价之后、有明细的拆解段。
                if not is_auxiliary and index > last_total.get(row.bid_doc_id, -1):
                    is_auxiliary = any(rows[k].row_type == "detail" for k in range(start, index)) and any(
                        abs(row.line_total - parent) <= _CENT for parent in closed_parents[row.bid_doc_id]
                    )
        if is_auxiliary:
            auxiliary.append(range(start, index + 1))
        else:
            has_main = True
            if row.row_type in _TOTALS:
                section_rows.extend(rows[start:index])
                closed_parents[row.bid_doc_id].update(_closed_section_parents(section_rows, row))
                section_rows.clear()
            else:
                section_rows.extend(rows[start:index + 1])
        start = index + 1
    excluded = {i for group in auxiliary for i in group}
    main = [row for i, row in enumerate(rows) if i not in excluded]
    if not auxiliary or not (has_main or any(r.source_table_type == "price_breakdown" for r in main)):
        return rows, []
    return main, [[rows[i] for i in group] for group in auxiliary]


def _period_multiplier(segment):
    valid = [(r.unit_price * r.quantity, r.line_total) for r in segment
             if r.extract_status == "ok" and all(v is not None and v > 0
                                                for v in (r.unit_price, r.quantity, r.line_total))]
    n = len(valid)
    if n < 2:
        return 1

    def matches(k):
        return {i for i, (product, amount) in enumerate(valid) if abs(product * k - amount) <= _CENT}

    regular = matches(1)
    if len(regular) * 2 >= n:
        return 1
    periods = {k: matches(k) for k in (3, 6, 12, 24, 36)}
    winners = [k for k, hits in periods.items() if len(hits) >= 2 and len(hits) * 5 >= n * 4]
    if len(winners) != 1:
        return 1
    winner, = winners
    # 剩余行若能独立组成另一周期组，不能用多数周期覆盖。
    if any(len(hits - periods[winner]) >= 2 for hits in (regular, *periods.values())):
        return 1
    return winner


def _subtotal_nodes(rows, categories):
    """累计节点不再计入后续基数。保留无显式总价时的末行合计候选。"""
    last = None
    if not any(r.source_table_type == "price_breakdown" and r.row_type in _TOTALS for r in rows):
        last = next((i for i in reversed(range(len(rows))) if rows[i].source_table_type == "price_breakdown"
                     and rows[i].row_type == "subtotal" and rows[i].extract_status == "ok"
                     and rows[i].line_total is not None), None)
    cumulative = defaultdict(Decimal)
    nonzero = defaultdict(int)
    intermediate = set()
    for i, row in enumerate(rows):
        # 总价已验证的并列分类即使碰巧等于前几项之和，也不是累计节点。
        if i in categories or row.row_type != "subtotal" or row.extract_status != "ok" or row.line_total is None:
            continue
        source = row.source_table_type
        if source in cumulative and abs(row.line_total - cumulative[source]) <= _CENT:
            if i == last:
                return intermediate, last
            if nonzero[source] >= 2:
                intermediate.add(i)
                continue
        cumulative[source] += row.line_total
        nonzero[source] += row.line_total != 0
    return intermediate, None


def _check_quote_group(rows, ceiling, minimum, prefix=""):
    categories = _category_indices(rows)
    intermediate, nested_total = _subtotal_nodes(rows, categories)
    multipliers = {}
    for start, end, segment in _row_runs(rows, ("detail",)):
        k = _period_multiplier(segment)
        if k != 1:
            multipliers.update(dict.fromkeys(range(start, end), k))
    candidates = []
    details = []
    exceed = False
    sums = defaultdict(Decimal)
    word_sums = defaultdict(Decimal)
    reasons = []
    shifted = False
    inconsistent = False
    for index, r in enumerate(rows):
        source = "开标一览表" if r.source_table_type == "bid_summary" else "分项报价表"
        location = f"{source}第{r.page_no}页" + (f"第{r.row_no}行" if r.row_no else "")
        if r.extract_status != "ok":
            if r.row_type not in _TOTALS:
                reasons.append(f"{location}的明细或小计未能可靠读取")
            elif r.extract_status == "low_confidence" and ceiling is not None:
                # 只兜底超限，不参与算术、一致性或异常低价判断。
                for value in (r.line_total, parse_chinese_amount(r.amount_in_words)):
                    if value is not None and value > ceiling:
                        exceed = True
                        details.append(f"{source}（低置信度待复核）{value:f}元（超限，最高限价{ceiling}元）")
            continue
        amount = r.line_total
        words = parse_chinese_amount(r.amount_in_words)
        if r.amount_in_words and words is None:
            reasons.append(f"{location}大写金额无法辨认")
        if r.row_type in _TOTALS or index == nested_total:
            if index == nested_total and words is not None and words != amount:
                inconsistent = True
                reasons.append(f"{location}大写金额{words}元与小计不一致")
            if amount is not None:
                candidates.append((source + "小写总价", amount))
            if words is not None:
                candidates.append((source + "大写总价", words))
            continue
        if index in intermediate:
            if words is not None and words != amount:
                inconsistent = True
                reasons.append(f"{location}大写金额{words}元与小计不一致")
            for label, value in (("小计", amount), ("大写金额", words)):
                if ceiling is not None and value is not None and value > ceiling:
                    exceed = True
                    details.append(f"{location}{label}{value:f}元（超限，最高限价{ceiling}元）")
            continue
        detail = r.row_type == "detail" and index not in categories
        kind = "明细合价" if detail else "小计"
        if amount is None:
            reasons.append(f"{location}缺少{kind}")
        else:
            sums[source + kind + "汇总"] += amount
        if words is not None or amount is not None:
            word_sums[source + kind + "汇总"] += words if words is not None else amount
        if words is not None and words != amount:
            inconsistent = True
            reasons.append(f"{location}大写金额{words}元与{kind}不一致")
        if detail:
            if r.unit_price is None or r.quantity is None:
                reasons.append(f"{location}缺少单价或数量")
                continue
            k = multipliers.get(index, 1)
            product = r.unit_price * r.quantity * k
            sums[source + "单价汇总"] += product
            if amount is not None and abs(product - amount) > Decimal("0.01"):
                inconsistent = True
                shifted |= _shifted(product, amount)
                period = f"×周期乘数{k}" if k != 1 else ""
                reasons.append(f"{location}单价{r.unit_price}×数量{r.quantity}{period}为{product}元，与合价{amount}元不符")
    candidates.extend(sums.items())
    candidates.extend((key + "（按大写）", value) for key, value in word_sums.items()
                      if value != sums.get(key))
    amounts = sorted({v for _, v in candidates})
    # 实报金额逐分比对。单价重算允许一分尾差，限价仍用未修正的实际候选。
    reported = {v for name, v in candidates if not name.endswith("单价汇总")}
    if len(reported) > 1 or (amounts and amounts[-1] - amounts[0] > Decimal("0.01")):
        inconsistent = True
        shifted |= any(_shifted(a, b) for a, b in combinations(amounts, 2))
        if prefix:
            reasons.append("明细合价、单价重算合计或小计不一致")
    if shifted:
        reasons.append("疑似小数点或百分比明显错位，请人工核对")
    if inconsistent:
        reasons.append("报价不一致，请改稿统一")
    for name, value in candidates:
        label = f"{prefix}{name} {value:f}元"
        if ceiling is not None and value > ceiling:
            exceed = True
            label += f"（超限，最高限价{ceiling}元）"
        if minimum is not None and value < minimum:
            reasons.append(f"{name}低于异常低价线{minimum}元，请人工核对")
        details.append(label)
    return exceed, details, [prefix + reason for reason in reasons]


_SPEC_TOKEN = re.compile(r"[a-z0-9]+(?:[./-][a-z0-9]+)*|[\u3400-\u9fff]+")
_SPEC_SUFFIX = re.compile(r"(?:\s*\([^()]*\))+\s*$")


def _item_key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text or "").casefold() if c.isalnum())


def _spec_tokens(text):
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"(?<=\d)\s+(?=mm|cm|kg|kw)", "", text)
    return {word for word in _SPEC_TOKEN.findall(text) if len(word) >= 2}


def _unique_spec(row, candidates, name, *, require_spec=False):
    if len(candidates) == 1:
        return candidates[0]
    tokens = _spec_tokens(row.item_name) - {name}
    matched = False
    if tokens:
        specs = [_spec_tokens(entry.get("spec")) for entry in candidates]
        # 只收窄有区分力的词，所有候选共有的描述（如“管内穿线”）不影响型号判断。
        remaining = set(range(len(candidates)))
        for token in tokens:
            # 中文短语可出现在长描述中；型号完整比对，避免 10mm 命中 110mm。
            hits = {i for i, words in enumerate(specs)
                    if token in words or (not token.isascii() and any(token in w for w in words))}
            if hits:
                matched = True
                remaining &= hits
        candidates = [entry for i, entry in enumerate(candidates) if i in remaining]
        if len(candidates) == 1:
            return candidates[0]
    if row.quantity is not None and (matched or not require_spec):
        matches = [e for e in candidates if e.get("quantity") is not None
                   and Decimal(str(e["quantity"])) == row.quantity]
        if len(matches) == 1:
            return matches[0]


def _match_unit_limit(row, by_name):
    raw = unicodedata.normalize("NFKC", row.item_name or "")
    if _BUNDLE_ROW_RE.search(raw):
        return None
    name = _item_key(raw)
    if name in by_name:
        return _unique_spec(row, by_name[name], name)
    base = _item_key(_SPEC_SUFFIX.sub("", raw))
    if base in by_name and (len(base) >= 4 or len(by_name[base]) > 1):
        return _unique_spec(row, by_name[base], base)
    # “电线2.5mm”“隔断 石膏板”需有规格佐证，不能仅凭短前缀和数量认定同名。
    first = _item_key(re.split(r"\s+|(?<=[\u3400-\u9fff])(?=[0-9])", raw.strip(), maxsplit=1)[0])
    if len(by_name.get(first, ())) > 1:
        return _unique_spec(row, by_name[first], first, require_spec=True)
    # 枚举行不做包含匹配。NFKC 已将全角分号转为半角。
    if len(name) >= 4 and "、" not in raw and ";" not in raw:
        matches = [
            entry for key, group in by_name.items()
            if len(key) >= 4 and (key in name or name in key)
            and min(len(key), len(name)) * 2 >= max(len(key), len(name))
            for entry in group
        ]
        if len(matches) == 1:
            return matches[0]


def _effective_ceiling(limit: dict) -> Decimal | None:
    return limit.get("max_ceiling_price") or limit.get("budget_amount")


def _lot_finding(code, rows, limit, hashes):
    main, auxiliary = _split_subtables(rows)
    ceiling = _effective_ceiling(limit)
    exceed, details, reasons = _check_quote_group(main, ceiling, limit.get("min_abnormal_price"))
    unit_limits = limit.get("unit_price_limits_json") or limit.get("unit_price_limits") or []
    if unit_limits:
        by_name = defaultdict(list)
        for entry in unit_limits:
            if isinstance(entry, UnitPriceLimitDraft):
                entry = entry.model_dump()
            if key := _item_key(entry.get("item_name")):
                by_name[key].append(entry)
        # 拆表只影响整包加总，所有明细按原始行各查一次单价限额。
        for row in rows:
            if row.extract_status != "ok" or row.row_type != "detail" or row.unit_price is None:
                continue
            entry = _match_unit_limit(row, by_name)
            if entry is None:
                continue
            max_unit_price = Decimal(str(entry["max_unit_price_yuan"]))
            if row.unit_price > max_unit_price:
                exceed = True
                details.append(f"分项单价超限：{row.item_name} 报价单价 {row.unit_price:f}元"
                               f"（超限，最高限制单价{max_unit_price:f}元）")
    for i, group in enumerate(auxiliary, 1):
        over, amounts, errors = _check_quote_group(group, ceiling, None, f"附属子表{i}：")
        exceed |= over
        if over or errors:
            details.extend(amounts)
            reasons.extend(errors)
    if exceed or reasons:
        return FindingDraft(
            "ceiling_exceed" if exceed else "quote_math", "red" if exceed else "need_human",
            f"分包 {code}，" + "；".join(details + list(dict.fromkeys(reasons))),
            evidence_refs_json=_refs(rows, hashes),
        )


def has_price_limit(limit: dict) -> bool:
    return (_effective_ceiling(limit) is not None or limit.get("min_abnormal_price") is not None
            or bool(limit.get("unit_price_limits_json") or limit.get("unit_price_limits")))


def evaluate_quotes(items: list[QuoteItemDraft], lot_limits: list[dict],
                    page_hashes: dict[tuple[UUID, int], str],
                    quote_requirement: QuoteRequirement = "required") -> list[FindingDraft]:
    row_codes, limits_by_code = resolve_lot_codes(items, lot_limits)
    missing = {code for code, limit in limits_by_code.items() if has_price_limit(limit)}
    has_summary = False
    failed = []
    lots = defaultdict(list)
    unmatched = {}
    for code, row in zip(row_codes, items, strict=True):
        if code not in limits_by_code:
            # 没有限价可匹配时仍合并同包明细，展示首次出现的包号。
            code = unmatched.setdefault(normalize_lot_code(code), code)
        lots[code].append(row)
        if row.row_type in _TOTALS:
            if row.extract_status != "ok" or row.line_total is None:
                failed.append(row)
            elif row.source_table_type == "bid_summary":
                has_summary = True
                missing.discard(code)
    findings = []
    if missing or failed or (not has_summary and quote_requirement != "not_applicable"):
        findings.append(FindingDraft("check_failed", "red", CHECK_FAILED_REASON,
                                     evidence_refs_json=_refs(failed, page_hashes)))
    with localcontext() as ctx:
        ctx.prec = 50  # 两个 NUMERIC(18,4) 相乘再累加
        for code in sorted(lots):
            finding = _lot_finding(code, lots[code], limits_by_code.get(code, {}), page_hashes)
            if finding:
                findings.append(finding)
    return findings


def select_quote_candidate_pages(pages: list[dict]) -> list[dict]:
    return [p for p in pages if _KEYWORDS.search(re.sub(r"\s+", "", p["extracted_text"] or ""))]


def wrap_bid_page(page):
    return wrap_untrusted_document(
        page["extracted_text"] or "", tag="untrusted_bid_page",
        attrs={"doc_id": str(page["document_id"]), "page": page["page_no"]},
    )


def _to_item(draft):
    fields = draft.model_dump()
    scales = {"unit_price": 4, "quantity": 4, "line_total": 2, "confidence": 3}
    try:
        for key, scale in scales.items():
            raw = fields[key]
            if raw is None:
                continue
            if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)", raw):
                raise ValueError
            value = Decimal(raw)
            if not value.is_finite() or value.as_tuple().exponent < -scale:
                raise ValueError
            if key == "confidence":
                if not 0 <= value <= 1:
                    raise ValueError
                if value < Decimal(".9") and fields["extract_status"] == "ok":
                    fields["extract_status"] = "low_confidence"
            elif value.copy_abs() >= 10 ** (18 - scale):
                raise ValueError
            fields[key] = value
        if draft.row_type in _TOTALS and draft.line_total is None:
            raise ValueError
    except (ValueError, ArithmeticError):
        fields.update(dict.fromkeys(scales))
        fields["extract_status"] = "failed"
    return QuoteItemDraft(**fields)


def extract_and_evaluate_quotes(
    pages: list[dict], lot_limits: list[dict], *, tenant_id: str | UUID,
    model_client: ModelClient, batch_size: int = 4, on_cost=None, should_stop=None,
    reasoning_effort: str | None = None, quote_requirement: QuoteRequirement = "required",
) -> tuple[list[QuoteItemDraft], list[FindingDraft], Decimal]:
    if batch_size < 1:
        raise ValueError("每批页数必须为正")
    if quote_requirement == "not_applicable" and not any(map(has_price_limit, lot_limits)):
        return [], [], Decimal(0)
    candidates = select_quote_candidate_pages(pages)
    hashes = {(UUID(str(p["document_id"])), p["page_no"]): p["page_content_sha256"] for p in pages}
    items = []
    cost = Decimal(0)

    def charge(amount: Decimal) -> None:
        nonlocal cost
        cost += amount
        if on_cost is not None:
            on_cost(amount)

    invalid_source = False
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start:start + batch_size]
        allowed = {(UUID(str(p["document_id"])), p["page_no"]) for p in batch}
        request = ModelRequest(
            tenant_id, STAGE3_QUOTE_EXTRACT_SYSTEM_PROMPT, "\n".join(map(wrap_bid_page, batch)),
            response_model=QuoteExtractOutput, purpose="stage3_quote_extract",
            reasoning_effort=reasoning_effort, should_stop=should_stop,
        )
        response = None
        for attempt in range(2):
            if should_stop and should_stop():
                break
            try:
                response = model_client.call(request)
                break
            except ModelOutputError as exc:
                charge(exc.cost_cny)
                if attempt == 1:
                    # Worker 会追加异常携带的费用，只传递尚未回调记账的部分。
                    exc.cost_cny = Decimal(0) if on_cost is not None else cost
                    raise
        if response is None:
            break
        charge(response.usage.cost_cny)
        for draft in response.parsed.items:
            if (draft.bid_doc_id, draft.page_no) not in allowed:
                invalid_source = True
                continue
            items.append(_to_item(draft))
    codes, _ = resolve_lot_codes(items, lot_limits)
    items = [replace(item, lot_code=code) if item.lot_code != code else item
             for item, code in zip(items, codes, strict=True)]
    findings = evaluate_quotes(items, lot_limits, hashes, quote_requirement)
    if invalid_source and not any(f.finding_type == "check_failed" for f in findings):
        findings.append(FindingDraft("check_failed", "red", "系统未完成核查，请人工核对（报价来源页无法核实）"))
    return items, findings, cost
