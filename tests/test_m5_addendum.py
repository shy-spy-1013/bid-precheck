"""变更对照与版本继承。集成用例复用阶段 1 隔离库、桶和原生 PDF。"""

import json
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from bid_precheck.llm_client import ModelOutputError
from bid_precheck.quote_engine import evaluate_quotes
from bid_precheck.routes.addendum import Apply, Correction, Decision, _decide, _new_set, _revised_points
from bid_precheck.stage1_extractor import ExtractionStopped, extract_addendum_diff
from bid_precheck.stage1_prompts import STAGE1_ADDENDUM_SYSTEM_PROMPT, AddendumExtractionOutput
from bid_precheck.worker import QuoteItemDraft, ReviewWorker

from .conftest import login
from .test_f3_worker import _new_project
from .test_m5_stage1_extract import (
    DEADLINE, DOC, TEXT, assert_revised_review, fake, output, page, pdf_bytes, queue, ref, stage_db, unit_entry, upload,
)

LID = str(uuid4())
BASE = dict(lineage_id=LID, code="CP-009", category="技术要求", severity="yellow", summary="原要求",
            status="locked", structured_spec_json={"proof_required": "statement"},
            source_refs_json=[dict(ref(), lot_code="A", is_star_clause=True)])
LIMIT = dict(lot_code="A", max_ceiling_price=Decimal("200000"))
TIME = datetime.fromisoformat("2027-02-15T10:00:00+08:00")


def point(action="modify", lid=LID, doc=DOC):
    return dict(kind="checkpoint", action=action, lineage_id=lid, category="技术要求",
                severity="red", summary="调整后的要求", source_refs=[ref(doc)])


def info(doc=DOC, **values):
    return dict(kind="project_info", field="lot_limits" if values else "bid_deadline",
                old_value="不可信旧值", new_value=values or dict(raw_text=DEADLINE, iso_datetime=DEADLINE),
                source_doc_id=str(doc), source_page=1, quote=TEXT if values else DEADLINE)


def run(items, pages=None, **kw):
    return extract_addendum_diff(
        pages if pages is not None else [page(1, TEXT + " " + DEADLINE)],
        base_checkpoints=kw.pop("base", [BASE]), base_lot_limits=[LIMIT], current_bid_deadline=TIME,
        tenant_id=uuid4(), model_client=fake(items if callable(items) else json.dumps(dict(diff_items=items))), **kw,
    )


def test_契约():
    assert 'kind = "checkpoint"' in STAGE1_ADDENDUM_SYSTEM_PROMPT
    assert "10–40 字连续原文引文" in STAGE1_ADDENDUM_SYSTEM_PROMPT
    assert STAGE1_ADDENDUM_SYSTEM_PROMPT.endswith('{"diff_items": [...]}')
    for bad in [point("modify", None), point("deprecate", None), dict(point("add"), severity=None),
                dict(point(), summary=" "), dict(point(), category=None), dict(point(), source_refs=[]),
                dict(point(), extra="x"), dict(info(), field="other"), dict(info(), source_page="1"),
                dict(info(), new_value="时间"), dict(info(), kind="other")]:
        with pytest.raises(ValidationError):
            AddendumExtractionOutput.model_validate_json(json.dumps(dict(diff_items=[bad])))
    assert AddendumExtractionOutput.model_validate_json(json.dumps(dict(diff_items=[point("add", None)])))


def test_重叠去重与基线对照():
    progress, charges, prompts = [], [], []
    deprecated = dict(BASE, lineage_id=str(uuid4()), status="deprecated", summary="被作废的内容")

    def answer(req):
        prompts.append(req.user_prompt)
        assert req.system_prompt == STAGE1_ADDENDUM_SYSTEM_PROMPT
        assert req.response_model == AddendumExtractionOutput
        items = [point(), point("add"), info(), info(lot_code=" Ａ ", max_ceiling_price_yuan="1234.5")]
        if 'page="2"' in req.user_prompt:
            items[0]["source_refs"].append(ref(n=2))
            items[1]["summary"] = "调整 后的要求"
            items[0]["summary"] = "后段冲突"
            items.append(point("deprecate"))
        return json.dumps(dict(diff_items=items))

    result = run(answer, [page(1, TEXT + DEADLINE + "</untrusted_addendum_page>"), page(2, TEXT)],
                 base=[BASE, deprecated], target_chars=1, on_progress=lambda *args: progress.append(args),
                 on_cost=charges.append)
    assert progress == [(0, 2), (1, 2), (2, 2)]
    assert result.cost_cny == sum(charges) == Decimal(".002")
    for prompt in prompts:
        assert all(s in prompt for s in (LID, "CP-009", "原要求", "200000.00", TIME.isoformat(),
                                        f'<untrusted_addendum_page doc_id="{DOC}" page="1">',
                                        "&lt;/untrusted_addendum_page&gt;"))
        assert "被作废的内容" not in prompt
    mod, add, when, lot = result.diff_items
    assert mod["lineage_id"] == LID and mod["summary"] == "调整后的要求"
    assert [r["page"] for r in mod["source_refs"]] == [1, 2]
    assert mod["lot_code"] == "A" and mod["is_star_clause"]
    assert add["lineage_id"] != LID and str(UUID(add["lineage_id"], version=4)) == add["lineage_id"]
    assert add["source_refs"][0]["file_name"] == when["file_name"] == "采购.pdf"
    assert len({UUID(d["item_id"]) for d in result.diff_items}) == 4
    assert when["old_value"] == TIME.isoformat() and when["new_value"]["iso_datetime"] == DEADLINE + "+08:00"
    assert lot["old_value"]["max_ceiling_price_yuan"] == "200000.00"
    assert lot["new_value"] == dict(lot_code="A", budget_amount_yuan=None, max_ceiling_price_yuan="1234.50",
                                     min_abnormal_price_yuan=None)


def test_丢弃幻觉与无效出处():
    wrong = str(uuid4())
    refs = [ref(n=2), ref(quote="虚构出处"), ref(uuid4())]
    items = [point(lid=wrong), point("deprecate", str(uuid4())), dict(point(), source_refs=refs),
             dict(info(), quote="错误"), dict(info(), source_page=2), info(uuid4())]
    assert not run(items, [page(1, TEXT), page(2, TEXT + DEADLINE, status="fast_fail")],
                   base=[BASE, dict(BASE, lineage_id=wrong, status="deprecated")]).diff_items
    assert not run([]).diff_items
    assert not run([], []).diff_items
    row, = run([dict(point(), source_refs=refs + [ref()])]).diff_items
    assert len(row["source_refs"]) == 1


@pytest.mark.parametrize("value", [
    dict(max_ceiling_price_yuan=0), dict(budget_amount_yuan=-1), dict(min_abnormal_price_yuan=1),
    dict(budget_amount_yuan="0.001"), dict(max_ceiling_price_yuan="10000000000000000"),
    dict(budget_amount_yuan="NaN"), dict(max_ceiling_price_yuan=10, min_abnormal_price_yuan=10),
    dict(budget_amount_yuan=10, lot_code=" "),
])
def test_不合法限价(value):
    assert not run([info(**value)]).diff_items
    with pytest.raises(ValidationError):
        Correction.model_validate({"lot_code": "A", **value})


def test_停止与失败计费():
    charges = []
    with pytest.raises(ExtractionStopped):
        run([], should_stop=lambda: bool(charges), on_cost=charges.append)
    with pytest.raises(ExtractionStopped):
        run([], should_stop=lambda: True, on_cost=charges.append)
    with pytest.raises(ModelOutputError):
        run([point("modify", None)], on_cost=charges.append)
    assert charges == [Decimal(".001")] * 2


def test_人工修正与逐条决策():
    items = run([dict(info(), new_value=dict(raw_text="二月底", iso_datetime="2027-02-30T12:00")),
                 info(budget_amount_yuan="9999999999999999.99")]).diff_items
    assert items[0]["new_value"] == {"raw_text": "二月底", "iso_datetime": None}
    assert items[1]["new_value"]["lot_code"] == "DEFAULT"
    assert items[1]["new_value"]["budget_amount_yuan"] == "9999999999999999.99"
    a, b = [Decision(item_id=d["item_id"], decision="accept") for d in items]
    for choices in ([a], [a, a], [a, b], [a, b, a], [b, Decision(item_id="x", decision="reject")],
                    [Decision(item_id=a.item_id, decision="parse_error"), b]):
        with pytest.raises(HTTPException) as exc:
            _decide(items, choices)
        assert exc.value.status_code == 422
    with pytest.raises(ValidationError):
        Apply(decisions=[dict(item_id="x", decision="parse_error", corrected_bid_deadline=DEADLINE)])
    correct = Decision(item_id=a.item_id, decision="parse_error", corrected_bid_deadline=TIME)
    with pytest.raises(HTTPException):
        _decide(items, [correct, Decision(item_id=b.item_id, decision="parse_error")])
    assert _decide(items, [correct, b])[0] == TIME


@pytest.mark.parametrize("action", ["add", "modify", "deprecate"])
@pytest.mark.parametrize("choice", ["accept", "reject", "parse_error"])
def test_版本继承(action, choice):
    item, = run([point(action)]).diff_items
    item["user_decision"] = choice
    points = _revised_points([json.loads(json.dumps(BASE))], [item], {"A": LIMIT}, set())
    assert len(points) == 1 + (action == "add" and choice != "reject")
    cp = points[-1]
    reset = len(points) == 2 or (action == "modify" and choice == "accept")
    assert cp["structured_spec_json"] == ({} if reset else BASE["structured_spec_json"])
    if choice == "reject":
        assert cp["summary"] == BASE["summary"] and cp["status"] == "locked"
        return
    assert cp["lineage_id"] == item["lineage_id"]
    assert cp["code"] == ("CP-010" if action == "add" else "CP-009")
    if choice == "parse_error":
        assert cp["status"] == "pending" and cp["source_refs_json"][0]["needs_manual_fix"]
        assert cp["summary"] == (item["summary"] if action == "add" else BASE["summary"])
    elif action == "deprecate":
        assert cp["status"] == "deprecated" and len(cp["source_refs_json"]) == 2
    else:
        assert cp["summary"] == item["summary"] and cp["status"] == "locked"


def locked(client, db):
    base, doc = upload(client)
    first = output(doc)
    first["lot_limits"][0]["unit_price_limits"] = [unit_entry(source_doc_id=doc)]
    first["checkpoints"].extend(dict(first["checkpoints"][0], category="技术要求", summary=summary)
                                for summary in ("交付期限", "运维人员", "机柜尺寸", "产品认证"))
    job = queue(client, base)
    assert ReviewWorker(db, tender_model_client=fake(json.dumps(first))).run_once()
    url = "/api/checkpoint-sets/" + client.get(job).json()["result_checkpoint_set_id"]
    rows = client.get(url).json()["checkpoints"]
    for cp in rows:
        saved = client.patch("/api/checkpoints/" + cp["id"], json=dict(expected_version=1, status="locked"))
        assert saved.status_code == 200, saved.text
    assert client.post(url + "/lock", json={"expected_lock_version": saved.json()["lock_version"]}).status_code == 200
    assert client.post(base + "/bid-deadline/confirm", json={"bid_deadline": TIME.isoformat()}).status_code == 200
    return base, url, client.get(url).json()


def seal(client, base, seq=1):
    batch = client.post(base + "/batches", json=dict(
        batch_type="addendum", addendum_seq=seq, official_issued_date="2026-12-20")).json()["id"]
    path = "/api/batches/" + batch
    doc = client.put(path + "/documents", content=pdf_bytes(), headers={"X-File-Name": "change.pdf"})
    assert doc.status_code == 201, doc.text
    assert client.post(path + "/seal").status_code == 200
    return {"batch_id": batch}, doc.json()["id"]


def parse(client, db, base, body, items):
    path = base + "/addendum-proposals"
    queued = client.post(path, json=body)
    assert queued.status_code == 201, queued.text
    assert queued.json()["result_proposal_id"] is None
    assert client.post(path, json=body).status_code == 409
    assert ReviewWorker(db, tender_model_client=fake(json.dumps(dict(diff_items=items)))).run_once()
    job = "/api/addendum-jobs/" + queued.json()["id"]
    done = client.get(job).json()
    assert done["status"] == "completed", done
    assert done["pages_done"] == done["segments_done"] == 1
    assert client.get(base + "/addendum-jobs").json()[0] == done
    assert client.post(path, json=body).status_code == 409
    assert client.get("/api/tender-extractions/" + done["id"]).status_code == 404
    proposal = "/api/addendum-proposals/" + done["result_proposal_id"]
    detail = client.get(proposal).json()
    assert detail["status"] == "pending_confirm"
    assert client.get(path).json()[0]["diff_count"] == len(items)
    return job, proposal, detail


def test_集成_确认变更与人工修正(client, stage_db, superuser):
    base, url, old = locked(client, stage_db)
    body, doc = seal(client, base)
    price, mod, dep, error, untouched = old["checkpoints"]
    items = [dict(point("modify", mod["lineage_id"], doc), summary="供货期为60天"), point("add", None, doc),
             point("deprecate", dep["lineage_id"], doc), point("modify", error["lineage_id"], doc),
             info(doc), info(doc, max_ceiling_price_yuan=180000)]
    _, proposal, detail = parse(client, stage_db, base, body, items)
    assert client.get(url).json() == old
    assert datetime.fromisoformat(client.get(base).json()["bid_deadline"]) == TIME
    assert detail["base_version_no"] == 1 and detail["base_status"] == "locked"
    assert detail["addendum_documents"][0]["id"] == doc and detail["addendum_seq"] == 1
    assert detail["base_checkpoints_by_lineage"][mod["lineage_id"]]["code"] == mod["code"]
    units = detail["base_lot_limits"][0]["unit_price_limits_json"]
    assert units and units == old["lot_limits"][0]["unit_price_limits_json"]
    assert detail["base_lot_limits"][0]["max_ceiling_price"] == "180000.00"
    decisions = [dict(item_id=d["item_id"], decision="accept") for d in detail["diff_items_json"]]
    decisions[3].update(decision="parse_error")
    decisions[5].update(decision="parse_error")
    apply = proposal + "/apply"
    for invalid in [decisions[:-1], decisions + decisions[:1], decisions]:
        assert client.post(apply, json=dict(decisions=invalid)).status_code == 422
    assert client.get(url).json() == old
    decisions[5]["corrected_lot_limit"] = dict(lot_code="DEFAULT", max_ceiling_price_yuan="150000")
    response = client.post(apply, json=dict(decisions=decisions))
    assert response.status_code == 200, response.text
    assert client.post(apply, json=dict(decisions=decisions)).status_code == 409
    assert client.get(url).json()["status"] == "superseded"
    new_url = "/api/checkpoint-sets/" + response.json()["checkpoint_set"]["id"]
    new = client.get(new_url).json()
    assert new["version_no"] == 2 and new["status"] == "draft" and new["source_batch_id"] == body["batch_id"]
    assert new["quote_correction_rules_json"] == old["quote_correction_rules_json"]
    assert new["lot_limits"][0]["max_ceiling_price"] == "150000.00"
    assert new["lot_limits"][0]["source_doc_id"] == doc
    assert new["lot_limits"][0]["unit_price_limits_json"] == units
    quote, changed, removed, flagged, same, added = new["checkpoints"]
    assert_revised_review(changed, mod["structured_spec_json"]["requirement"])
    assert flagged["structured_spec_json"] == error["structured_spec_json"] != {}
    assert removed["structured_spec_json"] == dep["structured_spec_json"]
    assert same["structured_spec_json"] == untouched["structured_spec_json"]
    assert added["structured_spec_json"] == {}
    assert same["lineage_id"] == untouched["lineage_id"] and same["status"] == "locked"
    assert price["content_hash"] != quote["content_hash"]
    assert changed["status"] == added["status"] == "locked" and removed["status"] == "deprecated"
    assert changed["summary"] == items[0]["summary"] and changed["lineage_id"] == mod["lineage_id"]
    assert added["code"] == "CP-006" and added["lineage_id"] == detail["diff_items_json"][1]["lineage_id"]
    assert flagged["summary"] == error["summary"] and flagged["source_refs_json"][0]["doc_id"] == doc
    for row in (quote, flagged):
        assert row["status"] == "pending" and row["source_refs_json"][0]["needs_manual_fix"]
        edit = "/api/checkpoints/" + row["id"]
        lock = dict(expected_version=row["version"], status="locked")
        assert client.patch(edit, json=lock).status_code == 409
        assert client.patch(edit, json=dict(lock, summary=row["summary"],
                                            source_refs_json=row["source_refs_json"])).status_code == 409
        fixed = client.patch(edit, json=dict(expected_version=row["version"], summary="已修正")).json()
        assert fixed["structured_spec_json"] == {}
        assert all("needs_manual_fix" not in r and "fix_reason" not in r for r in fixed["source_refs_json"])
        assert client.patch(edit, json=dict(lock, expected_version=fixed["version"])).json()["status"] == "locked"
    assert datetime.fromisoformat(client.get(base).json()["bid_deadline"]) == datetime.fromisoformat(DEADLINE + "+08:00")
    final = client.get(proposal).json()
    assert final["status"] == "applied" and final["diff_items_json"][5]["user_decision"] == "parse_error"
    assert superuser.execute("SELECT 1 FROM app.audit_logs WHERE target_id=%s AND action='addendum_sync'",
                             (detail["id"],)).fetchone()


@pytest.mark.parametrize("low", [120000, 120001])
def test_仅有预算的变更丢弃冲突低价线且旧提案采纳时复核(low):
    item, = run([info(budget_amount_yuan=120000, min_abnormal_price_yuan=low)]).diff_items
    value = item["new_value"]
    assert value["max_ceiling_price_yuan"] == "120000.00" and value["min_abnormal_price_yuan"] is None
    del value["max_ceiling_price_yuan"]
    choice = Decision(item_id=item["item_id"], decision="accept")
    assert _decide([item], [choice])[1]["DEFAULT"]["max_ceiling_price"] == 120000
    value["min_abnormal_price_yuan"] = str(low)
    with pytest.raises(HTTPException) as exc:
        _decide([item], [choice])
    assert exc.value.status_code == 422 and exc.value.detail == "异常低价线必须低于最高限价"


@pytest.mark.parametrize("choice", ["accept", "parse_error"])
def test_集成_变更仅填预算也核查报价(client, stage_db, superuser, choice):
    base, _, _ = locked(client, stage_db)
    body, doc = seal(client, base)
    _, proposal, detail = parse(client, stage_db, base, body, [info(doc, budget_amount_yuan=120000)])
    item, = detail["diff_items_json"]
    decision = dict(item_id=item["item_id"], decision=choice)
    if choice == "parse_error":
        correction = dict(lot_code="DEFAULT", budget_amount_yuan="120000")
        for low in ("120000", "120000.01"):
            bad = dict(decision, corrected_lot_limit=dict(correction, min_abnormal_price_yuan=low))
            assert client.post(proposal + "/apply", json=dict(decisions=[bad])).status_code == 422
        decision["corrected_lot_limit"] = correction
    response = client.post(proposal + "/apply", json=dict(decisions=[decision]))
    assert response.status_code == 200, response.text
    limit, = superuser.execute("SELECT * FROM app.tender_lot_limits WHERE checkpoint_set_id=%s",
                               (response.json()["checkpoint_set"]["id"],)).fetchall()
    assert limit["budget_amount"] == limit["max_ceiling_price"] == 120000
    assert not evaluate_quotes([QuoteItemDraft(line_total=Decimal(120000))], [limit], {})
    over, = evaluate_quotes([QuoteItemDraft(line_total=Decimal("120000.01"))], [limit], {})
    missing, = evaluate_quotes([], [limit], {})
    assert (over.finding_type, over.level) == ("ceiling_exceed", "red")
    assert (missing.finding_type, missing.level) == ("check_failed", "red")


def test_集成_权限取消驳回重跑与版本过期(client, stage_db, superuser):
    base, url, old = locked(client, stage_db)
    body, _ = seal(client, base)
    create = base + "/addendum-proposals"
    queued = client.post(create, json=body).json()
    assert client.post("/api/addendum-jobs/" + queued["id"] + "/cancel").json()["status"] == "cancelled"
    job, proposal, detail = parse(client, stage_db, base, body, [])
    for who in ("b_admin", "a_tech"):
        login(client, who)
        for path in (create, base + "/addendum-jobs", job, proposal):
            assert client.get(path).status_code == 404
        assert client.post(create, json=body).status_code == 404
        assert client.post(job + "/cancel").status_code == 404
        assert client.post(proposal + "/apply", json={"decisions": []}).status_code == 404
        assert client.post(proposal + "/reject").status_code == 404
    login(client, "a_biz")
    assert client.post(proposal + "/reject").json()["status"] == "rejected"
    assert client.post(proposal + "/reject").status_code == 409
    _, second, _ = parse(client, stage_db, base, body, [])
    assert client.post(url + "/copy-draft").status_code == 201
    assert client.post(second + "/apply", json={"decisions": []}).status_code == 409
    assert client.post(second + "/reject").status_code == 200
    _, third, _ = parse(client, stage_db, base, body, [])
    assert client.post(third + "/apply", json={"decisions": []}).json()["checkpoint_set"]["version_no"] == 3
    assert client.get(url).json()["checkpoints"] == old["checkpoints"]


def test_集成_无基线演练和清理禁止创建(client, stage_db, superuser):
    login(client, "a_biz")
    base = "/api/projects/" + _new_project(client)["id"]
    body, _ = seal(client, base)
    assert client.post(base + "/addendum-proposals", json=body).status_code == 409
    drill = "/api/projects/" + _new_project(client, is_drill=True)["id"]
    assert client.post(drill + "/addendum-proposals", json=body).status_code == 409
    base, _, _ = locked(client, stage_db)
    body, _ = seal(client, base)
    superuser.execute("UPDATE app.projects SET purged_at=now(),outline_json=NULL WHERE id=%s", (base.split("/")[-1],))
    assert client.post(base + "/addendum-proposals", json=body).status_code == 409


def test_报价退回与标记不可绕过():
    from copy import deepcopy
    from bid_precheck.routes.stage1 import EditCheckpoint, _manual_fix

    old = dict(deepcopy(BASE), category="报价与限价")
    revised, = _revised_points([old], [], {"A": LIMIT}, {"A"})
    assert revised["status"] == "pending"
    first = revised["source_refs_json"][0]
    assert first["needs_manual_fix"] and "分包限价" in first["fix_reason"]
    for fields in ({}, {"summary": BASE["summary"]}, {"source_refs_json": [first]},
                   {"source_refs_json": [ref()]}, {"lot_code": "B"}):
        changes = EditCheckpoint(expected_version=1, status="locked", **fields).model_dump(
            mode="json", exclude_unset=True, exclude={"expected_version"})
        with pytest.raises(HTTPException) as exc:
            _manual_fix(revised, changes, deepcopy(revised) | changes)
        assert exc.value.status_code == 409
    _manual_fix(revised, {"status": "deprecated"}, deepcopy(revised))
    values = deepcopy(revised)
    _manual_fix(revised, {"summary": "已修正"}, values)
    assert values["source_refs_json"] == BASE["source_refs_json"]
    assert revised["source_refs_json"][0]["needs_manual_fix"]


def test_离线接口注册与校验():
    from fastapi.testclient import TestClient
    from bid_precheck.app import create_app
    from bid_precheck.config import Settings
    from bid_precheck.identity import Identity, current_identity
    from bid_precheck.routes.addendum import router

    app = create_app(Settings(_env_file=None, app_web_password="test", s3_access_key="test",
                              s3_secret_key="test", dev_identity_switch=False))
    paths = app.openapi()["paths"]
    assert len(router.routes) == 8
    for route in router.routes:
        assert next(iter(route.methods)).lower() in paths[route.path]
    client = TestClient(app)
    path = f"/api/addendum-proposals/{uuid4()}"
    assert client.get(path).status_code == 401
    app.dependency_overrides[current_identity] = lambda: Identity(uuid4(), uuid4(), "甲", "测试")
    assert client.post(f"/api/projects/{uuid4()}/addendum-proposals", json={}).status_code == 422
    for invalid in [dict(corrected_bid_deadline=DEADLINE),
                    dict(corrected_lot_limit=dict(lot_code="A", max_ceiling_price_yuan="-1"))]:
        response = client.post(path + "/apply", json={
            "decisions": [dict(item_id="1", decision="parse_error", **invalid)]})
        assert response.status_code == 422 and isinstance(response.json()["detail"], str)


def test_集成_解析途中基线被替代不发布(client, stage_db):
    from bid_precheck.tender_worker import BASE_SUPERSEDED

    base, url, _ = locked(client, stage_db)
    body, _ = seal(client, base)
    path = base + "/addendum-proposals"
    queued = client.post(path, json=body).json()

    def change_base(_):
        assert client.post(url + "/copy-draft").status_code == 201
        return '{"diff_items":[]}'

    assert ReviewWorker(stage_db, tender_model_client=fake(change_base)).run_once()
    done = client.get("/api/addendum-jobs/" + queued["id"]).json()
    assert done["status"] == "failed" and done["error_message"] == BASE_SUPERSEDED
    assert not client.get(path).json()


def test_集成_审计失败整笔回滚(client, stage_db, monkeypatch):
    from bid_precheck import audit

    base, url, old = locked(client, stage_db)
    body, doc = seal(client, base)
    _, proposal, detail = parse(client, stage_db, base, body, [info(doc)])

    calls = []

    def fail(*args, **kwargs):
        calls.append(args[-1])
        raise RuntimeError("模拟审计失败")

    monkeypatch.setattr(audit, "write", fail)
    response = client.post(proposal + "/apply", json={
        "decisions": [dict(item_id=detail["diff_items_json"][0]["item_id"], decision="accept")]})
    assert response.status_code == 500 and calls == ["addendum_sync"]
    assert "模拟审计失败" not in response.text
    assert client.get(url).json() == old
    assert len(client.get(base + "/checkpoint-sets").json()) == 1
    assert client.get(proposal).json()["status"] == "pending_confirm"
    assert datetime.fromisoformat(client.get(base).json()["bid_deadline"]) == TIME


def test_重建分包保留既有分项单价而新增包为空():
    proposal = dict(project_id=uuid4(), base_checkpoint_set_id=uuid4(), addendum_batch_id=uuid4(),
                    diff_items_json=[])
    units = [unit_entry(lot_code="A")]
    before = dict(LIMIT, budget_amount=None, min_abnormal_price=None, source_doc_id=DOC, source_page=1,
                  unit_price_limits_json=units)
    changes = {k: dict(before, lot_code=k, max_ceiling_price=Decimal(150000), unit_price_limits_json=[])
               for k in ("A", "B")}
    conn, cur = Mock(), Mock()
    conn.execute.side_effect = [
        Mock(fetchone=lambda: dict(quote_correction_rules_json={}, switches={}, quote_requirement="required")),
        [before, dict(before, lot_code="C", unit_price_limits_json=[unit_entry(lot_code="C")])],
        Mock(fetchall=lambda: [dict(BASE)]), None, Mock(fetchone=lambda: dict(id=uuid4())),
    ]
    conn.cursor.return_value = nullcontext(cur)
    _new_set(conn, uuid4(), proposal, changes, {})
    point_sql, points = cur.executemany.call_args_list[1].args
    assert "structured_spec_json" in conn.execute.call_args_list[2].args[0]
    assert "structured_spec_json" in point_sql and point_sql.count("%s") == len(points[0])
    assert points[0][-2].obj == BASE["structured_spec_json"]
    sql, rows = cur.executemany.call_args_list[0].args
    assert "unit_price_limits_json" in sql and sql.count("%s") == len(rows[0])
    assert {row[2]: row[-1].obj for row in rows} == {"A": units, "B": [], "C": [unit_entry(lot_code="C")]}


@pytest.mark.parametrize("field,old,summary", [
    ("allow_import", "no", "本项目允许进口产品"),
    ("allow_import", "yes", "第二包禁止投标人提供进口产品"),
    ("allow_consortium", "yes", "第1包不接受以联合体形式投标"),
    ("allow_consortium", "no", "本项目接受联合体投标"),
])
def test_分包约定冲突仅降级相应开关(field, old, summary):
    from bid_precheck.stage1_extractor import resolve_effective_switches
    from bid_precheck.stage1_prompts import TenderSwitchesDraft
    from bid_precheck.stage3_reviewer import _excluded_by_switch

    switches = {"allow_import": "no", "allow_consortium": "yes", field: old}
    cp = dict(BASE, summary=summary)
    assert resolve_effective_switches(switches, [dict(cp, status="deprecated")]) == switches
    assert resolve_effective_switches(switches, [dict(cp, summary="若" + summary)]) == switches
    effective = resolve_effective_switches(switches, [cp])
    assert effective == {**switches, field: "unknown"} and switches[field] == old
    condition = ("允许" if old == "no" else "禁止") + ("进口产品" if field == "allow_import" else "联合体")
    assert _excluded_by_switch(condition, TenderSwitchesDraft(**switches))
    assert not _excluded_by_switch(condition, TenderSwitchesDraft(**effective))


def test_集成_报价乐观锁和多次项目约定变更保留历史(client, stage_db):
    base, url, old = locked(client, stage_db)
    assert old["quote_requirement"] == "required" and old["tender_switches_json"]["allow_import"] == "unknown"
    assert client.patch(url + "/quote-requirement", json=dict(
        expected_lock_version=old["lock_version"], quote_requirement="unknown")).status_code == 409
    copied = client.post(url + "/copy-draft").json()
    assert copied["tender_switches_json"] == old["tender_switches_json"]
    assert copied["quote_requirement"] == "required"
    path = "/api/checkpoint-sets/" + copied["id"]
    payload = dict(expected_lock_version=copied["lock_version"], quote_requirement="unknown")
    saved = client.patch(path + "/quote-requirement", json=payload)
    assert saved.status_code == 200, saved.text
    assert saved.json()["lock_version"] == copied["lock_version"] + 1
    assert client.patch(path + "/quote-requirement", json=payload).status_code == 409
    assert any(a["target_id"] == copied["id"] and a["payload"]["after"]["quote_requirement"] == "unknown"
               for a in client.get(base + "/audit-logs").json() if a["action"] == "edit")
    history = {url: "unknown", path: "unknown"}
    for seq, expected in enumerate(["no", "yes", "no", "unknown"], 1):
        body, doc = seal(client, base, seq)
        item = dict(info(doc, allow_import=expected if seq != 4 else "yes"), field="tender_switches")
        _, proposal, detail = parse(client, stage_db, base, body, [item])
        diff, = detail["diff_items_json"]
        assert diff["old_value"] == {"allow_import": list(history.values())[-1]}
        choice = dict(item_id=diff["item_id"], decision="accept")
        if seq == 4:
            choice["decision"] = "parse_error"
            assert client.post(proposal + "/apply", json={"decisions": [choice]}).status_code == 422
            choice["corrected_tender_switches"] = {"allow_import": "unknown"}
        response = client.post(proposal + "/apply", json={"decisions": [choice]})
        assert response.status_code == 200, response.text
        version = response.json()["checkpoint_set"]
        assert version["quote_requirement"] == "unknown"
        assert version["tender_switches_json"] == dict(old["tender_switches_json"], allow_import=expected)
        history["/api/checkpoint-sets/" + version["id"]] = expected
    for path, expected in history.items():
        assert client.get(path).json()["tender_switches_json"]["allow_import"] == expected


def test_集成_双人补改与独立变更保留新编辑(client, stage_db, data):
    base, url, _ = locked(client, stage_db)
    member = dict(user_id=data["ids"]["ua_tech"], role="tech")
    assert client.post(base + "/members", json=member).status_code == 201
    draft = "/api/checkpoint-sets/" + client.post(url + "/copy-draft").json()["id"]
    old = client.get(draft).json()
    a, b = old["checkpoints"][1:3]
    body, doc = seal(client, base)
    items = [point(action, cp["lineage_id"], doc) for action, cp in [("modify", a), ("deprecate", b)]]
    _, proposal, detail = parse(client, stage_db, base, body, items)
    assert detail["base_lock_version"] == old["lock_version"]
    for item, cp in zip(detail["diff_items_json"], (a, b), strict=True):
        for key in ("version", "content_hash", "summary"):
            assert item["base_" + key] == cp[key]
    decisions = dict(decisions=[dict(item_id=i["item_id"], decision="accept") for i in detail["diff_items_json"]])
    login(client, "a_tech")
    for cp in (a, b):
        saved = client.patch("/api/checkpoints/" + cp["id"], json=dict(
            expected_version=cp["version"], summary="补改" + cp["summary"]))
        assert saved.status_code == 200, saved.text
    edited = client.get(draft).json()
    login(client, "a_biz")
    for _ in range(2):
        response = client.post(proposal + "/apply", json=decisions)
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "基础要点表已被修改，请刷新核对冲突后再采纳"
        lock, *points = response.json()["conflicts"]
        assert lock["expected"] == old["lock_version"] and lock["current"] == edited["lock_version"]
        for conflict, cp, item in zip(points, (a, b), detail["diff_items_json"], strict=True):
            assert conflict["code"] == cp["code"] and conflict["item_id"] == item["item_id"]
            assert conflict["expected"]["summary"] == cp["summary"]
            assert conflict["current"]["summary"] == "补改" + cp["summary"]
        assert client.get(draft).json() == edited
        assert client.get(proposal).json()["status"] == "pending_confirm"
    assert client.post(proposal + "/reject").status_code == 200
    _, fresh, new = parse(client, stage_db, base, body, items[:1])
    valid = dict(decisions=[dict(item_id=new["diff_items_json"][0]["item_id"], decision="accept")])
    applied = client.post(fresh + "/apply", json=valid)
    assert applied.status_code == 200, applied.text
    assert client.post(fresh + "/apply", json=valid).status_code == 409
    rows = client.get("/api/checkpoint-sets/" + applied.json()["checkpoint_set"]["id"]).json()["checkpoints"]
    assert rows[1]["summary"] == items[0]["summary"] and rows[2]["summary"] == "补改" + b["summary"]


def test_集成_仅截标时间改变也拒绝覆盖(client, stage_db):
    base, url, old = locked(client, stage_db)
    body, doc = seal(client, base)
    _, proposal, detail = parse(client, stage_db, base, body, [info(doc)])
    later = TIME.replace(day=18)
    assert client.post(base + "/bid-deadline/confirm", json=dict(bid_deadline=later.isoformat())).status_code == 200
    choice = dict(item_id=detail["diff_items_json"][0]["item_id"], decision="accept")
    response = client.post(proposal + "/apply", json=dict(decisions=[choice]))
    assert response.status_code == 409
    conflict, = response.json()["conflicts"]
    assert conflict["field"] == "bid_deadline" and datetime.fromisoformat(conflict["expected"]) == TIME
    assert datetime.fromisoformat(conflict["current"]) == datetime.fromisoformat(client.get(base).json()["bid_deadline"]) == later
    assert client.get(url).json() == old


def test_集成_两个独立提案先采纳一个后另一个不能覆盖(client, stage_db):
    base, url, old = locked(client, stage_db)
    pending = []
    for seq in (1, 2):
        body, doc = seal(client, base, seq)
        item = point("modify", old["checkpoints"][seq]["lineage_id"], doc)
        _, proposal, detail = parse(client, stage_db, base, body, [item])
        pending.append((proposal + "/apply", dict(decisions=[
            dict(item_id=detail["diff_items_json"][0]["item_id"], decision="accept")])))
    first, second = pending
    result = client.post(first[0], json=first[1])
    assert result.status_code == 200
    current = "/api/checkpoint-sets/" + result.json()["checkpoint_set"]["id"]
    saved = client.get(current).json()
    assert client.post(second[0], json=second[1]).status_code == 409
    assert client.get(current).json() == saved
    assert saved["checkpoints"][1]["summary"] == "调整后的要求"
    assert saved["checkpoints"][2]["summary"] == old["checkpoints"][2]["summary"]


@pytest.mark.parametrize("changed", ["version", "content_hash", "tender_switches", "lot_limits", "lock_version"])
def test_各项基线独立校验(changed):
    from bid_precheck.routes.addendum import BaseConflict, _check_baseline

    cp = dict(BASE, version=3, content_hash="a"*64)
    items = run([point(), dict(info(allow_import="no"), field="tender_switches"),
                 info(lot_code="A", max_ceiling_price_yuan=123456)], base=[cp]).diff_items
    proposal = dict(base_checkpoint_set_id=uuid4(), base_lock_version=5, diff_items_json=items)
    base = dict(lock_version=5, switches={})
    limits = {"A": dict(LIMIT)}
    _check_baseline(proposal, base, [cp], limits)
    if changed == "lock_version":
        base["lock_version"] += 1
    elif changed == "lot_limits":
        limits["A"]["max_ceiling_price"] += 1
    elif changed == "tender_switches":
        base["switches"]["allow_import"] = "yes"
    else:
        cp[changed] = 4 if changed == "version" else "b"*64
    with pytest.raises(BaseConflict) as error:
        _check_baseline(proposal, base, [cp], limits)
    conflict, = error.value.conflicts
    assert conflict["expected"] != conflict["current"]
    if changed in ("version", "content_hash"):
        assert conflict["current"][changed] == cp[changed]
    else:
        assert conflict["field"] == changed


def test_集成_模型返回前的编辑不能被当作建议基线(client, stage_db):
    base, url, _ = locked(client, stage_db)
    draft = "/api/checkpoint-sets/" + client.post(url + "/copy-draft").json()["id"]
    old = client.get(draft).json()
    cp = old["checkpoints"][1]
    body, doc = seal(client, base)
    queued = client.post(base + "/addendum-proposals", json=body).json()

    def change_during_extraction(_):
        edited = client.patch("/api/checkpoints/" + cp["id"], json=dict(
            expected_version=cp["version"], summary="解析期间的新要求"))
        assert edited.status_code == 200
        return json.dumps(dict(diff_items=[point("modify", cp["lineage_id"], doc)]))

    assert ReviewWorker(stage_db, tender_model_client=fake(change_during_extraction)).run_once()
    job = client.get("/api/addendum-jobs/" + queued["id"]).json()
    proposal = "/api/addendum-proposals/" + job["result_proposal_id"]
    detail = client.get(proposal).json()
    item, = detail["diff_items_json"]
    assert detail["base_lock_version"] == old["lock_version"] and item["base_summary"] == cp["summary"]
    result = client.post(proposal + "/apply", json={"decisions": [dict(item_id=item["item_id"], decision="accept")]})
    assert result.status_code == 409
    assert client.get(draft).json()["checkpoints"][1]["summary"] == "解析期间的新要求"
