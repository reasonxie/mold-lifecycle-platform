from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.models import (
    MaintenanceRule,
    MoldAsset,
    MoldTrialOrder,
    MoldWaiverRecord,
    SystemSetting,
    utcnow,
)

STATUS_LABELS = {
    "DESIGN_REVIEW": "设计评审中",
    "TRIAL": "试模验证",
    "IN_STORAGE": "在库待用",
    "IN_TRANSIT": "配送中",
    "IN_PRODUCTION": "生产在用",
    "PENDING_PM": "待保养",
    "IN_PM": "保养中",
    "PENDING_REPAIR": "待维修",
    "IN_REPAIR": "维修中",
    "ECN": "改模设变中",
    "OUTSOURCED": "委外加工中",
    "ARCHIVED": "封存",
    "SCRAPPED": "报废",
}

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "DESIGN_REVIEW": {"TRIAL", "SCRAPPED"},
    "TRIAL": {"IN_STORAGE", "IN_REPAIR", "ECN", "DESIGN_REVIEW", "SCRAPPED"},
    "IN_STORAGE": {"IN_TRANSIT", "PENDING_PM", "IN_PM", "PENDING_REPAIR", "IN_REPAIR", "ECN", "OUTSOURCED", "ARCHIVED", "SCRAPPED"},
    "IN_TRANSIT": {"IN_PRODUCTION", "IN_STORAGE", "IN_PM", "IN_REPAIR", "TRIAL"},
    "IN_PRODUCTION": {"IN_STORAGE", "PENDING_PM", "IN_PM", "PENDING_REPAIR", "IN_REPAIR"},
    "PENDING_PM": {"IN_PM", "IN_STORAGE", "PENDING_REPAIR"},
    "IN_PM": {"IN_STORAGE", "PENDING_REPAIR", "IN_REPAIR", "SCRAPPED"},
    "PENDING_REPAIR": {"IN_REPAIR", "IN_STORAGE"},
    "IN_REPAIR": {"IN_STORAGE", "TRIAL", "OUTSOURCED", "SCRAPPED"},
    "ECN": {"TRIAL", "OUTSOURCED", "IN_STORAGE"},
    "OUTSOURCED": {"IN_STORAGE", "TRIAL"},
    "ARCHIVED": {"PENDING_PM", "IN_STORAGE", "SCRAPPED"},
    "SCRAPPED": set(),
}


@dataclass
class GuardResult:
    allowed: bool
    level: str  # OK / SOFT_WARN / HARD_BLOCK
    rule_code: str
    message: str
    active_waiver_id: Optional[int] = None


def is_hard_lock_enabled(db: Session) -> bool:
    s = db.query(SystemSetting).filter(SystemSetting.key == "HARD_LOCK_30K").first()
    if not s:
        return True
    return s.value.lower() in ("1", "true", "hard", "yes")


def get_active_waiver(db: Session, mold_id: int) -> Optional[MoldWaiverRecord]:
    now = utcnow()
    waivers = (
        db.query(MoldWaiverRecord)
        .filter(MoldWaiverRecord.mold_id == mold_id, MoldWaiverRecord.status == "ACTIVE")
        .order_by(MoldWaiverRecord.created_at.desc())
        .all()
    )
    for w in waivers:
        if w.expires_at <= now:
            w.status = "EXPIRED"
        elif w.shots_used >= w.grace_shots:
            w.status = "CONSUMED"
        else:
            return w
    return None


def expire_active_waivers_on_unmount(db: Session, mold_id: int):
    active = (
        db.query(MoldWaiverRecord)
        .filter(MoldWaiverRecord.mold_id == mold_id, MoldWaiverRecord.status == "ACTIVE")
        .all()
    )
    for w in active:
        w.status = "CONSUMED"


def check_pk02_checkout_guard(
    db: Session,
    mold: MoldAsset,
    target_purpose: str = "PRODUCTION",  # PRODUCTION / PM / REPAIR / TRIAL / OUTSOURCE
) -> GuardResult:
    """
    PK-02 生产领模拦截守卫（严格执行正交锁优先级）：
    1. quality_frozen（最高优先级，仅 QE 解冻，主管特批不可绕过）
    2. life_expired_locked（总寿命超限，须工程师+QE延寿审批）
    3. overdue_locked（超保养红线，允许凭有效主管特批或试模单特权放行）
    4. 非法主状态检查
    """
    if target_purpose in ("PM", "REPAIR", "OUTSOURCE"):
        if mold.lifecycle_status == "SCRAPPED":
            return GuardResult(False, "HARD_BLOCK", "PK-02", f"模具 {mold.mold_code} 已报废，禁止流转")
        return GuardResult(True, "OK", "PK-02", "非量产流转允许放行")

    if target_purpose == "TRIAL":
        if mold.quality_frozen:
            return GuardResult(
                False, "HARD_BLOCK", "PK-02",
                f"【质量冻结拦截】模具 {mold.mold_code} 已被 QE 冻结（{mold.quality_freeze_reason}），须 QE 解冻"
            )
        active_trial = (
            db.query(MoldTrialOrder)
            .filter(MoldTrialOrder.mold_id == mold.id, MoldTrialOrder.result == "OPEN")
            .first()
        )
        if not active_trial:
            return GuardResult(False, "HARD_BLOCK", "PK-02", f"模具 {mold.mold_code} 无有效试模验证单，无法按试模特权领出")
        return GuardResult(True, "OK", "PK-02", f"持试模单 {active_trial.trial_no}（T{active_trial.trial_round}）特权放行")

    # PRODUCTION checkout checks
    if mold.quality_frozen:
        return GuardResult(
            False, "HARD_BLOCK", "PK-02",
            f"【PK-02 最高级拦截·QE质量冻结】模具 {mold.mold_code} 处于质量冻结状态（原因：{mold.quality_freeze_reason or '质量异常'}），主管特批不可绕过，须 QE 解冻！"
        )

    if mold.life_expired_locked:
        return GuardResult(
            False, "HARD_BLOCK", "PK-02",
            f"【PK-02 拦截·设计总寿命到期】模具 {mold.mold_code} 总模次 {mold.total_shots:,} 已达设计寿命 {mold.design_life_shots:,}，须模具工程师+QE审批延寿！"
        )

    if mold.lifecycle_status not in ("IN_STORAGE", "IN_TRANSIT"):
        return GuardResult(
            False, "HARD_BLOCK", "PK-02",
            f"【PK-02 状态非法】模具 {mold.mold_code} 当前处于「{STATUS_LABELS.get(mold.lifecycle_status, mold.lifecycle_status)}」，不可直接领出生产"
        )

    if mold.overdue_locked:
        waiver = get_active_waiver(db, mold.id)
        if waiver:
            rem = waiver.grace_shots - waiver.shots_used
            return GuardResult(
                True, "SOFT_WARN", "PK-02",
                f"【特批放行中】模具 {mold.mold_code} 持主管 {waiver.approved_by} 特批放行（剩余宽限 {rem} 模次，截止 {waiver.expires_at.strftime('%m-%d %H:%M')}）",
                active_waiver_id=waiver.id,
            )
        if is_hard_lock_enabled(db):
            return GuardResult(
                False, "HARD_BLOCK", "PK-02",
                f"【PK-02 红线强锁拦截】模具 {mold.mold_code} 已超保养红线未保养，禁止领模生产！请安排保养或由模具主管审批限次特批。"
            )
        return GuardResult(
            True, "SOFT_WARN", "PK-02",
            f"【首月软告警提醒】模具 {mold.mold_code} 已超保养红线（当前为软告警试运行模式，已放行并记录审计，请尽快安排保养）"
        )

    return GuardResult(True, "OK", "PK-02", "状态与锁检全部通过")


def transition_status(mold: MoldAsset, target_status: str):
    if mold.lifecycle_status == target_status:
        return
    allowed = ALLOWED_TRANSITIONS.get(mold.lifecycle_status, set())
    if target_status not in allowed:
        raise ValueError(
            f"非法状态流转：不能从「{STATUS_LABELS.get(mold.lifecycle_status, mold.lifecycle_status)}」直接变更为「{STATUS_LABELS.get(target_status, target_status)}」"
        )
    mold.lifecycle_status = target_status
    mold.version += 1


def grant_supervisor_waiver(
    db: Session,
    mold: MoldAsset,
    approved_by: str,
    reason: str,
    grace_shots: int = 1000,
    hours: int = 24,
) -> MoldWaiverRecord:
    if mold.quality_frozen:
        raise ValueError("该模具处于 QE 质量冻结状态，模具主管特批无法绕过质量冻结")
    if not mold.overdue_locked:
        raise ValueError("该模具当前未处于超模次锁定状态，无需特批")

    red_rules = [r for r in mold.rules if r.alert_level == "RED" and r.lock_on_overdue]
    target_rule = red_rules[0] if red_rules else (mold.rules[0] if mold.rules else None)
    if target_rule and target_rule.waiver_count_in_cycle >= 2:
        raise ValueError("同一保养周期内最多允许主管特批 2 次，当前已达上限，必须执行保养！")

    # Revoke any previous active waiver
    for old in db.query(MoldWaiverRecord).filter(MoldWaiverRecord.mold_id == mold.id, MoldWaiverRecord.status == "ACTIVE").all():
        old.status = "REVOKED"

    waiver = MoldWaiverRecord(
        mold_id=mold.id,
        rule_id=target_rule.id if target_rule else None,
        approved_by=approved_by,
        reason=reason.strip() or "客户急单临时放行",
        grace_shots=max(100, min(grace_shots, 5000)),
        expires_at=utcnow() + timedelta(hours=max(1, min(hours, 72))),
        status="ACTIVE",
    )
    if target_rule:
        target_rule.waiver_count_in_cycle += 1
    db.add(waiver)
    db.flush()
    return waiver
