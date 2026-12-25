from __future__ import annotations

from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    AlertNotification,
    MaintenanceOrder,
    MaintenanceRule,
    MoldAsset,
    MoldSpareBom,
    RepairOrder,
    SpareInventoryTx,
    SparePart,
    SpareReservation,
)


def get_reserved_qty(db: Session, spare_part_id: int) -> int:
    val = (
        db.query(func.coalesce(func.sum(SpareReservation.reserved_qty), 0))
        .filter(SpareReservation.spare_part_id == spare_part_id, SpareReservation.status == "ACTIVE")
        .scalar()
    )
    return int(val or 0)


def get_available_stock(db: Session, part: SparePart) -> int:
    return max(0, part.stock_qty - get_reserved_qty(db, part.id))


def check_or_reserve_rule_kitting(
    db: Session,
    mold: MoldAsset,
    rule: MaintenanceRule,
    pm_order: Optional[MaintenanceOrder],
    reserve: bool = False,
) -> list[dict]:
    """
    2.5万黄灯（reserve=False）：只检查规则级 BOM 齐套缺口并推缺料告警，不锁库存；
    2.8万橙灯/红灯（reserve=True）：自动写入软预占 SpareReservation，不足标 SHORTAGE。
    """
    boms = (
        db.query(MoldSpareBom)
        .filter(
            MoldSpareBom.mold_id == mold.id,
            MoldSpareBom.usage_type == "PM_MANDATORY",
            (MoldSpareBom.rule_id == rule.id) | (MoldSpareBom.rule_id.is_(None)),
        )
        .all()
    )
    shortages: list[dict] = []
    for bom in boms:
        part = db.query(SparePart).filter(SparePart.id == bom.spare_part_id).first()
        if not part:
            continue
        avail = get_available_stock(db, part)
        if avail < bom.qty_per_service:
            gap = bom.qty_per_service - avail
            shortages.append({
                "part_code": part.part_code,
                "part_name": part.name,
                "required": bom.qty_per_service,
                "available": avail,
                "gap": gap,
            })
            db.add(AlertNotification(
                org_id=mold.org_id,
                alert_type="SPARE_SHORTAGE",
                severity="CRITICAL" if reserve else "WARNING",
                target_roles=["WAREHOUSE", "PMC", "SUPERVISOR"],
                mold_code=mold.mold_code,
                title=f"【备件齐套缺口】{mold.mold_code} 保养缺 {part.name} × {gap}",
                message=f"触发规则「{rule.rule_name}」需 {part.part_code}（{part.name}）×{bom.qty_per_service}，当前可用仅 {avail}，请及时请购。",
            ))
        elif reserve and pm_order:
            db.add(SpareReservation(
                org_id=mold.org_id,
                spare_part_id=part.id,
                maintenance_order_id=pm_order.id,
                mold_id=mold.id,
                reserved_qty=bom.qty_per_service,
                status="ACTIVE",
            ))

    if pm_order:
        pm_order.kitting_status = "SHORTAGE" if shortages else ("RESERVED" if reserve and boms else "OK")
    return shortages


def issue_spare_part(
    db: Session,
    part: SparePart,
    qty: int,
    operator: str,
    mold: MoldAsset,
    repair_order: Optional[RepairOrder] = None,
    maintenance_order: Optional[MaintenanceOrder] = None,
    emergency_override: bool = False,
    note: str = "",
) -> dict:
    """
    备件扫码领用（强关联模具号 + 工单）；
    遇产线停线急修（emergency_override=True）且常规可用不足但物理库存足够时，
    一键抢占预保养单软预占库存并反向将对应预保养单标红催补！
    """
    if qty <= 0:
        raise ValueError("领用数量必须大于 0")
    if part.stock_qty < qty:
        raise ValueError(f"备件 {part.part_code}（{part.name}）物理库存仅剩 {part.stock_qty}，无法领用 {qty}")

    overridden_orders: list[str] = []
    if maintenance_order:
        # Consume own reservation first if exists
        own_res = (
            db.query(SpareReservation)
            .filter(
                SpareReservation.maintenance_order_id == maintenance_order.id,
                SpareReservation.spare_part_id == part.id,
                SpareReservation.status == "ACTIVE",
            )
            .first()
        )
        if own_res:
            own_res.status = "CONSUMED"

    avail = get_available_stock(db, part)
    used_override = False
    if not maintenance_order and avail < qty:
        if not emergency_override:
            raise ValueError(
                f"备件 {part.part_code} 物理库存 {part.stock_qty}，但已被预保养单软预占 {part.stock_qty - avail}，"
                f"常规可用仅 {avail}。若为产线「停线急修」，请勾选一键急修抢占发料！"
            )
        # Emergency override: preempt active soft reservations
        need_release = qty - avail
        active_res_list = (
            db.query(SpareReservation)
            .filter(SpareReservation.spare_part_id == part.id, SpareReservation.status == "ACTIVE")
            .order_by(SpareReservation.created_at.desc())
            .all()
        )
        for res in active_res_list:
            if need_release <= 0:
                break
            res.status = "OVERRIDDEN"
            res.overridden_by_repair_id = repair_order.id if repair_order else None
            need_release -= res.reserved_qty
            used_override = True
            pm = db.query(MaintenanceOrder).filter(MaintenanceOrder.id == res.maintenance_order_id).first()
            if pm:
                pm.kitting_status = "SHORTAGE"
                overridden_orders.append(pm.order_no)
                target_m = db.query(MoldAsset).filter(MoldAsset.id == pm.mold_id).first()
                db.add(AlertNotification(
                    org_id=pm.org_id,
                    alert_type="SPARE_SHORTAGE",
                    severity="CRITICAL",
                    target_roles=["WAREHOUSE", "SUPERVISOR", "PMC"],
                    mold_code=target_m.mold_code if target_m else "",
                    title=f"【急修抢占预警】预保养单 {pm.order_no} 备件 {part.name} 已被抢占",
                    message=(
                        f"产线急修（模具 {mold.mold_code}）抢占了 {part.part_code} × {res.reserved_qty}，"
                        f"预保养单 {pm.order_no} 已转为缺料红灯，请立即紧急补货！"
                    ),
                ))

    part.stock_qty -= qty
    tx = SpareInventoryTx(
        org_id=part.org_id,
        spare_part_id=part.id,
        tx_type="ISSUE_PM" if maintenance_order else "ISSUE_REPAIR",
        qty_delta=-qty,
        mold_id=mold.id,
        repair_order_id=repair_order.id if repair_order else None,
        maintenance_order_id=maintenance_order.id if maintenance_order else None,
        is_emergency_override=used_override,
        unit_cost_cny=part.unit_price_cny,
        operator=operator,
        note=note or ("停线急修抢占发料" if used_override else "工单扫码领料"),
    )
    db.add(tx)

    # Static safety stock check
    if part.stock_qty <= part.safety_stock:
        db.add(AlertNotification(
            org_id=part.org_id,
            alert_type="SPARE_SHORTAGE",
            severity="WARNING",
            target_roles=["WAREHOUSE", "SUPERVISOR"],
            mold_code=mold.mold_code,
            title=f"【安全库存预警】{part.part_code} {part.name} 剩余 {part.stock_qty}",
            message=f"当前库存 {part.stock_qty} ≤ 安全库存下限 {part.safety_stock}（采购周期 {part.lead_time_days} 天），请发起企业 OA 请购。",
        ))
    db.flush()
    return {
        "tx_id": tx.id,
        "remaining_stock": part.stock_qty,
        "used_emergency_override": used_override,
        "overridden_pm_orders": overridden_orders,
    }


def compute_14day_net_shortage(db: Session, org_id: str) -> list[dict]:
    """
    一期透明口径：汇总当前全部黄/橙/红灯模具对应规则必换件需求 + 静态低于安全库存缺口。
    """
    molds = db.query(MoldAsset).filter(MoldAsset.org_id == org_id).all()
    demand_by_part: dict[int, dict] = {}
    for m in molds:
        alert_rules = [r for r in m.rules if r.alert_level in ("YELLOW", "ORANGE", "RED")]
        for r in alert_rules:
            boms = (
                db.query(MoldSpareBom)
                .filter(
                    MoldSpareBom.mold_id == m.id,
                    MoldSpareBom.usage_type == "PM_MANDATORY",
                    (MoldSpareBom.rule_id == r.id) | (MoldSpareBom.rule_id.is_(None)),
                )
                .all()
            )
            for b in boms:
                entry = demand_by_part.setdefault(b.spare_part_id, {"pm_demand": 0, "molds": set()})
                entry["pm_demand"] += b.qty_per_service
                entry["molds"].add(m.mold_code)

    results = []
    for part in db.query(SparePart).filter(SparePart.org_id == org_id).all():
        avail = get_available_stock(db, part)
        info = demand_by_part.get(part.id, {"pm_demand": 0, "molds": set()})
        pm_demand = info["pm_demand"]
        target_need = max(pm_demand, part.safety_stock)
        net_gap = max(0, target_need - avail)
        if net_gap > 0 or pm_demand > 0:
            results.append({
                "part_id": part.id,
                "part_code": part.part_code,
                "name": part.name,
                "spec": part.spec,
                "stock_qty": part.stock_qty,
                "reserved_qty": get_reserved_qty(db, part.id),
                "available_qty": avail,
                "safety_stock": part.safety_stock,
                "pm_demand_14d": pm_demand,
                "net_shortage": net_gap,
                "suggested_order_qty": max(net_gap, part.safety_stock) if net_gap > 0 else 0,
                "est_cost_cny": round((max(net_gap, part.safety_stock) if net_gap > 0 else 0) * part.unit_price_cny, 2),
                "impacted_molds": sorted(info["molds"]),
            })
    results.sort(key=lambda x: (-x["net_shortage"], -x["pm_demand_14d"]))
    return results
