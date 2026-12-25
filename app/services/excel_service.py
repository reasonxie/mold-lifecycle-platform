from __future__ import annotations

import io
from datetime import date, datetime
from typing import Optional

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy.orm import Session

from app.domain.shot_math import record_shot_count
from app.domain.spare_service import check_or_reserve_rule_kitting
from app.models import AlertNotification, MoldAsset, MoldProductMap, ShotCountRecord, utcnow


def build_shot_template_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "模次批量导入模板"
    headers = ["模具编号(mold_code)", "生产日期(YYYY-MM-DD)", "班次(DAY/NIGHT)", "录入方式(DELTA_SHIFT/OUTPUT_PCS/PHYSICAL_COUNTER)", "数值(模次或产出件数)", "产品料号(可选)", "备注(可选)"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="0E2642")
    header_font = Font(bold=True, color="FFFFFF")
    for idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
        ws.column_dimensions[cell.column_letter].width = 24

    today = date.today().isoformat()
    ws.append(["MLD-INJ-0101", today, "DAY", "DELTA_SHIFT", 1250, "PRD-CONN-6920", "白班正常生产"])
    ws.append(["MLD-INJ-0104", today, "DAY", "OUTPUT_PCS", 3600, "PRD-BOX-4611", "4穴封1穴按3穴折算"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def import_shots_xlsx(
    db: Session,
    org_id: str,
    file_bytes: bytes,
    operator: str,
    conflict_policy: str = "REJECT",  # REJECT / OVERWRITE / SKIP
) -> dict:
    wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
    ws = wb.active
    batch_id = f"IMP-{utcnow().strftime('%Y%m%d%H%M%S')}"
    imported, skipped, errors, warnings = [], [], [], []

    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row or not row[0]:
            continue
        mold_code = str(row[0]).strip()
        raw_date = row[1]
        shift_code = str(row[2] or "DAY").strip().upper()
        input_mode = str(row[3] or "DELTA_SHIFT").strip().upper()
        raw_val = row[4]
        product_code = str(row[5] or "").strip() if len(row) > 5 else ""
        note = str(row[6] or "").strip() if len(row) > 6 else ""

        try:
            if isinstance(raw_date, datetime):
                wdate = raw_date.date()
            elif isinstance(raw_date, date):
                wdate = raw_date
            else:
                wdate = date.fromisoformat(str(raw_date).strip()[:10])
            val_float = float(raw_val)
        except Exception as exc:
            errors.append({"row": row_idx, "mold_code": mold_code, "error": f"日期或数值格式错误：{exc}"})
            continue

        mold = db.query(MoldAsset).filter(MoldAsset.org_id == org_id, MoldAsset.mold_code == mold_code).first()
        if not mold:
            errors.append({"row": row_idx, "mold_code": mold_code, "error": f"当前组织 {org_id} 下未找到模具 {mold_code}"})
            continue

        try:
            outcome = record_shot_count(
                db=db,
                mold=mold,
                work_date=wdate,
                shift_code=shift_code,
                source_type="EXCEL",
                input_mode=input_mode,
                raw_value=val_float,
                recorded_by=operator,
                product_code=product_code,
                conflict_policy=conflict_policy,
                batch_import_id=batch_id,
                note=note,
                trigger_kitting_fn=check_or_reserve_rule_kitting,
            )
            if outcome.conflict_detected:
                skipped.append({"row": row_idx, "mold_code": mold_code, "reason": "重复班次已跳过"})
            else:
                imported.append({"row": row_idx, "mold_code": mold_code, "delta_shots": outcome.record.delta_shots, "total_after": mold.total_shots})
                for w in outcome.warnings:
                    warnings.append({"row": row_idx, "mold_code": mold_code, "warning": w})
        except ValueError as exc:
            errors.append({"row": row_idx, "mold_code": mold_code, "error": str(exc)})

    db.commit()
    return {
        "batch_id": batch_id,
        "imported_count": len(imported),
        "skipped_count": len(skipped),
        "error_count": len(errors),
        "imported": imported,
        "skipped": skipped,
        "errors": errors,
        "warnings": warnings,
    }


def reconcile_erp_output_sku(
    db: Session,
    org_id: str,
    erp_rows: list[dict],  # [{"product_code": "...", "erp_qty": 12000}]
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
) -> list[dict]:
    """
    PK-06: 按 SKU 聚合维度对比 ERP 同期入库量 vs ∑(适用该 SKU 的各副模具实录模次 × 启用穴数)，
    完美兼容「一品多模」场景，偏差超 ±15% 自动生成对账差异告警。
    """
    results = []
    for row in erp_rows:
        sku = str(row.get("product_code", "")).strip()
        erp_qty = float(row.get("erp_qty", 0) or 0)
        if not sku:
            continue
        maps = (
            db.query(MoldProductMap)
            .join(MoldAsset, MoldAsset.id == MoldProductMap.mold_id)
            .filter(MoldAsset.org_id == org_id, MoldProductMap.product_code == sku)
            .all()
        )
        mold_ids = [mp.mold_id for mp in maps]
        cav_map = {mp.mold_id: max(1, mp.active_cavities or mp.design_cavities or 1) for mp in maps}
        mold_codes = [mp.mold.mold_code for mp in maps]

        recorded_pcs = 0.0
        if mold_ids:
            q = db.query(ShotCountRecord).filter(
                ShotCountRecord.org_id == org_id,
                ShotCountRecord.mold_id.in_(mold_ids),
                ShotCountRecord.source_type != "TRIAL",
            )
            if date_from:
                q = q.filter(ShotCountRecord.work_date >= date_from)
            if date_to:
                q = q.filter(ShotCountRecord.work_date <= date_to)
            for rec in q.all():
                recorded_pcs += rec.delta_shots * cav_map.get(rec.mold_id, 1)

        if erp_qty > 0:
            variance_pct = round(((recorded_pcs - erp_qty) / erp_qty) * 100.0, 1)
        else:
            variance_pct = 0.0 if recorded_pcs == 0 else 100.0

        is_anomaly = (erp_qty > 0 and recorded_pcs == 0) or abs(variance_pct) > 15.0
        status = "ANOMALY" if is_anomaly else "MATCHED"
        if is_anomaly:
            db.add(AlertNotification(
                org_id=org_id,
                alert_type="ERP_DIFF",
                severity="WARNING",
                target_roles=["CLERK", "PMC", "SUPERVISOR"],
                mold_code=",".join(mold_codes[:2]),
                title=f"【PK-06 ERP 产量对账偏差】SKU {sku} 偏差 {variance_pct:+.1f}%",
                message=f"ERP 同期完工 {int(erp_qty):,} 件，适用模具组（{', '.join(mold_codes) or '无映射'}）折算仅 {int(recorded_pcs):,} 件，请核查漏报模次或封穴状态。",
            ))
        results.append({
            "product_code": sku,
            "applicable_molds": mold_codes,
            "erp_qty": int(erp_qty),
            "recorded_mold_pcs": int(recorded_pcs),
            "variance_pct": variance_pct,
            "status": status,
        })
    db.commit()
    return results


def export_scheduling_capacity_xlsx(db: Session, org_id: str) -> bytes:
    """导出 高级排产系统（APS / AI 排产）所需的「模具-产品-机台-穴数-标准CT-换模时长-保养余量」权威底表。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "AI排产模具产能底表"
    headers = [
        "组织编码", "模具编号", "模具名称", "工艺类型", "穴数模式", "适用产品料号",
        "设计穴数", "当前启用穴数(封穴)", "标准CT(秒)", "换模洗料(分钟)",
        "单模物理极限(模/时)", "适配机台清单", "当前状态", "拦截锁", "主规则剩余模次",
    ]
    ws.append(headers)
    fill = PatternFill("solid", fgColor="0E2642")
    font = Font(bold=True, color="FFFFFF")
    for idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=idx)
        c.fill = fill
        c.font = font
        ws.column_dimensions[c.column_letter].width = 18

    molds = db.query(MoldAsset).filter(MoldAsset.org_id == org_id).order_by(MoldAsset.mold_code).all()
    for m in molds:
        locks = []
        if m.quality_frozen:
            locks.append("质量冻结")
        if m.overdue_locked:
            locks.append("超周期锁")
        if m.life_expired_locked:
            locks.append("总寿命锁")
        shot_rule = next((r for r in m.rules if r.cycle_shots > 0), None)
        rem_shots = (shot_rule.cycle_shots - shot_rule.current_cycle_shots) if shot_rule else "-"
        prods = m.products or [None]
        for p in prods:
            ws.append([
                m.org_id,
                m.mold_code,
                m.name,
                m.process_type,
                m.cavity_mode,
                p.product_code if p else "-",
                p.design_cavities if p else 1,
                p.active_cavities if p else 1,
                m.std_cycle_time_sec,
                m.changeover_minutes,
                m.max_shots_per_hour,
                ",".join(m.compatible_equipment_codes or []),
                m.lifecycle_status,
                "/".join(locks) if locks else "正常",
                rem_shots,
            ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
