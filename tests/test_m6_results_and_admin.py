"""M6-B 接口契约、沿用判定与隔离库端到端回归。"""

import sys
from contextlib import nullcontext
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, call
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from bid_precheck import purge
from bid_precheck.app import create_app
from bid_precheck.config import Settings
from bid_precheck.finding_aggregator import aggregate_findings
from bid_precheck.identity import Identity, current_identity
from bid_precheck.routes import project_admin, review_findings as rf
from bid_precheck.worker import FindingDraft, JobHandlers, ParsedPageResult, QuoteItemDraft, ReviewWorker

from .conftest import login
from .test_f3_worker import _create_sealed_batch, _drain, _new_project, _seed_checkpoint_set
from .test_m5_addendum import seal


@pytest.fixture
def offline():
    app = create_app(Settings(_env_file=None, app_web_password="test", s3_access_key="test",
                              s3_secret_key="test", dev_identity_switch=False))
    return TestClient(app)


def test_接口注册与中文提示(offline):
    paths = offline.app.openapi()["paths"]
    routes = rf.router.routes + project_admin.router.routes
    assert len(routes) == 11
    for route in routes:
        assert next(iter(route.methods)).lower() in paths[route.path]
        assert route.endpoint.__annotations__["return"] in (dict, list[dict])
    assert offline.get("/api/tenant/users").status_code == 401
    offline.app.dependency_overrides[current_identity] = lambda: Identity(uuid4(), uuid4(), "甲", "乙")
    pid = uuid4()
    for method, url, body, word in [
        ("PATCH", f"/api/review-findings/{pid}/disposition", dict(expected_version=True, disposition="open"), "刷新问题"),
        ("PATCH", f"/api/review-findings/{pid}/disposition", dict(expected_version=1, disposition="pass"), "处理方式"),
        ("PATCH", f"/api/review-findings/{pid}/disposition", dict(expected_version=1, disposition="open",
            override_evidence_refs=[dict(bid_doc_id=str(pid), bid_page=0)]), "有效依据页"),
        ("POST", f"/api/review-runs/{pid}/inherit", dict(finding_ids=["bad"]), "重新选择"),
        ("POST", f"/api/review-runs/{pid}/inherit", dict(finding_id=[]), "核对"),
        ("POST", f"/api/projects/{pid}/members", dict(user_id=str(pid), role="boss"), "负责人"),
        ("POST", f"/api/projects/{pid}/purge", {}, "项目名称"),
    ]:
        response = offline.request(method, url, json=body)
        assert response.status_code == 422 and word in response.json()["detail"]


@pytest.mark.parametrize("value", [0, -1, True, "1", 1.1, None])
def test_严格版本与页码(value):
    with pytest.raises(ValidationError):
        rf.Disposition(expected_version=value, disposition="open")
    with pytest.raises(ValidationError):
        rf.EvidencePage(bid_doc_id=uuid4(), bid_page=value)


@pytest.mark.parametrize("kind,level,manual", [
    ("check_failed", "red", True), ("check_failed", "need_human", True),
    ("quote_math", "need_human", True), ("compliance_gap", "yellow", False),
    ("ceiling_exceed", "red", False),
])
def test_处置矩阵(kind, level, manual):
    row = dict(finding_type=kind, level=level)
    assert rf._compatible(row, "open") and rf._compatible(row, "fixed")
    assert rf._compatible(row, "need_human_resolved") == manual
    for choice in ("human_approved", "overruled_false_positive"):
        assert rf._compatible(row, choice) != manual


def test_依据页去重且不信客户端指纹():
    doc = uuid4()
    ref = rf.EvidencePage(bid_doc_id=doc, bid_page=1, page_content_sha256="forged")
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = [dict(document_id=doc, page_no=1, page_content_sha256="real")]
    assert rf._verified_refs(conn, uuid4(), uuid4(), [ref, ref]) == [
        dict(bid_doc_id=str(doc), bid_page=1, page_content_sha256="real")]


def test_清理后仅返回定位字段():
    loc = dict(bid_doc_id="id", bid_page=1, page_content_sha256="h", bbox_json=[[0, 0, 2, 2]])
    row = dict(finding_type="check_failed", level="red", diff_reason="敏感", checkpoint_snapshot_text="敏感",
               evidence_refs_json=[dict(loc, quote="敏感", raw_text="敏感"), "敏感"])
    assert rf._public_findings([row], True) == dict(red=0, yellow=0, need_human=0, check_failed=1)
    assert row["evidence_refs_json"] == [loc]
    assert row["diff_reason"] is row["checkpoint_snapshot_text"] is None


OLD = dict(level="yellow", finding_type="compliance_gap", base_fingerprint="a", content_hash="b",
           disposition="overruled_false_positive", disposition_reason="已查验",
           override_evidence_refs_json=[dict(page_content_sha256=h) for h in ("甲", "乙")])


@pytest.mark.parametrize("change,hashes,reason", [
    (dict(level="red", finding_type="check_failed"), set(), "系统未完成核查，不能沿用上一轮处理结果"),
    (dict(level="red", base_fingerprint="z"), set(), "问题级别升高"),
    (dict(content_hash="c", base_fingerprint="z"), set(), "要点内容变了"),
    (dict(base_fingerprint="z"), set(), "投标文件对应页改过"),
    (dict(base_fingerprint=None), set(), "投标文件对应页改过"),
    ({}, {"甲"}, "原判误报依据页已改动"),
])
def test_两步复核(change, hashes, reason):
    assert rf._match(dict(OLD, **change), [OLD], hashes, False) == (None, reason)


SPEC_CHANGES = dict(requirement="新要求", condition="仅适用于进口产品", scope="platform_external",
                    proof_required="evidence_doc")


def _default_spec(summary):
    return dict(condition="无前提", requirement=summary, scope="in_bid", proof_required="none")


@pytest.mark.parametrize("key,value", SPEC_CHANGES.items())
def test_沿用须逐项比对有效四要素(key, value):
    source = dict(OLD, summary="原要求", structured_spec_json={})
    current = dict(source, structured_spec_json=_default_spec("原 要求"))
    hashes = {"甲", "乙"}
    assert rf._match(current, [source], hashes, False) == (source, None)
    current["structured_spec_json"][key] = value
    assert rf._match(current, [source], hashes, False) == (None, "要点内容变了")


def test_旧摘要人工标记与明确范围等价():
    source = dict(OLD, summary="【平台另交】上传附件", structured_spec_json={})
    current = dict(source, structured_spec_json={"scope": "platform_external"})
    assert rf._match(current, [source], {"甲", "乙"}, False) == (source, None)
    current["structured_spec_json"]["scope"] = "in_bid"
    assert rf._match(current, [source], {"甲", "乙"}, False) == (None, "要点内容变了")


def test_同要点多问题先精确匹配冲突不沿用():
    other = dict(OLD, base_fingerprint="c", disposition="human_approved")
    hashes = {"乙", "甲"}
    assert rf._match(OLD, [other, OLD], hashes, False) == (OLD, None)
    assert rf._match(OLD, [OLD, dict(OLD, disposition_reason="冲突")], hashes, False)[0] is None
    assert rf._match(OLD, [OLD], hashes, True)[0] is None


LAYERS = ["document_pages", "quote_items", "document_chunks", "review_findings", "audit_log_payloads"]


@pytest.mark.parametrize("marked,legacy", [(False, 0), (True, 0), (True, 2)])
def test_先核实标记再删分页对象(marked, legacy):
    storage, db = MagicMock(), MagicMock()
    conn = db.tenant_tx.return_value.__enter__.return_value
    conn.execute.return_value.fetchone.side_effect = [marked, {"n": legacy}, dict.fromkeys(LAYERS, 0)]
    tenant, project = uuid4(), uuid4()
    prefix = f"tenants/{tenant}/projects/{project}/"
    paginator = storage.client.get_paginator.return_value
    paginator.paginate.side_effect = [[{"Contents": [{"Key": prefix + i}]} for i in ("a", "b")], [{}]]
    if not marked:
        with pytest.raises(ValueError):
            purge.purge_project_physical(None, storage, tenant, project, worker_db=db)
        storage.client.get_paginator.assert_not_called()
        return
    result = purge.purge_project_physical(None, storage, tenant, project, worker_db=db)
    assert paginator.paginate.call_args_list == [call(Bucket=storage.bucket, Prefix=prefix)] * 2
    assert result["storage"] == {"deleted": 2, "remaining": 0}
    assert result["storage_deleted_count"] == storage.delete.call_count == 2
    assert result["legacy_quote_rows"] == legacy
    assert result["physical_cleanup_pending"] is bool(legacy)


def test_缺少后台密码只读核验并报告待清理(monkeypatch, offline):
    db, storage = MagicMock(), MagicMock()
    conn = db.tenant_tx.return_value.__enter__.return_value
    conn.execute.return_value.fetchone.side_effect = [True, {"n": 0}]
    settings = offline.app.state.settings.model_copy(update={"app_worker_password": None})
    monkeypatch.setattr(purge, "_short_pool", lambda _: nullcontext(db))
    result = purge.purge_project_physical(settings, storage, uuid4(), uuid4())
    assert result["db_cleanup"] is None and result["physical_cleanup_pending"]
    assert conn.execute.call_count == 2


def test_Web只在标记事务内排队且不调用存储(offline):
    user = Identity(uuid4(), uuid4(), "甲", "乙")
    offline.app.dependency_overrides[current_identity] = lambda: user
    db = offline.app.state.db = MagicMock()
    tx = db.tenant_tx.return_value
    conn = tx.__enter__.return_value
    conn.execute.return_value.fetchone.side_effect = [
        dict(name="甲", is_drill=True, purged_at=None), dict(role="admin"), None, None, dict(purged_at="now"),
    ]

    storage = offline.app.state.storage = MagicMock()
    r = offline.post(f"/api/projects/{uuid4()}/purge", json={"confirm_project_name": "甲"})
    tx.__exit__.assert_called_once_with(None, None, None)
    assert "INSERT INTO app.purge_jobs" in conn.execute.call_args.args[0]
    assert r.status_code == 200 and r.json()["physical_cleanup_pending"]
    assert r.json()["purge_status"] == "pending" and not storage.mock_calls


@pytest.mark.parametrize("args", [[], ["--project-id", str(uuid4())], ["--all-purged", "--project-id", str(uuid4())]])
def test_清理命令必须明确范围(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["purge", *args])
    with pytest.raises(SystemExit) as err:
        purge.main()
    assert err.value.code == 2


# 仅在 isolated_services 的临时数据库与临时桶内运行。复用真实队列、触发器和两个业务角色。
def _setup(client, sql, ids, codes, *, drill=False, summaries=None):
    login(client, "a_biz")
    p = _new_project(client, is_drill=drill)
    pid = p["id"]
    tender = None if drill else _create_sealed_batch(client, pid, "tender_init", [1])["id"]
    summaries = summaries or {}
    cp = _seed_checkpoint_set(sql, ids["ta"], pid, tender, ids["ua_biz"], with_ceiling=True,
                              checkpoints_spec=[(code, "red", summaries.get(code, "要求" + code)) for code in codes])
    return SimpleNamespace(pid=pid, base=f"/api/projects/{pid}", name=p["name"], cp=cp["id"],
                           tender=tender, tenant=ids["ta"], mode="drill" if drill else "formal")


def _new_version(sql, p, owner, *, specs=None, budget=None, ceiling=900, switches=None):
    sql.execute("UPDATE app.checkpoint_sets SET status='superseded' WHERE id=%s", (p.cp,))
    new = sql.execute(
        "INSERT INTO app.checkpoint_sets(tenant_id,project_id,source_batch_id) VALUES (%s,%s,%s) RETURNING id",
        (p.tenant, p.pid, p.tender),
    ).fetchone()["id"]
    sql.execute(
        """INSERT INTO app.checkpoints (tenant_id,project_id,checkpoint_set_id,lineage_id,code,category,
                severity,summary,content_hash,is_drill,source_refs_json,status)
           SELECT tenant_id,project_id,%s,lineage_id,code,category,severity,summary,
                  CASE WHEN code='changed' THEN repeat('f',64) ELSE content_hash END,is_drill,source_refs_json,status
           FROM app.checkpoints WHERE checkpoint_set_id=%s""", (new, p.cp),
    )
    if switches:
        sql.execute("UPDATE app.checkpoint_sets SET tender_switches_json=%s WHERE id=%s", (Jsonb(switches), new))
    for code, spec in (specs or {}).items():
        sql.execute("UPDATE app.checkpoints SET structured_spec_json=%s WHERE checkpoint_set_id=%s AND code=%s",
                    (Jsonb(spec), new, code))
    sql.execute("""INSERT INTO app.tender_lot_limits(tenant_id,checkpoint_set_id,budget_amount,max_ceiling_price)
                   VALUES (%s,%s,%s,%s)""", (p.tenant, new, budget, ceiling))
    sql.execute("UPDATE app.checkpoint_sets SET status='locked',locked_by=%s,locked_at=now() WHERE id=%s",
                (owner, new))
    p.cp = str(new)


def _finish_round(worker, sql, rid):
    def terminal():
        row = sql.execute("SELECT status FROM app.review_runs WHERE id=%s", (rid,)).fetchone()
        return row["status"] not in ("queued", "running")

    _drain(worker, until=terminal)


def _round(client, sql, db, p, *, levels=None, reasons=None, changed=False, legacy=False, pause=False):
    batch = _create_sealed_batch(client, p.pid, "bid", [2])["id"]
    doc = sql.execute("SELECT id FROM app.documents WHERE batch_id=%s", (batch,)).fetchone()["id"]
    queued = client.post(p.base + "/review-runs", json=dict(
        bid_batch_id=batch, checkpoint_set_id=p.cp, entry_mode=p.mode))
    assert queued.status_code == 201, queued.text
    rid = queued.json()["id"]
    url = f"/api/review-runs/{rid}"

    def check(ctx):
        cp = ctx.checkpoint
        code = cp["code"]
        level = (levels or {}).get(code, "red")
        failed = level == "failed"
        ref = dict(bid_doc_id=str(doc), bid_page=1, page_content_sha256="a"*64, bbox_json=None)
        if legacy:
            ref.update(quote="历史引文", raw_text="历史残留")
        return [FindingDraft(
            "check_failed" if failed else "compliance_gap", "red" if failed else level,
            (reasons or {}).get(code, "判定理由"), cp["id"], cp["lineage_id"], cp["summary"], [ref],
            ("c" if changed and code in ("changed", "pages", "raised") else "b") * 64,
        )]

    def parse(ctx):
        digest = "a" if ctx.page["page_no"] == 1 else ("e" if changed else "d")
        return ParsedPageResult("native", digest * 64, "正文", [{"bbox": [1, 2, 3, 4]}])

    def quotes(ctx):
        return [QuoteItemDraft(bid_doc_id=doc, line_total=Decimal("121.50"))], []

    worker = ReviewWorker(db, handlers=JobHandlers(parse_page=parse, check_checkpoint=check, check_quotes=quotes))
    if pause:
        assert worker.run_once()
        return worker, rid
    _finish_round(worker, sql, rid)
    resp = client.get(url + "/results")
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["run"]["status"] == "completed" and len(result["quote_items"]) == 1
    return SimpleNamespace(url=url, rid=rid, result=result, doc=str(doc),
                           findings={f["code"]: f["id"] for f in result["findings"]})


def _patch(client, fid, disposition, *, version=1, reason="已现场核实", refs=None, status=200):
    r = client.patch(f"/api/review-findings/{fid}/disposition", json=dict(
        expected_version=version, disposition=disposition, disposition_reason=reason, override_evidence_refs=refs))
    assert r.status_code == status, r.text
    return r.json()


def _page(run, n=1):
    return dict(bid_doc_id=run.doc, bid_page=n, page_content_sha256="伪造的指纹")


def test_集成_历史结果人工处置与审计(client, superuser, data, worker_db):
    ids = data["ids"]
    p = _setup(client, superuser, ids, ["R", "Y", "H", "F"])
    one = _round(client, superuser, worker_db, p, levels={"Y": "yellow", "H": "need_human", "F": "failed"})
    _new_version(superuser, p, ids["ua_biz"])
    two = _round(client, superuser, worker_db, p)
    history = client.get(one.url + "/results").json()
    assert history["run"]["findings_summary"] == dict(red=1, yellow=1, need_human=1, check_failed=1)
    assert history["checkpoint_set"]["version_no"] == 1
    assert history["lot_limits"][0]["max_ceiling_price"] == "3850000.00"
    assert two.result["lot_limits"][0]["max_ceiling_price"] == "900.00"
    assert [d["id"] for d in history["bid_documents"]] == [one.doc]
    assert history["quote_items"][0]["line_total"] == "121.50"
    assert [f["code"] for f in history["findings"]] == ["F", "R", "Y", "H"]
    assert all(f["checkpoint_snapshot_text"] and f["diff_reason"] for f in history["findings"])
    f = one.findings
    for key in ("a_tech", "b_admin"):
        login(client, key)
        assert client.get(one.url + "/results").status_code == 404
        assert client.get(one.url + "/inherit-preview").status_code == 404
        assert client.post(one.url + "/inherit").status_code == 404
        _patch(client, f["R"], "fixed", status=404)
    login(client, "a_biz")
    _patch(client, f["R"], "human_approved", reason="  ", status=422)
    _patch(client, f["R"], "need_human_resolved", status=422)
    _patch(client, f["R"], "human_approved")
    _patch(client, f["R"], "fixed", status=409)
    _patch(client, f["R"], "human_approved", version=2, reason="补充说明")
    for refs in ([], [_page(two)], [_page(one), _page(one, 3)]):
        assert _patch(client, f["Y"], "overruled_false_positive", refs=refs, status=422)["detail"] == rf.INVALID_PAGE
    accepted = _patch(client, f["Y"], "overruled_false_positive", refs=[_page(one)]*2)
    assert accepted["override_evidence_refs_json"] == [dict(bid_doc_id=one.doc, bid_page=1, page_content_sha256="a"*64)]
    reopened = _patch(client, f["Y"], "open", version=2, reason=None)
    assert reopened["override_evidence_refs_json"] is reopened["disposition_reason"] is None
    for code in ("H", "F"):
        _patch(client, f[code], "human_approved", status=422)
        _patch(client, f[code], "overruled_false_positive", refs=[_page(one)], status=422)
        _patch(client, f[code], "need_human_resolved")
    logs = client.get(p.base + "/audit-logs").json()
    changes = [a for a in logs if a["target_id"] == f["R"]]
    assert {a["action"] for a in changes} == {"human_approve", "edit"}
    edit = next(a["payload"] for a in changes if a["action"] == "edit")
    assert edit["before"]["version"] == 2 and edit["after"]["disposition_reason"] == "补充说明"
    assert any(a["action"] == "override" and a["target_id"] == f["Y"] for a in logs)


def test_集成_沿用预览和应用拦截四要素变动并兼容默认值(client, superuser, data, worker_db):
    ids = data["ids"]
    codes = [*SPEC_CHANGES, "default"]
    p = _setup(client, superuser, ids, codes)
    one = _round(client, superuser, worker_db, p)
    for fid in one.findings.values():
        _patch(client, fid, "human_approved")
    specs = {code: _default_spec("要求" + code) for code in codes}
    for key, value in SPEC_CHANGES.items():
        specs[key][key] = value
    limit, = one.result["lot_limits"]
    _new_version(superuser, p, ids["ua_biz"], specs=specs, budget=limit["budget_amount"],
                 ceiling=limit["max_ceiling_price"])
    two = _round(client, superuser, worker_db, p)
    preview = client.get(two.url + "/inherit-preview").json()
    assert {x["checkpoint_code"]: x["reason"] for x in preview["ineligible"]} == {
        key: "要点内容变了" for key in SPEC_CHANGES}
    assert [x["checkpoint_code"] for x in preview["eligible"]] == ["default"]
    applied = client.post(two.url + "/inherit").json()
    assert applied["applied_finding_ids"] == [two.findings["default"]]


def test_集成_两步沿用与三轮接续(client, superuser, data, worker_db):
    ids = data["ids"]
    codes = ["changed", "pages", "raised", "override", "failed", "ok", "moved", "withdraw", "handled"]
    p = _setup(client, superuser, ids, codes)
    one = _round(client, superuser, worker_db, p, levels={"raised": "yellow"})
    assert client.get(one.url + "/inherit-preview").json() == dict(
        has_previous_run=False, previous_run_id=None, eligible=[], ineligible=[])
    for code in codes:
        if code in ("override", "moved"):
            _patch(client, one.findings[code], "overruled_false_positive",
                   refs=[_page(one, 2 if code == "override" else 1)])
        else:
            _patch(client, one.findings[code], "human_approved")
    _new_version(superuser, p, ids["ua_biz"])
    two = _round(client, superuser, worker_db, p, changed=True, levels={"failed": "failed"})
    preview = client.get(two.url + "/inherit-preview").json()
    assert preview["previous_run_id"] == one.rid
    assert {x["checkpoint_code"]: x["reason"] for x in preview["ineligible"]} == {
        "changed": "要点内容变了", "pages": "投标文件对应页改过", "raised": "问题级别升高",
        "override": "原判误报依据页已改动", "failed": "系统未完成核查，不能沿用上一轮处理结果",
    }
    assert {x["checkpoint_code"] for x in preview["eligible"]} == {"ok", "moved", "withdraw", "handled"}
    _patch(client, one.findings["withdraw"], "open", version=2)
    _patch(client, two.findings["handled"], "fixed")
    selected = [two.findings[c] for c in ("ok", "moved", "withdraw", "handled")]
    applied = client.post(two.url + "/inherit", json={"finding_ids": selected}).json()
    assert applied["applied_count"] == applied["skipped_count"] == 2
    assert set(applied["applied_finding_ids"]) == set(selected[:2])
    assert client.post(two.url + "/inherit", json={"finding_ids": selected}).json()["skipped_count"] == 4
    three = _round(client, superuser, worker_db, p, changed=True)
    assert client.get(three.url + "/inherit-preview").json()["previous_run_id"] == two.rid
    assert client.post(three.url + "/inherit").json()["applied_count"] == 2
    logs = [a for a in client.get(p.base + "/audit-logs").json() if a["action"] == "inherit"]
    assert len(logs) == 4
    for src, dst in [(one, two), (two, three)]:
        for code in ("ok", "moved"):
            payload = next(a["payload"] for a in logs if a["target_id"] == dst.findings[code])
            assert payload["inherited_from_finding_id"] == src.findings[code]
            assert payload["source_run_id"] == src.rid and payload["before"]["disposition"] == "open"
            assert payload["after"]["version"] == 2
    assert all(f["inherited_from_finding_id"] is None for f in client.get(three.url + "/results").json()["findings"])


def test_集成_成员权限与最后负责人(client, data):
    ids = data["ids"]
    login(client, "a_biz")
    p = _new_project(client)
    path = f"/api/projects/{p['id']}/members"
    new = dict(user_id=ids["ua_tech"], role="tech")
    for key in ("a_tech", "b_admin"):
        login(client, key)
        assert client.get(path).status_code == client.post(path, json=new).status_code == 404
    for key in ("a_biz", "a_tech"):
        login(client, key)
        base = f"/api/projects/{ids['pa1']}"
        assert client.post(base + "/members", json=new).status_code == 403
        assert client.post(base + "/purge", json={"confirm_project_name": "甲项目1"}).status_code == 403
    login(client, "a_biz")
    users = {u["id"] for u in client.get("/api/tenant/users").json()}
    assert ids["ua_tech"] in users and ids["ub_admin"] not in users
    assert client.post(path, json=dict(new, user_id=ids["ub_admin"])).status_code == 404
    admin = path + "/" + ids["ua_biz"]
    assert client.delete(admin).status_code == 409
    assert client.patch(admin, json={"role": "commercial"}).status_code == 409
    assert client.post(path, json=new).status_code == 201
    assert client.post(path, json=new).status_code == 409
    target = path + "/" + new["user_id"]
    assert client.patch(target, json={"role": "commercial"}).status_code == 200
    assert [x["role"] for x in client.get(path).json()] == ["admin", "commercial"]
    assert client.delete(target).status_code == 200
    logs = client.get(f"/api/projects/{p['id']}/audit-logs").json()
    assert len(logs) == 3 and all(a["action"] == "role_change" and a["target_type"] == "project_member"
                                  and a["target_id"] == new["user_id"] for a in logs)


def test_集成_演练不处置不沿用不写审计(client, superuser, data, worker_db):
    ids = data["ids"]
    p = _setup(client, superuser, ids, ["R"], drill=True)
    r = _round(client, superuser, worker_db, p)
    _patch(client, r.findings["R"], "human_approved", status=409)
    assert client.get(r.url + "/inherit-preview").json()["eligible"] == []
    assert client.post(r.url + "/inherit").status_code == 409
    assert client.post(p.base + "/members", json=dict(user_id=ids["ua_tech"], role="tech")).status_code == 201
    assert client.post(p.base + "/purge", json={"confirm_project_name": p.name}).status_code == 200
    assert client.get(p.base + "/audit-logs").json() == []
    assert ReviewWorker(worker_db).run_once()


def test_集成_未完成禁止处置与两类在途任务拦截(client, superuser, data, worker_db):
    p = _setup(client, superuser, data["ids"], ["R"])
    worker, rid = _round(client, superuser, worker_db, p, pause=True)
    url = f"/api/review-runs/{rid}"
    pending = superuser.execute(
        """INSERT INTO app.review_findings(tenant_id,run_id,finding_type,level)
           VALUES (%s,%s,'check_failed','red') RETURNING id""", (p.tenant, rid),
    ).fetchone()["id"]
    _patch(client, pending, "need_human_resolved", status=409)
    assert client.post(url + "/inherit").status_code == 409
    assert not client.get(url + "/inherit-preview").json()["eligible"]
    body = dict(confirm_project_name=p.name)
    assert client.post(p.base + "/purge", json=body).status_code == 409
    _finish_round(worker, superuser, rid)
    assert client.get(url).json()["status"] == "completed"
    change, _ = seal(client, p.base)
    job = client.post(p.base + "/addendum-proposals", json=change)
    assert job.status_code == 201, job.text
    assert client.post(p.base + "/purge", json=body).status_code == 409
    assert client.post("/api/addendum-jobs/" + job.json()["id"] + "/cancel").status_code == 200


@pytest.mark.parametrize("legacy", [False, True])
def test_集成_结标清理与旧引文残留(client, superuser, data, dev_settings, worker_db, legacy):
    p = _setup(client, superuser, data["ids"], ["R"])
    r = _round(client, superuser, worker_db, p, legacy=legacy)
    _patch(client, r.findings["R"], "human_approved")
    storage = client.app.state.storage
    tenant, pid = UUID(p.tenant), UUID(p.pid)
    prefix = f"tenants/{tenant}/projects/{pid}/"

    def keys():
        return storage.client.list_objects_v2(Bucket=storage.bucket, Prefix=prefix).get("Contents", [])

    def retry():
        return purge.purge_project_physical(dev_settings, storage, tenant, pid, worker_db=worker_db)

    with pytest.raises(ValueError):
        retry()
    assert len(keys()) == 2
    assert client.post(p.base + "/purge", json={"confirm_project_name": "不匹配"}).status_code == 422
    batch, _ = seal(client, p.base)
    superuser.execute("UPDATE app.projects SET outline_json='[1]' WHERE id=%s", (pid,))
    superuser.execute(
        """INSERT INTO app.document_chunks
           (tenant_id,project_id,document_id,page_no,chunk_index,chunk_text,tsv,tokenizer_version)
           VALUES (%s,%s,%s,1,0,'敏感',''::tsvector,'v1')""", (tenant, pid, r.doc),
    )
    for status in ("rejected", "pending_confirm"):
        proposal = superuser.execute(
            """INSERT INTO app.addendum_proposals(tenant_id,project_id,base_checkpoint_set_id,addendum_batch_id)
               VALUES (%s,%s,%s,%s) RETURNING id""", (tenant, pid, p.cp, batch["batch_id"]),
        ).fetchone()["id"]
        superuser.execute("UPDATE app.addendum_proposals SET status=%s,diff_items_json='[]' WHERE id=%s",
                          (status, proposal))
    before = client.get(p.base + "/audit-logs").json()
    assert any(a["payload"] for a in before)
    body = {"confirm_project_name": " " + p.name + " "}
    response = client.post(p.base + "/purge", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["purged_at"] and response.json()["purge_status"] == "pending"
    assert response.json()["physical_cleanup_pending"] and len(keys()) == 3
    assert ReviewWorker(worker_db, storage=storage, retry_base_delay=3600, retry_max_delay=3600).run_once()
    detail = client.get(p.base).json()
    assert detail["purge_status"] == ("pending" if legacy else "completed")
    result = detail["purge_receipt"]
    for _ in range(2):
        row = next(r for r in client.get("/api/projects").json() if r["id"] == p.pid)
        assert row["purge_receipt"] == client.get(p.base).json()["purge_receipt"] == result
        assert row["purge_status"] == detail["purge_status"]
    assert result["verified_zero_residuals"] is not legacy
    assert all(result[name]["remaining"] == 0 for name in LAYERS)
    assert result["physical_cleanup_pending"] is legacy
    assert result["legacy_quote_rows"] == int(legacy)
    assert result["storage_deleted_count"] == 3 and not keys()
    assert result["db_cleanup"]["document_pages"] == 2
    assert result["db_cleanup"]["quote_items"] == result["db_cleanup"]["document_chunks"] == 1
    assert superuser.execute("SELECT outline_json FROM app.projects WHERE id=%s", (pid,)).fetchone()["outline_json"] is None
    pages = superuser.execute("SELECT * FROM app.document_pages WHERE document_id=%s", (r.doc,)).fetchall()
    assert len(pages) == 2 and all(x["extracted_text"] is x["bbox_index_json"] is None for x in pages)
    for table in ("document_chunks", "audit_log_payloads"):
        assert not superuser.execute(f"SELECT 1 FROM app.{table} WHERE project_id=%s", (pid,)).fetchone()
    assert not superuser.execute("SELECT 1 FROM app.quote_items WHERE run_id=%s", (r.rid,)).fetchone()
    row = superuser.execute("SELECT * FROM app.review_findings WHERE run_id=%s", (r.rid,)).fetchone()
    assert row["checkpoint_snapshot_text"] is row["diff_reason"] is None
    assert ("quote" in row["evidence_refs_json"][0]) is legacy
    proposals = superuser.execute("SELECT * FROM app.addendum_proposals WHERE project_id=%s", (pid,)).fetchall()
    assert len(proposals) == 2 and all(x["status"] == "rejected" and x["diff_items_json"] is None for x in proposals)
    assert sum(x["confirmed_by"] is not None for x in proposals) == 1
    after = client.get(p.base + "/audit-logs").json()
    assert len(after) == len(before) + 1 and sum(a["action"] == "data_purge" for a in after) == 1
    assert {(a["id"], a["payload_sha256"]) for a in before} < {(a["id"], a["payload_sha256"]) for a in after}
    public = client.get(r.url + "/results").json()
    f, = public["findings"]
    assert public["quote_items"] == [] and f["checkpoint_snapshot_text"] is f["diff_reason"] is None
    assert set(f["evidence_refs_json"][0]) == set(rf.LOCATION_FIELDS) and f["disposition"] == "human_approved"
    _patch(client, f["id"], "open", version=2, status=409)
    assert client.post(r.url + "/inherit").status_code == 409
    assert client.post(p.base + "/members", json=dict(role="tech", user_id=data["ids"]["ua_tech"])).status_code == 409
    assert client.post(p.base + "/purge", json=body).status_code == 409
    again = retry()
    assert again["physical_cleanup_pending"] is legacy and not any(again["db_cleanup"].values())


def test_集成_物理清理失败仍立即遮蔽(client, superuser, data, worker_db, monkeypatch, caplog):
    p = _setup(client, superuser, data["ids"], ["R"])
    r = _round(client, superuser, worker_db, p, legacy=True)

    def unavailable(*args, **kwargs):
        raise RuntimeError("secret-12345")
    result = client.post(p.base + "/purge", json={"confirm_project_name": p.name}).json()
    assert result["physical_cleanup_pending"] and result["purged_at"]
    with monkeypatch.context() as m:
        m.setattr(purge, "purge_project_physical", unavailable)
        assert ReviewWorker(worker_db, retry_base_delay=3600, retry_max_delay=3600).run_once()
    job = superuser.execute("SELECT *,available_at>heartbeat_at AS delayed FROM app.purge_jobs WHERE project_id=%s",
                            (p.pid,)).fetchone()
    assert job["delayed"] and job["status"] == "pending" and job["attempt_count"] == 1
    assert "RuntimeError" in caplog.text and "secret-12345" not in caplog.text + str(job)
    assert superuser.execute("SELECT 1 FROM app.quote_items WHERE run_id=%s", (r.rid,)).fetchone()
    response = client.get(r.url + "/results")
    assert response.json()["quote_items"] == []
    assert not any(word in response.text for word in ["判定理由", "要求R", "历史引文", "历史残留"])
    assert purge.purge_project_physical(client.app.state.settings, client.app.state.storage,
                                        UUID(p.tenant), UUID(p.pid), worker_db=worker_db)["legacy_quote_rows"] == 1


def test_离线沿用只写处置字段与逐条来源(monkeypatch):
    user = Identity(uuid4(), uuid4(), "甲", "乙")
    run = dict(id=uuid4(), submitted_at="now", project_id=uuid4(), bid_batch_id=uuid4())
    prev, target, other = uuid4(), uuid4(), uuid4()
    source = dict(OLD, id=uuid4(), run_id=prev, checkpoint_lineage_id=uuid4(), code="R",
                  checkpoint_snapshot_text="快照", version=2)
    current = dict(source, id=target, run_id=run["id"], disposition="open",
                   disposition_reason=None, override_evidence_refs_json=None, version=1)
    conn = MagicMock()
    previous, old, new, pages, updated = [MagicMock() for _ in range(5)]
    previous.fetchone.return_value = {"id": prev}
    old.fetchall.return_value = [source]
    new.fetchall.return_value = [current]
    pages.__iter__.return_value = [dict(page_content_sha256=x) for x in ("甲", "乙")]
    updated.fetchone.return_value = {k: source[k] for k in rf.STATE_FIELDS}
    conn.execute.side_effect = [previous, old, new, pages, updated]
    write = MagicMock()
    monkeypatch.setattr(rf.audit, "write", write)
    result = rf._inherit(conn, user, run, apply=True, selected={target, other})
    assert result == dict(applied_count=1, skipped_count=1, applied_finding_ids=[target])
    sql = [call.args[0] for call in conn.execute.call_args_list]
    assert "FOR SHARE OF f" in sql[1] and "FOR UPDATE OF f" in sql[2]
    assert "inherited_from_finding_id" not in sql[-1]
    write.assert_called_once_with(conn, user, run["project_id"], "review_finding", target, "inherit",
                                  reason=source["disposition_reason"], payload=dict(
                                      inherited_from_finding_id=str(source["id"]), source_run_id=str(prev),
                                      before={k: current[k] for k in rf.STATE_FIELDS},
                                      after=updated.fetchone.return_value))


def test_对象部分失败保留已提交统计():
    tenant, project = uuid4(), uuid4()
    storage, db = MagicMock(), MagicMock()
    conn = db.tenant_tx.return_value.__enter__.return_value
    conn.execute.return_value.fetchone.side_effect = [True, {"n": 1}, dict.fromkeys(LAYERS, 0)]
    conn.execute.return_value.rowcount = 1
    prefix = f"tenants/{tenant}/projects/{project}/"
    storage.client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": prefix + x} for x in ("1", "2")]}]
    storage.delete.side_effect = [None, RuntimeError("失败")]
    with pytest.raises(purge.StorageCleanupError) as error:
        purge.purge_project_physical(None, storage, tenant, project, worker_db=db)
    stats = error.value.stats
    assert stats["storage_deleted_count"] == 1 and stats["physical_cleanup_pending"]
    assert stats["legacy_quote_rows"] == 1 and stats["db_cleanup"]["review_findings"] == 1


def test_命令全量逐企业扫描且单项目失败继续(monkeypatch, offline):
    tenant1, tenant2, p1, p2 = (uuid4() for _ in range(4))
    monkeypatch.setattr(sys, "argv", ["purge", "--all-purged"])
    monkeypatch.setenv("PURGE_CATALOG_DSN", "test")
    db, catalog, connect = MagicMock(), MagicMock(), MagicMock()
    connect.return_value.__enter__.return_value = catalog
    catalog.execute.return_value.fetchone.return_value = (False,)
    catalog.execute.return_value.__iter__.return_value = [(tenant1,), (tenant2,)]
    monkeypatch.setattr(purge.psycopg, "connect", connect)
    monkeypatch.setattr(purge, "_short_pool", lambda _: nullcontext(db))
    settings = offline.app.state.settings.model_copy(update={"app_worker_password": "test"})
    monkeypatch.setattr(purge, "Settings", lambda: settings)
    monkeypatch.setattr(purge, "ObjectStorage", lambda _: MagicMock())
    conn = db.tenant_tx.return_value.__enter__.return_value
    conn.execute.return_value.fetchall.side_effect = [[dict(id=p1)], [dict(id=p2)]]
    clean = MagicMock(side_effect=[RuntimeError(), dict(physical_cleanup_pending=False)])
    monkeypatch.setattr(purge, "purge_project_physical", clean)
    assert purge.main() == 1
    assert [call.args[2:] for call in clean.call_args_list] == [(tenant1, p1), (tenant2, p2)]
    assert all("purged_at IS NOT NULL" in call.args[0] for call in conn.execute.call_args_list)


def test_集成_开关变化阻止沿用(client, data, superuser, worker_db):
    p = _setup(client, superuser, data["ids"], ["R"])
    first = _round(client, superuser, worker_db, p)
    _patch(client, first.findings["R"], "human_approved")
    _new_version(superuser, p, data["ids"]["ua_biz"], switches={"allow_import": "yes"})
    second = _round(client, superuser, worker_db, p)
    preview = client.get(second.url + "/inherit-preview").json()
    assert not preview["eligible"] and "项目约定变了" in preview["ineligible"][0]["reason"]
    assert client.post(second.url + "/inherit").json()["applied_count"] == 0


def test_集成_清理掉线后重启回收与重复刷新(client, data, superuser, worker_db, monkeypatch):
    import time
    p = _setup(client, superuser, data["ids"], ["R"])
    r = _round(client, superuser, worker_db, p)
    storage = client.app.state.storage
    response = client.post(p.base + "/purge", json={"confirm_project_name": p.name})
    assert response.json()["purge_status"] == "pending"
    with worker_db.pool.connection() as conn:
        claimed = conn.execute("SELECT * FROM app.dequeue_purge_job('crashed')").fetchone()
    assert client.get(p.base).json()["purge_status"] == "running"
    superuser.execute("UPDATE app.purge_jobs SET lease_expires_at=now()-interval '1 minute' WHERE id=%s",
                      (claimed["job_id"],))
    with monkeypatch.context() as patch:
        patch.setattr(storage, "delete", MagicMock(side_effect=ConnectionError("断网")))
        assert ReviewWorker(worker_db, storage=storage, retry_max_delay=0.05).run_once()
    pending = client.get(p.base).json()
    assert pending["purge_status"] == "pending"
    assert pending["purge_receipt"]["quote_items"]["deleted"] == 1
    assert pending["purge_receipt"]["storage"]["remaining"] is None
    assert not pending["purge_receipt"]["verified_zero_residuals"]
    deadline = time.monotonic() + 5
    while not superuser.execute(
        "SELECT available_at <= now() AS due FROM app.purge_jobs WHERE id=%s", (claimed["job_id"],),
    ).fetchone()["due"]:
        assert time.monotonic() < deadline
        time.sleep(.01)
    assert ReviewWorker(worker_db, storage=storage, worker_id="restart").run_once()
    for _ in range(2):
        detail = client.get(p.base).json()
        result = client.get(r.url + "/results").json()["project"]
        assert detail["purge_status"] == result["purge_status"] == "completed"
        assert client.get(r.url).json()["execution_receipt"]["quotes_status"] == "succeeded"
        assert detail["purge_receipt"] == result["purge_receipt"]
        assert detail["purge_receipt"]["quote_items"]["deleted"] == 1
        assert detail["purge_receipt"]["storage"] == {"deleted": 2, "remaining": 0}
    row = superuser.execute("SELECT attempt_count,last_error FROM app.purge_jobs WHERE id=%s",
                            (claimed["job_id"],)).fetchone()
    assert row == {"attempt_count": 3, "last_error": None}


def test_集成_旧库仅标记无任务永不误报完成(client, data, superuser):
    p = _setup(client, superuser, data["ids"], ["R"])
    superuser.execute("UPDATE app.projects SET purged_at=now() WHERE id=%s", (p.pid,))
    for _ in range(2):
        row = next(r for r in client.get("/api/projects").json() if r["id"] == p.pid)
        assert row["purge_status"] == client.get(p.base).json()["purge_status"] == "pending"
        assert row["purge_receipt"] == {}


def _issue(key, text, reason="未提供", *, level="red", pages=(), **changes):
    row = dict(id=key, code=key, checkpoint_id=key, finding_type="compliance_gap", level=level,
               category="资格与符合性", checkpoint_snapshot_text=text, diff_reason=reason,
               disposition="open", version=1, evidence_refs_json=[dict(bid_doc_id="doc", bid_page=p) for p in pages])
    return row | changes


def test_同一证照跨章合并且保留全部出处与版本():
    rows = [_issue("B", "应提交营业执照扫描件", pages=[4, 2], level="yellow", disposition="fixed", version=3),
            _issue("A", "营业执照", "缺少扫描件", pages=[4]),
            _issue("C", "ＩＳＯ / IEC 27001", "过期"), _issue("D", "信息安全管理体系认证", "证书已失效")]
    rows[0]["evidence_refs_json"][0]["bbox_json"] = [[1, 2, 3, 4], [5, 6, 7, 8]]
    rows[1]["evidence_refs_json"][0]["bbox_json"] = [1, 2, 3, 4]
    before = deepcopy(rows)
    result = aggregate_findings(rows)
    assert rows == before
    assert result["grouping_summary"] == dict(
        raw_finding_count=4, effective_issue_count=2, group_count=2, merged_group_count=2,
        merged_raw_count=4, rollup_group_count=0, rollup_raw_count=0, single_count=0,
        by_level_effective=dict(red=2, yellow=0, need_human=0, check_failed=0))
    group, iso = result["finding_groups"]
    assert group["group_id"].startswith("mg-") and group["primary_level"] == "red"
    assert "营业执照" in group["title"] and "缺少扫描件" in group["summary_reason"]
    assert "ISO 27001" in iso["title"] and "过期" in iso["title"]
    assert group["member_finding_ids"] == ["A", "B"] and group["member_versions"] == {"A": 1, "B": 3}
    assert [s["code"] for s in group["source_checkpoints"]] == ["A", "B"]
    assert group["open_count"] == 1 and group["combined_disposition"] == "mixed"
    assert [r["bid_page"] for r in group["merged_evidence_refs"]] == [2, 4]
    assert group["merged_evidence_refs"][1]["bbox_json"] == [[1, 2, 3, 4], [5, 6, 7, 8]]
    assert aggregate_findings(rows[1::-1])["finding_groups"] == [group]


@pytest.mark.parametrize("first,second,reason", [
    ("营业执照", "社保证明", "未附"), ("营业执照", "营业执照", "已过期"),
    ("营业执照", "营业执照及纳税证明", "缺失"), ("ISO9001 和 ISO27001", "ISO9001 和 ISO27001", "缺少"),
    ("增值电信业务经营许可证", "基础电信业务经营许可证", "未附"),
    ("营业执照", "营业执照", "未见材料，可能已过期"),
    ("工作站1配置清单", "工作站2配置清单", "未提供"),
])
def test_同页高相似也不得误合并(first, second, reason):
    prefix = "投标人必须按本章附件要求提供相应的证明材料并加盖公章"
    result = aggregate_findings([_issue("a", prefix + first, pages=[1]), _issue("b", prefix + second, reason, pages=[1])])
    assert result["grouping_summary"]["merged_group_count"] == 0
    assert result["grouping_summary"]["effective_issue_count"] == 2


@pytest.mark.parametrize("summaries,reason", [
    (["防火墙硬件要求", "数据库审计系统硬件配置要求", "序号2设备：敏感数据保护"], "未提供安全可靠测评"),
    (["不少于10人项目团队及项目经理", "团队人员资质及社保证明"], "未提供社保证明"),
    (["工作站1安可测评", "工作站2安可测评"], "未提供"),
    (["序号 2 设备安可测评", "安可测评"], "未提供"),
    (["第一包营业执照", "第二包营业执照"], "未提供"),
    (["投标有效期不足时的要求", "投标有效期冲突处理"], "请核对"),
    (["第一包交货期", "第二包交货期"], "不足"),
])
def test_实体动作不匹配或槽位不同不合并(summaries, reason):
    rows = [_issue(str(i), text, reason) for i, text in enumerate(summaries)]
    counts = aggregate_findings(rows)["grouping_summary"]
    assert counts["merged_group_count"] == 0
    assert counts["effective_issue_count"] == len(rows)


@pytest.mark.parametrize("first,second,reason,title", [
    ("营业执照不得过期", "营业执照", "未提供营业执照", "缺少营业执照"),
    ("节能环保认证证书", "节能产品认证证书", "未提供", "缺少节能产品认证证书"),
    ("网络安全专用产品", "安全销售许可", "未提供", "缺少网络安全专用产品证明"),
    ("工作站 １、服务器安可测评", "服务器、工作站1、服务器安全可靠测评", "未提供", "缺少安全可靠测评"),
])
def test_同槽位证照按摘要识别实体按理由识别动作(first, second, reason, title):
    group, = aggregate_findings([_issue("a", first, reason), _issue("b", second, reason)])["finding_groups"]
    assert group["group_kind"] == "merged_issue"
    assert group["title"] == title


def test_期限须有共同依据或全部无依据且相似摘要要求页集合相同():
    rows = [_issue(str(i), "投标有效期", "不足", pages=pages)
            for i, pages in enumerate(([1], [1, 2], [2], (), ()))]
    rows += [_issue("x", "免费质保期", "冲突", pages=[1]),
             _issue("y", "质保期", "不足", evidence_refs_json=[dict(bid_doc_id="other", bid_page=1)]),
             _issue("k", "提供驻场人员的简历清单", pages=[2, 3]),
             _issue("l", "提供驻场人员简历清单。", pages=[3, 2]),
             _issue("m", "提供驻场人员简历清单", pages=[3])]
    merged = [g["member_finding_ids"] for g in aggregate_findings(rows)["finding_groups"]
              if g["group_kind"] == "merged_issue"]
    assert merged == [["0", "1"], ["3", "4"], ["k", "l"]]


def test_强制独立和折叠阈值分色分模块逐条计数():
    rows = [_issue(str(i), text, level=level, category="技术要求")
            for i, (text, level) in enumerate([
                ("防火墙吞吐量", "red"), ("防火墙并发数", "red"), ("防火墙接口", "yellow"),
                ("服务器容量", "red"), ("服务器硬盘", "need_human"), ("服务器内存", "need_human")])]
    rows += [_issue(kind, "营业执照", finding_type=kind)
             for kind in ("scan_unreadable", "check_failed", "ceiling_exceed", "quote_math")]
    rows += [_issue(name, name, checkpoint_id=None) for name in ("签字盖章自检清单", "平台另交自检清单")]
    rows += [_issue(key, "核对期限", level="need_human") for key in ("a", "b", "c")]
    result = aggregate_findings(rows)
    groups, counts = result["finding_groups"], result["grouping_summary"]
    assert counts["effective_issue_count"] == len(rows) == sum(counts["by_level_effective"].values())
    assert counts["by_level_effective"] == dict(red=8, yellow=1, need_human=5, check_failed=1)
    assert counts["single_count"] == 10 and counts["rollup_raw_count"] == 5
    assert all(g["group_kind"] == "single" for g in groups[:-2])
    assert groups[0]["primary_level"] == "check_failed"
    assert [g["member_finding_ids"] for g in groups[1:3]] == [["ceiling_exceed"], ["quote_math"]]
    assert groups[-2]["member_finding_ids"] == ["0", "1"] and "防火墙" in groups[-2]["title"]
    assert groups[-1]["member_finding_ids"] == ["a", "b", "c"]


def test_汇总清理所有类型仅保留定位字段():
    rows = [_issue(key, "敏感营业执照", "未提供敏感信息", pages=[1]) for key in ("a", "b")]
    rows += [_issue(key, "敏感摘要") for key in ("c", "d")] + [_issue("e", "敏感清单", checkpoint_id=None)]
    rows[0]["evidence_refs_json"][0].update(quote="敏感原文", raw_text="敏感", page_content_sha256="h",
                                              bbox_json=[[1, 2, 3, 4]])
    groups = aggregate_findings(rows, purged=True)["finding_groups"]
    assert len(groups) == 3 and "敏感" not in str(groups) and "营业执照" not in str(groups)
    for g in groups:
        assert g["title"].startswith("已清理") and g["summary_reason"] is None
        assert all(c["checkpoint_snapshot_text"] is None for c in g["source_checkpoints"])
        for ref in g["merged_evidence_refs"]:
            assert set(ref) == set(rf.LOCATION_FIELDS)


def test_集成_整组处理校验版本归属及逐条审计(client, superuser, data, worker_db, monkeypatch):
    p = _setup(client, superuser, data["ids"], ["R", "Y", "M"],
               summaries={"R": "营业执照", "Y": "营业执照扫描件"})
    run = _round(client, superuser, worker_db, p, levels={"M": "need_human", "Y": "yellow"},
                 reasons={"R": "未附营业执照", "Y": "缺少营业执照扫描件"})
    other = _round(client, superuser, worker_db, p)
    url = run.url + "/findings/batch-disposition"
    assert run.result["grouping_summary"]["raw_finding_count"] == len(run.result["findings"]) == 3
    assert {i for g in run.result["finding_groups"] for i in g["member_finding_ids"]} == set(run.findings.values())
    assert run.result["run"]["findings_summary"] == dict(red=1, yellow=1, need_human=1, check_failed=0)
    assert run.result["grouping_summary"]["effective_issue_count"] == 2
    group = next(g for g in run.result["finding_groups"] if g["group_kind"] == "merged_issue")
    assert group["primary_level"] == "red" and group["open_count"] == 2
    items = [dict(finding_id=i, expected_version=group["member_versions"][i])
             for i in reversed(group["member_finding_ids"])]
    body = dict(items=items, disposition="human_approved", disposition_reason=" 核对无误 ")

    def check(status, **changes):
        response = client.post(url, json=body | changes)
        assert response.status_code == status, response.text
        return response.json()

    def changes():
        return [a for a in client.get(p.base + "/audit-logs").json() if a["target_id"] in run.findings.values()]

    login(client, "b_admin")
    check(404)
    login(client, "a_biz")
    check(422, items=[])
    check(422, items=[dict(finding_id=str(uuid4()), expected_version=1) for _ in range(101)])
    check(422, items=items + items[:1])
    check(422, extra=True)
    check(422, items=[dict(items[0], expected_version=True)])
    check(422, disposition_reason=" ")
    check(422, items=items + [dict(finding_id=run.findings["M"], expected_version=1)])
    for fid in (str(uuid4()), other.findings["R"]):
        check(404, items=items + [dict(finding_id=fid, expected_version=1)])
    for refs in (None, [_page(other)], [_page(run, 3)]):
        check(422, disposition="overruled_false_positive", override_evidence_refs=refs)
    check(409, items=[items[0], dict(items[1], expected_version=2)])
    # 第二条写审计时故障，第一条数据和日志也须一起回滚。
    with monkeypatch.context() as patch:
        write = rf.audit.write

        def fail_second(*args, **kwargs):
            if args[4] == max(UUID(i["finding_id"]) for i in items):
                raise rf.HTTPException(503, "写入中断")
            write(*args, **kwargs)

        patch.setattr(rf.audit, "write", fail_second)
        check(503)
    assert not changes()
    assert all(f["version"] == 1 and f["disposition"] == "open" for f in client.get(run.url + "/results").json()["findings"])
    saved = check(200, disposition="overruled_false_positive", override_evidence_refs=[_page(run)] * 2)
    assert saved["updated_count"] == len(saved["updated"]) == 2
    assert {f["id"] for f in saved["updated"]} == {item["finding_id"] for item in items}
    logs = changes()
    assert len(logs) == 2 and {a["target_id"] for a in logs} == {item["finding_id"] for item in items}
    for log in logs:
        before, after = log["payload"]["before"], log["payload"]["after"]
        assert log["action"] == "override" and before["version"] == 1 and after["version"] == 2
        assert after["disposition_reason"] == "核对无误"
        assert after["override_evidence_refs_json"] == [dict(bid_doc_id=run.doc, bid_page=1, page_content_sha256="a"*64)]
    check(409, items=[dict(items[0], expected_version=2), items[1]])
    assert len(changes()) == 2
    refreshed = client.get(run.url + "/results").json()
    saved_group = next(g for g in refreshed["finding_groups"] if g["group_id"] == group["group_id"])
    assert saved_group["open_count"] == 0 and saved_group["combined_disposition"] == "overruled_false_positive"
    assert saved_group["member_versions"] == {item["finding_id"]: 2 for item in items}
    assert client.post(p.base + "/purge", json={"confirm_project_name": p.name}).status_code == 200
    check(409, items=[dict(i, expected_version=2) for i in items])
    purged = client.get(run.url + "/results").json()
    assert purged["grouping_summary"]["merged_group_count"] == 0
    assert "营业执照" not in str(purged["finding_groups"]) and "判定理由" not in str(purged["finding_groups"])
    assert ReviewWorker(
        worker_db, storage=client.app.state.storage, retry_base_delay=3600, retry_max_delay=3600
    ).run_once()
    assert client.get(p.base).json()["purge_status"] == "completed"
