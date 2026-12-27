"""从可读页逐行推断招标书章节。章节上下文独立于模型分段和重叠窗口。"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby
from typing import Literal, Protocol
from uuid import UUID

from .bm25_retrieval import is_toc_page


class TenderPageInput(Protocol):
    @property
    def doc_id(self) -> UUID: ...

    @property
    def page_no(self) -> int: ...

    @property
    def text(self) -> str: ...

    @property
    def parse_status(self) -> str: ...


SectionAuthority = Literal[
    "front_table", "specific_requirement", "general_template",
    "reference_template", "background_info", "unknown",
]


@dataclass(frozen=True)
class PageSection:
    section_path: str
    section_authority: SectionAuthority


_UNKNOWN = PageSection("", "unknown")
_NUM = r"[一二三四五六七八九十百〇零\d]+"
_CHAPTER = re.compile(rf"第\s*({_NUM})\s*(?:章|部分|篇)")
_DIGITS = str.maketrans("〇零一二三四五六七八九", "00123456789")
_SUB = re.compile(rf"(?:{_NUM}、|[（(]{_NUM}[）)]|\d+[.．](?!\d))")
_TABLE_HEADING = re.compile(r"\d+\s+(.+)")
_BODY = re.compile(
    r"[。，,；;！!？?…]|[.．·]{2,}|[.．]$|[:：].|^(?:中(?!标)|的|所|为|见|是|由|按|规定|有关|包括|载明|列明|要求的)"
    r"|须(?!知)|应当|不得|提供|提交|按照|执行|参照|详见|满足|不低于|不超过|如下|应在|应于|应向|应符合|应按"
    r"|(?:投标人|供应商|采购人|招标人)(?:将|可|应|需|有权)|(?:中|内)规定|所列|所述|进行了|为准"
)
_RULES: tuple[tuple[SectionAuthority, tuple[str, ...]], ...] = (
    ("front_table", ("招标公告", "投标邀请", "投标人须知前附表", "前附表", "专用条款", "专用合同条款", "实质性条款汇总")),
    ("specific_requirement", ("采购需求", "技术要求", "技术规格", "参数表", "服务要求", "评标方法", "评标标准",
                              "评分标准", "评分细则", "评审办法及标准", "招标内容及采购要求")),
    ("general_template", ("投标人须知", "通用合同条款", "合同范本", "中标合同")),
    ("reference_template", ("投标文件格式", "格式与附件", "附件模板", "响应文件格式", "投标材料格式",
                            "投标文件构成及格式")),
    ("background_info", ("项目背景", "项目概况", "建设背景", "现状清单", "现有系统")),
)
_STANDALONE = {word for _, words in _RULES for word in words} | {"合同条款", "通用条款", "附件"}
_BARE_SUB = {"专用条款", "通用条款", "专用合同条款", "通用合同条款", "前附表",
             "项目背景", "项目概况", "建设背景", "现状清单", "现有系统", "技术要求", "服务要求"}


def _match_authority(title: str, *, chapter: str) -> SectionAuthority:
    if "通用条款" in title and ("中标合同" in chapter or "合同条款" in chapter):
        return "general_template"
    for authority, keywords in _RULES:
        if any(word in title for word in keywords):
            return authority
    return "unknown"


def _authority(top: str, sub: str) -> SectionAuthority:
    chapter = _CHAPTER.sub("", re.sub(r"\s+", "", top), count=1)
    top_auth = _match_authority(chapter, chapter=chapter)
    if top_auth == "unknown" and chapter == "附件":
        top_auth = "reference_template"
    if top_auth in ("front_table", "reference_template"):
        return top_auth

    sub_auth = _match_authority(re.sub(r"\s+", "", sub), chapter=chapter)
    if top_auth == "general_template":
        return sub_auth if sub_auth == "front_table" else top_auth
    if top_auth == "specific_requirement":
        return sub_auth if sub_auth == "background_info" else top_auth
    if top_auth == "background_info":
        return sub_auth if sub_auth in ("front_table", "specific_requirement") else top_auth
    return sub_auth


def _chapter_number(raw: str) -> int | None:
    digits = raw.translate(_DIGITS)
    if digits.isdecimal():
        return int(digits) if len(digits) <= 9 else None
    match = re.fullmatch(r"(?:(\d)百)?0?(?:(\d?)十)?(\d)?", digits)
    if not match:
        return None
    hundreds, tens, ones = match.groups()
    if tens == "":  # “十”和“十一”省略了十位上的“一”。
        tens = "1"
    return int(hundreds or 0) * 100 + int(tens or 0) * 10 + int(ones or 0)


def _scan(text: str, top: str, sub: str, last_summary_ch: int | None = None) -> tuple[str, str]:
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.isdecimal():
            continue
        # 只在页首连续匹配，任一正文行都结束上一页的组成清单。
        preceding, last_summary_ch = last_summary_ch, None
        if len(line) > 45:
            continue
        chapter = _CHAPTER.match(line)
        numbered = chapter or _SUB.match(line)
        if numbered:
            title = re.sub(r"\s+", "", line[numbered.end():])
            if not title or _BODY.search(title):
                continue
            if chapter:
                if preceding is not None and _chapter_number(chapter[1]) == preceding + 1:
                    last_summary_ch = preceding + 1
                    continue
                top, sub = line, ""
            elif len(line) <= 30 and (len(title) <= 10 or _authority("", title) != "unknown"
                                      or title.endswith(("要求", "条款", "标准", "细则", "说明", "清单", "须知"))):
                sub = line
        elif table := _TABLE_HEADING.fullmatch(line):
            # 编号与标题只用空白隔开时，排除普通表格数值行。
            if len(line) <= 30 and re.sub(r"\s+", "", table[1]) in _STANDALONE:
                sub = line
        else:
            title = re.sub(r"\s+", "", line)
            if title in _STANDALONE:
                if top and title in _BARE_SUB:
                    sub = line
                else:
                    top, sub = line, ""
    return top, sub


def infer_page_sections(pages: Iterable[TenderPageInput]) -> dict[tuple[UUID, int], PageSection]:
    readable = (p for p in pages if p.parse_status == "ok" and p.text.strip())
    ordered = sorted(readable, key=lambda p: (p.doc_id, p.page_no))
    result = {}
    for doc_id, document in groupby(ordered, key=lambda p: p.doc_id):
        top = sub = ""
        last_summary_ch = None
        for page in document:
            key = doc_id, page.page_no
            chapters = _CHAPTER.findall(page.text)
            summary = len(set(chapters)) >= 3
            if summary or is_toc_page(page.text):
                last_summary_ch = _chapter_number(chapters[-1]) if summary else None
                result[key] = _UNKNOWN
                continue
            top, sub = _scan(page.text, top, sub, last_summary_ch)
            last_summary_ch = None
            result[key] = PageSection(" > ".join(filter(None, (top, sub))), _authority(top, sub))
    return result
