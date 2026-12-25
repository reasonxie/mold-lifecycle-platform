from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.ai_gateway.vectors import embed_text
from app.auth import get_active_org, get_current_user, require_roles, write_audit
from app.db import get_db
from app.domain.poka_yoke import (
    check_pk01_location_capacity,
    check_pk03_mount_compatibility,
    check_pk07_pm_completion,
    check_pk08_repair_closure,
    evaluate_pk09_auto_ll_trigger,
)
from app.domain.shot_math import evaluate_mold_rules, record_shot_count, reset_rules_after_pm
from app.domain.spare_service import (
    check_or_reserve_rule_kitting,
    compute_14day_net_shortage,
    get_available_stock,
    get_reserved_qty,
    issue_spare_part,
)
from app.domain.state_machine import (
    check_pk02_checkout_guard,
    expire_active_waivers_on_unmount,
    grant_supervisor_waiver,
    transition_status,
)
from app.models import (
    DefectKnowledge,
    Equipment,
    IntegrationOutboxEvent,
    LocationNode,
    MaintenanceOrder,
    MaintenanceRule,
    MoldAsset,
    MoldDispatchOrder,
    MoldMovementLog,
    MoldTrialOrder,
    RepairOrder,
    ShotCountRecord,
    SpareInventoryTx,
    SparePart,
    User,
    utcnow,
)
from app.services.excel_service import (
    build_shot_template_xlsx,
    import_shots_xlsx,
    reconcile_erp_output_sku,
)

router = APIRouter(prefix="/api", tags=["operations"])


class MoveReq(BaseModel):
    mold_code: str
    target_location_code: str
    action_type: str = "MOVE"  # MOVE / RETURN / OUTSOURCE_OUT / OUTSOURCE_IN
    vendor_name: str = ""
    vendor_expected_return: Optional[str] = None
    note: str = ""


class CheckoutReq(BaseModel):
    mold_code: str
    target_location_code: str = "CRT-01-S1"
    dispatch_order_no: str = ""
    target_purpose: str = "PRODUCTION"  # PRODUCTION / PM / REPAIR / TRIAL


class MountReq(BaseModel):
    mold_code: str
    equipment_code: str
    product_code: str = ""
    dispatch_order_no: str = ""


class UnmountReq(BaseModel):
    mold_code: str
    target_location_code: str
    reason: str = "NORMAL"  # NORMAL / PM / REPAIR
    delta_shots: int = 0
    fault_symptom: str = ""


class WaiverReq(BaseModel):
    mold_code: str
    reason: str
    grace_shots: int = 1000
    hours: int = 24


class QualityFreezeReq(BaseModel):
    mold_code: str
    freeze: bool
    reason: str


class LifeExtendReq(BaseModel):
    mold_code: str
    extra_shots: int = 50000
    reason: str = "经模具工程师与QE联合评估型腔状态良好，准予延寿"


class DispatchCreateReq(BaseModel):
    mold_code: str
    target_equipment_code: str
    planned_product_code: str = ""
    exec_mode: str = "MANUAL"


class ShotEntryReq(BaseModel):
    mold_code: str
    work_date: Optional[str] = None
    shift_code: str = "DAY"
    source_type: str = "PDA"
    input_mode: str = "DELTA_SHIFT"  # DELTA_SHIFT / OUTPUT_PCS / PHYSICAL_COUNTER
    raw_value: float
    product_code: str = ""
    family_outputs: Optional[dict[str, float]] = None
    conflict_policy: str = "REJECT"
    allow_override_pk04: bool = False
    note: str = ""


class ErpReconcileReq(BaseModel):
    rows: list[dict]
    date_from: Optional[str] = None
    date_to: Optional[str] = None


class PmCompleteReq(BaseModel):
    checklist_results: list[dict]
    photo_urls: list[str]
    found_defect_transfer_repair: bool = False
    defect_symptom: str = ""


class RepairCreateReq(BaseModel):
    mold_code: str
    urgency: str = "EMERGENCY_STOP"
    symptom_desc: str


class RepairCloseReq(BaseModel):
    fault_part: str
    fault_mode: str
    root_cause: str
    corrective_action: str
    involves_spare_parts: bool = False
    involves_cavity_work: bool = False
    downtime_minutes: int = 30
    manual_major: bool = False
    photo_urls: list[str] = []


class TrialShotReq(BaseModel):
    trial_shots: int


class TrialApproveReq(BaseModel):
    role_side: str  # TECH / QE
    decision: str   # APPROVED / REJECTED
    fail_route: str = "FAIL_REPAIR"  # FAIL_REPAIR / FAIL_ECN / FAIL_REDESIGN / SCRAP
    notes: str = ""


class SpareCreateReq(BaseModel):
    part_code: str
    name: str
    spec: str = ""
    category: str = "顶针/司筒"
    location_code: str = "SP-A01"
    stock_qty: int = 10
    safety_stock: int = 5
    unit_price_cny: float = 30.0
    lead_time_days: int = 7


class SpareIssueReq(BaseModel):
    part_code: str
    qty: int
    mold_code: str
    repair_order_no: str = ""
    maintenance_order_no: str = ""
    emergency_override: bool = False
    note: str = ""


def _get_mold(db: Session, mold_code: str) -> MoldAsset:
    m = db.query(MoldAsset).filter(MoldAsset.mold_code == mold_code.strip()).first()
    if not m:
        raise HTTPException(status_code=404, detail=f"未找到模具 {mold_code}")
    return m


def _get_loc(db: Session, loc_code: str) -> LocationNode:
    loc = db.query(LocationNode).filter(LocationNode.location_code == loc_code.strip()).first()
    if not loc:
        raise HTTPException(status_code=404, detail=f"【PK-01 拦截】目标位置码 {loc_code} 不存在")
    return loc


# ---------------- Shop-Floor PDA / PAD Flows ----------------

@router.post("/ops/checkout")
def api_checkout(req: CheckoutReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mold = _get_mold(db, req.mold_code)
    guard = check_pk02_checkout_guard(db, mold, target_purpose=req.target_purpose)
    if not guard.allowed:
        raise HTTPException(status_code=409, detail=guard.message)

    target_loc = _get_loc(db, req.target_location_code)
    try:
        check_pk01_location_capacity(db, mold, target_loc)
        old_loc = db.query(LocationNode).filter(LocationNode.id == mold.current_location_id).first()
        old_status = mold.lifecycle_status
        if req.target_purpose == "PRODUCTION":
            transition_status(mold, "IN_TRANSIT")
        elif req.target_purpose == "PM":
            transition_status(mold, "IN_PM")
        elif req.target_purpose == "REPAIR":
            transition_status(mold, "IN_REPAIR")
        elif req.target_purpose == "TRIAL":
            transition_status(mold, "TRIAL")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    mold.current_location_id = target_loc.id
    mold.last_handled_by = user.full_name
    mold.last_moved_at = utcnow()

    if req.dispatch_order_no:
        dsp = db.query(MoldDispatchOrder).filter(MoldDispatchOrder.order_no == req.dispatch_order_no).first()
        if dsp:
            dsp.status = "PICKED"

    db.add(MoldMovementLog(
        org_id=mold.org_id, mold_id=mold.id, action_type="CHECKOUT",
        from_location_code=old_loc.location_code if old_loc else "",
        to_location_code=target_loc.location_code, operator=user.full_name,
        note=f"{req.target_purpose} | {guard.message}",
    ))
    write_audit(db, user, "MOLD_CHECKOUT", "MOLD", mold.mold_code, org_id=mold.org_id, before={"status": old_status}, after={"status": mold.lifecycle_status, "location": target_loc.location_code}, reason=guard.message)
    db.commit()
    return {"ok": True, "guard_level": guard.level, "message": f"出库成功（{guard.message}）", "lifecycle_status": mold.lifecycle_status}


@router.post("/ops/move")
def api_move(req: MoveReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mold = _get_mold(db, req.mold_code)
    target_loc = _get_loc(db, req.target_location_code)
    try:
        check_pk01_location_capacity(db, mold, target_loc)
        old_loc = db.query(LocationNode).filter(LocationNode.id == mold.current_location_id).first()
        old_status = mold.lifecycle_status
        if req.action_type == "RETURN" or (target_loc.node_type == "RACK_SLOT" and mold.lifecycle_status in ("IN_TRANSIT", "OUTSOURCED")):
            transition_status(mold, "IN_STORAGE")
            mold.current_equipment_id = None
            mold.vendor_name = ""
            mold.vendor_expected_return = None
        elif req.action_type == "OUTSOURCE_OUT" or target_loc.node_type == "VENDOR":
            transition_status(mold, "OUTSOURCED")
            mold.vendor_name = req.vendor_name or target_loc.name
            if req.vendor_expected_return:
                mold.vendor_expected_return = date.fromisoformat(req.vendor_expected_return)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    mold.current_location_id = target_loc.id
    mold.last_handled_by = user.full_name
    mold.last_moved_at = utcnow()
    db.add(MoldMovementLog(
        org_id=mold.org_id, mold_id=mold.id, action_type=req.action_type,
        from_location_code=old_loc.location_code if old_loc else "",
        to_location_code=target_loc.location_code, operator=user.full_name, note=req.note,
    ))
    write_audit(db, user, f"MOLD_{req.action_type}", "MOLD", mold.mold_code, org_id=mold.org_id, before={"location": old_loc.location_code if old_loc else "", "status": old_status}, after={"location": target_loc.location_code, "status": mold.lifecycle_status}, reason=req.note)
    db.commit()
    home_warn = ""
    if mold.home_location_id and target_loc.node_type == "RACK_SLOT" and target_loc.id != mold.home_location_id:
        home_node = db.query(LocationNode).filter(LocationNode.id == mold.home_location_id).first()
        home_warn = f"（提示：非默认家库位 {home_node.location_code if home_node else ''}，已按临时库位更新）"
    return {"ok": True, "message": f"双码位置绑定成功：{mold.mold_code} → {target_loc.location_code}{home_warn}"}


@router.post("/ops/mount")
def api_mount(req: MountReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mold = _get_mold(db, req.mold_code)
    eq = db.query(Equipment).filter(Equipment.equipment_code == req.equipment_code.strip()).first()
    if not eq:
        raise HTTPException(status_code=404, detail=f"未找到机台 {req.equipment_code}")

    is_trial_mount = mold.lifecycle_status == "TRIAL"
    guard = check_pk02_checkout_guard(db, mold, target_purpose="TRIAL" if is_trial_mount else "PRODUCTION")
    if not guard.allowed:
        raise HTTPException(status_code=409, detail=guard.message)

    dsp = db.query(MoldDispatchOrder).filter(MoldDispatchOrder.order_no == req.dispatch_order_no).first() if req.dispatch_order_no else None
    try:
        check_pk03_mount_compatibility(db, mold, eq, product_code=req.product_code, dispatch_order=dsp)
        if not is_trial_mount:
            if mold.lifecycle_status == "IN_STORAGE":
                transition_status(mold, "IN_TRANSIT")
            transition_status(mold, "IN_PRODUCTION")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    old_loc = db.query(LocationNode).filter(LocationNode.id == mold.current_location_id).first()
    eq_loc = db.query(LocationNode).filter(LocationNode.id == eq.location_node_id).first() if eq.location_node_id else None
    if eq_loc:
        mold.current_location_id = eq_loc.id
    mold.current_equipment_id = eq.id
    mold.mounted_at = utcnow()
    mold.last_moved_at = utcnow()
    mold.last_handled_by = user.full_name
    if dsp:
        dsp.status = "MOUNTED"

    db.add(MoldMovementLog(
        org_id=mold.org_id, mold_id=mold.id, action_type="MOUNT",
        from_location_code=old_loc.location_code if old_loc else "",
        to_location_code=eq_loc.location_code if eq_loc else eq.equipment_code,
        equipment_code=eq.equipment_code, operator=user.full_name,
        note=f"产品:{req.product_code or (dsp.planned_product_code if dsp else '默认')}",
    ))
    write_audit(db, user, "MOLD_MOUNT", "MOLD", mold.mold_code, org_id=mold.org_id, after={"equipment": eq.equipment_code, "product": req.product_code, "status": mold.lifecycle_status})
    db.commit()
    return {"ok": True, "guard_level": guard.level, "message": f"上模防错核验通过：{mold.mold_code} 已绑定至 {eq.equipment_code}"}


@router.post("/ops/unmount")
def api_unmount(req: UnmountReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mold = _get_mold(db, req.mold_code)
    target_loc = _get_loc(db, req.target_location_code)
    warnings = []

    if req.delta_shots > 0:
        try:
            out = record_shot_count(
                db=db, mold=mold, work_date=date.today(), shift_code="DAY",
                source_type="PDA", input_mode="DELTA_SHIFT", raw_value=req.delta_shots,
                recorded_by=user.full_name, conflict_policy="OVERWRITE",
                note="下模快录", trigger_kitting_fn=check_or_reserve_rule_kitting,
            )
            warnings.extend(out.warnings)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    # Expire any active supervisor waiver immediately on unmount!
    expire_active_waivers_on_unmount(db, mold.id)
    evaluate_mold_rules(db, mold, trigger_kitting_fn=check_or_reserve_rule_kitting)

    try:
        check_pk01_location_capacity(db, mold, target_loc)
        target_status = {"NORMAL": "IN_STORAGE", "PM": "PENDING_PM", "REPAIR": "PENDING_REPAIR"}.get(req.reason, "IN_STORAGE")
        if mold.lifecycle_status == "IN_PRODUCTION":
            transition_status(mold, target_status)
        else:
            mold.lifecycle_status = target_status
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    old_eq = db.query(Equipment).filter(Equipment.id == mold.current_equipment_id).first()
    mold.current_equipment_id = None
    mold.current_location_id = target_loc.id
    mold.last_moved_at = utcnow()
    mold.last_handled_by = user.full_name

    created_repair_no = ""
    if req.reason == "REPAIR":
        rep_no = f"REP-{utcnow().strftime('%Y%m%d%H%M%S')}-{mold.id}"
        db.add(RepairOrder(
            org_id=mold.org_id, order_no=rep_no, mold_id=mold.id,
            urgency="EMERGENCY_STOP", status="OPEN",
            symptom_desc=req.fault_symptom or "产线故障下模报修",
            reported_by=user.full_name,
        ))
        created_repair_no = rep_no

    db.add(MoldMovementLog(
        org_id=mold.org_id, mold_id=mold.id, action_type="UNMOUNT",
        from_location_code=old_eq.equipment_code if old_eq else "",
        to_location_code=target_loc.location_code, operator=user.full_name,
        note=f"下模原因:{req.reason} 补录模次:{req.delta_shots}",
    ))
    write_audit(db, user, "MOLD_UNMOUNT", "MOLD", mold.mold_code, org_id=mold.org_id, after={"status": mold.lifecycle_status, "location": target_loc.location_code, "overdue_locked": mold.overdue_locked})
    db.commit()
    return {
        "ok": True,
        "message": f"下模完成：{mold.mold_code} → {target_loc.location_code}" + ("（已触发超模次锁定！）" if mold.overdue_locked else ""),
        "overdue_locked": mold.overdue_locked,
        "created_repair_no": created_repair_no,
        "warnings": warnings,
    }


@router.post("/ops/waiver")
def api_grant_waiver(req: WaiverReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR"})
    mold = _get_mold(db, req.mold_code)
    try:
        w = grant_supervisor_waiver(db, mold, approved_by=f"{user.full_name}({user.username})", reason=req.reason, grace_shots=req.grace_shots, hours=req.hours)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    write_audit(db, user, "SUPERVISOR_WAIVER", "MOLD", mold.mold_code, org_id=mold.org_id, after={"waiver_id": w.id, "grace_shots": w.grace_shots, "expires_at": w.expires_at.isoformat()}, reason=req.reason)
    db.commit()
    return {"ok": True, "waiver_id": w.id, "message": f"已批准特批放行（宽限 {w.grace_shots} 次，截止 {w.expires_at.strftime('%m-%d %H:%M')}）"}


@router.post("/ops/quality-freeze")
def api_quality_freeze(req: QualityFreezeReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "QE"})
    mold = _get_mold(db, req.mold_code)
    old = {"quality_frozen": mold.quality_frozen, "overdue_locked": mold.overdue_locked}
    mold.quality_frozen = req.freeze
    mold.quality_freeze_reason = req.reason if req.freeze else ""
    mold.version += 1
    write_audit(db, user, "QE_QUALITY_FREEZE" if req.freeze else "QE_QUALITY_UNFREEZE", "MOLD", mold.mold_code, org_id=mold.org_id, before=old, after={"quality_frozen": mold.quality_frozen, "overdue_locked": mold.overdue_locked}, reason=req.reason)
    db.commit()
    return {"ok": True, "quality_frozen": mold.quality_frozen, "overdue_locked": mold.overdue_locked}


@router.post("/ops/life-extend")
def api_life_extend(req: LifeExtendReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR", "QE"})
    mold = _get_mold(db, req.mold_code)
    old_life = mold.design_life_shots
    mold.design_life_shots += max(10000, req.extra_shots)
    mold.life_expired_locked = mold.total_shots >= mold.design_life_shots
    write_audit(db, user, "MOLD_LIFE_EXTEND", "MOLD", mold.mold_code, org_id=mold.org_id, before={"design_life_shots": old_life}, after={"design_life_shots": mold.design_life_shots, "life_expired_locked": mold.life_expired_locked}, reason=req.reason)
    db.commit()
    return {"ok": True, "design_life_shots": mold.design_life_shots, "life_expired_locked": mold.life_expired_locked}


# ---------------- Dispatch Orders ----------------

@router.get("/dispatch-orders")
def api_list_dispatch(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    rows = db.query(MoldDispatchOrder).filter(MoldDispatchOrder.org_id == active_org).order_by(MoldDispatchOrder.id.desc()).limit(50).all()
    out = []
    for d in rows:
        m = db.query(MoldAsset).filter(MoldAsset.id == d.mold_id).first()
        e = db.query(Equipment).filter(Equipment.id == d.target_equipment_id).first()
        out.append({
            "id": d.id, "order_no": d.order_no, "mold_code": m.mold_code if m else "",
            "target_equipment_code": e.equipment_code if e else "",
            "planned_product_code": d.planned_product_code, "exec_mode": d.exec_mode,
            "status": d.status, "created_by": d.created_by, "created_at": d.created_at.strftime("%m-%d %H:%M"),
        })
    return out


@router.post("/dispatch-orders")
def api_create_dispatch(req: DispatchCreateReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "PMC", "SUPERVISOR", "WAREHOUSE"})
    mold = _get_mold(db, req.mold_code)
    eq = db.query(Equipment).filter(Equipment.equipment_code == req.target_equipment_code.strip()).first()
    if not eq:
        raise HTTPException(status_code=404, detail="目标机台不存在")
    ono = f"DSP-{utcnow().strftime('%Y%m%d%H%M%S')}-{mold.id}"
    # NOTE: PLANNED dispatch order does NOT change physical lifecycle_status until PDA pick!
    d = MoldDispatchOrder(
        org_id=mold.org_id, order_no=ono, mold_id=mold.id,
        target_equipment_id=eq.id, planned_product_code=req.planned_product_code.strip(),
        exec_mode=req.exec_mode, status="PLANNED", created_by=user.full_name,
    )
    db.add(d)
    db.commit()
    return {"ok": True, "order_no": ono, "mold_status_unchanged": mold.lifecycle_status}


# ---------------- Shot Counts, Excel & ERP Reconciliation ----------------

@router.get("/shots")
def api_list_shots(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    rows = db.query(ShotCountRecord).filter(ShotCountRecord.org_id == active_org).order_by(ShotCountRecord.id.desc()).limit(60).all()
    out = []
    for r in rows:
        m = db.query(MoldAsset).filter(MoldAsset.id == r.mold_id).first()
        out.append({
            "id": r.id, "mold_code": m.mold_code if m else "", "work_date": r.work_date.isoformat(),
            "shift_code": r.shift_code, "source_type": r.source_type, "input_mode": r.input_mode,
            "raw_input_value": r.raw_input_value, "delta_shots": r.delta_shots,
            "total_shots_after": r.total_shots_after, "product_code": r.product_code,
            "recorded_by": r.recorded_by, "note": r.note,
        })
    return out


@router.post("/shots/record")
def api_record_shot(req: ShotEntryReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mold = _get_mold(db, req.mold_code)
    wdate = date.fromisoformat(req.work_date) if req.work_date else date.today()
    if req.allow_override_pk04:
        require_roles(user, {"ADMIN", "SUPERVISOR"})
    try:
        out = record_shot_count(
            db=db, mold=mold, work_date=wdate, shift_code=req.shift_code,
            source_type=req.source_type, input_mode=req.input_mode, raw_value=req.raw_value,
            recorded_by=user.full_name, product_code=req.product_code,
            family_outputs=req.family_outputs, conflict_policy=req.conflict_policy,
            allow_override_pk04=req.allow_override_pk04, note=req.note,
            trigger_kitting_fn=check_or_reserve_rule_kitting,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    write_audit(db, user, "SHOT_RECORD", "MOLD", mold.mold_code, org_id=mold.org_id, after={"delta": out.record.delta_shots, "total": mold.total_shots, "overdue_locked": mold.overdue_locked}, reason=req.note)
    db.commit()
    return {
        "ok": True,
        "delta_shots": out.record.delta_shots,
        "total_shots": mold.total_shots,
        "overdue_locked": mold.overdue_locked,
        "warnings": out.warnings,
        "triggered_alerts": out.triggered_alerts,
    }


@router.get("/shots/template.xlsx")
def api_shot_template():
    data = build_shot_template_xlsx()
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=mold_shot_import_template.xlsx"},
    )


@router.post("/shots/import-xlsx")
async def api_import_shots_xlsx(
    request: Request,
    file: UploadFile = File(...),
    conflict_policy: str = Form("REJECT"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    active_org = get_active_org(request, user)
    content = await file.read()
    res = import_shots_xlsx(db, active_org, content, operator=user.full_name, conflict_policy=conflict_policy)
    write_audit(db, user, "SHOT_EXCEL_IMPORT", "BATCH", res["batch_id"], org_id=active_org, after={"imported": res["imported_count"], "errors": res["error_count"]})
    db.commit()
    return res


@router.post("/erp/reconcile")
def api_erp_reconcile(req: ErpReconcileReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    d_from = date.fromisoformat(req.date_from) if req.date_from else None
    d_to = date.fromisoformat(req.date_to) if req.date_to else None
    return reconcile_erp_output_sku(db, active_org, req.rows, date_from=d_from, date_to=d_to)


# ---------------- PM Orders (PK-07 & Night-Shift Fast Release) ----------------

@router.get("/pm-orders")
def api_list_pm(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    rows = db.query(MaintenanceOrder).filter(MaintenanceOrder.org_id == active_org).order_by(MaintenanceOrder.id.desc()).limit(50).all()
    out = []
    for p in rows:
        m = db.query(MoldAsset).filter(MoldAsset.id == p.mold_id).first()
        r = db.query(MaintenanceRule).filter(MaintenanceRule.id == p.rule_id).first()
        out.append({
            "id": p.id, "order_no": p.order_no, "mold_code": m.mold_code if m else "",
            "mold_name": m.name if m else "", "rule_name": r.rule_name if r else "常规保养",
            "tier_level": p.tier_level, "order_type": p.order_type, "status": p.status,
            "kitting_status": p.kitting_status, "assigned_to": p.assigned_to,
            "qa_review_status": p.qa_review_status,
            "checklist_template": r.checklist_items if r else [],
            "created_at": p.created_at.strftime("%m-%d %H:%M"),
        })
    return out


@router.post("/pm-orders/{order_id}/start")
def api_start_pm(order_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    pm = db.query(MaintenanceOrder).filter(MaintenanceOrder.id == order_id).first()
    if not pm:
        raise HTTPException(status_code=404, detail="保养单不存在")
    mold = db.query(MoldAsset).filter(MoldAsset.id == pm.mold_id).first()
    pm.status = "IN_PROGRESS"
    pm.assigned_to = user.full_name
    pm.started_at = utcnow()
    if mold and mold.lifecycle_status in ("IN_STORAGE", "PENDING_PM", "IN_TRANSIT"):
        mold.lifecycle_status = "IN_PM"
    db.commit()
    return {"ok": True, "order_no": pm.order_no, "status": pm.status}


@router.post("/pm-orders/{order_id}/complete")
def api_complete_pm(order_id: int, req: PmCompleteReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    pm = db.query(MaintenanceOrder).filter(MaintenanceOrder.id == order_id).first()
    if not pm:
        raise HTTPException(status_code=404, detail="保养单不存在")
    mold = db.query(MoldAsset).filter(MoldAsset.id == pm.mold_id).first()
    rule = db.query(MaintenanceRule).filter(MaintenanceRule.id == pm.rule_id).first()

    if req.found_defect_transfer_repair:
        pm.status = "CLOSED"
        rep_no = f"REP-{utcnow().strftime('%Y%m%d%H%M%S')}-{mold.id}"
        db.add(RepairOrder(org_id=mold.org_id, order_no=rep_no, mold_id=mold.id, urgency="NORMAL", status="OPEN", symptom_desc=req.defect_symptom or "保养拆检发现故障转维修", reported_by=user.full_name))
        mold.lifecycle_status = "PENDING_REPAIR"
        db.commit()
        return {"ok": True, "transferred_repair_no": rep_no, "message": f"保养拆检发现故障，已转建维修单 {rep_no}"}

    try:
        check_pk07_pm_completion(pm, req.checklist_results, req.photo_urls)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    pm.checklist_results = req.checklist_results
    pm.photo_urls = req.photo_urls
    pm.completed_at = utcnow()

    # Night-shift operable rule: tier_level == 1 (routine minor PM) releases immediately + 24h async supervisor review!
    # tier_level >= 2 (major overhaul) requires synchronous supervisor approval before resetting shots & releasing!
    if pm.tier_level <= 1:
        pm.status = "COMPLETED_ASYNC_REVIEW"
        pm.qa_review_status = "PENDING"
        reset_rules_after_pm(mold, rule)
        if mold.lifecycle_status in ("IN_PM", "PENDING_PM", "IN_STORAGE"):
            mold.lifecycle_status = "IN_STORAGE"
            if mold.home_location_id:
                mold.current_location_id = mold.home_location_id
        msg = "常规小保已完成：周期模次已归零并即刻放行回库（已推主管 24h 内异步复核）"
    else:
        pm.status = "PENDING_SYNC_APPROVAL"
        pm.qa_review_status = "PENDING"
        msg = "大保点检已提交，等待模具主管同步验收通过后归零周期模次（将同步覆盖清零下级小保）"

    write_audit(db, user, "PM_COMPLETE", "MAINTENANCE_ORDER", pm.order_no, org_id=pm.org_id, after={"status": pm.status, "overdue_locked": mold.overdue_locked})
    db.commit()
    return {"ok": True, "status": pm.status, "overdue_locked": mold.overdue_locked, "message": msg}


@router.post("/pm-orders/{order_id}/approve")
def api_approve_pm(order_id: int, decision: str = "APPROVED", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR"})
    pm = db.query(MaintenanceOrder).filter(MaintenanceOrder.id == order_id).first()
    if not pm:
        raise HTTPException(status_code=404, detail="保养单不存在")
    mold = db.query(MoldAsset).filter(MoldAsset.id == pm.mold_id).first()
    rule = db.query(MaintenanceRule).filter(MaintenanceRule.id == pm.rule_id).first()

    pm.qa_review_status = decision
    pm.qa_reviewer = user.full_name
    if decision == "APPROVED":
        if pm.status == "PENDING_SYNC_APPROVAL":
            reset_rules_after_pm(mold, rule)
            if mold.lifecycle_status in ("IN_PM", "PENDING_PM"):
                mold.lifecycle_status = "IN_STORAGE"
        pm.status = "CLOSED"
    else:
        pm.status = "REJECTED"
    write_audit(db, user, f"PM_QA_{decision}", "MAINTENANCE_ORDER", pm.order_no, org_id=pm.org_id)
    db.commit()
    return {"ok": True, "status": pm.status, "overdue_locked": mold.overdue_locked}


# ---------------- Repair Orders (PK-08, Night-Shift Fast Release, KB Index, PK-09 Auto LL) ----------------

@router.get("/repairs")
def api_list_repairs(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    rows = db.query(RepairOrder).filter(RepairOrder.org_id == active_org).order_by(RepairOrder.id.desc()).limit(60).all()
    out = []
    for r in rows:
        m = db.query(MoldAsset).filter(MoldAsset.id == r.mold_id).first()
        out.append({
            "id": r.id, "order_no": r.order_no, "mold_code": m.mold_code if m else "",
            "mold_name": m.name if m else "", "process_type": m.process_type if m else "",
            "material": (m.process_attrs or {}).get("material", "") if m else "",
            "urgency": r.urgency, "status": r.status, "symptom_desc": r.symptom_desc,
            "reported_by": r.reported_by, "assigned_to": r.assigned_to,
            "fault_part": r.fault_part, "fault_mode": r.fault_mode, "root_cause": r.root_cause,
            "corrective_action": r.corrective_action, "is_major_repair": r.is_major_repair,
            "downtime_minutes": r.downtime_minutes, "spare_cost_cny": r.spare_cost_cny,
            "qa_review_status": r.qa_review_status, "created_at": r.created_at.strftime("%m-%d %H:%M"),
        })
    return out


@router.post("/repairs")
def api_create_repair(req: RepairCreateReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mold = _get_mold(db, req.mold_code)
    rep_no = f"REP-{utcnow().strftime('%Y%m%d%H%M%S')}-{mold.id}"
    rep = RepairOrder(
        org_id=mold.org_id, order_no=rep_no, mold_id=mold.id,
        urgency=req.urgency, status="IN_PROGRESS",
        symptom_desc=req.symptom_desc.strip(), reported_by=user.full_name,
        assigned_to=user.full_name,
    )
    db.add(rep)
    if mold.lifecycle_status not in ("SCRAPPED",):
        mold.lifecycle_status = "IN_REPAIR"
        mold.current_equipment_id = None
    write_audit(db, user, "REPAIR_CREATE", "REPAIR_ORDER", rep_no, org_id=mold.org_id, after={"mold_code": mold.mold_code, "urgency": req.urgency})
    db.commit()
    return {"ok": True, "id": rep.id, "order_no": rep_no}


@router.post("/repairs/{repair_id}/close")
def api_close_repair(repair_id: int, req: RepairCloseReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rep = db.query(RepairOrder).filter(RepairOrder.id == repair_id).first()
    if not rep:
        raise HTTPException(status_code=404, detail="维修单不存在")
    mold = db.query(MoldAsset).filter(MoldAsset.id == rep.mold_id).first()

    try:
        is_major = check_pk08_repair_closure(
            db, rep, req.fault_part, req.fault_mode, req.root_cause, req.corrective_action,
            req.involves_spare_parts, req.involves_cavity_work, req.downtime_minutes, req.manual_major,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    rep.fault_part = req.fault_part.strip()
    rep.fault_mode = req.fault_mode.strip()
    rep.root_cause = req.root_cause.strip()
    rep.corrective_action = req.corrective_action.strip()
    rep.involves_spare_parts = req.involves_spare_parts
    rep.involves_cavity_work = req.involves_cavity_work
    rep.downtime_minutes = req.downtime_minutes
    rep.photo_urls = req.photo_urls
    rep.closed_at = utcnow()

    # Auto-index into Defect Knowledge Base with vector
    mat = (mold.process_attrs or {}).get("material", "")
    summary = f"{mold.process_type} {mat} {rep.fault_part} {rep.fault_mode} {rep.root_cause} {rep.corrective_action}"
    txs = db.query(SpareInventoryTx).filter(SpareInventoryTx.repair_order_id == rep.id).all()
    spares_used = []
    for tx in txs:
        sp = db.query(SparePart).filter(SparePart.id == tx.spare_part_id).first()
        if sp:
            spares_used.append(f"{sp.part_code} {sp.name} ×{abs(tx.qty_delta)}")
    db.add(DefectKnowledge(
        org_id=mold.org_id, source_repair_id=rep.id, mold_code=mold.mold_code,
        process_type=mold.process_type, material_tag=mat,
        fault_part=rep.fault_part, fault_mode=rep.fault_mode,
        root_cause=rep.root_cause, corrective_action=rep.corrective_action,
        recommended_spares=spares_used, avg_fix_minutes=max(10, rep.downtime_minutes),
        summary_text=summary, embedding_vec=embed_text(summary),
    ))

    # PK-09 Repeat / Major auto-LL trigger
    auto_ll = evaluate_pk09_auto_ll_trigger(db, mold, rep)

    created_trial_no = ""
    if is_major:
        rep.status = "PENDING_SYNC_APPROVAL"
        if req.involves_cavity_work:
            mold.lifecycle_status = "TRIAL"
            trl_no = f"TRL-{utcnow().strftime('%Y%m%d%H%M%S')}-{mold.id}"
            db.add(MoldTrialOrder(
                org_id=mold.org_id, trial_no=trl_no, mold_id=mold.id, trial_round=1,
                source_type="MAJOR_REPAIR", deferred_dfm_items=[f"验证型腔修模后首件尺寸（关联 {rep.order_no}）"],
                notes=f"由重大修模单 {rep.order_no} 自动转入试模验证",
            ))
            created_trial_no = trl_no
        msg = "重大修模已提交（触发同步强审" + (f"并自动转入试模单 {created_trial_no}" if created_trial_no else "") + "）"
    else:
        rep.status = "COMPLETED_ASYNC_REVIEW"
        # NOTE: Orthogonal locks (overdue_locked / quality_frozen) remain untouched!
        mold.lifecycle_status = "IN_STORAGE"
        if mold.home_location_id:
            mold.current_location_id = mold.home_location_id
        msg = "常规维修四元组结单成功：已入知识库并即刻放行回库（推主管 24h 内异步复核）"

    write_audit(db, user, "REPAIR_CLOSE", "REPAIR_ORDER", rep.order_no, org_id=rep.org_id, after={"is_major": is_major, "status": rep.status, "auto_ll": auto_ll.ll_code if auto_ll else None})
    db.commit()
    return {
        "ok": True, "is_major_repair": is_major, "status": rep.status,
        "auto_ll_code": auto_ll.ll_code if auto_ll else None,
        "created_trial_no": created_trial_no, "message": msg,
    }


@router.post("/repairs/{repair_id}/approve")
def api_approve_repair(repair_id: int, decision: str = "APPROVED", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR"})
    rep = db.query(RepairOrder).filter(RepairOrder.id == repair_id).first()
    if not rep:
        raise HTTPException(status_code=404, detail="维修单不存在")
    mold = db.query(MoldAsset).filter(MoldAsset.id == rep.mold_id).first()
    rep.qa_review_status = decision
    rep.qa_reviewer = user.full_name
    if decision == "APPROVED":
        if rep.status == "PENDING_SYNC_APPROVAL" and mold.lifecycle_status == "IN_REPAIR":
            mold.lifecycle_status = "IN_STORAGE"
        rep.status = "CLOSED"
    else:
        rep.status = "REJECTED"
    write_audit(db, user, f"REPAIR_QA_{decision}", "REPAIR_ORDER", rep.order_no, org_id=rep.org_id)
    db.commit()
    return {"ok": True, "status": rep.status}


# ---------------- Trial Orders (T1 / T2 / T3) ----------------

@router.get("/trials")
def api_list_trials(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    rows = db.query(MoldTrialOrder).filter(MoldTrialOrder.org_id == active_org).order_by(MoldTrialOrder.id.desc()).all()
    out = []
    for t in rows:
        m = db.query(MoldAsset).filter(MoldAsset.id == t.mold_id).first()
        out.append({
            "id": t.id, "trial_no": t.trial_no, "mold_code": m.mold_code if m else "",
            "mold_name": m.name if m else "", "trial_round": t.trial_round,
            "source_type": t.source_type, "deferred_dfm_items": t.deferred_dfm_items or [],
            "trial_shots_logged": t.trial_shots_logged,
            "tech_approval_status": t.tech_approval_status, "tech_approver": t.tech_approver,
            "qe_approval_status": t.qe_approval_status, "qe_approver": t.qe_approver,
            "result": t.result, "notes": t.notes,
        })
    return out


@router.post("/trials/{trial_id}/record-shots")
def api_trial_record_shots(trial_id: int, req: TrialShotReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tr = db.query(MoldTrialOrder).filter(MoldTrialOrder.id == trial_id).first()
    if not tr:
        raise HTTPException(status_code=404, detail="试模单不存在")
    mold = db.query(MoldAsset).filter(MoldAsset.id == tr.mold_id).first()
    # Trial shots count toward total_shots, NOT toward production PM cycle!
    record_shot_count(
        db=db, mold=mold, work_date=date.today(), shift_code="DAY",
        source_type="TRIAL", input_mode="DELTA_SHIFT", raw_value=req.trial_shots,
        recorded_by=user.full_name, counts_toward_pm_cycle=False,
        note=f"T{tr.trial_round} 试模记次（只计总寿命不计保养周期）",
    )
    tr.trial_shots_logged += req.trial_shots
    db.commit()
    return {"ok": True, "trial_shots_logged": tr.trial_shots_logged, "mold_total_shots": mold.total_shots}


@router.post("/trials/{trial_id}/approve")
def api_trial_approve(trial_id: int, req: TrialApproveReq, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tr = db.query(MoldTrialOrder).filter(MoldTrialOrder.id == trial_id).first()
    if not tr:
        raise HTTPException(status_code=404, detail="试模单不存在")
    mold = db.query(MoldAsset).filter(MoldAsset.id == tr.mold_id).first()

    if req.role_side == "TECH":
        require_roles(user, {"ADMIN", "SUPERVISOR", "DESIGNER"})
        tr.tech_approval_status = req.decision
        tr.tech_approver = user.full_name
    else:
        require_roles(user, {"ADMIN", "QE"})
        tr.qe_approval_status = req.decision
        tr.qe_approver = user.full_name

    if req.notes:
        tr.notes = f"{tr.notes}\n[{req.role_side}:{user.full_name}] {req.notes}".strip()

    if req.decision == "REJECTED":
        tr.result = req.fail_route
        route_map = {"FAIL_REPAIR": "IN_REPAIR", "FAIL_ECN": "ECN", "FAIL_REDESIGN": "DESIGN_REVIEW", "SCRAP": "SCRAPPED"}
        mold.lifecycle_status = route_map.get(req.fail_route, "IN_REPAIR")
        if req.fail_route != "SCRAP":
            # Auto-spawn next trial round T+1 when re-entered
            next_tr = MoldTrialOrder(
                org_id=tr.org_id, trial_no=f"{tr.trial_no}-T{tr.trial_round + 1}",
                mold_id=tr.mold_id, trial_round=tr.trial_round + 1, source_type=tr.source_type,
                deferred_dfm_items=tr.deferred_dfm_items, notes=f"由 T{tr.trial_round} 不合格打回自动生成",
            )
            db.add(next_tr)
    elif tr.tech_approval_status == "APPROVED" and tr.qe_approval_status == "APPROVED":
        tr.result = "PASS"
        mold.lifecycle_status = "IN_STORAGE"
        if mold.home_location_id:
            mold.current_location_id = mold.home_location_id

    write_audit(db, user, f"TRIAL_{req.role_side}_{req.decision}", "MOLD_TRIAL", tr.trial_no, org_id=tr.org_id, after={"result": tr.result, "mold_status": mold.lifecycle_status})
    db.commit()
    return {"ok": True, "result": tr.result, "mold_status": mold.lifecycle_status}


# ---------------- Spare Parts & Emergency Override ----------------

@router.get("/spares")
def api_list_spares(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    parts = db.query(SparePart).filter(SparePart.org_id == active_org).order_by(SparePart.part_code).all()
    return [
        {
            "id": p.id, "part_code": p.part_code, "name": p.name, "spec": p.spec,
            "category": p.category, "location_code": p.location_code,
            "stock_qty": p.stock_qty, "reserved_qty": get_reserved_qty(db, p.id),
            "available_qty": get_available_stock(db, p),
            "safety_stock": p.safety_stock, "unit_price_cny": p.unit_price_cny,
            "lead_time_days": p.lead_time_days,
        }
        for p in parts
    ]


@router.post("/spares")
def api_create_spare(req: SpareCreateReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "WAREHOUSE", "SUPERVISOR"})
    active_org = get_active_org(request, user)
    if db.query(SparePart).filter(SparePart.part_code == req.part_code.strip()).first():
        raise HTTPException(status_code=400, detail="备件编码已存在")
    p = SparePart(org_id=active_org, **req.model_dump())
    db.add(p)
    db.commit()
    return {"ok": True, "part_code": p.part_code}


@router.post("/spares/issue")
def api_issue_spare(req: SpareIssueReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    part = db.query(SparePart).filter(SparePart.part_code == req.part_code.strip()).first()
    if not part:
        raise HTTPException(status_code=404, detail=f"备件 {req.part_code} 不存在")
    mold = _get_mold(db, req.mold_code)
    rep = db.query(RepairOrder).filter(RepairOrder.order_no == req.repair_order_no).first() if req.repair_order_no else None
    pm = db.query(MaintenanceOrder).filter(MaintenanceOrder.order_no == req.maintenance_order_no).first() if req.maintenance_order_no else None
    try:
        res = issue_spare_part(
            db, part, req.qty, operator=user.full_name, mold=mold,
            repair_order=rep, maintenance_order=pm, emergency_override=req.emergency_override, note=req.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    write_audit(db, user, "SPARE_ISSUE_OVERRIDE" if res["used_emergency_override"] else "SPARE_ISSUE", "SPARE_PART", part.part_code, org_id=part.org_id, after=res, reason=req.note)
    db.commit()
    return {"ok": True, **res}


@router.get("/spares/shortages-14d")
def api_spare_shortages(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    return compute_14day_net_shortage(db, active_org)


@router.post("/spares/export-oa-pr")
def api_export_oa_pr(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """生成企业 OA 备件请购草稿事件，写入 Outbox 审计。"""
    active_org = get_active_org(request, user)
    shortages = [s for s in compute_14day_net_shortage(db, active_org) if s["net_shortage"] > 0]
    ev = IntegrationOutboxEvent(
        org_id=active_org, target_system="OA", event_type="SEEYON_PR_DRAFT",
        payload={"operator": user.full_name, "items": shortages}, status="SIMULATED",
    )
    db.add(ev)
    write_audit(db, user, "OA_PR_PUSH", "SPARE_PR", f"PR-{utcnow().strftime('%Y%m%d%H%M')}", org_id=active_org, after={"item_count": len(shortages)})
    db.commit()
    return {"ok": True, "outbox_id": ev.id, "item_count": len(shortages), "message": f"已生成企业 OA 请购单草稿（含 {len(shortages)} 项缺口备件）"}
