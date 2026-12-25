from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now().replace(microsecond=0)


class OrgUnit(Base):
    __tablename__ = "org_unit"

    org_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    org_name: Mapped[str] = mapped_column(String(64), nullable=False)
    division: Mapped[str] = mapped_column(String(32), nullable=False)  # OVERSEAS / DOMESTIC / MOLD / GROUP
    notify_channel: Mapped[str] = mapped_column(String(32), default="CORP_MAIL")
    has_mes: Mapped[bool] = mapped_column(Boolean, default=False)
    mes_mode: Mapped[str] = mapped_column(String(32), default="NONE")  # NONE / EXT_MES_READONLY
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(64), nullable=False)
    employee_no: Mapped[str] = mapped_column(String(32), nullable=False)
    org_id: Mapped[str] = mapped_column(String(32), ForeignKey("org_unit.org_id"), nullable=False)
    roles: Mapped[list] = mapped_column(JSON, default=list)
    # Roles: ADMIN, WAREHOUSE, LINE_LEADER, CLERK, TECHNICIAN, SUPERVISOR, DESIGNER, PMC, QE, MANAGER
    email: Mapped[str] = mapped_column(String(128), default="")
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    hr_status: Mapped[str] = mapped_column(String(16), default="ACTIVE")  # ACTIVE / DEPARTED
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SystemSetting(Base):
    __tablename__ = "system_setting"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str] = mapped_column(String(256), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class LocationNode(Base):
    __tablename__ = "location_node"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), ForeignKey("org_unit.org_id"), nullable=False, index=True)
    location_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    node_type: Mapped[str] = mapped_column(String(24), nullable=False)  # ZONE / RACK_SLOT / MACHINE / REPAIR_BENCH / CART / VENDOR
    zone_name: Mapped[str] = mapped_column(String(64), default="A区模具库")
    rack_code: Mapped[str] = mapped_column(String(32), default="")
    level_no: Mapped[int] = mapped_column(Integer, default=1)
    slot_no: Mapped[int] = mapped_column(Integer, default=1)
    max_slot_count: Mapped[int] = mapped_column(Integer, default=1)
    max_weight_kg: Mapped[float] = mapped_column(Float, default=500.0)
    dimensions_mm: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    amr_eligible: Mapped[bool] = mapped_column(Boolean, default=False)


class Equipment(Base):
    __tablename__ = "equipment"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), ForeignKey("org_unit.org_id"), nullable=False, index=True)
    equipment_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    process_type: Mapped[str] = mapped_column(String(24), nullable=False)  # INJECTION / STAMPING / ASSEMBLY / PACKAGING / DIECASTING
    tonnage: Mapped[float] = mapped_column(Float, default=120.0)
    mounting_cardinality: Mapped[str] = mapped_column(String(24), default="ONE_TO_ONE")  # ONE_TO_ONE / MANY_TO_ONE
    location_node_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("location_node.id"), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ShiftCalendar(Base):
    __tablename__ = "shift_calendar"

    shift_code: Mapped[str] = mapped_column(String(16), primary_key=True)  # DAY / NIGHT
    shift_name: Mapped[str] = mapped_column(String(32), nullable=False)
    effective_hours: Mapped[float] = mapped_column(Float, default=11.0)
    start_time: Mapped[str] = mapped_column(String(8), default="08:00")
    end_time: Mapped[str] = mapped_column(String(8), default="20:00")


class MoldAsset(Base):
    __tablename__ = "mold_asset"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), ForeignKey("org_unit.org_id"), nullable=False, index=True)
    mold_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    asset_category: Mapped[str] = mapped_column(String(24), default="MOLD")  # MOLD / FIXTURE / GAUGE
    process_type: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    # INJECTION / STAMPING / ASSEMBLY / PACKAGING / DIECASTING
    cavity_mode: Mapped[str] = mapped_column(String(24), default="SINGLE")
    # SINGLE / FAMILY / INSERT_SWITCH / UNIT_OR_BATCH
    customer_project: Mapped[str] = mapped_column(String(64), default="")
    owner_engineer: Mapped[str] = mapped_column(String(64), default="")
    weight_kg: Mapped[float] = mapped_column(Float, default=45.0)
    dimensions_mm: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    # AI scheduling & PK-04 baselines
    std_cycle_time_sec: Mapped[float] = mapped_column(Float, default=24.0)
    changeover_minutes: Mapped[int] = mapped_column(Integer, default=35)
    max_shots_per_hour: Mapped[int] = mapped_column(Integer, default=180)
    compatible_equipment_codes: Mapped[list] = mapped_column(JSON, default=list)

    # Dual-dimension State Machine
    lifecycle_status: Mapped[str] = mapped_column(String(32), default="IN_STORAGE", index=True)
    # DESIGN_REVIEW / TRIAL / IN_STORAGE / IN_TRANSIT / IN_PRODUCTION /
    # PENDING_PM / IN_PM / PENDING_REPAIR / IN_REPAIR / ECN / OUTSOURCED / ARCHIVED / SCRAPPED
    overdue_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    life_expired_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    quality_frozen: Mapped[bool] = mapped_column(Boolean, default=False)
    quality_freeze_reason: Mapped[str] = mapped_column(String(256), default="")

    # Space & tracking
    home_location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("location_node.id"), nullable=True)
    current_location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("location_node.id"), nullable=True)
    current_equipment_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("equipment.id"), nullable=True)
    last_handled_by: Mapped[str] = mapped_column(String(64), default="系统初始化")
    last_moved_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    mounted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_shot_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    vendor_expected_return: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    vendor_name: Mapped[str] = mapped_column(String(128), default="")

    # Life metrics
    total_shots: Mapped[int] = mapped_column(Integer, default=0)
    design_life_shots: Mapped[int] = mapped_column(Integer, default=500000)
    process_attrs: Mapped[dict] = mapped_column(JSON, default=dict)
    blueprint_file: Mapped[str] = mapped_column(String(256), default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    products: Mapped[list["MoldProductMap"]] = relationship(back_populates="mold", cascade="all, delete-orphan")
    rules: Mapped[list["MaintenanceRule"]] = relationship(back_populates="mold", cascade="all, delete-orphan")


class MoldProductMap(Base):
    __tablename__ = "mold_product_map"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id", ondelete="CASCADE"), nullable=False, index=True)
    product_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    product_name: Mapped[str] = mapped_column(String(128), default="")
    design_cavities: Mapped[int] = mapped_column(Integer, default=4)
    active_cavities: Mapped[int] = mapped_column(Integer, default=4)  # supports sealed cavity (封穴)
    is_primary_for_family: Mapped[bool] = mapped_column(Boolean, default=True)
    batch_unit_factor: Mapped[float] = mapped_column(Float, default=1.0)

    mold: Mapped["MoldAsset"] = relationship(back_populates="products")


class MaintenanceRule(Base):
    __tablename__ = "maintenance_rule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id", ondelete="CASCADE"), nullable=False, index=True)
    rule_name: Mapped[str] = mapped_column(String(64), nullable=False)
    tier_level: Mapped[int] = mapped_column(Integer, default=1)  # 1=小保, 2=大保
    resets_lower_tiers: Mapped[bool] = mapped_column(Boolean, default=True)
    trigger_mode: Mapped[str] = mapped_column(String(16), default="SHOT")  # SHOT / TIME / HYBRID
    time_basis: Mapped[str] = mapped_column(String(32), default="CALENDAR_SINCE_PM")
    # CALENDAR_SINCE_PM / CONSECUTIVE_IDLE_DAYS
    cycle_shots: Mapped[int] = mapped_column(Integer, default=30000)
    warn_l1_shots: Mapped[int] = mapped_column(Integer, default=25000)
    warn_l2_shots: Mapped[int] = mapped_column(Integer, default=28000)
    cycle_days: Mapped[int] = mapped_column(Integer, default=0)
    warn_l1_days: Mapped[int] = mapped_column(Integer, default=7)
    warn_l2_days: Mapped[int] = mapped_column(Integer, default=3)
    current_cycle_shots: Mapped[int] = mapped_column(Integer, default=0)
    last_maintained_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    reset_anchor_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    checklist_items: Mapped[list] = mapped_column(JSON, default=list)
    alert_level: Mapped[str] = mapped_column(String(16), default="NORMAL")  # NORMAL / YELLOW / ORANGE / RED
    lock_on_overdue: Mapped[bool] = mapped_column(Boolean, default=True)
    waiver_count_in_cycle: Mapped[int] = mapped_column(Integer, default=0)

    mold: Mapped["MoldAsset"] = relationship(back_populates="rules")


class MoldWaiverRecord(Base):
    __tablename__ = "mold_waiver_record"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False, index=True)
    rule_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("maintenance_rule.id"), nullable=True)
    approved_by: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(256), nullable=False)
    grace_shots: Mapped[int] = mapped_column(Integer, default=1000)
    shots_used: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")  # ACTIVE / EXPIRED / CONSUMED / REVOKED
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ShotCountRecord(Base):
    __tablename__ = "shot_count_record"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False, index=True)
    work_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift_code: Mapped[str] = mapped_column(String(16), default="DAY")
    source_type: Mapped[str] = mapped_column(String(24), default="PDA")
    # EXCEL / PDA / PAD / MES_SYNC / IOT / TRIAL
    input_mode: Mapped[str] = mapped_column(String(24), default="DELTA_SHIFT")
    # DELTA_SHIFT / OUTPUT_PCS / PHYSICAL_COUNTER
    raw_input_value: Mapped[float] = mapped_column(Float, default=0.0)
    delta_shots: Mapped[int] = mapped_column(Integer, nullable=False)
    physical_counter_reading: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    total_shots_after: Mapped[int] = mapped_column(Integer, default=0)
    counts_toward_pm_cycle: Mapped[bool] = mapped_column(Boolean, default=True)
    product_code: Mapped[str] = mapped_column(String(64), default="")
    batch_import_id: Mapped[str] = mapped_column(String(64), default="")
    validation_status: Mapped[str] = mapped_column(String(16), default="OK")  # OK / WARNING / BLOCKED
    note: Mapped[str] = mapped_column(String(256), default="")
    recorded_by: Mapped[str] = mapped_column(String(64), default="system")
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MoldDispatchOrder(Base):
    __tablename__ = "mold_dispatch_order"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    order_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False)
    target_equipment_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("equipment.id"), nullable=True)
    planned_product_code: Mapped[str] = mapped_column(String(64), default="")
    exec_mode: Mapped[str] = mapped_column(String(16), default="MANUAL")  # MANUAL / AMR
    status: Mapped[str] = mapped_column(String(24), default="PLANNED")  # PLANNED / PICKED / MOUNTED / CANCELLED
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MoldMovementLog(Base):
    __tablename__ = "mold_movement_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False, index=True)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # CHECKOUT / RETURN / MOVE / MOUNT / UNMOUNT / OUTSOURCE_OUT / OUTSOURCE_IN / CANCEL_TRANSIT
    from_location_code: Mapped[str] = mapped_column(String(64), default="")
    to_location_code: Mapped[str] = mapped_column(String(64), default="")
    equipment_code: Mapped[str] = mapped_column(String(64), default="")
    operator: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MaintenanceOrder(Base):
    __tablename__ = "maintenance_order"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    order_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False, index=True)
    rule_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("maintenance_rule.id"), nullable=True)
    tier_level: Mapped[int] = mapped_column(Integer, default=1)
    order_type: Mapped[str] = mapped_column(String(24), default="PRE_PM")  # PRE_PM / MANDATORY_PM / IDLE_RUST
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    # PENDING / IN_PROGRESS / PENDING_SYNC_APPROVAL / COMPLETED_ASYNC_REVIEW / CLOSED / REJECTED
    kitting_status: Mapped[str] = mapped_column(String(24), default="OK")  # OK / SHORTAGE / RESERVED
    assigned_to: Mapped[str] = mapped_column(String(64), default="")
    checklist_results: Mapped[list] = mapped_column(JSON, default=list)
    photo_urls: Mapped[list] = mapped_column(JSON, default=list)
    qa_review_status: Mapped[str] = mapped_column(String(24), default="PENDING")  # PENDING / APPROVED / REJECTED
    qa_reviewer: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RepairOrder(Base):
    __tablename__ = "repair_order"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    order_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False, index=True)
    urgency: Mapped[str] = mapped_column(String(16), default="NORMAL")  # EMERGENCY_STOP / NORMAL
    status: Mapped[str] = mapped_column(String(24), default="OPEN")
    # OPEN / IN_PROGRESS / PENDING_SYNC_APPROVAL / COMPLETED_ASYNC_REVIEW / CLOSED / REJECTED
    symptom_desc: Mapped[str] = mapped_column(Text, default="")
    reported_by: Mapped[str] = mapped_column(String(64), default="")
    assigned_to: Mapped[str] = mapped_column(String(64), default="")

    # Mandatory 4-tuple (PK-08)
    fault_part: Mapped[str] = mapped_column(String(64), default="")
    fault_mode: Mapped[str] = mapped_column(String(64), default="")
    root_cause: Mapped[str] = mapped_column(String(128), default="")
    corrective_action: Mapped[str] = mapped_column(Text, default="")

    involves_spare_parts: Mapped[bool] = mapped_column(Boolean, default=False)
    involves_cavity_work: Mapped[bool] = mapped_column(Boolean, default=False)
    is_major_repair: Mapped[bool] = mapped_column(Boolean, default=False)
    downtime_minutes: Mapped[int] = mapped_column(Integer, default=0)
    spare_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    photo_urls: Mapped[list] = mapped_column(JSON, default=list)
    qa_review_status: Mapped[str] = mapped_column(String(24), default="PENDING")
    qa_reviewer: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class MoldTrialOrder(Base):
    __tablename__ = "mold_trial_order"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    trial_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False, index=True)
    trial_round: Mapped[int] = mapped_column(Integer, default=1)  # T1 / T2 / T3
    source_type: Mapped[str] = mapped_column(String(24), default="MAJOR_REPAIR")  # NEW_MOLD / ECN / MAJOR_REPAIR
    equipment_code: Mapped[str] = mapped_column(String(64), default="")
    deferred_dfm_items: Mapped[list] = mapped_column(JSON, default=list)
    trial_shots_logged: Mapped[int] = mapped_column(Integer, default=0)
    tech_approval_status: Mapped[str] = mapped_column(String(16), default="PENDING")  # PENDING / APPROVED / REJECTED
    tech_approver: Mapped[str] = mapped_column(String(64), default="")
    qe_approval_status: Mapped[str] = mapped_column(String(16), default="PENDING")
    qe_approver: Mapped[str] = mapped_column(String(64), default="")
    result: Mapped[str] = mapped_column(String(24), default="OPEN")
    # OPEN / PASS / FAIL_REPAIR / FAIL_ECN / FAIL_REDESIGN / SCRAP
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SparePart(Base):
    __tablename__ = "spare_part"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    part_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    spec: Mapped[str] = mapped_column(String(128), default="")
    category: Mapped[str] = mapped_column(String(32), default="顶针/司筒")
    location_code: Mapped[str] = mapped_column(String(64), default="SP-A01")
    stock_qty: Mapped[int] = mapped_column(Integer, default=0)
    safety_stock: Mapped[int] = mapped_column(Integer, default=10)
    unit_price_cny: Mapped[float] = mapped_column(Float, default=25.0)
    lead_time_days: Mapped[int] = mapped_column(Integer, default=7)


class MoldSpareBom(Base):
    __tablename__ = "mold_spare_bom"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id", ondelete="CASCADE"), nullable=False, index=True)
    rule_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("maintenance_rule.id", ondelete="SET NULL"), nullable=True)
    spare_part_id: Mapped[int] = mapped_column(Integer, ForeignKey("spare_part.id"), nullable=False)
    qty_per_service: Mapped[int] = mapped_column(Integer, default=2)
    usage_type: Mapped[str] = mapped_column(String(24), default="PM_MANDATORY")  # PM_MANDATORY / COMMON_REPAIR


class SpareReservation(Base):
    __tablename__ = "spare_reservation"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False)
    spare_part_id: Mapped[int] = mapped_column(Integer, ForeignKey("spare_part.id"), nullable=False, index=True)
    maintenance_order_id: Mapped[int] = mapped_column(Integer, ForeignKey("maintenance_order.id"), nullable=False)
    mold_id: Mapped[int] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=False)
    reserved_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE")  # ACTIVE / CONSUMED / OVERRIDDEN / RELEASED
    overridden_by_repair_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SpareInventoryTx(Base):
    __tablename__ = "spare_inventory_tx"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    spare_part_id: Mapped[int] = mapped_column(Integer, ForeignKey("spare_part.id"), nullable=False, index=True)
    tx_type: Mapped[str] = mapped_column(String(24), nullable=False)  # IN / ISSUE_REPAIR / ISSUE_PM / RETURN / ADJUST
    qty_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    mold_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=True)
    repair_order_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("repair_order.id"), nullable=True)
    maintenance_order_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("maintenance_order.id"), nullable=True)
    is_emergency_override: Mapped[bool] = mapped_column(Boolean, default=False)
    unit_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    operator: Mapped[str] = mapped_column(String(64), default="")
    note: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DefectKnowledge(Base):
    __tablename__ = "defect_knowledge"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source_repair_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("repair_order.id"), nullable=True)
    mold_code: Mapped[str] = mapped_column(String(64), default="")
    process_type: Mapped[str] = mapped_column(String(24), nullable=False)
    material_tag: Mapped[str] = mapped_column(String(64), default="")
    fault_part: Mapped[str] = mapped_column(String(64), nullable=False)
    fault_mode: Mapped[str] = mapped_column(String(64), nullable=False)
    root_cause: Mapped[str] = mapped_column(String(256), nullable=False)
    corrective_action: Mapped[str] = mapped_column(Text, nullable=False)
    recommended_spares: Mapped[list] = mapped_column(JSON, default=list)
    avg_fix_minutes: Mapped[int] = mapped_column(Integer, default=45)
    summary_text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding_vec: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LessonLearned(Base):
    __tablename__ = "lesson_learned"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ll_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    source_org_id: Mapped[str] = mapped_column(String(32), nullable=False)
    is_group_shared: Mapped[bool] = mapped_column(Boolean, default=False)
    trigger_type: Mapped[str] = mapped_column(String(24), default="AUTO_REPEAT")
    # AUTO_REPEAT / CROSS_MOLD / MAJOR_LOSS / QE_QUALITY / MANUAL
    applicable_processes: Mapped[list] = mapped_column(JSON, default=list)
    match_features: Mapped[dict] = mapped_column(JSON, default=dict)  # material, structure, fault_part
    sanitized_problem_pattern: Mapped[str] = mapped_column(Text, nullable=False)
    maintenance_guidance: Mapped[str] = mapped_column(Text, default="")
    design_prevention_rule: Mapped[str] = mapped_column(Text, nullable=False)
    source_repair_nos: Mapped[list] = mapped_column(JSON, default=list)
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1)
    suggest_tighten_cycle: Mapped[bool] = mapped_column(Boolean, default=False)
    approval_status: Mapped[str] = mapped_column(String(24), default="DRAFT")
    # DRAFT / PENDING_QE / APPROVED / REJECTED
    supervisor_approved_by: Mapped[str] = mapped_column(String(64), default="")
    qe_approved_by: Mapped[str] = mapped_column(String(64), default="")
    embedding_vec: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DesignReviewRecord(Base):
    __tablename__ = "design_review_record"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    review_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_name: Mapped[str] = mapped_column(String(128), nullable=False)
    review_type: Mapped[str] = mapped_column(String(16), default="NEW_MOLD")  # NEW_MOLD / ECN
    mold_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("mold_asset.id"), nullable=True)
    process_type: Mapped[str] = mapped_column(String(24), nullable=False)
    material_spec: Mapped[str] = mapped_column(String(64), default="")
    structure_features: Mapped[list] = mapped_column(JSON, default=list)
    target_life_shots: Mapped[int] = mapped_column(Integer, default=500000)
    design_summary: Mapped[str] = mapped_column(Text, default="")
    designer: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(24), default="IN_REVIEW")  # IN_REVIEW / SUBMITTED / APPROVED
    approved_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    items: Mapped[list["DesignReviewItem"]] = relationship(back_populates="review", cascade="all, delete-orphan")


class DesignReviewItem(Base):
    __tablename__ = "design_review_item"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[int] = mapped_column(Integer, ForeignKey("design_review_record.id", ondelete="CASCADE"), nullable=False)
    source_layer: Mapped[str] = mapped_column(String(24), nullable=False)
    # PLANT_VERIFIED (Layer 1 mandatory) / AI_INDUSTRY_REF (Layer 2 cold-start optional)
    risk_level: Mapped[str] = mapped_column(String(16), default="HIGH")  # HIGH / MEDIUM / INFO
    source_ref_code: Mapped[str] = mapped_column(String(64), default="")
    occurrence_count: Mapped[int] = mapped_column(Integer, default=0)
    prompt_title: Mapped[str] = mapped_column(String(256), nullable=False)
    prevention_advice: Mapped[str] = mapped_column(Text, nullable=False)
    disposition: Mapped[str] = mapped_column(String(24), default="PENDING")
    # PENDING / MITIGATED / NOT_APPLICABLE / DEFER_TO_TRIAL
    designer_response: Mapped[str] = mapped_column(Text, default="")

    review: Mapped["DesignReviewRecord"] = relationship(back_populates="items")


class AlertNotification(Base):
    __tablename__ = "alert_notification"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    alert_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # SHOT_YELLOW / SHOT_ORANGE / SHOT_RED / SILENT_48H / LOST_MOLD / VENDOR_OVERDUE / SPARE_SHORTAGE / ERP_DIFF / LL_DRAFT
    severity: Mapped[str] = mapped_column(String(16), default="WARNING")  # INFO / WARNING / ORANGE / CRITICAL
    target_roles: Mapped[list] = mapped_column(JSON, default=list)
    mold_code: Mapped[str] = mapped_column(String(64), default="")
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    message: Mapped[str] = mapped_column(Text, default="")
    channel: Mapped[str] = mapped_column(String(32), default="INAPP_TV_MAIL")
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    acknowledged_by: Mapped[str] = mapped_column(String(64), default="")
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class IntegrationOutboxEvent(Base):
    __tablename__ = "integration_outbox_event"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False)
    target_system: Mapped[str] = mapped_column(String(32), nullable=False)  # CORP_MAIL / IM_WEBHOOK / OA / AMR_RCS / ERP / MES_EXT
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")  # PENDING / SENT / SIMULATED / FAILED
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    operator: Mapped[str] = mapped_column(String(64), nullable=False)
    operator_roles: Mapped[str] = mapped_column(String(128), default="")
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_code: Mapped[str] = mapped_column(String(64), default="")
    before_snapshot: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    after_snapshot: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    reason: Mapped[str] = mapped_column(String(256), default="")
    client_ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
