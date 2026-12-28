"""页内分片和三路页级 RRF 检索。向量计算与持久化严格分开。"""

import json
import re
import threading
from dataclasses import dataclass

import jieba
from psycopg.pq import TransactionStatus

from .llm_client import EmbeddingClient, FakeEmbeddingClient, embed_texts

TOKENIZER_VERSION = "jieba-v1"
_WORDS = (
    "开标一览表 最高限价 废标 实质性响应 营业执照 分项报价表 骑缝章 偏离表 质保期 交货期 "
    "联合体 异常低价 中标通知书 中小企业声明函 投标保证金 法定代表人 授权委托书"
).split()
_tokenizer = jieba.Tokenizer()
_ready = threading.Event()
_lock = threading.Lock()


def chunk_page_text(text: str, *, chunk_size: int = 600, overlap: int = 100) -> list[str]:
    if not 0 <= overlap < chunk_size:
        raise ValueError("重叠长度必须非负且小于切片长度")
    chunks = []
    for start in range(0, len(text), chunk_size - overlap):
        chunk = text[start:start + chunk_size]
        if chunk.strip():
            chunks.append(chunk)
        if start + chunk_size >= len(text):
            break
    return chunks


def tokenize_zh(text: str) -> str:
    if not _ready.is_set():
        with _lock:
            if not _ready.is_set():
                for word in _WORDS:
                    _tokenizer.add_word(word, freq=100000)
                _ready.set()
    return " ".join(
        t for t in _tokenizer.cut_for_search(text)
        if t.strip() and (len(t) > 1 or t.isalnum())
    )


@dataclass(frozen=True)
class PreparedChunk:
    text: str
    tokens: str
    vector: str | None
    model: str | None


def prepare_page_chunks(*, tenant_id, extracted_text, embedding_client: EmbeddingClient | None = None,
                        should_stop=None):
    texts = chunk_page_text(extracted_text or "")
    vectors = (
        embed_texts(embedding_client, texts, tenant_id=tenant_id, should_stop=should_stop)
        if texts and embedding_client else [None] * len(texts)
    )
    return [
        PreparedChunk(text, tokenize_zh(text), json.dumps(v, allow_nan=False) if v else None,
                      embedding_client.model_name if v else None)
        for text, v in zip(texts, vectors, strict=True)
    ]


def write_page_chunks(conn, *, tenant_id, project_id, document_id, page_no, chunks) -> int:
    key = (tenant_id, project_id, document_id, page_no)
    # Worker 没有 UPDATE(chunk_text) 权限。只删除变更或多出的旧片，保留未变的行。
    conn.execute(
        """DELETE FROM app.document_chunks
            WHERE tenant_id=%s AND project_id=%s AND document_id=%s AND page_no=%s
              AND chunk_text IS DISTINCT FROM (%s::text[])[chunk_index + 1]""",
        (*key, [c.text for c in chunks]),
    )
    for i, c in enumerate(chunks):
        conn.execute(
            """INSERT INTO app.document_chunks
               (tenant_id,project_id,document_id,page_no,chunk_index,chunk_text,tsv,
                tokenizer_version,embedding,embedding_model)
               VALUES (%s,%s,%s,%s,%s,%s,to_tsvector('simple',%s),%s,%s::public.vector,%s)
               ON CONFLICT (tenant_id,document_id,page_no,chunk_index) DO UPDATE SET
                 tsv=excluded.tsv, tokenizer_version=excluded.tokenizer_version,
                 embedding=excluded.embedding, embedding_model=excluded.embedding_model""",
            (*key, i, c.text, c.tokens, TOKENIZER_VERSION, c.vector, c.model),
        )
    return len(chunks)


def upsert_page_chunks(conn, *, tenant_id, project_id, document_id, page_no, extracted_text,
                       embedding_client=None) -> int:
    if (embedding_client is not None and type(embedding_client) is not FakeEmbeddingClient
            and conn.info.transaction_status != TransactionStatus.IDLE):
        raise ValueError("请在事务外 prepare_page_chunks，再在事务内 write_page_chunks")
    chunks = prepare_page_chunks(tenant_id=tenant_id, extracted_text=extracted_text,
                                 embedding_client=embedding_client)
    return write_page_chunks(conn, tenant_id=tenant_id, project_id=project_id,
                             document_id=document_id, page_no=page_no, chunks=chunks)


def _phrases(text):
    # 不把纯数字、小数或货币字符串送入 trigram。保留复合编号及标准号。
    text = re.sub(r"(?:人民币)?[零壹贰叁肆伍陆柒捌玖拾佰仟万亿]+[元圆][零壹贰叁肆伍陆柒捌玖角分整正]*", " ", text)
    phrases = []
    for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9._/-]{2,}|[\u4e00-\u9fff]{2,}", text):
        if re.fullmatch(r"[0-9.]+|(?:CNY|RMB)[0-9.]+|[0-9.]+(?:CNY|RMB)", token, re.I):
            continue
        phrases.append(token.replace("_", r"\_"))
    return list(dict.fromkeys(phrases))


def retrieve_vector_pages(conn, *, tenant_id, project_id, bid_batch_id, query_embedding,
                          embedding_model, top_k=20) -> list[tuple[str, int]]:
    """按同页最佳切片的余弦相似度排序，只返回批次内可读的页键。"""
    if top_k < 1 or not query_embedding or not embedding_model:
        return []
    rows = conn.execute(
        """SELECT c.document_id,c.page_no,
                  max(1 - (c.embedding OPERATOR(public.<=>) %s::public.vector)) AS score
             FROM app.document_chunks c
             JOIN app.documents d ON d.tenant_id=c.tenant_id AND d.project_id=c.project_id
                                 AND d.id=c.document_id
             JOIN app.document_pages p ON p.tenant_id=c.tenant_id AND p.document_id=c.document_id
                                      AND p.page_no=c.page_no
            WHERE c.tenant_id=%s AND c.project_id=%s AND d.batch_id=%s
              AND p.parse_status='ok' AND c.embedding_model=%s AND public.vector_dims(c.embedding)=%s
            GROUP BY c.document_id,c.page_no
            ORDER BY score DESC,c.document_id,c.page_no LIMIT %s""",
        (json.dumps(query_embedding, allow_nan=False), tenant_id, project_id, bid_batch_id,
         embedding_model, len(query_embedding), top_k),
    ).fetchall()
    return [(str(row["document_id"]), int(row["page_no"])) for row in rows]


def retrieve_candidate_pages(conn, *, tenant_id, project_id, bid_batch_id, query_text,
                             query_embedding=None, embedding_model=None, top_k=6) -> list[dict]:
    if top_k < 1:
        return []
    tokens = dict.fromkeys(t for t in tokenize_zh(query_text).split() if t.isalnum())
    routes = []
    args = [tenant_id, project_id, bid_batch_id, TOKENIZER_VERSION]
    if tokens:
        routes.append("""
            SELECT document_id,page_no,max(ts_rank(tsv,q)) AS score,1 AS route
              FROM scoped, to_tsquery('simple', %s) AS q
             WHERE tsv @@ q GROUP BY document_id,page_no""")
        args.append(" | ".join(tokens))
    phrases = _phrases(query_text)
    if phrases:
        routes.append("""
            SELECT document_id,page_no,max(CASE WHEN hit THEN 1 ELSE 0 END + sim),2
              FROM scoped, unnest(%s::text[]) AS phrase,
                   LATERAL (SELECT chunk_text ILIKE ('%%'||phrase||'%%') AS hit,
                                   public.similarity(chunk_text,phrase) AS sim) AS m
             WHERE hit OR sim >= 0.3 GROUP BY document_id,page_no""")
        args.append(phrases)
    if query_embedding and embedding_model:
        routes.append("""
            SELECT document_id,page_no,max(1 - (embedding OPERATOR(public.<=>) %s::public.vector)),3
              FROM scoped WHERE embedding_model=%s AND public.vector_dims(embedding)=%s
             GROUP BY document_id,page_no""")
        args.extend([json.dumps(query_embedding, allow_nan=False), embedding_model, len(query_embedding)])
    if not routes:
        return []
    # 每路先取同页最佳片，再排名。三个排名和最终截断均有稳定的平局顺序。
    sql = """
        WITH scoped AS MATERIALIZED (
            SELECT c.document_id,c.page_no,c.chunk_text,c.tsv,c.embedding,c.embedding_model
              FROM app.document_chunks c
              JOIN app.documents d ON d.tenant_id=c.tenant_id AND d.project_id=c.project_id
                                  AND d.id=c.document_id
              JOIN app.document_pages p ON p.tenant_id=c.tenant_id AND p.document_id=c.document_id
                                       AND p.page_no=c.page_no
             WHERE c.tenant_id=%s AND c.project_id=%s
               AND d.batch_id=%s AND c.tokenizer_version=%s AND p.parse_status='ok'
        ), scores(document_id,page_no,score,route) AS (""" + " UNION ALL ".join(routes) + """),
        ranked AS (
            SELECT document_id,page_no,row_number() OVER (
                PARTITION BY route ORDER BY score DESC,document_id,page_no
            ) AS pos FROM scores
        ), best AS (
            SELECT document_id,page_no,sum(1.0/(60+pos)) AS rrf FROM ranked
             GROUP BY document_id,page_no ORDER BY rrf DESC,document_id,page_no LIMIT %s
        )
        SELECT b.document_id,d.file_name,b.page_no,p.parse_route,p.page_content_sha256,
               p.extracted_text,p.bbox_index_json
          FROM best b JOIN app.documents d ON d.id=b.document_id
          JOIN app.document_pages p ON p.tenant_id=d.tenant_id AND p.document_id=d.id
                                   AND p.page_no=b.page_no
         ORDER BY b.rrf DESC,b.document_id,b.page_no"""
    return conn.execute(sql, (*args, top_k)).fetchall()
