from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.ai_gateway.engine import extract_repair_4tuple, generate_dfm_checklist_items
from app.ai_gateway.sanitizer import sanitize_text
from app.ai_gateway.vectors import embed_text
from app.auth import get_active_org, get_current_user, write_audit
from app.db import get_db
from app.domain.shot_math import evaluate_mold_rules, record_shot_count, reset_rules_after_pm
from app.domain.spare_service import check_or_reserve_rule_kitting, compute_14day_net_shortage
from app.domain.state_machine import STATUS_LABELS, grant_supervisor_waiver
from app.models import (
    DefectKnowledge,
    DesignReviewItem,
    DesignReviewRecord,
    LessonLearned,
    LocationNode,
    MaintenanceOrder,
    MaintenanceRule,
    MoldAsset,
    MoldMovementLog,
    MoldSpareBom,
    RepairOrder,
    ShotCountRecord,
    SpareInventoryTx,
    SparePart,
    User,
    utcnow,
)
from app.services.qr_watermark import generate_qr_svg

router = APIRouter(prefix="/api/slim", tags=["slim-ui"])


class QuickMoveReq(BaseModel):
    mold_code: str
    target_location_code: str
    note: str = ""


class QuickPmDoneReq(BaseModel):
    checklist_items: list[dict] = []
    photo_note: str = ""


class QuickRepairCloseReq(BaseModel):
    fault_part: str
    fault_mode: str = ""
    root_cause: str
    corrective_action: str
    used_spares: list[dict] = []  # [{"part_code": "...", "qty": 2}]
    downtime_minutes: int = 30


class QuickSpareAdjustReq(BaseModel):
    part_code: str
    delta_qty: int  # positive = stock in, negative = stock out
    mold_code: str = ""
    note: str = ""


class QuickLlDraftReq(BaseModel):
    process_type: str = "INJECTION"
    material: str = "PA66+30%GF"
    raw_summary: str


class QuickDfmReq(BaseModel):
    project_name: str
    process_type: str = "INJECTION"
    material_spec: str = "PA66+30%GF"
    design_summary: str = ""


@router.get("/mold/{mold_code}/dossier")
def api_mold_dossier(mold_code: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """借鉴 Atlas CMMS「一模一页」资产中心：一次调用返回模具全景详情。"""
    m = db.query(MoldAsset).filter(MoldAsset.mold_code == mold_code.strip()).first()
    if not m:
        raise HTTPException(status_code=404, detail=f"未找到模具 {mold_code}")

    cur_loc = db.query(LocationNode).filter(LocationNode.id == m.current_location_id).first()
    home_loc = db.query(LocationNode).filter(LocationNode.id == m.home_location_id).first()
    shots = db.query(ShotCountRecord).filter(ShotCountRecord.mold_id == m.id).order_by(ShotCountRecord.id.desc()).limit(10).all()
    repairs = db.query(RepairOrder).filter(RepairOrder.mold_id == m.id).order_by(RepairOrder.id.desc()).limit(10).all()
    pms = db.query(MaintenanceOrder).filter(MaintenanceOrder.mold_id == m.id).order_by(MaintenanceOrder.id.desc()).limit(8).all()
    boms = db.query(MoldSpareBom).filter(MoldSpareBom.mold_id == m.id).all()

    spare_list = []
    for b in boms:
        sp = db.query(SparePart).filter(SparePart.id == b.spare_part_id).first()
        if sp:
            spare_list.append({
                "part_code": sp.part_code, "name": sp.name, "spec": sp.spec,
                "qty_per_service": b.qty_per_service, "stock_qty": sp.stock_qty,
                "low": sp.stock_qty < max(b.qty_per_service, sp.safety_stock),
            })

    main_rule = m.rules[0] if m.rules else None
    pct = 0.0
    if main_rule and main_rule.cycle_shots > 0:
        pct = round(min(130.0, (main_rule.current_cycle_shots / main_rule.cycle_shots) * 100), 1)
    elif main_rule and main_rule.alert_level != "NORMAL":
        pct = 90.0 if main_rule.alert_level == "ORANGE" else (100.0 if main_rule.alert_level == "RED" else 75.0)

    return {
        "id": m.id,
        "mold_code": m.mold_code,
        "name": m.name,
        "process_type": m.process_type,
        "weight_kg": m.weight_kg,
        "std_cycle_time_sec": m.std_cycle_time_sec,
        "total_shots": m.total_shots,
        "design_life_shots": m.design_life_shots,
        "lifecycle_status": m.lifecycle_status,
        "lifecycle_label": STATUS_LABELS.get(m.lifecycle_status, m.lifecycle_status),
        "overdue_locked": m.overdue_locked,
        "quality_frozen": m.quality_frozen,
        "current_location_code": cur_loc.location_code if cur_loc else "",
        "current_location_name": cur_loc.name if cur_loc else "",
        "home_location_code": home_loc.location_code if home_loc else "",
        "last_handled_by": m.last_handled_by,
        "last_moved_at": m.last_moved_at.strftime("%Y-%m-%d %H:%M") if m.last_moved_at else "",
        "process_attrs": m.process_attrs or {},
        "products": [{"code": p.product_code, "name": p.product_name, "active_cavities": p.active_cavities, "design_cavities": p.design_cavities} for p in m.products],
        "main_rule": {
            "id": main_rule.id, "rule_name": main_rule.rule_name,
            "current_cycle_shots": main_rule.current_cycle_shots, "cycle_shots": main_rule.cycle_shots,
            "warn_l1_shots": main_rule.warn_l1_shots, "warn_l2_shots": main_rule.warn_l2_shots,
            "cycle_days": main_rule.cycle_days, "alert_level": main_rule.alert_level, "progress_pct": pct,
        } if main_rule else None,
        "qr_svg": generate_qr_svg(m.mold_code),
        "recent_shots": [{"date": s.work_date.isoformat(), "shift": s.shift_code, "delta": s.delta_shots, "source": s.source_type, "by": s.recorded_by} for s in shots],
        "recent_repairs": [{"id": r.id, "order_no": r.order_no, "status": r.status, "symptom": r.symptom_desc, "fault_part": r.fault_part, "root_cause": r.root_cause, "action": r.corrective_action, "date": r.created_at.strftime("%m-%d %H:%M")} for r in repairs],
        "recent_pms": [{"id": p.id, "order_no": p.order_no, "status": p.status, "date": p.created_at.strftime("%m-%d %H:%M")} for p in pms],
        "spares": spare_list,
    }


@router.post("/quick-move")
def api_quick_move(req: QuickMoveReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """极简一步改位置（扫码或选库位/机台直接生效，自动识别状态并记录流转）。"""
    m = db.query(MoldAsset).filter(MoldAsset.mold_code == req.mold_code.strip()).first()
    if not m:
        raise HTTPException(status_code=404, detail=f"未找到模具 {req.mold_code}")
    loc = db.query(LocationNode).filter(LocationNode.location_code == req.target_location_code.strip()).first()
    if not loc:
        # Auto-create simple rack/machine location if workshop adds a new label on the fly
        loc = LocationNode(
            org_id=m.org_id, location_code=req.target_location_code.strip(),
            name=req.target_location_code.strip(), node_type="RACK_SLOT",
            zone_name="现场新增位置", max_slot_count=4, max_weight_kg=500.0,
        )
        db.add(loc)
        db.flush()

    old_loc = db.query(LocationNode).filter(LocationNode.id == m.current_location_id).first()
    m.current_location_id = loc.id
    m.last_handled_by = user.full_name
    m.last_moved_at = utcnow()
    if loc.node_type == "MACHINE":
        m.lifecycle_status = "IN_PRODUCTION"
        m.mounted_at = utcnow()
    elif loc.node_type == "REPAIR_BENCH":
        m.lifecycle_status = "IN_REPAIR"
    elif loc.node_type == "RACK_SLOT":
        m.lifecycle_status = "IN_STORAGE"
        m.current_equipment_id = None

    db.add(MoldMovementLog(
        org_id=m.org_id, mold_id=m.id, action_type="QUICK_MOVE",
        from_location_code=old_loc.location_code if old_loc else "",
        to_location_code=loc.location_code, operator=user.full_name, note=req.note or "快捷更新位置",
    ))
    write_audit(db, user, "QUICK_MOVE", "MOLD", m.mold_code, org_id=m.org_id, after={"location": loc.location_code, "status": m.lifecycle_status})
    db.commit()
    return {"ok": True, "message": f"位置已更新：{m.mold_code} → {loc.location_code}（{STATUS_LABELS.get(m.lifecycle_status, m.lifecycle_status)}）"}


@router.post("/pm/{order_id}/done")
def api_quick_pm_done(order_id: int, req: QuickPmDoneReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """极简保养完成：勾选点检项一键完成，自动归零当前周期模次并解除超次红灯。"""
    pm = db.query(MaintenanceOrder).filter(MaintenanceOrder.id == order_id).first()
    if not pm:
        raise HTTPException(status_code=404, detail="保养单不存在")
    if req.checklist_items and any(not i.get("checked") for i in req.checklist_items):
        raise HTTPException(status_code=409, detail="请先勾选全部保养点检项再完成归零")

    mold = db.query(MoldAsset).filter(MoldAsset.id == pm.mold_id).first()
    rule = db.query(MaintenanceRule).filter(MaintenanceRule.id == pm.rule_id).first()
    pm.checklist_results = req.checklist_items
    pm.photo_urls = [req.photo_note] if req.photo_note else []
    pm.status = "CLOSED"
    pm.qa_review_status = "APPROVED"
    pm.assigned_to = user.full_name
    pm.completed_at = utcnow()
    reset_rules_after_pm(mold, rule)
    if mold.lifecycle_status in ("IN_PM", "PENDING_PM"):
        mold.lifecycle_status = "IN_STORAGE"
    write_audit(db, user, "PM_DONE", "MAINTENANCE_ORDER", pm.order_no, org_id=pm.org_id, after={"cycle_shots": 0})
    db.commit()
    return {"ok": True, "message": f"保养单 {pm.order_no} 已完成，模具 {mold.mold_code} 周期模次已归零！"}


@router.post("/mold/{mold_code}/create-pm")
def api_quick_create_pm(mold_code: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.query(MoldAsset).filter(MoldAsset.mold_code == mold_code.strip()).first()
    if not m:
        raise HTTPException(status_code=404, detail="模具不存在")
    rule = m.rules[0] if m.rules else None
    pm_no = f"MNT-{utcnow().strftime('%Y%m%d%H%M%S')}-{m.id}"
    pm = MaintenanceOrder(
        org_id=m.org_id, order_no=pm_no, mold_id=m.id, rule_id=rule.id if rule else None,
        tier_level=1, order_type="PRE_PM", status="PENDING", assigned_to=user.full_name,
    )
    db.add(pm)
    db.commit()
    return {"ok": True, "id": pm.id, "order_no": pm_no}


@router.post("/repair/{repair_id}/finish")
def api_quick_repair_finish(repair_id: int, req: QuickRepairCloseReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """极简三框维修结单（坏哪了 / 为什么坏 / 怎么修好）+ 勾选备件自动扣库 + 自动入知识库。"""
    rep = db.query(RepairOrder).filter(RepairOrder.id == repair_id).first()
    if not rep:
        raise HTTPException(status_code=404, detail="维修单不存在")
    if not all([req.fault_part.strip(), req.root_cause.strip(), req.corrective_action.strip()]):
        raise HTTPException(status_code=409, detail="请填齐「坏哪了、为什么坏、怎么修好」三项，方便沉淀知识库")

    mold = db.query(MoldAsset).filter(MoldAsset.id == rep.mold_id).first()
    used_labels = []
    spare_cost = 0.0
    for sp_item in req.used_spares:
        pcode = str(sp_item.get("part_code", "")).strip()
        qty = int(sp_item.get("qty", 0) or 0)
        if not pcode or qty <= 0:
            continue
        part = db.query(SparePart).filter(SparePart.part_code == pcode).first()
        if part:
            part.stock_qty = max(0, part.stock_qty - qty)
            spare_cost += qty * part.unit_price_cny
            used_labels.append(f"{part.part_code} {part.name} ×{qty}")
            db.add(SpareInventoryTx(
                org_id=part.org_id, spare_part_id=part.id, tx_type="ISSUE_REPAIR",
                qty_delta=-qty, mold_id=mold.id, repair_order_id=rep.id,
                unit_cost_cny=part.unit_price_cny, operator=user.full_name, note=f"维修单 {rep.order_no} 自动扣减",
            ))

    rep.fault_part = req.fault_part.strip()
    rep.fault_mode = req.fault_mode.strip() or req.fault_part.strip()
    rep.root_cause = req.root_cause.strip()
    rep.corrective_action = req.corrective_action.strip()
    rep.downtime_minutes = req.downtime_minutes
    rep.spare_cost_cny = round(spare_cost, 2)
    rep.status = "CLOSED"
    rep.qa_review_status = "APPROVED"
    rep.closed_at = utcnow()
    if mold.lifecycle_status in ("IN_REPAIR", "PENDING_REPAIR"):
        mold.lifecycle_status = "IN_STORAGE"
        if mold.home_location_id:
            mold.current_location_id = mold.home_location_id

    mat = (mold.process_attrs or {}).get("material", "")
    summary = f"{mold.process_type} {mat} {rep.fault_part} {rep.fault_mode} {rep.root_cause} {rep.corrective_action}"
    db.add(DefectKnowledge(
        org_id=mold.org_id, source_repair_id=rep.id, mold_code=mold.mold_code,
        process_type=mold.process_type, material_tag=mat,
        fault_part=rep.fault_part, fault_mode=rep.fault_mode,
        root_cause=rep.root_cause, corrective_action=rep.corrective_action,
        recommended_spares=used_labels, avg_fix_minutes=max(10, req.downtime_minutes),
        summary_text=summary, embedding_vec=embed_text(summary),
    ))
    write_audit(db, user, "REPAIR_FINISH", "REPAIR_ORDER", rep.order_no, org_id=rep.org_id, after={"used_spares": used_labels})
    db.commit()
    return {"ok": True, "message": f"维修单 {rep.order_no} 已结单，案例已沉淀入故障知识库" + (f"（已扣备件：{', '.join(used_labels)}）" if used_labels else "")}


@router.post("/spare/adjust")
def api_quick_spare_adjust(req: QuickSpareAdjustReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """极简备件一键入库(+N) / 领用(-N)。"""
    part = db.query(SparePart).filter(SparePart.part_code == req.part_code.strip()).first()
    if not part:
        raise HTTPException(status_code=404, detail="备件不存在")
    if req.delta_qty == 0:
        raise HTTPException(status_code=400, detail="变动数量不能为 0")
    if part.stock_qty + req.delta_qty < 0:
        raise HTTPException(status_code=409, detail=f"库存不足：当前库存 {part.stock_qty}，无法领出 {abs(req.delta_qty)}")
    mold = db.query(MoldAsset).filter(MoldAsset.mold_code == req.mold_code.strip()).first() if req.mold_code.strip() else None
    part.stock_qty += req.delta_qty
    db.add(SpareInventoryTx(
        org_id=part.org_id, spare_part_id=part.id,
        tx_type="IN" if req.delta_qty > 0 else "ISSUE_REPAIR",
        qty_delta=req.delta_qty, mold_id=mold.id if mold else None,
        unit_cost_cny=part.unit_price_cny, operator=user.full_name,
        note=req.note or ("快捷入库" if req.delta_qty > 0 else "快捷领用"),
    ))
    db.commit()
    return {"ok": True, "part_code": part.part_code, "stock_qty": part.stock_qty, "low_stock": part.stock_qty <= part.safety_stock}


@router.post("/ll/ai-create")
def api_quick_ai_ll(req: QuickLlDraftReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """AI 一键从故障描述提炼并保存生效 Lesson Learn（自动脱敏）。"""
    active_org = get_active_org(request, user)
    parsed = extract_repair_4tuple(req.raw_summary, process_type=req.process_type)
    sanitized_pat, masked = sanitize_text(
        f"【{req.process_type}·{req.material}】{parsed['fault_part']} 频发「{parsed['fault_mode']}」— 根因：{parsed['root_cause']}"
    )
    design_rule, masked_design = sanitize_text(
        f"新模设计针对 {req.material} 材质的 {parsed['fault_part']} 结构，建议：{parsed['corrective_action']}，并优化耐磨与防错设计。"
    )
    all_masked = list(dict.fromkeys((parsed.get("masked_items") or []) + masked + masked_design))
    cnt = db.query(LessonLearned).count() + 1
    ll = LessonLearned(
        ll_code=f"LL-{utcnow().strftime('%Y')}-{cnt:03d}",
        source_org_id=active_org,
        is_group_shared=True,
        trigger_type="AI_DISTILLED",
        applicable_processes=[req.process_type],
        match_features={"material": req.material, "fault_part": parsed["fault_part"]},
        sanitized_problem_pattern=sanitized_pat,
        maintenance_guidance=parsed["corrective_action"],
        design_prevention_rule=design_rule,
        occurrence_count=3,
        approval_status="APPROVED",
        supervisor_approved_by=user.full_name,
        qe_approved_by=user.full_name,
        embedding_vec=embed_text(f"{req.process_type} {req.material} {sanitized_pat} {design_rule}"),
    )
    db.add(ll)
    db.commit()
    return {"ok": True, "ll_code": ll.ll_code, "masked_items": all_masked, "message": f"AI 已提炼并保存经验卡片 {ll.ll_code}"}


@router.post("/dfm/quick-check")
def api_quick_dfm_check(req: QuickDfmReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """极简新模设计防错检查：输入工艺+材质+特点，一键吐出厂内历史踩坑+AI预防建议。"""
    active_org = get_active_org(request, user)
    items = generate_dfm_checklist_items(
        db, active_org, req.process_type, req.material_spec, [], req.design_summary, include_cold_start_ai=True
    )
    rno = f"DFM-{utcnow().strftime('%Y%m%d%H%M%S')}"
    dr = DesignReviewRecord(
        org_id=active_org, review_no=rno, project_name=req.project_name.strip() or "新模设计防错检查",
        process_type=req.process_type, material_spec=req.material_spec,
        design_summary=req.design_summary, designer=user.full_name, status="IN_REVIEW",
    )
    db.add(dr)
    db.flush()
    out_items = []
    for it in items:
        obj = DesignReviewItem(review_id=dr.id, **it)
        db.add(obj)
        db.flush()
        out_items.append({
            "id": obj.id, "source_layer": obj.source_layer, "risk_level": obj.risk_level,
            "source_ref_code": obj.source_ref_code, "prompt_title": obj.prompt_title,
            "prevention_advice": obj.prevention_advice, "disposition": obj.disposition,
        })
    db.commit()
    return {"ok": True, "review_id": dr.id, "review_no": rno, "items": out_items}


@router.get("/locations/simple")
def api_simple_locations(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    nodes = db.query(LocationNode).filter(LocationNode.org_id == active_org).order_by(LocationNode.zone_name, LocationNode.location_code).all()
    return [{"location_code": n.location_code, "name": n.name, "zone_name": n.zone_name, "node_type": n.node_type} for n in nodes]
