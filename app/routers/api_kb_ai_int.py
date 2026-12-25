from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.ai_gateway.engine import (
    copilot_readonly_query,
    extract_repair_4tuple,
    generate_dfm_checklist_items,
    rag_diagnose_fault,
)
from app.ai_gateway.sanitizer import sanitize_text
from app.ai_gateway.vectors import cosine_similarity, embed_text
from app.auth import get_active_org, get_current_user, require_roles, write_audit
from app.db import get_db
from app.domain.poka_yoke import check_pk10_dfm_review_gate
from app.domain.shot_math import record_shot_count
from app.domain.spare_service import check_or_reserve_rule_kitting
from app.models import (
    DefectKnowledge,
    DesignReviewItem,
    DesignReviewRecord,
    Equipment,
    IntegrationOutboxEvent,
    LessonLearned,
    LocationNode,
    MoldAsset,
    MoldMovementLog,
    MoldTrialOrder,
    SystemSetting,
    User,
    utcnow,
)

router = APIRouter(prefix="/api", tags=["kb-ai-integrations"])

# Simple in-memory RFID debounce cache: (reader_id, epc) -> last_seen_datetime
_RFID_DEBOUNCE: dict[tuple[str, str], datetime] = {}


class LLApproveReq(BaseModel):
    role_side: str  # SUPERVISOR / QE
    decision: str = "APPROVED"
    is_group_shared: bool = True
    sanitized_problem_pattern: Optional[str] = None
    design_prevention_rule: Optional[str] = None


class DesignReviewCreateReq(BaseModel):
    project_name: str
    review_type: str = "NEW_MOLD"
    mold_code: str = ""
    process_type: str = "INJECTION"
    material_spec: str = "PA66+30%GF"
    structure_features: list[str] = []
    target_life_shots: int = 500000
    design_summary: str = ""
    include_cold_start_ai: bool = True


class DesignItemRespondReq(BaseModel):
    item_id: int
    disposition: str  # MITIGATED / NOT_APPLICABLE / DEFER_TO_TRIAL
    designer_response: str


class AiExtractReq(BaseModel):
    raw_text: str
    process_type: str = "INJECTION"


class AiDiagnoseReq(BaseModel):
    process_type: str = "INJECTION"
    material: str = ""
    symptom_text: str
    mold_code: str = ""


class AiCopilotReq(BaseModel):
    question: str


class RfidEventReq(BaseModel):
    reader_id: str
    target_location_code: str
    epc_list: list[str]
    direction: str = "IN"


class IotShotReq(BaseModel):
    device_id: str
    binding_type: str = "MOLD_COUNTER"  # MOLD_COUNTER / MACHINE_PLC
    target_code: str  # mold_code if MOLD_COUNTER, equipment_code if MACHINE_PLC
    mode: str = "DELTA"  # DELTA / ABSOLUTE
    value: int


class AmrDispatchReq(BaseModel):
    mold_code: str
    from_location_code: str
    to_location_code: str


class AmrCallbackReq(BaseModel):
    task_id: str
    mold_code: str
    to_location_code: str
    status: str = "ARRIVED"  # PICKED / ARRIVED / FAILED


# ---------------- Defect KB & Lessons Learned ----------------

@router.get("/kb")
def api_search_kb(q: str = "", process_type: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    query = db.query(DefectKnowledge)
    if process_type:
        query = query.filter(DefectKnowledge.process_type == process_type)
    rows = query.order_by(DefectKnowledge.id.desc()).all()
    if q.strip():
        q_vec = embed_text(q)
        scored = []
        for kb in rows:
            sim = cosine_similarity(q_vec, kb.embedding_vec or embed_text(kb.summary_text))
            if q.lower() in kb.summary_text.lower():
                sim = min(0.99, sim + 0.25)
            if sim >= 0.12:
                scored.append((sim, kb))
        scored.sort(key=lambda x: x[0], reverse=True)
        rows_with_sim = [(round(s * 100), k) for s, k in scored]
    else:
        rows_with_sim = [(100, k) for k in rows]

    return [
        {
            "id": k.id, "org_id": k.org_id, "mold_code": k.mold_code,
            "process_type": k.process_type, "material_tag": k.material_tag,
            "fault_part": k.fault_part, "fault_mode": k.fault_mode,
            "root_cause": k.root_cause, "corrective_action": k.corrective_action,
            "recommended_spares": k.recommended_spares or [],
            "avg_fix_minutes": k.avg_fix_minutes, "match_score": score,
        }
        for score, k in rows_with_sim[:40]
    ]


@router.get("/lessons")
def api_list_lessons(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    rows = (
        db.query(LessonLearned)
        .filter((LessonLearned.source_org_id == active_org) | (LessonLearned.is_group_shared.is_(True)))
        .order_by(LessonLearned.id.desc())
        .all()
    )
    return [
        {
            "id": ll.id, "ll_code": ll.ll_code, "source_org_id": ll.source_org_id,
            "is_group_shared": ll.is_group_shared, "trigger_type": ll.trigger_type,
            "applicable_processes": ll.applicable_processes or [],
            "sanitized_problem_pattern": ll.sanitized_problem_pattern,
            "maintenance_guidance": ll.maintenance_guidance,
            "design_prevention_rule": ll.design_prevention_rule,
            "source_repair_nos": ll.source_repair_nos or [],
            "occurrence_count": ll.occurrence_count,
            "suggest_tighten_cycle": ll.suggest_tighten_cycle,
            "approval_status": ll.approval_status,
            "supervisor_approved_by": ll.supervisor_approved_by,
            "qe_approved_by": ll.qe_approved_by,
        }
        for ll in rows
    ]


@router.post("/lessons/{ll_id}/approve")
def api_approve_lesson(ll_id: int, req: LLApproveReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ll = db.query(LessonLearned).filter(LessonLearned.id == ll_id).first()
    if not ll:
        raise HTTPException(status_code=404, detail="Lesson Learn 不存在")
    if req.sanitized_problem_pattern:
        ll.sanitized_problem_pattern, _ = sanitize_text(req.sanitized_problem_pattern)
    if req.design_prevention_rule:
        ll.design_prevention_rule, _ = sanitize_text(req.design_prevention_rule)

    if req.role_side == "SUPERVISOR":
        require_roles(user, {"ADMIN", "SUPERVISOR"})
        ll.supervisor_approved_by = user.full_name
        ll.is_group_shared = req.is_group_shared
        if req.decision == "REJECTED":
            ll.approval_status = "REJECTED"
        else:
            ll.approval_status = "APPROVED" if ll.qe_approved_by else "PENDING_QE"
    else:
        require_roles(user, {"ADMIN", "QE"})
        ll.qe_approved_by = user.full_name
        ll.is_group_shared = req.is_group_shared
        if req.decision == "REJECTED":
            ll.approval_status = "REJECTED"
        else:
            ll.approval_status = "APPROVED" if ll.supervisor_approved_by else "PENDING_QE"

    ll.embedding_vec = embed_text(f"{' '.join(ll.applicable_processes or [])} {ll.sanitized_problem_pattern} {ll.design_prevention_rule}")
    write_audit(db, user, f"LL_{req.role_side}_{req.decision}", "LESSON_LEARNED", ll.ll_code, org_id=ll.source_org_id, after={"approval_status": ll.approval_status, "is_group_shared": ll.is_group_shared})
    db.commit()
    return {"ok": True, "ll_code": ll.ll_code, "approval_status": ll.approval_status, "is_group_shared": ll.is_group_shared}


# ---------------- Design Review (DFM Gate PK-10) ----------------

@router.get("/design-reviews")
def api_list_design_reviews(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    # Show own org reviews; if ORG-PLT-A or ORG-MOLD-CTR, allow viewing cross-org relevant reviews cleanly by active org
    rows = db.query(DesignReviewRecord).filter(DesignReviewRecord.org_id == active_org).order_by(DesignReviewRecord.id.desc()).all()
    if not rows and active_org == "ORG-PLT-A":
        # Also let admin/demo easily inspect ORG-MOLD-CTR reviews if none in YW yet
        rows = db.query(DesignReviewRecord).order_by(DesignReviewRecord.id.desc()).limit(10).all()
    return [
        {
            "id": r.id, "org_id": r.org_id, "review_no": r.review_no,
            "project_name": r.project_name, "review_type": r.review_type,
            "process_type": r.process_type, "material_spec": r.material_spec,
            "structure_features": r.structure_features or [],
            "designer": r.designer, "status": r.status, "approved_by": r.approved_by,
            "created_at": r.created_at.strftime("%Y-%m-%d %H:%M"),
            "items": [
                {
                    "id": i.id, "source_layer": i.source_layer, "risk_level": i.risk_level,
                    "source_ref_code": i.source_ref_code, "occurrence_count": i.occurrence_count,
                    "prompt_title": i.prompt_title, "prevention_advice": i.prevention_advice,
                    "disposition": i.disposition, "designer_response": i.designer_response,
                }
                for i in r.items
            ],
        }
        for r in rows
    ]


@router.post("/design-reviews")
def api_create_design_review(req: DesignReviewCreateReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "DESIGNER", "SUPERVISOR"})
    active_org = get_active_org(request, user)
    mold = db.query(MoldAsset).filter(MoldAsset.mold_code == req.mold_code.strip()).first() if req.mold_code.strip() else None

    s = db.query(SystemSetting).filter(SystemSetting.key == "AI_COLD_START_REF").first()
    allow_cold = req.include_cold_start_ai and (not s or s.value.lower() == "true")

    rno = f"DFM-{utcnow().strftime('%Y%m%d%H%M%S')}"
    review = DesignReviewRecord(
        org_id=active_org, review_no=rno, project_name=req.project_name.strip(),
        review_type=req.review_type, mold_id=mold.id if mold else None,
        process_type=req.process_type, material_spec=req.material_spec,
        structure_features=req.structure_features, target_life_shots=req.target_life_shots,
        design_summary=req.design_summary, designer=user.full_name, status="IN_REVIEW",
    )
    db.add(review)
    db.flush()

    generated = generate_dfm_checklist_items(
        db, active_org, req.process_type, req.material_spec, req.structure_features,
        req.design_summary, include_cold_start_ai=allow_cold,
    )
    for item in generated:
        db.add(DesignReviewItem(review_id=review.id, **item))
    write_audit(db, user, "DFM_REVIEW_CREATE", "DESIGN_REVIEW", rno, org_id=active_org, after={"item_count": len(generated)})
    db.commit()
    return {"ok": True, "id": review.id, "review_no": rno, "generated_items": len(generated)}


@router.post("/design-reviews/{review_id}/respond-item")
def api_respond_dfm_item(review_id: int, req: DesignItemRespondReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    item = db.query(DesignReviewItem).filter(DesignReviewItem.id == req.item_id, DesignReviewItem.review_id == review_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="评审条款不存在")
    if not req.designer_response.strip():
        raise HTTPException(status_code=400, detail="请填写具体规避措施、不适用理由或试模验证要求")
    item.disposition = req.disposition
    item.designer_response = req.designer_response.strip()
    db.commit()
    return {"ok": True}


@router.post("/design-reviews/{review_id}/approve")
def api_approve_dfm_review(review_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR", "DESIGNER"})
    review = db.query(DesignReviewRecord).filter(DesignReviewRecord.id == review_id).first()
    if not review:
        raise HTTPException(status_code=404, detail="设计评审单不存在")
    try:
        check_pk10_dfm_review_gate(review)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    review.status = "APPROVED"
    review.approved_by = user.full_name

    # Auto-carry DEFER_TO_TRIAL items into MoldTrialOrder!
    deferred = [f"{i.source_ref_code}: {i.prompt_title} → {i.designer_response}" for i in review.items if i.disposition == "DEFER_TO_TRIAL"]
    created_trial = ""
    if review.mold_id:
        mold = db.query(MoldAsset).filter(MoldAsset.id == review.mold_id).first()
        if mold and mold.lifecycle_status == "DESIGN_REVIEW":
            mold.lifecycle_status = "TRIAL"
            trl_no = f"TRL-{utcnow().strftime('%Y%m%d%H%M%S')}-{mold.id}"
            db.add(MoldTrialOrder(
                org_id=mold.org_id, trial_no=trl_no, mold_id=mold.id, trial_round=1,
                source_type=review.review_type, deferred_dfm_items=deferred,
                notes=f"由设计防错评审单 {review.review_no} 放行自动转入 T1 试模",
            ))
            created_trial = trl_no

    write_audit(db, user, "DFM_REVIEW_APPROVE", "DESIGN_REVIEW", review.review_no, org_id=review.org_id, after={"deferred_to_trial": len(deferred), "trial_no": created_trial})
    db.commit()
    return {"ok": True, "status": "APPROVED", "created_trial_no": created_trial, "deferred_count": len(deferred)}


# ---------------- AI Endpoints (A1 / A2 / A6) ----------------

@router.post("/ai/extract-4tuple")
def api_ai_extract(req: AiExtractReq, user: User = Depends(get_current_user)):
    return extract_repair_4tuple(req.raw_text, process_type=req.process_type)


@router.post("/ai/diagnose")
def api_ai_diagnose(req: AiDiagnoseReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    return rag_diagnose_fault(db, active_org, req.process_type, req.symptom_text, material=req.material, mold_code=req.mold_code)


@router.post("/ai/copilot")
def api_ai_copilot(req: AiCopilotReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    return copilot_readonly_query(db, active_org, req.question)


# ---------------- External Integrations & Simulator (QR / RFID / AMR / IoT / MES-EXT) ----------------

@router.get("/integrations/outbox")
def api_list_outbox(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(IntegrationOutboxEvent).order_by(IntegrationOutboxEvent.id.desc()).limit(40).all()
    return [
        {
            "id": e.id, "org_id": e.org_id, "target_system": e.target_system,
            "event_type": e.event_type, "payload": e.payload, "status": e.status,
            "created_at": e.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        }
        for e in rows
    ]


@router.post("/integrations/rfid/events")
def api_rfid_events(req: RfidEventReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """UHF RFID 通道门/读写器批量上报接口（内置 5 秒防抖窗口）。"""
    loc = db.query(LocationNode).filter(LocationNode.location_code == req.target_location_code).first()
    if not loc:
        raise HTTPException(status_code=404, detail="RFID 目标位置码不存在")
    now = utcnow()
    processed, debounced = [], []
    for epc in req.epc_list:
        key = (req.reader_id, epc)
        last = _RFID_DEBOUNCE.get(key)
        if last and (now - last) < timedelta(seconds=5):
            debounced.append(epc)
            continue
        _RFID_DEBOUNCE[key] = now
        mold = db.query(MoldAsset).filter(MoldAsset.mold_code == epc).first()
        if mold:
            mold.current_location_id = loc.id
            mold.last_moved_at = now
            mold.last_handled_by = f"RFID:{req.reader_id}"
            db.add(MoldMovementLog(org_id=mold.org_id, mold_id=mold.id, action_type="RFID_MOVE", to_location_code=loc.location_code, operator=f"RFID:{req.reader_id}", note=f"方向:{req.direction}"))
            processed.append(mold.mold_code)
    db.add(IntegrationOutboxEvent(org_id=loc.org_id, target_system="RFID", event_type="RFID_BATCH_INGEST", payload={"reader": req.reader_id, "processed": processed, "debounced": debounced}, status="SIMULATED"))
    db.commit()
    return {"ok": True, "processed": processed, "debounced": debounced}


@router.post("/integrations/iot/shot-counts")
def api_iot_shots(req: IotShotReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """IoT 无线模次计（MOLD_COUNTER）与机台 PLC 脉冲（MACHINE_PLC）双模式采集接口。"""
    if req.binding_type == "MACHINE_PLC":
        eq = db.query(Equipment).filter(Equipment.equipment_code == req.target_code).first()
        if not eq:
            raise HTTPException(status_code=404, detail="机台不存在")
        mold = db.query(MoldAsset).filter(MoldAsset.current_equipment_id == eq.id, MoldAsset.lifecycle_status == "IN_PRODUCTION").first()
        if not mold:
            raise HTTPException(status_code=409, detail=f"机台 {req.target_code} 当前无在用绑定模具，脉冲已转入待认领告警池")
    else:
        mold = db.query(MoldAsset).filter(MoldAsset.mold_code == req.target_code).first()
        if not mold:
            raise HTTPException(status_code=404, detail="模具不存在")

    input_mode = "PHYSICAL_COUNTER" if req.mode == "ABSOLUTE" else "DELTA_SHIFT"
    try:
        out = record_shot_count(
            db=db, mold=mold, work_date=date.today(), shift_code="DAY",
            source_type="IOT", input_mode=input_mode, raw_value=req.value,
            recorded_by=f"IOT:{req.device_id}", note=f"{req.binding_type} 自动上报",
            trigger_kitting_fn=check_or_reserve_rule_kitting,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.add(IntegrationOutboxEvent(org_id=mold.org_id, target_system="IOT", event_type="IOT_SHOT_INGEST", payload=req.model_dump(), status="SENT"))
    db.commit()
    return {"ok": True, "mold_code": mold.mold_code, "delta_shots": out.record.delta_shots, "total_shots": mold.total_shots, "triggered_alerts": out.triggered_alerts}


@router.post("/integrations/amr/dispatch")
def api_amr_dispatch(req: AmrDispatchReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    AMR 搬运任务派发（严守 AMR 现场安全红线）：
    仅允许 amr_eligible=True 的纯平面宽通道节点且模具载重 ≤ 250kg 派发 AMR！
    """
    mold = db.query(MoldAsset).filter(MoldAsset.mold_code == req.mold_code).first()
    if not mold:
        raise HTTPException(status_code=404, detail="模具不存在")
    src = db.query(LocationNode).filter(LocationNode.location_code == req.from_location_code).first()
    dst = db.query(LocationNode).filter(LocationNode.location_code == req.to_location_code).first()
    if not src or not dst:
        raise HTTPException(status_code=404, detail="起止库位节点不存在")
    if mold.weight_kg > 250.0:
        raise HTTPException(status_code=409, detail=f"【AMR 载重拦截】模具重量 {mold.weight_kg}kg 超过轻载潜伏式 AMR 限重 250kg，请转人工叉车/行车！")
    if not (src.amr_eligible and dst.amr_eligible):
        raise HTTPException(status_code=409, detail=f"【AMR 物理红线拦截】起点 {src.location_code} 或终点 {dst.location_code} 位于窄通道(<2m)/斜坡(4.05°)/高位货架区，按人机解耦策略禁止派发 AMR，请改走人工推车！")

    task_id = f"AMR-{utcnow().strftime('%Y%m%d%H%M%S')}"
    ev = IntegrationOutboxEvent(
        org_id=mold.org_id, target_system="AMR_RCS", event_type="VDA5050_DISPATCH",
        payload={"task_id": task_id, "mold_code": mold.mold_code, "from": src.location_code, "to": dst.location_code, "weight_kg": mold.weight_kg},
        status="SIMULATED",
    )
    db.add(ev)
    db.commit()
    return {"ok": True, "task_id": task_id, "message": f"已通过 VDA 5050 协议向 RCS 模拟派发搬运任务 {task_id}"}


@router.post("/integrations/amr/callback")
def api_amr_callback(req: AmrCallbackReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mold = db.query(MoldAsset).filter(MoldAsset.mold_code == req.mold_code).first()
    dst = db.query(LocationNode).filter(LocationNode.location_code == req.to_location_code).first()
    if not mold or not dst:
        raise HTTPException(status_code=404, detail="模具或目标位置不存在")
    if req.status == "ARRIVED":
        mold.current_location_id = dst.id
        mold.last_moved_at = utcnow()
        mold.last_handled_by = f"AMR:{req.task_id}"
        db.add(MoldMovementLog(org_id=mold.org_id, mold_id=mold.id, action_type="AMR_ARRIVED", to_location_code=dst.location_code, operator=f"AMR:{req.task_id}", note="AMR自动回调更新位置"))
    db.add(IntegrationOutboxEvent(org_id=mold.org_id, target_system="AMR_RCS", event_type=f"AMR_CALLBACK_{req.status}", payload=req.model_dump(), status="SENT"))
    db.commit()
    return {"ok": True, "mold_code": mold.mold_code, "new_location": dst.location_code}


@router.post("/integrations/mes-ext/sync")
def api_mes_ext_sync(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """模拟 V2.0 外部 MES 只读互补同步（不让试点厂车间重复录入）。"""
    m = db.query(MoldAsset).filter(MoldAsset.org_id == "ORG-PLT-B", MoldAsset.mold_code == "MLD-PB-8001").first()
    if not m:
        return {"ok": False, "message": "未找到试点厂演示模具"}
    out = record_shot_count(
        db=db, mold=m, work_date=date.today(), shift_code="DAY",
        source_type="MES_SYNC", input_mode="DELTA_SHIFT", raw_value=820,
        recorded_by="外部MES只读同步", conflict_policy="OVERWRITE",
        note="从外部MES自动同步注塑模次", trigger_kitting_fn=check_or_reserve_rule_kitting,
    )
    db.add(IntegrationOutboxEvent(org_id="ORG-PLT-B", target_system="MES_EXT", event_type="READONLY_SHOT_SYNC", payload={"mold_code": m.mold_code, "delta": 820, "total": m.total_shots}, status="SENT"))
    db.commit()
    return {"ok": True, "mold_code": m.mold_code, "synced_delta": 820, "total_shots": m.total_shots, "alerts": out.triggered_alerts}
