from __future__ import annotations

from datetime import timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.ai_gateway.sanitizer import sanitize_text
from app.ai_gateway.vectors import embed_text
from app.models import (
    AlertNotification,
    DesignReviewRecord,
    Equipment,
    LessonLearned,
    LocationNode,
    MaintenanceOrder,
    MoldAsset,
    MoldDispatchOrder,
    RepairOrder,
    SpareInventoryTx,
    utcnow,
)


def check_pk01_location_capacity(db: Session, mold: MoldAsset, target_loc: LocationNode):
    """PK-01: 校验目标位置合法性、槽位容量 max_slot_count 与承重 max_weight_kg。"""
    if mold.current_location_id == target_loc.id:
        return
    occupants = (
        db.query(MoldAsset)
        .filter(MoldAsset.current_location_id == target_loc.id, MoldAsset.id != mold.id)
        .all()
    )
    if target_loc.node_type != "VENDOR":
        if len(occupants) >= target_loc.max_slot_count:
            occ_codes = ", ".join(m.mold_code for m in occupants[:3])
            raise ValueError(
                f"【PK-01 库位超容拦截】位置 {target_loc.location_code} 最大容量 {target_loc.max_slot_count}，"
                f"当前已存放 {len(occupants)} 套（{occ_codes}），请扫描其他空余位置！"
            )
        total_weight = sum(m.weight_kg or 0 for m in occupants) + (mold.weight_kg or 0)
        if target_loc.max_weight_kg > 0 and total_weight > target_loc.max_weight_kg:
            raise ValueError(
                f"【PK-01 承重超限拦截】位置 {target_loc.location_code} 限重 {target_loc.max_weight_kg}kg，"
                f"放入后总重将达 {total_weight:.1f}kg"
            )


def check_pk03_mount_compatibility(
    db: Session,
    mold: MoldAsset,
    equipment: Equipment,
    product_code: str = "",
    dispatch_order: Optional[MoldDispatchOrder] = None,
):
    """PK-03: 上模防错模校验（机台工艺、单/多工装挂载模式、产品匹配）。"""
    if equipment.process_type != mold.process_type:
        raise ValueError(
            f"【PK-03 工艺不匹配拦截】模具 {mold.mold_code}（{mold.process_type}）不能安装至机台 {equipment.equipment_code}（{equipment.process_type}）"
        )

    if equipment.mounting_cardinality == "ONE_TO_ONE":
        other_mounted = (
            db.query(MoldAsset)
            .filter(
                MoldAsset.current_equipment_id == equipment.id,
                MoldAsset.lifecycle_status == "IN_PRODUCTION",
                MoldAsset.id != mold.id,
            )
            .first()
        )
        if other_mounted:
            raise ValueError(
                f"【PK-03 机台占用拦截】单模机台 {equipment.equipment_code} 当前已挂载 {other_mounted.mold_code}，请先执行下模扫码！"
            )

    expected_product = (dispatch_order.planned_product_code if dispatch_order else "") or product_code
    if expected_product:
        valid_products = {p.product_code for p in mold.products}
        if valid_products and expected_product not in valid_products:
            raise ValueError(
                f"【PK-03 错模强拦截】计划生产产品 {expected_product} 不在模具 {mold.mold_code} 适配清单（{', '.join(sorted(valid_products))}）内，严禁装模！"
            )


def check_pk07_pm_completion(pm_order: MaintenanceOrder, checklist_results: list, photo_urls: list):
    """PK-07: 保养防造假——点检必填项全部勾选且至少上传 1 张现场照片。"""
    if not checklist_results or any(not item.get("checked") for item in checklist_results):
        raise ValueError("【PK-07 保养防造假拦截】所有必填点检项尚未全部勾选完成，禁止结单清零周期模次！")
    if not photo_urls:
        raise ValueError("【PK-07 保养防造假拦截】至少需要上传 1 张保养关键部位现场照片（或现场拍照存证）方可结单！")


def check_pk08_repair_closure(
    db: Session,
    repair: RepairOrder,
    fault_part: str,
    fault_mode: str,
    root_cause: str,
    corrective_action: str,
    involves_spare_parts: bool,
    involves_cavity_work: bool,
    downtime_minutes: int,
    manual_major: bool = False,
) -> bool:
    """
    PK-08: 维修结单必须填齐标准化四元组；勾选换件须有关联备件领料流水。
    返回是否为重大修模（自动量化判定）。
    """
    if not all([fault_part.strip(), fault_mode.strip(), root_cause.strip(), corrective_action.strip()]):
        raise ValueError("【PK-08 空壳结单拦截】必须完整填写「故障部位 + 故障现象 + 根本原因 + 处理对策」四元组才可结单！")

    spare_txs = db.query(SpareInventoryTx).filter(SpareInventoryTx.repair_order_id == repair.id).all()
    if involves_spare_parts and not spare_txs:
        raise ValueError("【PK-08 换件漏领拦截】已勾选「涉及换件」，但尚未关联任何备品备件领料记录，请先扫码领料！")

    spare_cost = sum(abs(tx.qty_delta) * (tx.unit_cost_cny or 0.0) for tx in spare_txs)
    repair.spare_cost_cny = round(spare_cost, 2)
    is_major = bool(
        manual_major
        or involves_cavity_work
        or downtime_minutes >= 240
        or spare_cost >= 2000.0
    )
    repair.is_major_repair = is_major
    return is_major


def evaluate_pk09_auto_ll_trigger(db: Session, mold: MoldAsset, repair: RepairOrder) -> Optional[LessonLearned]:
    """
    PK-09 重复故障/重大损失自动触发 Lesson Learn 提案草稿：
    - 单模 90 天同类故障 >= 3 次
    - 跨模 180 天同类工艺+部位+现象 >= 5 次
    - 或重大修模（>=4h / >=¥2000 / 动型腔）
    """
    now = utcnow()
    cutoff_90 = now - timedelta(days=90)
    cutoff_180 = now - timedelta(days=180)

    single_mold_cnt = (
        db.query(RepairOrder)
        .filter(
            RepairOrder.mold_id == mold.id,
            RepairOrder.fault_part == repair.fault_part,
            RepairOrder.fault_mode == repair.fault_mode,
            RepairOrder.created_at >= cutoff_90,
        )
        .count()
    )

    cross_mold_cnt = (
        db.query(RepairOrder)
        .join(MoldAsset, MoldAsset.id == RepairOrder.mold_id)
        .filter(
            MoldAsset.process_type == mold.process_type,
            RepairOrder.fault_part == repair.fault_part,
            RepairOrder.fault_mode == repair.fault_mode,
            RepairOrder.created_at >= cutoff_180,
        )
        .count()
    )

    trigger_type = None
    occ_count = single_mold_cnt
    if single_mold_cnt >= 3:
        trigger_type = "AUTO_REPEAT"
        occ_count = single_mold_cnt
    elif cross_mold_cnt >= 5:
        trigger_type = "CROSS_MOLD"
        occ_count = cross_mold_cnt
    elif repair.is_major_repair:
        trigger_type = "MAJOR_LOSS"
        occ_count = max(1, single_mold_cnt)

    if not trigger_type:
        return None

    # Avoid duplicate open draft for same fault pattern
    existing_draft = (
        db.query(LessonLearned)
        .filter(
            LessonLearned.source_org_id == mold.org_id,
            LessonLearned.approval_status.in_(["DRAFT", "PENDING_QE"]),
            LessonLearned.sanitized_problem_pattern.contains(repair.fault_part),
            LessonLearned.sanitized_problem_pattern.contains(repair.fault_mode),
        )
        .first()
    )
    if existing_draft:
        existing_draft.occurrence_count = max(existing_draft.occurrence_count, occ_count)
        nos = list(existing_draft.source_repair_nos or [])
        if repair.order_no not in nos:
            nos.append(repair.order_no)
            existing_draft.source_repair_nos = nos
        return existing_draft

    mat = (mold.process_attrs or {}).get("material", "")
    raw_pattern = (
        f"【{mold.process_type}·{repair.fault_part}】发生「{repair.fault_mode}」（累计 {occ_count} 次，材质：{mat or '通用'}）。"
        f"典型根因：{repair.root_cause}"
    )
    sanitized_pattern, _ = sanitize_text(raw_pattern)
    design_rule, _ = sanitize_text(
        f"针对 {mold.process_type} 模具（材质 {mat or '同类'}）的 {repair.fault_part} 结构，设计阶段须重点规避「{repair.fault_mode}」："
        f"建议采用 {repair.corrective_action} 并评估耐磨材质/间隙优化。"
    )
    ll_cnt = db.query(LessonLearned).count() + 1
    ll = LessonLearned(
        ll_code=f"LL-{now.strftime('%Y')}-{ll_cnt:03d}",
        source_org_id=mold.org_id,
        is_group_shared=False,
        trigger_type=trigger_type,
        applicable_processes=[mold.process_type],
        match_features={"material": mat, "fault_part": repair.fault_part, "fault_mode": repair.fault_mode},
        sanitized_problem_pattern=sanitized_pattern,
        maintenance_guidance=repair.corrective_action,
        design_prevention_rule=design_rule,
        source_repair_nos=[repair.order_no],
        occurrence_count=occ_count,
        suggest_tighten_cycle=(single_mold_cnt >= 3),
        approval_status="DRAFT",
        embedding_vec=embed_text(f"{mold.process_type} {mat} {repair.fault_part} {repair.fault_mode} {sanitized_pattern} {design_rule}"),
    )
    db.add(ll)
    db.flush()

    db.add(AlertNotification(
        org_id=mold.org_id,
        alert_type="LL_DRAFT",
        severity="WARNING",
        target_roles=["SUPERVISOR", "QE"],
        mold_code=mold.mold_code,
        title=f"【PK-09 自动触发 LL 提案】{ll.ll_code}（{repair.fault_part}·{repair.fault_mode}）",
        message=f"触发条件：{trigger_type}（累计 {occ_count} 次），已自动生成脱敏草稿，请主管与 QE 审核发布并评估共享至集团模具设计中心。",
    ))
    return ll


def check_pk10_dfm_review_gate(review: DesignReviewRecord):
    """PK-10: 设计评审第一层「厂内历史实证/已生效LL」存在未答复项时强阻断放行。"""
    pending_l1 = [
        item for item in review.items
        if item.source_layer == "PLANT_VERIFIED" and (item.disposition == "PENDING" or not item.designer_response.strip())
    ]
    if pending_l1:
        titles = "；".join(i.prompt_title[:24] for i in pending_l1[:3])
        raise ValueError(
            f"【PK-10 设计防错门禁拦截】尚有 {len(pending_l1)} 条「厂内实证/生效 LL」必检项未闭环答复（{titles}），不可提交通过！"
        )


def scan_pk05_and_lost_molds(db: Session, org_id: Optional[str] = None) -> dict:
    """扫描 PK-05（在机 48h 无模次）、出库 2h 未上机失联、委外超预计回厂日告警。"""
    now = utcnow()
    q = db.query(MoldAsset)
    if org_id:
        q = q.filter(MoldAsset.org_id == org_id)
    molds = q.all()

    silent_list, lost_list, vendor_overdue_list = [], [], []
    for m in molds:
        if m.lifecycle_status == "IN_PRODUCTION":
            ref_time = m.last_shot_at or m.mounted_at or m.last_moved_at
            if ref_time and (now - ref_time) >= timedelta(hours=48):
                silent_list.append(m.mold_code)
        elif m.lifecycle_status == "IN_TRANSIT":
            if m.last_moved_at and (now - m.last_moved_at) >= timedelta(hours=2):
                lost_list.append(m.mold_code)
        elif m.lifecycle_status == "OUTSOURCED":
            if m.vendor_expected_return and m.vendor_expected_return < now.date():
                vendor_overdue_list.append(m.mold_code)

    return {
        "silent_48h": silent_list,
        "transit_lost_2h": lost_list,
        "vendor_overdue": vendor_overdue_list,
    }
