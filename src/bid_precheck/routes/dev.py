"""开发期切换身份。只有 dev_identity_switch 打开时才挂上这组接口；正式配置下这些路径根本不存在。

测试身份清单来自 db/seeds/dev_identities.json（和写库脚本 scripts/seed_dev.py 用同一份）。
清单只用来给下拉框显示；真正切换时仍会回库核对（identity.load_identity）。
"""

import hashlib
import json
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from ..authz import require_project_role
from ..identity import DEV_IDENTITY_COOKIE, Identity, current_identity, load_identity

router = APIRouter(prefix="/api/dev")


def read_dev_identities(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    tenant_names = {t["id"]: t["name"] for t in data["tenants"]}
    return [
        {
            "key": u["key"],
            "label": f'{tenant_names[u["tenant_id"]]} · {u["display_name"]}',
            "tenant_id": u["tenant_id"],
            "user_id": u["id"],
        }
        for u in data["users"]
    ]


class SwitchBody(BaseModel):
    key: str


@router.get("/identities")
def identities(request: Request) -> list[dict]:
    return read_dev_identities(request.app.state.settings.dev_identities_file)


@router.post("/switch")
def switch(body: SwitchBody, request: Request, response: Response) -> dict:
    found = next(
        (i for i in read_dev_identities(request.app.state.settings.dev_identities_file) if i["key"] == body.key), None
    )
    if found is None:
        raise HTTPException(404, "没有这个测试身份")
    identity = load_identity(request.app.state.db, UUID(found["tenant_id"]), UUID(found["user_id"]))
    if identity is None:
        raise HTTPException(409, "测试身份还没写进数据库，请先运行 scripts/seed_dev.py")
    response.set_cookie(
        DEV_IDENTITY_COOKIE, f"{identity.tenant_id}:{identity.user_id}", httponly=True, samesite="lax"
    )
    return {"key": found["key"], "label": found["label"]}


@router.post("/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(DEV_IDENTITY_COOKIE)
    return {"ok": True}


class SeedCheckpointSet(BaseModel):
    locked: bool = False
    with_ceiling: bool = False


@router.post("/projects/{project_id}/seed-checkpoint-set", status_code=201)
def seed_checkpoint_set(
    project_id: UUID,
    body: SeedCheckpointSet,
    request: Request,
    identity: Identity = Depends(current_identity),
) -> dict:
    """开发期辅助接口：阶段 1 拆解未接模型前，为项目生成 3 条示例要点以便联调第 7 页检查进度。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        require_project_role(conn, identity, project_id)
        project = conn.execute(
            "SELECT id, is_drill, purged_at FROM app.projects WHERE tenant_id = %s AND id = %s FOR UPDATE",
            (identity.tenant_id, project_id),
        ).fetchone()
        if project["purged_at"] is not None:
            raise HTTPException(409, "项目已做结标清理，不能生成示例要点表")

        active_set = conn.execute(
            "SELECT id, status FROM app.checkpoint_sets "
            "WHERE tenant_id = %s AND project_id = %s AND status <> 'superseded' "
            "ORDER BY version_no DESC FOR UPDATE",
            (identity.tenant_id, project_id),
        ).fetchone()
        if active_set is not None:
            if active_set["status"] in ("draft", "locked"):
                raise HTTPException(409, "这个项目已有可用的要点表版本，可直接发起检查")
            # 已冻结（未锁定）允许在开发期置为已取代，以便重新生成新版测试要点表
            conn.execute(
                "UPDATE app.checkpoint_sets SET status = 'superseded' WHERE tenant_id = %s AND id = %s",
                (identity.tenant_id, active_set["id"]),
            )

        source_batch_id = None
        source_refs: list[dict] = []
        source_doc_id = None
        if not project["is_drill"]:
            tender_batch = conn.execute(
                "SELECT id FROM app.document_batches "
                "WHERE tenant_id = %s AND project_id = %s AND batch_type = 'tender_init' AND status = 'sealed' "
                "ORDER BY batch_no DESC LIMIT 1",
                (identity.tenant_id, project_id),
            ).fetchone()
            if tender_batch is None:
                raise HTTPException(409, "请先上传并封存招标文件，再生成示例要点表")
            source_batch_id = tender_batch["id"]
            first_doc = conn.execute(
                "SELECT id FROM app.documents WHERE tenant_id = %s AND batch_id = %s ORDER BY uploaded_at LIMIT 1",
                (identity.tenant_id, source_batch_id),
            ).fetchone()
            if first_doc is not None:
                source_doc_id = first_doc["id"]
                source_refs = [{"doc_id": str(source_doc_id), "page": 1}]

        cp_set = conn.execute(
            """
            INSERT INTO app.checkpoint_sets (tenant_id, project_id, version_no, source_batch_id)
            VALUES (%s, %s, 0, %s)
            RETURNING id, project_id, version_no, status
            """,
            (identity.tenant_id, project_id, source_batch_id),
        ).fetchone()

        cp_status = "locked" if body.locked else "pending"
        price_requirement = (
            "投标总价不得超过最高限价 385 万元，超限或无报价投标无效。"
            if body.with_ceiling else "须填写投标总价，无报价投标无效。"
        )
        samples = [
            ("CP-001", "报价与限价", "red", price_requirement),
            ("CP-002", "资格与信用", "red", "须提供有效期内营业执照及信用查询承诺，列入失信名单投标无效。"),
            ("CP-003", "评分标准", "yellow", "ISO27001 / ISO9001 体系认证证书缺失将按分值项扣分。"),
        ]
        for code, category, severity, summary in samples:
            digest = hashlib.sha256(f"{category}|{severity}|{summary}".encode("utf-8")).hexdigest()
            conn.execute(
                """
                INSERT INTO app.checkpoints
                       (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category,
                        severity, summary, content_hash, is_drill, source_refs_json, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    identity.tenant_id,
                    project_id,
                    cp_set["id"],
                    uuid4(),
                    code,
                    category,
                    severity,
                    summary,
                    digest,
                    project["is_drill"],
                    Jsonb(source_refs),
                    cp_status,
                ),
            )

        if body.with_ceiling:
            conn.execute(
                """
                INSERT INTO app.tender_lot_limits
                       (tenant_id, checkpoint_set_id, lot_code, max_ceiling_price, source_doc_id, source_page)
                VALUES (%s, %s, 'DEFAULT', 3850000.00, %s, %s)
                """,
                (
                    identity.tenant_id,
                    cp_set["id"],
                    source_doc_id if not project["is_drill"] else None,
                    1 if (not project["is_drill"] and source_doc_id is not None) else None,
                ),
            )

        if body.locked:
            cp_set = conn.execute(
                """
                UPDATE app.checkpoint_sets
                   SET status = 'locked', locked_by = %s, locked_at = now()
                 WHERE tenant_id = %s AND id = %s
                RETURNING id, project_id, version_no, status
                """,
                (identity.user_id, identity.tenant_id, cp_set["id"]),
            ).fetchone()

    return {
        "id": cp_set["id"],
        "project_id": cp_set["project_id"],
        "version_no": cp_set["version_no"],
        "status": cp_set["status"],
        "checkpoint_count": len(samples),
    }
