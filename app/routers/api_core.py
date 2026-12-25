from __future__ import annotations

from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import (
    authenticate_user,
    create_session_token,
    get_active_org,
    get_current_user,
    require_roles,
    write_audit,
)
from app.config import SESSION_COOKIE_NAME, SESSION_MAX_AGE
from app.db import get_db
from app.domain.poka_yoke import scan_pk05_and_lost_molds
from app.domain.spare_service import compute_14day_net_shortage
from app.domain.state_machine import STATUS_LABELS, get_active_waiver, is_hard_lock_enabled
from app.models import (
    AlertNotification,
    AuditLog,
    Equipment,
    LessonLearned,
    LocationNode,
    MaintenanceOrder,
    MaintenanceRule,
    MoldAsset,
    MoldProductMap,
    MoldTrialOrder,
    OrgUnit,
    RepairOrder,
    SystemSetting,
    User,
    utcnow,
)
from app.services.excel_service import export_scheduling_capacity_xlsx
from app.services.qr_watermark import generate_qr_svg, render_watermarked_preview_png

router = APIRouter(prefix="/api", tags=["core"])


class LoginReq(BaseModel):
    username: str
    password: str


class SwitchOrgReq(BaseModel):
    org_id: str


class CreateMoldReq(BaseModel):
    mold_code: str
    name: str
    asset_category: str = "MOLD"
    process_type: str = "INJECTION"
    cavity_mode: str = "SINGLE"
    customer_project: str = ""
    owner_engineer: str = ""
    weight_kg: float = 45.0
    std_cycle_time_sec: float = 24.0
    changeover_minutes: int = 35
    max_shots_per_hour: int = 180
    design_life_shots: int = 500000
    home_location_code: str = ""
    product_code: str = ""
    product_name: str = ""
    design_cavities: int = 4
    active_cavities: int = 4
    cycle_shots: int = 30000
    warn_l1_shots: int = 25000
    warn_l2_shots: int = 28000
    cycle_days: int = 0
    trigger_mode: str = "SHOT"
    material: str = "PA66+30%GF"
    gate_type: str = "点浇口"


class SealedCavityReq(BaseModel):
    product_code: str
    active_cavities: int
    reason: str = ""


class ToggleSettingReq(BaseModel):
    key: str
    value: str


@router.post("/auth/login")
def api_login(req: LoginReq, request: Request, response: Response, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else ""
    user = authenticate_user(db, req.username, req.password, client_ip=ip)
    token = create_session_token(user, active_org=user.org_id)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_MAX_AGE,
    )
    return {
        "ok": True,
        "user": {
            "username": user.username,
            "full_name": user.full_name,
            "employee_no": user.employee_no,
            "org_id": user.org_id,
            "roles": user.roles,
        },
    }


@router.post("/auth/logout")
def api_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"ok": True}


@router.get("/auth/me")
def api_me(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    org = db.query(OrgUnit).filter(OrgUnit.org_id == active_org).first()
    return {
        "username": user.username,
        "full_name": user.full_name,
        "employee_no": user.employee_no,
        "home_org_id": user.org_id,
        "active_org_id": active_org,
        "active_org_name": org.org_name if org else active_org,
        "roles": user.roles,
    }


@router.post("/auth/switch-org")
def api_switch_org(req: SwitchOrgReq, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    org = db.query(OrgUnit).filter(OrgUnit.org_id == req.org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="目标组织不存在")
    token = create_session_token(user, active_org=org.org_id)
    response.set_cookie(key=SESSION_COOKIE_NAME, value=token, httponly=True, samesite="lax", max_age=SESSION_MAX_AGE)
    return {"ok": True, "active_org_id": org.org_id, "active_org_name": org.org_name}


@router.get("/orgs")
def api_list_orgs(db: Session = Depends(get_db)):
    return [
        {
            "org_id": o.org_id,
            "org_name": o.org_name,
            "division": o.division,
            "notify_channel": o.notify_channel,
            "has_mes": o.has_mes,
            "mes_mode": o.mes_mode,
        }
        for o in db.query(OrgUnit).all()
    ]


@router.get("/settings")
def api_settings(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return [{"key": s.key, "value": s.value, "description": s.description} for s in db.query(SystemSetting).all()]


@router.post("/settings/update")
def api_update_setting(req: ToggleSettingReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR"})
    s = db.query(SystemSetting).filter(SystemSetting.key == req.key).first()
    old_val = s.value if s else None
    if s:
        s.value = req.value
    else:
        db.add(SystemSetting(key=req.key, value=req.value))
    write_audit(db, user, "SETTING_UPDATE", "SYSTEM_SETTING", req.key, before={"value": old_val}, after={"value": req.value}, client_ip=request.client.host if request.client else "")
    db.commit()
    return {"ok": True, "key": req.key, "value": req.value}


def _serialize_mold(db: Session, m: MoldAsset) -> dict:
    cur_loc = db.query(LocationNode).filter(LocationNode.id == m.current_location_id).first()
    home_loc = db.query(LocationNode).filter(LocationNode.id == m.home_location_id).first()
    eq = db.query(Equipment).filter(Equipment.id == m.current_equipment_id).first()
    waiver = get_active_waiver(db, m.id)

    rules_out = []
    highest_alert = "NORMAL"
    rank = {"NORMAL": 0, "YELLOW": 1, "ORANGE": 2, "RED": 3}
    for r in m.rules:
        if rank.get(r.alert_level, 0) > rank.get(highest_alert, 0):
            highest_alert = r.alert_level
        pct = round(min(150.0, (r.current_cycle_shots / r.cycle_shots) * 100), 1) if r.cycle_shots > 0 else 0.0
        rules_out.append({
            "id": r.id,
            "rule_name": r.rule_name,
            "tier_level": r.tier_level,
            "trigger_mode": r.trigger_mode,
            "time_basis": r.time_basis,
            "cycle_shots": r.cycle_shots,
            "warn_l1_shots": r.warn_l1_shots,
            "warn_l2_shots": r.warn_l2_shots,
            "cycle_days": r.cycle_days,
            "current_cycle_shots": r.current_cycle_shots,
            "progress_pct": pct,
            "alert_level": r.alert_level,
            "lock_on_overdue": r.lock_on_overdue,
            "waiver_count_in_cycle": r.waiver_count_in_cycle,
            "checklist_items": r.checklist_items or [],
        })

    return {
        "id": m.id,
        "org_id": m.org_id,
        "mold_code": m.mold_code,
        "name": m.name,
        "asset_category": m.asset_category,
        "process_type": m.process_type,
        "cavity_mode": m.cavity_mode,
        "customer_project": m.customer_project,
        "owner_engineer": m.owner_engineer,
        "weight_kg": m.weight_kg,
        "std_cycle_time_sec": m.std_cycle_time_sec,
        "changeover_minutes": m.changeover_minutes,
        "max_shots_per_hour": m.max_shots_per_hour,
        "compatible_equipment_codes": m.compatible_equipment_codes or [],
        "lifecycle_status": m.lifecycle_status,
        "lifecycle_label": STATUS_LABELS.get(m.lifecycle_status, m.lifecycle_status),
        "overdue_locked": m.overdue_locked,
        "life_expired_locked": m.life_expired_locked,
        "quality_frozen": m.quality_frozen,
        "quality_freeze_reason": m.quality_freeze_reason,
        "active_waiver": {
            "id": waiver.id,
            "approved_by": waiver.approved_by,
            "remaining_shots": waiver.grace_shots - waiver.shots_used,
            "expires_at": waiver.expires_at.strftime("%Y-%m-%d %H:%M"),
            "reason": waiver.reason,
        } if waiver else None,
        "home_location_code": home_loc.location_code if home_loc else "",
        "current_location_code": cur_loc.location_code if cur_loc else "",
        "current_location_name": cur_loc.name if cur_loc else "",
        "current_equipment_code": eq.equipment_code if eq else "",
        "last_handled_by": m.last_handled_by,
        "last_moved_at": m.last_moved_at.strftime("%Y-%m-%d %H:%M") if m.last_moved_at else "",
        "vendor_name": m.vendor_name,
        "vendor_expected_return": m.vendor_expected_return.isoformat() if m.vendor_expected_return else "",
        "total_shots": m.total_shots,
        "design_life_shots": m.design_life_shots,
        "process_attrs": m.process_attrs or {},
        "highest_alert": highest_alert,
        "products": [
            {
                "product_code": p.product_code,
                "product_name": p.product_name,
                "design_cavities": p.design_cavities,
                "active_cavities": p.active_cavities,
                "is_primary_for_family": p.is_primary_for_family,
            }
            for p in m.products
        ],
        "rules": rules_out,
    }


@router.get("/dashboard/summary")
def api_dashboard_summary(request: Request, org_id: Optional[str] = None, db: Session = Depends(get_db)):
    # Allow TV screen (/screen) read-only access with explicit org_id
    active_org = org_id or getattr(request.state, "active_org", None) or "ORG-PLT-A"
    molds = db.query(MoldAsset).filter(MoldAsset.org_id == active_org).all()
    serialized = [_serialize_mold(db, m) for m in molds]

    alert_queue = []
    for sm in serialized:
        for r in sm["rules"]:
            if r["alert_level"] in ("RED", "ORANGE", "YELLOW"):
                pm = (
                    db.query(MaintenanceOrder)
                    .filter(MaintenanceOrder.mold_id == sm["id"], MaintenanceOrder.rule_id == r["id"], MaintenanceOrder.status.in_(["PENDING", "IN_PROGRESS"]))
                    .first()
                )
                alert_queue.append({
                    "mold_code": sm["mold_code"],
                    "name": sm["name"],
                    "process_type": sm["process_type"],
                    "rule_name": r["rule_name"],
                    "trigger_mode": r["trigger_mode"],
                    "cycle_days": r["cycle_days"],
                    "alert_level": r["alert_level"],
                    "current_cycle_shots": r["current_cycle_shots"],
                    "cycle_shots": r["cycle_shots"],
                    "progress_pct": r["progress_pct"] if r["cycle_shots"] > 0 else (100 if r["alert_level"] == "RED" else 90),
                    "location": sm["current_location_code"],
                    "lifecycle_label": sm["lifecycle_label"],
                    "overdue_locked": sm["overdue_locked"],
                    "quality_frozen": sm["quality_frozen"],
                    "active_waiver": sm["active_waiver"],
                    "kitting_status": pm.kitting_status if pm else "OK",
                })
    order = {"RED": 0, "ORANGE": 1, "YELLOW": 2}
    alert_queue.sort(key=lambda x: (order.get(x["alert_level"], 9), -x["progress_pct"]))

    # Active shop-floor tasks (repairs, PMs, trials)
    now = utcnow()
    active_tasks = []
    for rep in db.query(RepairOrder).filter(RepairOrder.org_id == active_org, RepairOrder.status.in_(["OPEN", "IN_PROGRESS", "PENDING_SYNC_APPROVAL"])).all():
        m = db.query(MoldAsset).filter(MoldAsset.id == rep.mold_id).first()
        elapsed = int((now - rep.created_at).total_seconds() // 60)
        active_tasks.append({
            "kind": "REPAIR",
            "order_no": rep.order_no,
            "mold_code": m.mold_code if m else "",
            "status": rep.status,
            "urgency": rep.urgency,
            "assignee": rep.assigned_to or "待接单",
            "elapsed_min": elapsed,
            "detail": rep.symptom_desc[:40],
        })
    for pm in db.query(MaintenanceOrder).filter(MaintenanceOrder.org_id == active_org, MaintenanceOrder.status.in_(["PENDING", "IN_PROGRESS", "PENDING_SYNC_APPROVAL"])).all():
        m = db.query(MoldAsset).filter(MoldAsset.id == pm.mold_id).first()
        elapsed = int((now - (pm.started_at or pm.created_at)).total_seconds() // 60)
        active_tasks.append({
            "kind": "PM",
            "order_no": pm.order_no,
            "mold_code": m.mold_code if m else "",
            "status": pm.status,
            "urgency": "MANDATORY" if pm.order_type == "MANDATORY_PM" else "NORMAL",
            "assignee": pm.assigned_to or "待排程",
            "elapsed_min": elapsed,
            "detail": f"T{pm.tier_level}保养 · 齐套:{pm.kitting_status}",
        })
    for tr in db.query(MoldTrialOrder).filter(MoldTrialOrder.org_id == active_org, MoldTrialOrder.result == "OPEN").all():
        m = db.query(MoldAsset).filter(MoldAsset.id == tr.mold_id).first()
        active_tasks.append({
            "kind": "TRIAL",
            "order_no": tr.trial_no,
            "mold_code": m.mold_code if m else "",
            "status": f"T{tr.trial_round}试模",
            "urgency": "NORMAL",
            "assignee": f"技:{tr.tech_approval_status}/QE:{tr.qe_approval_status}",
            "elapsed_min": int((now - tr.created_at).total_seconds() // 60),
            "detail": tr.notes[:40],
        })

    # Process breakdown & health KPIs
    proc_counts = {}
    for m in molds:
        proc_counts[m.process_type] = proc_counts.get(m.process_type, 0) + 1

    closed_repairs = db.query(RepairOrder).filter(RepairOrder.org_id == active_org, RepairOrder.status.in_(["CLOSED", "COMPLETED_ASYNC_REVIEW"])).all()
    mttr = round(sum(r.downtime_minutes for r in closed_repairs) / len(closed_repairs), 1) if closed_repairs else 0.0
    fault_part_stats = {}
    for r in closed_repairs:
        if r.fault_part:
            fault_part_stats[r.fault_part] = fault_part_stats.get(r.fault_part, 0) + 1

    anomalies = scan_pk05_and_lost_molds(db, org_id=active_org)
    shortages = compute_14day_net_shortage(db, active_org)
    unacked_alerts = db.query(AlertNotification).filter(AlertNotification.org_id == active_org, AlertNotification.acknowledged.is_(False)).order_by(AlertNotification.created_at.desc()).limit(12).all()

    return {
        "org_id": active_org,
        "hard_lock_30k": is_hard_lock_enabled(db),
        "kpis": {
            "total": len(molds),
            "in_production": sum(1 for m in molds if m.lifecycle_status == "IN_PRODUCTION"),
            "in_storage": sum(1 for m in molds if m.lifecycle_status == "IN_STORAGE"),
            "in_repair_pm": sum(1 for m in molds if m.lifecycle_status in ("PENDING_REPAIR", "IN_REPAIR", "PENDING_PM", "IN_PM", "TRIAL")),
            "overdue_locked": sum(1 for m in molds if m.overdue_locked),
            "quality_frozen": sum(1 for m in molds if m.quality_frozen),
            "alert_count": len(alert_queue),
            "mttr_minutes": mttr,
            "ll_approved_count": db.query(LessonLearned).filter(LessonLearned.approval_status == "APPROVED").count(),
            "availability_pct": round(((len(molds) - sum(1 for m in molds if m.lifecycle_status in ("PENDING_REPAIR", "IN_REPAIR", "SCRAPPED"))) / max(1, len(molds))) * 100, 1),
        },
        "process_counts": proc_counts,
        "fault_part_top": sorted([{"part": k, "count": v} for k, v in fault_part_stats.items()], key=lambda x: -x["count"]),
        "alert_queue": alert_queue,
        "active_tasks": active_tasks,
        "shortages": shortages,
        "anomalies": anomalies,
        "recent_alerts": [
            {
                "id": a.id, "alert_type": a.alert_type, "severity": a.severity,
                "mold_code": a.mold_code, "title": a.title, "message": a.message,
                "acknowledged": a.acknowledged, "created_at": a.created_at.strftime("%m-%d %H:%M"),
            }
            for a in unacked_alerts
        ],
    }


@router.get("/molds")
def api_list_molds(
    request: Request,
    q: str = "",
    process_type: str = "",
    status: str = "",
    org_id: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    active_org = org_id or get_active_org(request, user)
    query = db.query(MoldAsset).filter(MoldAsset.org_id == active_org)
    if process_type:
        query = query.filter(MoldAsset.process_type == process_type)
    if status:
        query = query.filter(MoldAsset.lifecycle_status == status)
    molds = query.order_by(MoldAsset.mold_code).all()
    out = [_serialize_mold(db, m) for m in molds]
    if q.strip():
        kw = q.strip().lower()
        out = [
            x for x in out
            if kw in x["mold_code"].lower()
            or kw in x["name"].lower()
            or kw in x["customer_project"].lower()
            or kw in x["current_location_code"].lower()
            or any(kw in p["product_code"].lower() or kw in p["product_name"].lower() for p in x["products"])
        ]
    return out


@router.get("/molds/{mold_code}")
def api_get_mold(mold_code: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.query(MoldAsset).filter(MoldAsset.mold_code == mold_code.strip()).first()
    if not m:
        raise HTTPException(status_code=404, detail=f"未找到模具 {mold_code}")
    return _serialize_mold(db, m)


@router.post("/molds")
def api_create_mold(req: CreateMoldReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR", "DESIGNER", "WAREHOUSE"})
    active_org = get_active_org(request, user)
    if db.query(MoldAsset).filter(MoldAsset.mold_code == req.mold_code.strip()).first():
        raise HTTPException(status_code=400, detail=f"模具编号 {req.mold_code} 已存在")

    home_loc = None
    if req.home_location_code:
        home_loc = db.query(LocationNode).filter(LocationNode.location_code == req.home_location_code.strip()).first()
    if not home_loc:
        home_loc = db.query(LocationNode).filter(LocationNode.org_id == active_org, LocationNode.node_type == "RACK_SLOT").first()

    m = MoldAsset(
        org_id=active_org,
        mold_code=req.mold_code.strip().upper(),
        name=req.name.strip(),
        asset_category=req.asset_category,
        process_type=req.process_type,
        cavity_mode=req.cavity_mode,
        customer_project=req.customer_project,
        owner_engineer=req.owner_engineer or user.full_name,
        weight_kg=req.weight_kg,
        std_cycle_time_sec=req.std_cycle_time_sec,
        changeover_minutes=req.changeover_minutes,
        max_shots_per_hour=req.max_shots_per_hour,
        design_life_shots=req.design_life_shots,
        home_location_id=home_loc.id if home_loc else None,
        current_location_id=home_loc.id if home_loc else None,
        last_handled_by=user.full_name,
        process_attrs={"cavities": req.design_cavities, "material": req.material, "gate_type": req.gate_type},
    )
    db.add(m)
    db.flush()

    if req.product_code.strip():
        db.add(MoldProductMap(
            mold_id=m.id,
            product_code=req.product_code.strip(),
            product_name=req.product_name.strip() or req.name.strip(),
            design_cavities=req.design_cavities,
            active_cavities=req.active_cavities,
            is_primary_for_family=True,
        ))

    db.add(MaintenanceRule(
        mold_id=m.id,
        rule_name=f"{req.cycle_shots // 10000}万次常规保养" if req.cycle_shots >= 10000 else f"{req.cycle_days}天周期保养",
        tier_level=1,
        trigger_mode=req.trigger_mode,
        cycle_shots=req.cycle_shots,
        warn_l1_shots=req.warn_l1_shots,
        warn_l2_shots=req.warn_l2_shots,
        cycle_days=req.cycle_days,
        checklist_items=[
            {"item": "型腔/工作面清洗与磨损检查", "checked": False},
            {"item": "导向与顶出/气动部件动作润滑复核", "checked": False},
            {"item": "关键紧固件与防呆传感器检查", "checked": False},
        ],
    ))
    write_audit(db, user, "MOLD_CREATE", "MOLD", m.mold_code, org_id=active_org, after={"name": m.name, "process": m.process_type}, client_ip=request.client.host if request.client else "")
    db.commit()
    return _serialize_mold(db, m)


@router.post("/molds/{mold_code}/sealed-cavity")
def api_update_sealed_cavity(mold_code: str, req: SealedCavityReq, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, {"ADMIN", "SUPERVISOR", "DESIGNER", "TECHNICIAN"})
    m = db.query(MoldAsset).filter(MoldAsset.mold_code == mold_code).first()
    if not m:
        raise HTTPException(status_code=404, detail="模具不存在")
    mp = db.query(MoldProductMap).filter(MoldProductMap.mold_id == m.id, MoldProductMap.product_code == req.product_code).first()
    if not mp:
        raise HTTPException(status_code=404, detail="未找到该产品映射")
    if req.active_cavities < 1 or req.active_cavities > mp.design_cavities:
        raise HTTPException(status_code=400, detail=f"启用穴数必须在 1 到设计穴数 {mp.design_cavities} 之间")
    old_cav = mp.active_cavities
    mp.active_cavities = req.active_cavities
    write_audit(db, user, "SEALED_CAVITY_UPDATE", "MOLD", m.mold_code, org_id=m.org_id, before={"active_cavities": old_cav}, after={"active_cavities": req.active_cavities}, reason=req.reason)
    db.commit()
    return {"ok": True, "mold_code": m.mold_code, "active_cavities": mp.active_cavities}


@router.get("/locations/map")
def api_location_map(request: Request, q: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    nodes = db.query(LocationNode).filter(LocationNode.org_id == active_org).order_by(LocationNode.zone_name, LocationNode.location_code).all()
    molds = db.query(MoldAsset).filter(MoldAsset.org_id == active_org).all()
    by_loc: dict[int, list[dict]] = {}
    for m in molds:
        if m.current_location_id:
            by_loc.setdefault(m.current_location_id, []).append(_serialize_mold(db, m))

    kw = q.strip().lower()
    zones: dict[str, list[dict]] = {}
    for n in nodes:
        occ = by_loc.get(n.id, [])
        highlighted = False
        if kw:
            highlighted = kw in n.location_code.lower() or any(
                kw in m["mold_code"].lower() or kw in m["name"].lower() or any(kw in p["product_code"].lower() for p in m["products"])
                for m in occ
            )
        zones.setdefault(n.zone_name, []).append({
            "id": n.id,
            "location_code": n.location_code,
            "name": n.name,
            "node_type": n.node_type,
            "max_slot_count": n.max_slot_count,
            "max_weight_kg": n.max_weight_kg,
            "amr_eligible": n.amr_eligible,
            "occupied_count": len(occ),
            "highlighted": highlighted,
            "molds": [
                {
                    "mold_code": m["mold_code"],
                    "name": m["name"],
                    "process_type": m["process_type"],
                    "lifecycle_label": m["lifecycle_label"],
                    "highest_alert": m["highest_alert"],
                    "overdue_locked": m["overdue_locked"],
                    "quality_frozen": m["quality_frozen"],
                    "last_handled_by": m["last_handled_by"],
                }
                for m in occ
            ],
        })
    return {"org_id": active_org, "zones": zones}


@router.get("/equipments")
def api_equipments(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    return [
        {
            "id": e.id, "equipment_code": e.equipment_code, "name": e.name,
            "process_type": e.process_type, "tonnage": e.tonnage,
            "mounting_cardinality": e.mounting_cardinality,
        }
        for e in db.query(Equipment).filter(Equipment.org_id == active_org).all()
    ]


@router.get("/qr/{code}.svg")
def api_qr_svg(code: str):
    svg = generate_qr_svg(code)
    return Response(content=svg, media_type="image/svg+xml")


@router.get("/molds/qr-sheet/print", response_class=HTMLResponse)
def api_qr_print_sheet(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    molds = db.query(MoldAsset).filter(MoldAsset.org_id == active_org).order_by(MoldAsset.mold_code).all()
    cards = []
    for m in molds:
        svg = generate_qr_svg(m.mold_code)
        cards.append(
            f'<div class="lbl"><div class="qr">{svg}</div><div class="meta">'
            f'<div class="code">{m.mold_code}</div><div class="name">{m.name}</div>'
            f'<div class="sub">{m.process_type} · {m.weight_kg}kg · {m.org_id}</div></div></div>'
        )
    html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><title>一模一码批量打印</title>
    <style>body{{font-family:"Microsoft YaHei",sans-serif;padding:16px;}} .bar{{margin-bottom:14px;display:flex;justify-content:space-between;}}
    .grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;}}
    .lbl{{border:1.5px solid #0E2642;border-radius:8px;padding:10px;display:flex;align-items:center;gap:10px;break-inside:avoid;}}
    .qr svg{{width:86px;height:86px;}} .code{{font-size:15px;font-weight:700;color:#0E2642;}} .name{{font-size:12px;margin:3px 0;}} .sub{{font-size:11px;color:#556;}}
    @media print{{.bar{{display:none;}}}}</style></head><body>
    <div class="bar"><strong>集团模具一模一码耐高温标签批量打印（{active_org} · 共 {len(molds)} 套）</strong><button onclick="window.print()">打印标签</button></div>
    <div class="grid">{''.join(cards)}</div></body></html>"""
    return HTMLResponse(html)


@router.get("/molds/{mold_code}/blueprint")
def api_mold_blueprint(mold_code: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.query(MoldAsset).filter(MoldAsset.mold_code == mold_code).first()
    if not m:
        raise HTTPException(status_code=404, detail="模具不存在")
    viewer_label = f"{user.employee_no} {user.username}"
    png_bytes = render_watermarked_preview_png(m.mold_code, m.name, m.process_type, m.process_attrs or {}, viewer_label)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Content-Disposition": "inline", "Cache-Control": "no-store"},
    )


@router.get("/exports/scheduling-capacity.xlsx")
def api_export_scheduling(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    data = export_scheduling_capacity_xlsx(db, active_org)
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=mold_scheduling_capacity_{active_org}.xlsx"},
    )


@router.get("/alerts")
def api_alerts(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    now = utcnow()
    rows = db.query(AlertNotification).filter(AlertNotification.org_id == active_org).order_by(AlertNotification.created_at.desc()).limit(50).all()
    out = []
    for a in rows:
        if not a.acknowledged and a.severity in ("ORANGE", "CRITICAL") and (now - a.created_at) >= timedelta(minutes=30):
            a.escalated = True
        out.append({
            "id": a.id, "alert_type": a.alert_type, "severity": a.severity,
            "mold_code": a.mold_code, "title": a.title, "message": a.message,
            "acknowledged": a.acknowledged, "acknowledged_by": a.acknowledged_by,
            "escalated": a.escalated, "created_at": a.created_at.strftime("%Y-%m-%d %H:%M"),
        })
    db.commit()
    return out


@router.post("/alerts/{alert_id}/ack")
def api_ack_alert(alert_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    a = db.query(AlertNotification).filter(AlertNotification.id == alert_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="告警不存在")
    a.acknowledged = True
    a.acknowledged_by = user.full_name
    db.commit()
    return {"ok": True}


@router.get("/audit-logs")
def api_audit_logs(request: Request, limit: int = 80, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active_org = get_active_org(request, user)
    logs = db.query(AuditLog).filter(AuditLog.org_id == active_org).order_by(AuditLog.id.desc()).limit(min(limit, 200)).all()
    return [
        {
            "id": l.id, "operator": l.operator, "roles": l.operator_roles,
            "action": l.action, "entity_type": l.entity_type, "entity_code": l.entity_code,
            "before": l.before_snapshot, "after": l.after_snapshot, "reason": l.reason,
            "created_at": l.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        }
        for l in logs
    ]


@router.post("/hr/sync-departed")
def api_sync_hr_departed(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """模拟对接 .8 HR 员工主数据，一键自动停用离职人员账号。"""
    require_roles(user, {"ADMIN"})
    departed = db.query(User).filter(User.hr_status == "DEPARTED").all()
    disabled = []
    for u in departed:
        u.is_active = False
        disabled.append(u.username)
    write_audit(db, user, "HR_DEPARTED_SYNC", "USER", ",".join(disabled) or "NONE", reason="同步HR离职人员并自动停用账号")
    db.commit()
    return {"ok": True, "disabled_accounts": disabled}
