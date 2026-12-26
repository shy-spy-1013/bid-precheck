"""投标文件页级检索。正文、结构上下文分域计分，无模型调用。"""

from __future__ import annotations

import math
import re
import threading
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import jieba

from .retrieval import _WORDS as _BID_WORDS, chunk_page_text

_TOKENIZER = jieba.Tokenizer()
_READY = threading.Event()
_LOCK = threading.Lock()

# 通用中文虚词与招标套话停用词（严格领域通用，不含任何测试标书专属词）
_STOPWORDS = frozenset({
    "的", "了", "和", "是", "就", "都", "而", "及", "与", "着", "或", "一个", "没有", "我们",
    "你们", "他们", "是否", "进行", "相关", "以及", "或者", "应当", "必须", "不得", "可以",
    "如果", "按照", "根据", "通过", "作为", "其中", "以上", "以下", "之一", "其他", "其它",
    "要求", "提供", "满足", "符合", "投标人", "招标人", "投标", "招标", "文件", "项目",
    "采购", "采购人", "响应", "证明", "材料", "内容", "情况", "说明", "规定", "否则",
    "视为", "无效", "拒绝", "予以", "不予", "须在", "须按", "按要求", "全部", "均须",
    "如有", "具有", "具备", "包括", "如下", "上述", "本项目", "投标文件", "招标文件",
    "供应商", "条款", "指标", "重要", "一般", "代表",
})

# 通用招投标同义词组（仅作轻量 0.35x 查词扩展，仅扩展正文查询词）
_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("运营商", "中国联通", "中国电信", "中国移动", "联通", "电信", "移动", "骨干网", "接入商"),
    ("报价", "总报价", "总价", "开标一览表", "最高限价", "分项报价"),
    ("期限", "履约", "服务期", "服务周期", "工期", "交货期", "实施周期"),
    ("质保", "质保期", "保修", "维保", "售后服务"),
    ("资质", "认证", "证书", "许可证"),
    ("团队", "运维团队", "项目团队", "人员", "项目经理"),
)
_SYN_MAP: dict[str, tuple[str, ...]] = {
    term: tuple(w for w in grp if w != term)
    for grp in _SYNONYM_GROUPS
    for term in grp
}

# 通用章节亲和词表（对齐阶段 1 分类枚举）
_CATEGORY_SECTION_HINTS: dict[str, tuple[str, ...]] = {
    "报价与限价": ("报价", "开标一览表", "一览表", "价格", "单价", "合价", "分项"),
    "资格与符合性": ("资格", "营业执照", "财务", "审计", "声明", "承诺", "投标函", "社保", "纳税", "信用"),
    "评分标准": ("资质", "认证", "证书", "体系", "业绩", "合同", "团队", "人员", "售后", "方案", "培训", "实施"),
    "商务与合同": ("商务", "合同", "实施", "交货", "付款", "质保", "保修", "售后", "投标函", "服务期", "工期", "运输", "验收"),
    "技术要求": ("技术", "偏离表", "规范", "指标", "参数", "配置", "方案", "响应表", "清单"),
    "格式与附件": ("格式", "声明函", "授权", "目录", "封面", "投标函", "承诺书", "附件"),
}

_PART_RE = re.compile(r"^\s*(第[一二三四五六七八九十百0-9]+部分(?:\s*[^\n]{1,40})?)\s*$")
_SEC_RE = re.compile(r"^\s*([一二三四五六七八九十]+、\s*[^\n]{1,45})\s*$")
_HEADER_WORDS = (
    "序号", "清单项", "货物", "服务名称", "单价", "合价", "偏离", "指标要求", "响应内容",
    "证明材料", "项目名称", "证书名称", "有效期", "签订日期", "验收日期", "投标人", "数量",
    "单位", "重要性", "采购单位", "合同金额",
)
_ISO_RE = re.compile(r"(?<![a-z0-9])is[o0](?:[\s/\-]*iec)?[\s/\-]*(\d{4,5})(?:[:\-]\d{4})?(?![a-z0-9])", re.I)
_GBT_RE = re.compile(r"(?<![a-z0-9])gb\s*/\s*t[\s\-]*(\d{3,6})(?![a-z0-9])", re.I)
_ALNUM_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]{1,8}|[\u4e00-\u9fff]{1,4})")
_TOC_LINE_RE = re.compile(r"^(?:[•◦▪●·\-*]\s*)?(?:第[一二三四五六七八九十百0-9]+部分|[一二三四五六七八九十]+、|\d+[.、）)])")


def _ensure_tokenizer() -> None:
    if _READY.is_set():
        return
    with _LOCK:
        if _READY.is_set():
            return
        for word in _BID_WORDS:
            _TOKENIZER.add_word(word, freq=100000)
        for word in (
            "投标函", "开标一览表", "分项报价表", "财务审计", "审计报告", "业绩合同",
            "基础电信", "增值电信", "营业执照", "社保", "割接", "骨干网", "等保",
            "验证码", "防火墙", "数据库审计", "节能产品", "本国产品", "声明函",
            "质保期", "交货期", "售后服务", "预验收", "知识产权",
        ):
            _TOKENIZER.add_word(word, freq=100000)
        _READY.set()


def tokenize_bid(text: str, *, keep_stopwords: bool = False) -> list[str]:
    """招标领域词法切分：标准号归一 + 数字单位拆分 + 剔除单字虚词与通用套话。"""
    _ensure_tokenizer()
    if not text:
        return []
    norm = unicodedata.normalize("NFKC", text).casefold()
    # 归一标准号，兼容 ISO/IEC 27001 / ISO 27001 / IS027001(OCR 把 O 识别成 0)
    extra: list[str] = []
    for m in _ISO_RE.finditer(norm):
        code = m.group(1)
        extra.extend((f"iso{code}", "iso", code))
    for m in _GBT_RE.finditer(norm):
        code = m.group(1)
        extra.extend((f"gbt{code}", code))

    # 数字与常见单位边界拆分（如 45gbps -> 45gbps 45 gbps；120日历天 -> 120 日历天）
    for num, unit in _ALNUM_UNIT_RE.findall(norm):
        if unit.isascii():
            extra.extend((f"{num}{unit}", num, unit))
        else:
            extra.append(num)

    raw_toks = _TOKENIZER.cut_for_search(norm)
    out: list[str] = []
    for tok in raw_toks:
        t = tok.strip()
        if not t:
            continue
        if not t.isascii():
            # 过滤纯标点和单字中文
            if len(t) < 2:
                continue
            if not any("\u4e00" <= ch <= "\u9fff" for ch in t):
                continue
        else:
            # 仅保留字母/数字词，过滤单字符噪声（如单独的 "a" / "-"）
            cleaned = t.strip(".,;:!?()[]{}'\"/\\-_+=<>≥≤×÷%~`|@#")
            if not cleaned or (len(cleaned) == 1 and not cleaned.isdigit()):
                continue
            t = cleaned
            if not re.search(r"[a-z0-9]", t):
                continue
        if not keep_stopwords and t in _STOPWORDS:
            continue
        out.append(t)

    for t in extra:
        if keep_stopwords or t not in _STOPWORDS:
            out.append(t)
    return out


def _is_table_header_line(line: str) -> bool:
    s = line.strip()
    if len(s) < 6 or len(s) > 120:
        return False
    hits = sum(1 for w in _HEADER_WORDS if w in s)
    if hits >= 3:
        return True
    if hits >= 2 and ("序号" in s or "清单项" in s) and len(s.split()) >= 3:
        return True
    return False


def _looks_like_doc_chrome(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if re.fullmatch(r"第\s*\d+\s*页(?:\s*[/／共]\s*\d+\s*页?)?", s):
        return True
    if s.endswith("投标文件") and len(s) <= 80 and not s.startswith(("我方", "投标人", "本", "须")):
        return True
    return False


def is_toc_page(text: str) -> bool:
    """识别纯目录页：避免目录里的章节名抢走正文证据页的排名。"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not _looks_like_doc_chrome(ln)]
    if not lines:
        return False
    first = re.sub(r"\s+", "", lines[0])
    if any("。" in ln or len(ln) > 120 for ln in lines):
        return False
    if first in ("目录", "文件目录", "投标文件目录"):
        return True
    if len(lines) >= 3 and all(re.search(r"(?:\.{3,}|…{2,}|·{3,})\s*\d+$", ln) for ln in lines):
        return True
    if len(lines) >= 6:
        toc_like = sum(1 for ln in lines if _TOC_LINE_RE.match(ln) and "。" not in ln and len(ln) <= 45)
        if toc_like / len(lines) >= 0.72:
            return True
    return False


@dataclass(frozen=True)
class BidChunk:
    document_id: str
    page_no: int
    prefix: str
    body: str
    is_toc: bool

    @property
    def full_text(self) -> str:
        return f"{self.prefix}{self.body}" if self.prefix else self.body


def readable_pages(pages: list[dict[str, Any]]):
    """两条召回路径共用页坐标和顺序，同一文件内按页号排序。"""
    by_doc = defaultdict(list)
    for page in pages:
        status = page.get("parse_status", page.get("status", "ok"))
        text = (page.get("extracted_text") or page.get("text") or "").strip()
        if status not in ("native_ok", "vlm_readable", "ok") or not text:
            continue
        doc = page.get("document_id", page.get("bid_id", ""))
        by_doc[str(doc)].append((int(page["page_no"]), text))
    for doc, rows in by_doc.items():
        for number, text in sorted(rows, key=lambda row: row[0]):
            yield doc, number, text


def chunk_bid_pages_contextual(
    pages: list[dict[str, Any]],
    *,
    chunk_size: int = 400,
    overlap: int = 80,
) -> list[BidChunk]:
    """按页顺序跟踪章节/表头并切成较细粒度的 400 字上下文切片。"""
    if not 0 <= overlap < chunk_size:
        raise ValueError("重叠长度必须非负且小于切片长度")
    last_doc = None
    chunks: list[BidChunk] = []
    for document_id, pno, text in readable_pages(pages):
        if last_doc != document_id:
            current_part = current_sec = current_header = ""
            last_doc = document_id
        toc = is_toc_page(text)
        blocks: list[tuple[str, str]] = []

        for ln in text.splitlines():
            s = ln.strip()
            if not s or _looks_like_doc_chrome(s):
                continue
            # 目录页里出现“第一部分”“一、”不能覆盖正文追踪状态
            if not toc:
                m_part = _PART_RE.match(s)
                if m_part:
                    current_part = m_part.group(1).strip()
                    current_sec = ""
                    current_header = ""
                else:
                    m_sec = _SEC_RE.match(s)
                    if m_sec and len(s) <= 50 and "。" not in s:
                        current_sec = m_sec.group(1).strip()
                        current_header = ""
                if _is_table_header_line(s):
                    current_header = re.sub(r"\s+", " ", s)[:80]

            if toc:
                prefix = "[章节: 目录]\n"
            else:
                sec_bits = [x for x in (current_part, current_sec) if x]
                pp = []
                if sec_bits:
                    pp.append("章节: " + " / ".join(sec_bits))
                if current_header:
                    pp.append("表头: " + current_header)
                prefix = f"[{' | '.join(pp)}]\n" if pp else ""
            # 个别 OCR 页整页没有换行，仍须限制正文长度。
            for line in chunk_page_text(s, chunk_size=chunk_size, overlap=overlap):
                blocks.append((prefix, line))

        if not blocks:
            continue

        idx = 0
        while idx < len(blocks):
            chosen_prefix = blocks[idx][0]
            buf: list[str] = []
            buf_len = 0
            j = idx
            while j < len(blocks):
                ln = blocks[j][1]
                if buf and buf_len + len(ln) > chunk_size:
                    break
                buf.append(ln)
                buf_len += len(ln) + 1
                j += 1

            body = "\n".join(buf).strip()
            if body:
                if not chosen_prefix:
                    for k in range(idx, j):
                        if blocks[k][0]:
                            chosen_prefix = blocks[k][0]
                            break
                chunks.append(BidChunk(document_id, pno, chosen_prefix, body, toc))

            if j >= len(blocks):
                break
            ov_len = 0
            next_idx = j
            while next_idx > idx + 1 and ov_len < overlap:
                next_idx -= 1
                ov_len += len(blocks[next_idx][1]) + 1
            idx = next_idx
    return chunks


class BM25BidIndex:
    """轻量确定性 Okapi BM25 索引（正文 + 章节表头双域加权）。"""

    def __init__(self, chunks: list[BidChunk], *, k1: float = 1.5, b: float = 0.75) -> None:
        self.chunks = chunks
        self.k1 = k1
        self.b = b
        self._body = self._index_field([ch.body for ch in chunks])
        self._prefix = self._index_field([ch.prefix for ch in chunks])

    def _index_field(self, texts: list[str]) -> list[dict[str, float]]:
        """每轮正文与前缀各预计算一次，后续要点只需累加命中词的 BM25 分数。"""
        if not texts:
            return []
        frequencies = [Counter(tokenize_bid(text)) for text in texts]
        n = len(texts)
        avg_len = max(1.0, sum(row.total() for row in frequencies) / n)
        doc_freq = Counter(term for row in frequencies for term in row)
        idf = {term: math.log(1.0 + (n - df + 0.5) / (df + 0.5)) for term, df in doc_freq.items()}
        scores = []
        for row in frequencies:
            norm = self.k1 * (1.0 - self.b + self.b * row.total() / avg_len)
            scores.append({
                term: idf[term] * (tf * (self.k1 + 1.0)) / (tf + norm)
                for term, tf in row.items()
            })
        return scores

    def search_pages(
        self,
        query: str,
        *,
        category: str = "",
        top_k: int = 20,
    ) -> list[tuple[tuple[str, int], float, str]]:
        """返回 [( (document_id, page_no), score, best_chunk_text ), ...]"""
        if not self.chunks or top_k < 1:
            return []
        q_toks = list(dict.fromkeys(tokenize_bid(query)))
        if not q_toks:
            q_toks = list(dict.fromkeys(tokenize_bid(query, keep_stopwords=True)))
        q_set = set(q_toks)
        syn_toks: list[str] = []
        for t in q_toks:
            for alt in _SYN_MAP.get(t, ()):
                for sub in tokenize_bid(alt):
                    if sub not in q_set and sub not in syn_toks:
                        syn_toks.append(sub)
        hints = _CATEGORY_SECTION_HINTS.get((category or "").strip(), ())

        by_page: dict[tuple[str, int], list[tuple[float, BidChunk]]] = defaultdict(list)
        for i, ch in enumerate(self.chunks):
            body, prefix = self._body[i], self._prefix[i]
            score = (sum(body.get(t, 0.0) for t in q_toks)
                     + 0.40 * sum(prefix.get(t, 0.0) for t in q_toks)
                     + 0.35 * sum(body.get(t, 0.0) for t in syn_toks))
            if score <= 0.0:
                continue
            if ch.is_toc:
                score *= 0.40
            elif hints and any(h in ch.prefix for h in hints):
                score *= 1.18
            by_page[(ch.document_id, ch.page_no)].append((score, ch))

        ranked_pages: list[tuple[tuple[str, int], float, str]] = []
        for key, items in by_page.items():
            items.sort(key=lambda x: -x[0])
            top1_sc, top1_ch = items[0]
            page_sc = top1_sc + (0.25 * items[1][0] if len(items) > 1 else 0.0)
            ranked_pages.append((key, page_sc, top1_ch.full_text))

        ranked_pages.sort(key=lambda x: (-x[1], x[0][0], x[0][1]))
        return ranked_pages[:top_k]
