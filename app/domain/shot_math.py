from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.domain.state_machine import get_active_waiver
from app.models import (
    AlertNotification,
    IntegrationOutboxEvent,
    MaintenanceOrder,
    MaintenanceRule,
    MoldAsset,
    MoldProductMap,
    ShiftCalendar,
    ShotCountRecord,
    utcnow,
)


@dataclass
class ShotRecordOutcome:
    record: ShotCountRecord
    warnings: list[str]
    triggered_alerts: list[str]
    conflict_detected: bool = False


def convert_output_to_shots(
    mold: MoldAsset,
    output_pcs: float,
    product_code: str = "",
    family_outputs: Optional[dict[str, float]] = None,
) -> tuple[int, list[str]]:
    """
    依据模具 cavity_mode（SINGLE / FAMILY / INSERT_SWITCH / UNIT_OR_BATCH）
    及启用穴数（支持封穴 active_cavities）精准折算模次。
    """
    warnings: list[str] = []
    products = list(mold.products or [])

    if mold.cavity_mode == "UNIT_OR_BATCH":
        factor = 1.0
        if products:
            p = next((x for x in products if x.product_code == product_code), products[0])
            factor = max(0.001, p.batch_unit_factor or 1.0)
        return max(0, int(math.ceil(output_pcs / factor))), warnings

    if mold.cavity_mode == "FAMILY":
        if family_outputs:
            per_prod_shots: dict[str, int] = {}
            for p in products:
                qty = family_outputs.get(p.product_code)
                if qty is not None and qty > 0:
                    cav = max(1, p.active_cavities or p.design_cavities or 1)
                    per_prod_shots[p.product_code] = int(math.ceil(qty / cav))
            if per_prod_shots:
                vals = list(per_prod_shots.values())
                max_s, min_s = max(vals), min(vals)
                if max_s > 0 and (max_s - min_s) / max_s > 0.05:
                    warnings.append(
                        f"共模各产品折算模次偏差超 5%（{per_prod_shots}），系统已按最大值 {max_s} 计次，请核查废品或封穴状态"
                    )
                return max_s, warnings
        # fallback: use primary product in family mold, NEVER sum cavities across distinct family SKUs
        primary = next((x for x in products if x.is_primary_for_family), products[0] if products else None)
        cav = max(1, (primary.active_cavities if primary else 1) or 1)
        return max(0, int(math.ceil(output_pcs / cav))), warnings

    # SINGLE or INSERT_SWITCH
    chosen = None
    if product_code:
        chosen = next((x for x in products if x.product_code == product_code), None)
    if not chosen and products:
        chosen = products[0]
    cav = max(1, (chosen.active_cavities if chosen else 1) or 1)
    if chosen and chosen.active_cavities < chosen.design_cavities:
        warnings.append(
            f"已按当前封穴启用穴数 {chosen.active_cavities}（设计 {chosen.design_cavities} 穴）折算模次"
        )
    return max(0, int(math.ceil(output_pcs / cav))), warnings


def evaluate_mold_rules(db: Session, mold: MoldAsset, trigger_kitting_fn=None) -> list[str]:
    """
    评估模具全部保养规则（按模次 / 按自然日 / 按连续闲置天数 / 混合先到为准）及总设计寿命。
    """
    now = utcnow()
    alerts_created: list[str] = []
    any_red_lock = False

    # 1. Total design life check
    if mold.design_life_shots > 0 and mold.total_shots >= mold.design_life_shots:
        if not mold.life_expired_locked:
            mold.life_expired_locked = True
            alerts_created.append(f"总寿命锁定：{mold.mold_code} 累计 {mold.total_shots:,} 已达设计寿命 {mold.design_life_shots:,}")
            db.add(AlertNotification(
                org_id=mold.org_id,
                alert_type="LIFE_EXPIRED",
                severity="CRITICAL",
                target_roles=["SUPERVISOR", "QE", "DESIGNER"],
                mold_code=mold.mold_code,
                title=f"【总寿命到期锁模】{mold.mold_code} 须延寿评估",
                message=f"总模次 {mold.total_shots:,} 已达设计寿命 {mold.design_life_shots:,}，须模具工程师+QE评估延寿或报废。",
            ))

    # 2. Per-rule evaluation
    for rule in mold.rules:
        old_level = rule.alert_level
        shot_level = "NORMAL"
        time_level = "NORMAL"

        if rule.trigger_mode in ("SHOT", "HYBRID") and rule.cycle_shots > 0:
            if rule.current_cycle_shots >= rule.cycle_shots:
                shot_level = "RED"
            elif rule.current_cycle_shots >= rule.warn_l2_shots:
                shot_level = "ORANGE"
            elif rule.current_cycle_shots >= rule.warn_l1_shots:
                shot_level = "YELLOW"

        if rule.trigger_mode in ("TIME", "HYBRID") and rule.cycle_days > 0:
            if rule.time_basis == "CONSECUTIVE_IDLE_DAYS":
                if mold.lifecycle_status in ("IN_STORAGE", "ARCHIVED"):
                    idle_days = max(0, (now - (mold.last_moved_at or rule.last_maintained_at)).days)
                    rem_days = rule.cycle_days - idle_days
                else:
                    rem_days = rule.cycle_days  # running in production resets idle clock
            else:
                elapsed_days = max(0, (now - rule.last_maintained_at).days)
                rem_days = rule.cycle_days - elapsed_days

            if rem_days <= 0:
                time_level = "RED"
            elif rem_days <= rule.warn_l2_days:
                time_level = "ORANGE"
            elif rem_days <= rule.warn_l1_days:
                time_level = "YELLOW"

        rank = {"NORMAL": 0, "YELLOW": 1, "ORANGE": 2, "RED": 3}
        new_level = shot_level if rank[shot_level] >= rank[time_level] else time_level
        rule.alert_level = new_level

        if new_level == "RED" and rule.lock_on_overdue:
            any_red_lock = True

        if rank[new_level] > rank.get(old_level, 0):
            sev = {"YELLOW": "WARNING", "ORANGE": "ORANGE", "RED": "CRITICAL"}[new_level]
            atype = {"YELLOW": "SHOT_YELLOW", "ORANGE": "SHOT_ORANGE", "RED": "SHOT_RED"}[new_level]
            msg = (
                f"模具 {mold.mold_code}（{mold.name}）触发规则「{rule.rule_name}」{new_level} 预警："
                f"当前周期 {rule.current_cycle_shots:,}/{rule.cycle_shots:,} 次"
            )
            alerts_created.append(msg)
            db.add(AlertNotification(
                org_id=mold.org_id,
                alert_type=atype,
                severity=sev,
                target_roles=["WAREHOUSE", "PMC", "SUPERVISOR", "LINE_LEADER"],
                mold_code=mold.mold_code,
                title=f"【{new_level} 模次/周期预警】{mold.mold_code} · {rule.rule_name}",
                message=msg,
            ))
            db.add(IntegrationOutboxEvent(
                org_id=mold.org_id,
                target_system="CORP_MAIL" if mold.org_id.startswith("ORG-PLT") or mold.org_id.startswith("ORG-PLT-B") else "INAPP",
                event_type=f"ALERT_{new_level}",
                payload={"mold_code": mold.mold_code, "rule": rule.rule_name, "shots": rule.current_cycle_shots, "cycle": rule.cycle_shots},
                status="SIMULATED",
            ))

            # Auto-create PM order on ORANGE (PRE_PM + soft reserve) or RED (MANDATORY_PM)
            if new_level in ("ORANGE", "RED"):
                existing_pm = (
                    db.query(MaintenanceOrder)
                    .filter(
                        MaintenanceOrder.mold_id == mold.id,
                        MaintenanceOrder.rule_id == rule.id,
                        MaintenanceOrder.status.in_(["PENDING", "IN_PROGRESS"]),
                    )
                    .first()
                )
                if not existing_pm:
                    order_no = f"MNT-{now.strftime('%Y%m%d%H%M%S')}-{mold.id}-{rule.id}"
                    pm_order = MaintenanceOrder(
                        org_id=mold.org_id,
                        order_no=order_no,
                        mold_id=mold.id,
                        rule_id=rule.id,
                        tier_level=rule.tier_level,
                        order_type="MANDATORY_PM" if new_level == "RED" else "PRE_PM",
                        status="PENDING",
                        kitting_status="OK",
                    )
                    db.add(pm_order)
                    db.flush()
                    if trigger_kitting_fn:
                        trigger_kitting_fn(db, mold, rule, pm_order, reserve=True)
                elif new_level == "RED":
                    existing_pm.order_type = "MANDATORY_PM"
            elif new_level == "YELLOW" and trigger_kitting_fn:
                # 2.5w Yellow: check gap without locking stock!
                trigger_kitting_fn(db, mold, rule, None, reserve=False)

    # Set overdue_locked cleanly (never touch quality_frozen or life_expired_locked!)
    mold.overdue_locked = any_red_lock
    return alerts_created


def record_shot_count(
    db: Session,
    mold: MoldAsset,
    work_date: date,
    shift_code: str,
    source_type: str,
    input_mode: str,  # DELTA_SHIFT / OUTPUT_PCS / PHYSICAL_COUNTER
    raw_value: float,
    recorded_by: str,
    product_code: str = "",
    family_outputs: Optional[dict[str, float]] = None,
    conflict_policy: str = "REJECT",  # REJECT / OVERWRITE / SKIP
    allow_override_pk04: bool = False,
    counts_toward_pm_cycle: bool = True,
    batch_import_id: str = "",
    note: str = "",
    event_time: Optional[datetime] = None,
    trigger_kitting_fn=None,
) -> ShotRecordOutcome:
    """
    统一模次记账入口：
    - PK-04 物理防倒退 & 单班物理极限校验（班次小时 × mold.max_shots_per_hour × 1.2）
    - (mold_id, work_date, shift_code) 跨渠道防重冲突检测
    - reset_anchor_at 历史补录锚点防污染（早于锚点只累加 total_shots，不污染新周期）
    - 扣减生效中的主管特批宽限额度
    """
    warnings: list[str] = []
    now = event_time or utcnow()

    # 1. Cross-channel deduplication check (skip for TRIAL or IOT)
    existing = None
    if source_type not in ("TRIAL", "IOT"):
        existing = (
            db.query(ShotCountRecord)
            .filter(
                ShotCountRecord.mold_id == mold.id,
                ShotCountRecord.work_date == work_date,
                ShotCountRecord.shift_code == shift_code,
                ShotCountRecord.source_type != "TRIAL",
                ShotCountRecord.validation_status != "BLOCKED",
            )
            .first()
        )
        if existing:
            if conflict_policy == "REJECT":
                raise ValueError(
                    f"【跨渠道防重冲突】模具 {mold.mold_code} 在 {work_date} {shift_code} 班次已有 {existing.source_type} 录入记录（+{existing.delta_shots} 模次），请选择覆盖或跳过"
                )
            if conflict_policy == "SKIP":
                return ShotRecordOutcome(record=existing, warnings=["已按策略跳过重复班次记录"], triggered_alerts=[], conflict_detected=True)

    # 2. Compute delta_shots
    physical_reading: Optional[int] = None
    if input_mode == "PHYSICAL_COUNTER":
        physical_reading = int(raw_value)
        last_phys = (
            db.query(ShotCountRecord)
            .filter(ShotCountRecord.mold_id == mold.id, ShotCountRecord.physical_counter_reading.isnot(None))
            .order_by(ShotCountRecord.recorded_at.desc(), ShotCountRecord.id.desc())
            .first()
        )
        prev_val = last_phys.physical_counter_reading if last_phys else mold.total_shots
        if physical_reading < prev_val and not allow_override_pk04:
            raise ValueError(
                f"【PK-04 防倒退拦截】物理计数器新读数 {physical_reading:,} 小于历史最新读数 {prev_val:,}，禁止录入（更换计数器须主管复核）"
            )
        delta = max(0, physical_reading - prev_val)
    elif input_mode == "OUTPUT_PCS":
        delta, conv_warns = convert_output_to_shots(mold, raw_value, product_code=product_code, family_outputs=family_outputs)
        warnings.extend(conv_warns)
    else:
        delta = int(round(raw_value))
        if delta < 0:
            raise ValueError("【PK-04 拦截】新增模次不能为负数")

    # 3. PK-04 physical shift ceiling validation
    shift = db.query(ShiftCalendar).filter(ShiftCalendar.shift_code == shift_code).first()
    shift_hours = shift.effective_hours if shift else 11.0
    max_allowed = int(shift_hours * max(1, mold.max_shots_per_hour) * 1.2)
    if source_type != "TRIAL" and delta > max_allowed and not allow_override_pk04:
        raise ValueError(
            f"【PK-04 单班产能极限拦截】{mold.mold_code} 单班增量 {delta:,} 超过理论极限 {max_allowed:,}"
            f"（{shift_hours}h × {mold.max_shots_per_hour}模/h × 1.2），请核对是否多输入了零！"
        )

    # 4. Handle OVERWRITE rollback of previous shift delta
    net_delta = delta
    if existing and conflict_policy == "OVERWRITE":
        net_delta = delta - existing.delta_shots
        existing.delta_shots = delta
        existing.raw_input_value = raw_value
        existing.source_type = source_type
        existing.recorded_by = recorded_by
        existing.note = f"[覆盖原记录] {note}".strip()
        existing.recorded_at = now
        rec = existing
    else:
        rec = ShotCountRecord(
            org_id=mold.org_id,
            mold_id=mold.id,
            work_date=work_date,
            shift_code=shift_code,
            source_type=source_type,
            input_mode=input_mode,
            raw_input_value=raw_value,
            delta_shots=delta,
            physical_counter_reading=physical_reading,
            counts_toward_pm_cycle=counts_toward_pm_cycle,
            product_code=product_code,
            batch_import_id=batch_import_id,
            validation_status="WARNING" if warnings else "OK",
            note=note,
            recorded_by=recorded_by,
            recorded_at=now,
        )
        db.add(rec)

    # 5. Update total_shots & rules (respecting reset_anchor_at!)
    mold.total_shots = max(0, mold.total_shots + net_delta)
    rec.total_shots_after = mold.total_shots
    mold.last_shot_at = now

    if counts_toward_pm_cycle:
        record_dt = datetime.combine(work_date, datetime.max.time().replace(microsecond=0))
        for rule in mold.rules:
            # Backdated record strictly before reset_anchor_at must NOT pollute new PM cycle!
            if rule.reset_anchor_at and record_dt < rule.reset_anchor_at and work_date < rule.reset_anchor_at.date():
                warnings.append(
                    f"历史补录日期 {work_date} 早于规则「{rule.rule_name}」保养清零锚点 {rule.reset_anchor_at.date()}，仅计入总寿命，不污染新周期模次"
                )
            else:
                rule.current_cycle_shots = max(0, rule.current_cycle_shots + net_delta)

        # Deduct active waiver grace shots if running under waiver
        waiver = get_active_waiver(db, mold.id)
        if waiver and net_delta > 0:
            waiver.shots_used += net_delta
            if waiver.shots_used >= waiver.grace_shots:
                waiver.status = "CONSUMED"
                warnings.append(f"主管特批宽限额度（{waiver.grace_shots} 模次）已耗尽，模具下模后将重新强锁")

    triggered = evaluate_mold_rules(db, mold, trigger_kitting_fn=trigger_kitting_fn)
    mold.version += 1
    db.flush()
    return ShotRecordOutcome(record=rec, warnings=warnings, triggered_alerts=triggered)


def reset_rules_after_pm(mold: MoldAsset, completed_rule: Optional[MaintenanceRule]):
    """
    保养验收通过后重置规则周期模次与 reset_anchor_at；
    支持高阶覆盖低阶（如 15万大保 tier_level=2 同步清零 3万小保 tier_level=1）。
    """
    now = utcnow()
    if completed_rule:
        completed_rule.current_cycle_shots = 0
        completed_rule.last_maintained_at = now
        completed_rule.reset_anchor_at = now
        completed_rule.alert_level = "NORMAL"
        completed_rule.waiver_count_in_cycle = 0
        if completed_rule.resets_lower_tiers:
            for other in mold.rules:
                if other.id != completed_rule.id and other.tier_level < completed_rule.tier_level:
                    other.current_cycle_shots = 0
                    other.last_maintained_at = now
                    other.reset_anchor_at = now
                    other.alert_level = "NORMAL"
                    other.waiver_count_in_cycle = 0
    else:
        for r in mold.rules:
            r.current_cycle_shots = 0
            r.last_maintained_at = now
            r.reset_anchor_at = now
            r.alert_level = "NORMAL"
            r.waiver_count_in_cycle = 0

    # Re-evaluate overdue_locked cleanly (keep quality_frozen & life_expired_locked intact!)
    mold.overdue_locked = any(r.alert_level == "RED" and r.lock_on_overdue for r in mold.rules)
