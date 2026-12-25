from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy.orm import Session

from app.ai_gateway.vectors import embed_text
from app.auth import hash_password
from app.models import (
    AlertNotification,
    AuditLog,
    DefectKnowledge,
    DesignReviewItem,
    DesignReviewRecord,
    Equipment,
    IntegrationOutboxEvent,
    LessonLearned,
    LocationNode,
    MaintenanceOrder,
    MaintenanceRule,
    MoldAsset,
    MoldDispatchOrder,
    MoldMovementLog,
    MoldProductMap,
    MoldSpareBom,
    MoldTrialOrder,
    MoldWaiverRecord,
    OrgUnit,
    RepairOrder,
    ShiftCalendar,
    ShotCountRecord,
    SpareInventoryTx,
    SparePart,
    SpareReservation,
    SystemSetting,
    User,
    utcnow,
)


def seed_if_empty(db: Session):
    if db.query(OrgUnit).count() > 0:
        return

    now = utcnow()
    today = now.date()

    # 1. Organizations (DIC-001 standard codes)
    orgs = [
        OrgUnit(org_id="ORG-PLT-A", org_name="制造一厂", division="OVERSEAS", notify_channel="CORP_MAIL", has_mes=False, mes_mode="NONE"),
        OrgUnit(org_id="ORG-MOLD-CTR", org_name="集团模具中心", division="MOLD", notify_channel="CORP_MAIL", has_mes=False, mes_mode="NONE"),
        OrgUnit(org_id="ORG-PLT-B", org_name="试点制造厂", division="DOMESTIC", notify_channel="IM_WEBHOOK", has_mes=True, mes_mode="EXT_MES_READONLY"),
        OrgUnit(org_id="ORG-PLT-C", org_name="制造二厂", division="OVERSEAS", notify_channel="CORP_MAIL", has_mes=False, mes_mode="NONE"),
        OrgUnit(org_id="ORG-PLT-OS1", org_name="海外工厂A", division="OVERSEAS", notify_channel="CORP_MAIL", has_mes=False, mes_mode="NONE"),
    ]
    db.add_all(orgs)

    # 2. System Settings
    db.add_all([
        SystemSetting(key="HARD_LOCK_30K", value="true", description="到达3万次红线是否启用强锁拦截（false=首月软告警试运行）"),
        SystemSetting(key="AI_COLD_START_REF", value="true", description="新模设计评审是否展示第二层AI行业冷启动参考（显式标明非本厂历史）"),
        SystemSetting(key="SILENT_ALERT_HOURS", value="48", description="在机无模次更新静默催办阈值（小时）"),
    ])

    # 3. Shifts
    db.add_all([
        ShiftCalendar(shift_code="DAY", shift_name="白班", effective_hours=11.0, start_time="08:00", end_time="20:00"),
        ShiftCalendar(shift_code="NIGHT", shift_name="夜班", effective_hours=11.0, start_time="20:00", end_time="08:00"),
    ])

    # 4. Users (RBAC roles)
    users = [
        User(username="admin", full_name="系统管理员", employee_no="IT-001", org_id="ORG-PLT-A", roles=["ADMIN", "SUPERVISOR", "QE", "DESIGNER", "PMC", "WAREHOUSE", "TECHNICIAN", "LINE_LEADER", "CLERK"], email="it-admin@company.local", password_hash=hash_password("MoldAdmin@2026")),
        User(username="supervisor", full_name="张主管", employee_no="EMP-102", org_id="ORG-PLT-A", roles=["SUPERVISOR", "PMC"], email="mold-sup@company.local", password_hash=hash_password("Mold@2026")),
        User(username="qe", full_name="质量工程师(QE)", employee_no="EMP-205", org_id="ORG-PLT-A", roles=["QE"], email="qe@company.local", password_hash=hash_password("Mold@2026")),
        User(username="designer", full_name="陈设计", employee_no="MJ-008", org_id="ORG-MOLD-CTR", roles=["DESIGNER", "SUPERVISOR"], email="design@company.local", password_hash=hash_password("Mold@2026")),
        User(username="tech", full_name="修模技师A", employee_no="EMP-311", org_id="ORG-PLT-A", roles=["TECHNICIAN"], email="tech@company.local", password_hash=hash_password("Mold@2026")),
        User(username="warehouse", full_name="库管员A", employee_no="EMP-408", org_id="ORG-PLT-A", roles=["WAREHOUSE", "LINE_LEADER"], email="wh@company.local", password_hash=hash_password("Mold@2026")),
        User(username="pmc", full_name="计划员A", employee_no="EMP-501", org_id="ORG-PLT-A", roles=["PMC", "CLERK"], email="pmc@company.local", password_hash=hash_password("Mold@2026")),
        User(username="departed_demo", full_name="离职演示员", employee_no="EMP-999", org_id="ORG-PLT-A", roles=["LINE_LEADER"], is_active=False, hr_status="DEPARTED", password_hash=hash_password("Mold@2026")),
    ]
    db.add_all(users)
    db.flush()

    # 5. Locations (4-level rack slots, machines, repair benches, carts, vendor)
    locs_spec = [
        # ORG-PLT-A Racks (A01, A02, B01 multi-slot light jigs)
        ("ORG-PLT-A", "PA-MLD-R01-L1-01", "模具库A区-1架1层1格", "RACK_SLOT", "A区注塑模库", "R01", 1, 1, 1, 300.0, True),
        ("ORG-PLT-A", "PA-MLD-R01-L1-02", "模具库A区-1架1层2格", "RACK_SLOT", "A区注塑模库", "R01", 1, 2, 1, 300.0, True),
        ("ORG-PLT-A", "PA-MLD-R01-L2-01", "模具库A区-1架2层1格", "RACK_SLOT", "A区注塑模库", "R01", 2, 1, 1, 200.0, False),
        ("ORG-PLT-A", "PA-MLD-R01-L2-02", "模具库A区-1架2层2格", "RACK_SLOT", "A区注塑模库", "R01", 2, 2, 1, 200.0, False),
        ("ORG-PLT-A", "PA-MLD-R02-L1-01", "模具库A区-2架1层1格", "RACK_SLOT", "A区注塑模库", "R02", 1, 1, 1, 300.0, True),
        ("ORG-PLT-A", "PA-MLD-R02-L1-02", "模具库A区-2架1层2格", "RACK_SLOT", "A区注塑模库", "R02", 1, 2, 1, 300.0, True),
        ("ORG-PLT-A", "PA-MLD-R02-L2-01", "模具库A区-2架2层1格", "RACK_SLOT", "A区注塑模库", "R02", 2, 1, 1, 200.0, False),
        ("ORG-PLT-A", "PA-MLD-R02-L2-02", "模具库A区-2架2层2格", "RACK_SLOT", "A区注塑模库", "R02", 2, 2, 1, 200.0, False),
        ("ORG-PLT-A", "PA-JIG-B01-L1-01", "轻小治具B区-1架多格周转位", "RACK_SLOT", "B区轻小治具库", "B01", 1, 1, 6, 120.0, True),
        ("ORG-PLT-A", "PA-JIG-B01-L1-02", "轻小治具B区-1架包装模位", "RACK_SLOT", "B区轻小治具库", "B01", 1, 2, 4, 120.0, True),
        # Machines
        ("ORG-PLT-A", "PA-INJ-M06", "成型车间-6号注塑机(160T)", "MACHINE", "成型注塑区", "INJ", 1, 6, 1, 500.0, False),
        ("ORG-PLT-A", "PA-INJ-M09", "成型车间-9号注塑机(120T)", "MACHINE", "成型注塑区", "INJ", 1, 9, 1, 500.0, False),
        ("ORG-PLT-A", "PA-INJ-M11", "成型车间-11号注塑机(180T)", "MACHINE", "成型注塑区", "INJ", 1, 11, 1, 500.0, False),
        ("ORG-PLT-A", "PA-INJ-M12", "成型车间-12号注塑机(120T)", "MACHINE", "成型注塑区", "INJ", 1, 12, 1, 500.0, True),
        ("ORG-PLT-A", "PA-STP-S02", "冲压车间-2号高速冲床(60T)", "MACHINE", "冲压区", "STP", 1, 2, 1, 400.0, False),
        ("ORG-PLT-A", "PA-ASM-L01-ST01", "组立1线-1号多治具工位", "MACHINE", "组立装配区", "ASM", 1, 1, 4, 150.0, True),
        ("ORG-PLT-A", "PA-PKG-P02", "包装区-2号吸塑热封机", "MACHINE", "包装区", "PKG", 1, 2, 2, 200.0, True),
        # Repair benches, cart, vendor
        ("ORG-PLT-A", "PA-REP-T01", "修模区-1号保养/修模台", "REPAIR_BENCH", "修模保养区", "REP", 1, 1, 3, 600.0, True),
        ("ORG-PLT-A", "PA-REP-T02", "修模区-2号精修台", "REPAIR_BENCH", "修模保养区", "REP", 1, 2, 3, 600.0, True),
        ("ORG-PLT-A", "CRT-01-S1", "1号轻载模具料车(兼容AMR)", "CART", "移动转运", "CRT", 1, 1, 3, 250.0, True),
        ("ORG-PLT-A", "VND-HT-01", "协力热处理/委外修模厂", "VENDOR", "委外协力", "VND", 1, 1, 20, 5000.0, False),
        # ORG-MOLD-CTR (Mold Division)
        ("ORG-MOLD-CTR", "MC-DES-01", "集团模具中心-设计评审区", "ZONE", "技术部设计科", "DES", 1, 1, 50, 5000.0, False),
        ("ORG-MOLD-CTR", "MC-TRY-M01", "集团模具中心-试模1号机", "MACHINE", "工程科试模区", "TRY", 1, 1, 1, 800.0, False),
        # ORG-PLT-B (Plant-B External MES readonly complement)
        ("ORG-PLT-B", "PB-MLD-A01-L1-01", "试点厂模具库-A1架1层1格", "RACK_SLOT", "试点厂模具库", "A01", 1, 1, 1, 300.0, False),
        ("ORG-PLT-B", "PB-INJ-M22", "试点厂成型-22号注塑机(MES联网)", "MACHINE", "试点厂成型区", "INJ", 1, 22, 1, 500.0, False),
    ]
    loc_map: dict[str, LocationNode] = {}
    for org_id, code, name, ntype, zone, rack, lv, sl, cap, wt, amr in locs_spec:
        node = LocationNode(
            org_id=org_id, location_code=code, name=name, node_type=ntype,
            zone_name=zone, rack_code=rack, level_no=lv, slot_no=sl,
            max_slot_count=cap, max_weight_kg=wt, amr_eligible=amr,
        )
        db.add(node)
        loc_map[code] = node
    db.flush()

    # 6. Equipment
    eq_spec = [
        ("ORG-PLT-A", "EQP-INJ-M06", "6号注塑机(160T)", "INJECTION", 160, "ONE_TO_ONE", "PA-INJ-M06"),
        ("ORG-PLT-A", "EQP-INJ-M09", "9号注塑机(120T)", "INJECTION", 120, "ONE_TO_ONE", "PA-INJ-M09"),
        ("ORG-PLT-A", "EQP-INJ-M11", "11号注塑机(180T)", "INJECTION", 180, "ONE_TO_ONE", "PA-INJ-M11"),
        ("ORG-PLT-A", "EQP-INJ-M12", "12号注塑机(120T)", "INJECTION", 120, "ONE_TO_ONE", "PA-INJ-M12"),
        ("ORG-PLT-A", "EQP-STP-S02", "2号高速冲床(60T)", "STAMPING", 60, "ONE_TO_ONE", "PA-STP-S02"),
        ("ORG-PLT-A", "EQP-ASM-L01", "组立1线1号多治具工位", "ASSEMBLY", 5, "MANY_TO_ONE", "PA-ASM-L01-ST01"),
        ("ORG-PLT-A", "EQP-PKG-P02", "2号吸塑热封包装机", "PACKAGING", 10, "MANY_TO_ONE", "PA-PKG-P02"),
        ("ORG-MOLD-CTR", "EQP-MC-T01", "模具中心试模1号机(180T)", "INJECTION", 180, "ONE_TO_ONE", "MC-TRY-M01"),
        ("ORG-PLT-B", "EQP-PB-M22", "试点厂22号注塑机(外部MES)", "INJECTION", 150, "ONE_TO_ONE", "PB-INJ-M22"),
    ]
    eq_map: dict[str, Equipment] = {}
    for org_id, ecode, name, proc, ton, card, lcode in eq_spec:
        eq = Equipment(
            org_id=org_id, equipment_code=ecode, name=name, process_type=proc,
            tonnage=ton, mounting_cardinality=card, location_node_id=loc_map[lcode].id,
        )
        db.add(eq)
        eq_map[ecode] = eq
    db.flush()

    # 7. Spare Parts (ORG-PLT-A)
    parts_spec = [
        ("PRT-EJ-30150", "SKH51 耐磨顶针", "φ3.0×150mm", "顶针/司筒", "SP-A01", 4, 10, 38.0, 5),
        ("PRT-OR-1202", "耐高温氟胶 O 型圈", "12×2.0mm 220℃", "密封件", "SP-A03", 18, 15, 6.5, 3),
        ("PRT-HT-220", "热流道热嘴加热圈", "220V 350W φ18", "热流道备件", "SP-B02", 3, 6, 185.0, 10),
        ("PRT-TC-J01", "J型铠装热电偶", "φ1.5×1200mm", "热流道备件", "SP-B04", 12, 8, 65.0, 7),
        ("PRT-PN-045", "钨钢精密冲头", "SKD11/钨钢 φ4.5", "冲压刃口", "SP-C01", 2, 6, 320.0, 12),
        ("PRT-SN-18", "电感式防错接近传感器", "M8 PNP 24V", "治具气电", "SP-D01", 14, 8, 95.0, 5),
    ]
    part_map: dict[str, SparePart] = {}
    for code, name, spec, cat, loc, qty, safe, price, lead in parts_spec:
        p = SparePart(
            org_id="ORG-PLT-A", part_code=code, name=name, spec=spec,
            category=cat, location_code=loc, stock_qty=qty, safety_stock=safe,
            unit_price_cny=price, lead_time_days=lead,
        )
        db.add(p)
        part_map[code] = p
    db.flush()

    # 8. Representative Molds across 5 processes & 3 orgs
    molds_data = [
        # (org, code, name, cat, proc, cav_mode, proj, eng, wt, ct, chg, max_h, compat, status, ovd, life_lk, qf, qf_r, home, cur, eq, tot, life, attrs, prods, rules, last_shot_hrs_ago, moved_hrs_ago)
        (
            "ORG-PLT-A", "MLD-INJ-0101", "防水连接器4穴护套模", "MOLD", "INJECTION", "SINGLE",
            "海外线束A项目", "工程师A", 68.0, 22.0, 35, 190, ["EQP-INJ-M12", "EQP-INJ-M09"],
            "IN_PRODUCTION", False, False, False, "",
            "PA-MLD-R01-L1-01", "PA-INJ-M12", "EQP-INJ-M12", 148450, 500000,
            {"cavities": 4, "material": "PA66+30%GF", "gate_type": "点浇口", "tonnage": "120T", "cooling_loops": 4},
            [("PRD-CONN-6920", "4Pin防水护套", 4, 4, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 28450, "ORANGE", True),
             ("15万次深度大保", 2, True, "SHOT", "CALENDAR_SINCE_PM", 150000, 135000, 145000, 0, 148450, "ORANGE", True)],
            4, 18,
        ),
        (
            "ORG-PLT-A", "MLD-INJ-0102", "保险盒主壳体4穴热流道模", "MOLD", "INJECTION", "SINGLE",
            "新能源高压盒B项目", "工程师A", 92.0, 28.0, 45, 150, ["EQP-INJ-M11", "EQP-INJ-M06"],
            "IN_REPAIR", False, False, False, "",
            "PA-MLD-R01-L1-02", "PA-REP-T02", None, 142300, 500000,
            {"cavities": 4, "material": "PA66+30%GF", "gate_type": "热流道4点针阀", "tonnage": "180T", "cooling_loops": 6},
            [("PRD-BOX-4069", "主保险盒壳体", 4, 4, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 22300, "NORMAL", True)],
            6, 2,
        ),
        (
            "ORG-PLT-A", "MLD-INJ-0103", "接插件锁片8穴精密模", "MOLD", "INJECTION", "SINGLE",
            "海外线束A项目", "工程师B", 52.0, 18.0, 30, 230, ["EQP-INJ-M09", "EQP-INJ-M12"],
            "IN_STORAGE", True, False, False, "",
            "PA-MLD-R01-L2-01", "PA-MLD-R01-L2-01", None, 90400, 500000,
            {"cavities": 8, "material": "PBT+15%GF", "gate_type": "潜伏浇口", "tonnage": "120T", "cooling_loops": 4},
            [("PRD-LOCK-3108", "二次锁片TPA", 8, 8, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 30400, "RED", True)],
            26, 26,
        ),
        (
            "ORG-PLT-A", "MLD-INJ-0104", "线束固定支架4穴模(封1穴)", "MOLD", "INJECTION", "SINGLE",
            "海外线束C项目", "工程师C", 58.0, 24.0, 30, 180, ["EQP-INJ-M09"],
            "IN_PRODUCTION", False, False, False, "",
            "PA-MLD-R01-L2-02", "PA-INJ-M09", "EQP-INJ-M09", 85600, 400000,
            {"cavities": 4, "material": "PA66+30%GF", "gate_type": "冷流道侧浇口", "tonnage": "120T", "sealed_cavity_note": "4号穴顶针孔暂封"},
            [("PRD-BOX-4611", "线束固定卡扣", 4, 3, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 25600, "YELLOW", True)],
            5, 20,
        ),
        (
            "ORG-PLT-A", "MLD-INJ-0105", "左右对称护套共模(2+2穴)", "MOLD", "INJECTION", "FAMILY",
            "海外线束A项目", "工程师B", 74.0, 26.0, 40, 160, ["EQP-INJ-M11"],
            "IN_PRODUCTION", False, False, False, "",
            "PA-MLD-R02-L1-01", "PA-INJ-M11", "EQP-INJ-M11", 61200, 500000,
            {"cavities": 4, "material": "ABS+PC", "gate_type": "热流道2点", "tonnage": "180T"},
            [("PRD-HSG-7701-LH", "左护套(LH)", 2, 2, True), ("PRD-HSG-7701-RH", "右护套(RH)", 2, 2, False)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 14200, "NORMAL", True)],
            54, 60,  # >48h silent -> triggers PK-05!
        ),
        (
            "ORG-PLT-A", "MLD-INJ-0106", "高压互锁连接器主模", "MOLD", "INJECTION", "SINGLE",
            "新能源高压B项目", "工程师A", 86.0, 30.0, 45, 140, ["EQP-INJ-M06"],
            "IN_STORAGE", False, False, True, "首件平面度超差0.08mm，待QE复核型腔尺寸",
            "PA-MLD-R02-L1-02", "PA-MLD-R02-L1-02", None, 48900, 500000,
            {"cavities": 2, "material": "PA66+35%GF", "gate_type": "热流道", "tonnage": "160T"},
            [("PRD-HV-9012", "高压互锁外壳", 2, 2, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 18900, "NORMAL", True)],
            36, 36,
        ),
        (
            "ORG-PLT-A", "MLD-INJ-0107", "继电器底座4穴模(特批运行)", "MOLD", "INJECTION", "SINGLE",
            "海外急单D项目", "工程师C", 64.0, 20.0, 35, 200, ["EQP-INJ-M06"],
            "IN_PRODUCTION", True, False, False, "",
            "PA-MLD-R02-L2-01", "PA-INJ-M06", "EQP-INJ-M06", 120200, 500000,
            {"cavities": 4, "material": "PBT", "gate_type": "点浇口", "tonnage": "160T"},
            [("PRD-RLY-2205", "继电器底座", 4, 4, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 30200, "RED", True)],
            2, 10,
        ),
        (
            "ORG-PLT-A", "MLD-STP-0201", "精密铜端子高速连续冲压模", "MOLD", "STAMPING", "SINGLE",
            "端子冲压E项目", "工程师D", 78.0, 1.2, 50, 3600, ["EQP-STP-S02"],
            "IN_PRODUCTION", False, False, False, "",
            "PA-MLD-R02-L2-02", "PA-STP-S02", "EQP-STP-S02", 247200, 1000000,
            {"die_type": "连续模", "material": "C2680黄铜 0.4mm", "blade_steel": "钨钢/硬质合金", "tonnage": "60T"},
            [("PRD-TRM-0801", "0.64系列精密端子", 2, 2, True)],
            [("5万次刃磨小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 50000, 42000, 46000, 0, 47200, "ORANGE", True)],
            3, 14,
        ),
        (
            "ORG-PLT-A", "MLD-STP-0202", "保险丝铜片复合冲压模(试模)", "MOLD", "STAMPING", "SINGLE",
            "端子冲压E项目", "工程师D", 62.0, 2.0, 40, 2000, ["EQP-STP-S02"],
            "TRIAL", False, False, False, "",
            "PA-MLD-R02-L2-02", "PA-REP-T01", None, 15200, 800000,
            {"die_type": "复合模", "material": "T2紫铜 0.8mm", "blade_steel": "SKD11", "tonnage": "60T"},
            [("PRD-BUS-1102", "汇流铜排", 1, 1, True)],
            [("5万次刃磨小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 50000, 42000, 46000, 0, 15200, "NORMAL", True)],
            12, 5,
        ),
        (
            "ORG-PLT-A", "MLD-ASM-0301", "保险盒插针气动压装治具", "FIXTURE", "ASSEMBLY", "UNIT_OR_BATCH",
            "新能源高压盒B项目", "工程师E", 14.5, 8.0, 10, 450, ["EQP-ASM-L01"],
            "IN_PRODUCTION", False, False, False, "",
            "PA-JIG-B01-L1-01", "PA-ASM-L01-ST01", "EQP-ASM-L01", 38500, 300000,
            {"fixture_type": "气动压装", "drive": "气动", "sensor": "M8接近开关×2", "calibration": "±0.05mm"},
            [("PRD-BOX-4069", "主保险盒总成", 1, 1, True)],
            [("1万次或30天精度点检", 1, True, "HYBRID", "CALENDAR_SINCE_PM", 10000, 8000, 9200, 30, 8600, "YELLOW", True)],
            3, 12,
        ),
        (
            "ORG-PLT-A", "MLD-ASM-0302", "端子防错通止检测轻型治具", "GAUGE", "ASSEMBLY", "UNIT_OR_BATCH",
            "海外线束A项目", "工程师E", 6.2, 6.0, 5, 600, ["EQP-ASM-L01"],
            "IN_PRODUCTION", False, False, False, "",
            "PA-JIG-B01-L1-01", "PA-ASM-L01-ST01", "EQP-ASM-L01", 21400, 200000,
            {"fixture_type": "通止防错检具", "drive": "手动+光电", "sensor": "光纤防错×4"},
            [("PRD-CONN-6920", "4Pin防水护套总成", 1, 1, True)],
            [("30天周期精度校准", 1, True, "TIME", "CALENDAR_SINCE_PM", 0, 0, 0, 30, 0, "NORMAL", False)],
            4, 12,
        ),
        (
            "ORG-PLT-A", "MLD-ASM-0303", "超声焊定位轻小治具(出库失联)", "FIXTURE", "ASSEMBLY", "UNIT_OR_BATCH",
            "海外线束C项目", "工程师E", 8.0, 10.0, 10, 360, ["EQP-ASM-L01"],
            "IN_TRANSIT", False, False, False, "",
            "PA-JIG-B01-L1-01", "CRT-01-S1", None, 12400, 200000,
            {"fixture_type": "超声焊定位", "drive": "手动快夹"},
            [("PRD-BOX-4611", "线束固定组件", 1, 1, True)],
            [("30天周期点检", 1, True, "TIME", "CALENDAR_SINCE_PM", 0, 0, 0, 30, 0, "NORMAL", False)],
            48, 4,  # >2h in transit -> lost-mold warning!
        ),
        (
            "ORG-PLT-A", "MLD-PKG-0401", "防静电吸塑托盘成型模", "MOLD", "PACKAGING", "UNIT_OR_BATCH",
            "通用包装", "王工", 18.0, 12.0, 15, 300, ["EQP-PKG-P02"],
            "IN_STORAGE", False, False, False, "",
            "PA-JIG-B01-L1-02", "PA-JIG-B01-L1-02", None, 41200, 300000,
            {"pkg_type": "吸塑成型模", "material": "防静电PET 0.8mm", "temp_range": "145±5℃"},
            [("PRD-PKG-TRAY01", "防静电吸塑盘", 1, 1, True)],
            [("30天温控与切刀点检", 1, True, "TIME", "CALENDAR_SINCE_PM", 0, 0, 0, 30, 0, "ORANGE", False)],
            72, 28,
        ),
        (
            "ORG-PLT-A", "MLD-DIE-0501", "铝合金屏蔽罩压铸模(委外超期)", "MOLD", "DIECASTING", "SINGLE",
            "屏蔽件预研", "工程师A", 145.0, 38.0, 60, 100, [],
            "OUTSOURCED", False, False, False, "",
            "PA-MLD-R02-L1-01", "VND-HT-01", None, 29800, 150000,
            {"cavities": 2, "material": "ADC12铝合金", "temp_range": "220-260℃"},
            [("PRD-SHD-5501", "屏蔽压铸壳", 2, 2, True)],
            [("3万次去应力回火", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 29800, "ORANGE", True)],
            120, 120,
        ),
        # ORG-MOLD-CTR (Mold Division design review sample)
        (
            "ORG-MOLD-CTR", "MLD-MC-9001", "高速连接器8穴热流道新模", "MOLD", "INJECTION", "SINGLE",
            "高速连接器平台开发", "陈设计", 82.0, 20.0, 35, 200, ["EQP-MC-T01"],
            "DESIGN_REVIEW", False, False, False, "",
            "MC-DES-01", "MC-DES-01", None, 0, 600000,
            {"cavities": 8, "material": "PA66+30%GF", "gate_type": "热流道针阀", "tonnage": "180T"},
            [("HS-CONN-8801", "高速连接器主壳", 8, 8, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 0, "NORMAL", True)],
            0, 24,
        ),
        # ORG-PLT-B (Plant-B External MES readonly complement sample)
        (
            "ORG-PLT-B", "MLD-PB-8001", "低压护套4穴模(MES同步)", "MOLD", "INJECTION", "SINGLE",
            "国内主机厂L项目", "工程师F", 66.0, 23.0, 35, 180, ["EQP-PB-M22"],
            "IN_PRODUCTION", False, False, False, "",
            "PB-MLD-A01-L1-01", "PB-INJ-M22", "EQP-PB-M22", 116800, 500000,
            {"cavities": 4, "material": "PA66+30%GF", "gate_type": "冷流道", "mes_source": "外部MES只读同步"},
            [("PRB-CONN-3501", "国内低压护套", 4, 4, True)],
            [("3万次常规小保", 1, True, "SHOT", "CALENDAR_SINCE_PM", 30000, 25000, 28000, 0, 26800, "YELLOW", True)],
            1, 15,
        ),
    ]

    mold_map: dict[str, MoldAsset] = {}
    rule_map: dict[str, list[MaintenanceRule]] = {}
    default_checklist = [
        {"item": "型腔/分型面清洗去油污及检查拉伤", "checked": False},
        {"item": "顶针/滑块/斜顶动作顺畅度检查与高温润滑", "checked": False},
        {"item": "冷却水路通畅性测试与O型圈检漏", "checked": False},
        {"item": "排气槽清理及导柱导套紧固复核", "checked": False},
    ]

    for row in molds_data:
        (
            org_id, mcode, name, cat, proc, cav_mode, proj, eng, wt, ct, chg, max_h, compat,
            status, ovd, life_lk, qf, qf_r, home_c, cur_c, eq_c, tot, life, attrs, prods, rules,
            last_shot_h, moved_h
        ) = row
        m = MoldAsset(
            org_id=org_id, mold_code=mcode, name=name, asset_category=cat, process_type=proc,
            cavity_mode=cav_mode, customer_project=proj, owner_engineer=eng, weight_kg=wt,
            std_cycle_time_sec=ct, changeover_minutes=chg, max_shots_per_hour=max_h,
            compatible_equipment_codes=compat, lifecycle_status=status,
            overdue_locked=ovd, life_expired_locked=life_lk, quality_frozen=qf, quality_freeze_reason=qf_r,
            home_location_id=loc_map[home_c].id, current_location_id=loc_map[cur_c].id,
            current_equipment_id=eq_map[eq_c].id if eq_c else None,
            last_handled_by="库管员A" if mcode != "MLD-ASM-0303" else "赵班长",
            last_moved_at=now - timedelta(hours=moved_h),
            mounted_at=(now - timedelta(hours=moved_h)) if status == "IN_PRODUCTION" else None,
            last_shot_at=(now - timedelta(hours=last_shot_h)) if last_shot_h > 0 else None,
            vendor_expected_return=(today - timedelta(days=1)) if status == "OUTSOURCED" else None,
            vendor_name="协力精密热处理厂" if status == "OUTSOURCED" else "",
            total_shots=tot, design_life_shots=life, process_attrs=attrs,
        )
        db.add(m)
        db.flush()
        mold_map[mcode] = m

        for pcode, pname, dcav, acav, prim in prods:
            db.add(MoldProductMap(
                mold_id=m.id, product_code=pcode, product_name=pname,
                design_cavities=dcav, active_cavities=acav, is_primary_for_family=prim,
            ))

        rule_map[mcode] = []
        for rname, tier, resets, tmode, tbasis, cshots, l1, l2, cdays, cur_s, alv, lk in rules:
            maint_at = now - timedelta(days=27) if (mcode == "MLD-PKG-0401") else (now - timedelta(days=12))
            r = MaintenanceRule(
                mold_id=m.id, rule_name=rname, tier_level=tier, resets_lower_tiers=resets,
                trigger_mode=tmode, time_basis=tbasis, cycle_shots=cshots, warn_l1_shots=l1, warn_l2_shots=l2,
                cycle_days=cdays, current_cycle_shots=cur_s, last_maintained_at=maint_at,
                reset_anchor_at=maint_at, checklist_items=default_checklist, alert_level=alv, lock_on_overdue=lk,
            )
            db.add(r)
            db.flush()
            rule_map[mcode].append(r)

    # 9. Active Supervisor Waiver for MLD-INJ-0107
    db.add(MoldWaiverRecord(
        mold_id=mold_map["MLD-INJ-0107"].id,
        rule_id=rule_map["MLD-INJ-0107"][0].id,
        approved_by="张主管(supervisor)",
        reason="海外客户急单交期紧迫，特批宽限 1000 模次完成当前批次后立即下模保养",
        grace_shots=1000,
        shots_used=200,
        expires_at=now + timedelta(hours=18),
        status="ACTIVE",
    ))
    rule_map["MLD-INJ-0107"][0].waiver_count_in_cycle = 1

    # 10. Rule-Level Spare Part BOMs + Active Soft Reservation on MLD-INJ-0101 (Orange)
    boms = [
        ("MLD-INJ-0101", 0, "PRT-EJ-30150", 2, "PM_MANDATORY"),
        ("MLD-INJ-0101", 0, "PRT-OR-1202", 4, "PM_MANDATORY"),
        ("MLD-INJ-0101", 1, "PRT-HT-220", 2, "PM_MANDATORY"),
        ("MLD-INJ-0102", 0, "PRT-EJ-30150", 2, "COMMON_REPAIR"),
        ("MLD-INJ-0102", 0, "PRT-HT-220", 1, "PM_MANDATORY"),
        ("MLD-INJ-0102", 0, "PRT-TC-J01", 2, "PM_MANDATORY"),
        ("MLD-INJ-0103", 0, "PRT-EJ-30150", 4, "PM_MANDATORY"),
        ("MLD-INJ-0104", 0, "PRT-EJ-30150", 4, "PM_MANDATORY"),
        ("MLD-STP-0201", 0, "PRT-PN-045", 2, "PM_MANDATORY"),
        ("MLD-ASM-0301", 0, "PRT-SN-18", 2, "PM_MANDATORY"),
    ]
    for mcode, r_idx, pcode, qty, utype in boms:
        db.add(MoldSpareBom(
            mold_id=mold_map[mcode].id,
            rule_id=rule_map[mcode][r_idx].id,
            spare_part_id=part_map[pcode].id,
            qty_per_service=qty,
            usage_type=utype,
        ))

    # Pre-PM order for MLD-INJ-0101 (Orange) with soft reservation of 2 ejector pins (so stock=4, reserved=2, avail=2!)
    pm_101 = MaintenanceOrder(
        org_id="ORG-PLT-A", order_no="MNT-20261225-001", mold_id=mold_map["MLD-INJ-0101"].id,
        rule_id=rule_map["MLD-INJ-0101"][0].id, tier_level=1, order_type="PRE_PM",
        status="PENDING", kitting_status="RESERVED", assigned_to="修模技师A",
    )
    pm_103 = MaintenanceOrder(
        org_id="ORG-PLT-A", order_no="MNT-20261225-002", mold_id=mold_map["MLD-INJ-0103"].id,
        rule_id=rule_map["MLD-INJ-0103"][0].id, tier_level=1, order_type="MANDATORY_PM",
        status="PENDING", kitting_status="SHORTAGE", assigned_to="修模技师A",
    )
    db.add_all([pm_101, pm_103])
    db.flush()

    db.add(SpareReservation(
        org_id="ORG-PLT-A", spare_part_id=part_map["PRT-EJ-30150"].id,
        maintenance_order_id=pm_101.id, mold_id=mold_map["MLD-INJ-0101"].id,
        reserved_qty=2, status="ACTIVE",
    ))

    # 11. Active & Historical Repair Orders
    rep_open = RepairOrder(
        org_id="ORG-PLT-A", order_no="REP-20261225-008", mold_id=mold_map["MLD-INJ-0102"].id,
        urgency="EMERGENCY_STOP", status="IN_PROGRESS",
        symptom_desc="2号腔产品顶白明显，顶针回位发卡拉伤，产线停机待修",
        reported_by="库管员A", assigned_to="修模技师A",
        created_at=now - timedelta(minutes=42),
    )
    rep_hist1 = RepairOrder(
        org_id="ORG-PLT-A", order_no="REP-20261118-014", mold_id=mold_map["MLD-INJ-0102"].id,
        urgency="EMERGENCY_STOP", status="CLOSED",
        symptom_desc="PA66+30%GF连续生产2.6万次后顶针拉伤导致产品顶白",
        reported_by="王班长", assigned_to="修模技师A",
        fault_part="顶出系统-顶针", fault_mode="顶出拉伤/产品顶白",
        root_cause="PA66+GF高温高磨蚀工况磨损",
        corrective_action="更换2根φ3×150 SKH51耐磨顶针，型腔抛光并加大顶针避空0.02mm",
        involves_spare_parts=True, downtime_minutes=45, spare_cost_cny=76.0,
        qa_review_status="APPROVED", qa_reviewer="张主管",
        created_at=now - timedelta(days=37), closed_at=now - timedelta(days=37),
    )
    rep_hist2 = RepairOrder(
        org_id="ORG-PLT-A", order_no="REP-20261202-021", mold_id=mold_map["MLD-INJ-0101"].id,
        urgency="NORMAL", status="CLOSED",
        symptom_desc="冷却水路接头渗漏导致分型面水渍",
        reported_by="刘班长", assigned_to="修模技师A",
        fault_part="冷却系统-水路/密封圈", fault_mode="水路渗漏",
        root_cause="耐高温密封件/橡胶件热老化",
        corrective_action="全套更换4只耐高温220℃氟胶O型圈并做0.6MPa保压测试10分钟无渗漏",
        involves_spare_parts=True, downtime_minutes=35, spare_cost_cny=26.0,
        qa_review_status="APPROVED", qa_reviewer="张主管",
        created_at=now - timedelta(days=23), closed_at=now - timedelta(days=23),
    )
    rep_hist3 = RepairOrder(
        org_id="ORG-PLT-A", order_no="REP-20261210-033", mold_id=mold_map["MLD-STP-0201"].id,
        urgency="EMERGENCY_STOP", status="CLOSED",
        symptom_desc="高速冲压端子毛刺超标并偶发废料跳屑压伤料带",
        reported_by="陈班长", assigned_to="修模技师A",
        fault_part="冲裁部-冲头", fault_mode="刃口崩刃/钝化",
        root_cause="高模次交变载荷引发金属疲劳",
        corrective_action="更换钨钢冲头2支，刃磨凹模0.05mm并清理落料孔防跳屑槽",
        involves_spare_parts=True, downtime_minutes=95, spare_cost_cny=640.0,
        qa_review_status="APPROVED", qa_reviewer="张主管",
        created_at=now - timedelta(days=15), closed_at=now - timedelta(days=15),
    )
    db.add_all([rep_open, rep_hist1, rep_hist2, rep_hist3])
    db.flush()

    # 12. Trial Order (T2 for MLD-STP-0202)
    db.add(MoldTrialOrder(
        org_id="ORG-PLT-A", trial_no="TRL-20261225-001", mold_id=mold_map["MLD-STP-0202"].id,
        trial_round=2, source_type="MAJOR_REPAIR", equipment_code="EQP-STP-S02",
        deferred_dfm_items=["复核高速冲裁废料跳屑抑制效果", "抽检50件端子毛刺高度≤0.02mm"],
        trial_shots_logged=350, tech_approval_status="APPROVED", tech_approver="张主管",
        qe_approval_status="PENDING", result="OPEN",
        notes="T1 试模刃口微毛刺已精磨，T2 技术验证通过待 QE 首件会签",
    ))

    # 13. Verified Defect Knowledge Base (with vectors!)
    kbs_spec = [
        ("ORG-PLT-A", rep_hist1.id, "MLD-INJ-0102", "INJECTION", "PA66+30%GF", "顶出系统-顶针", "顶出拉伤/产品顶白",
         "PA66+30%GF 含玻纤塑胶料高温高磨蚀导致普通顶针磨耗拉伤卡滞",
         "更换 φ3×150 SKH51 耐磨顶针，抛光型腔脱模面并检查顶针配合避空 0.02mm",
         ["PRT-EJ-30150 SKH51 耐磨顶针 ×2"], 45),
        ("ORG-PLT-A", rep_hist2.id, "MLD-INJ-0101", "INJECTION", "PA66+30%GF", "冷却系统-水路/密封圈", "水路渗漏",
         "常规丁腈 O 型圈在 110℃ 以上模温长期运行硬化开裂导致渗水",
         "全部升级更换为 220℃ 耐高温氟胶 O 型圈，0.6MPa 试压 10 分钟确认无渗漏",
         ["PRT-OR-1202 耐高温氟胶 O 型圈 ×4"], 35),
        ("ORG-PLT-A", rep_hist3.id, "MLD-STP-0201", "STAMPING", "C2680黄铜", "冲裁部-冲头", "刃口崩刃/钝化",
         "4.5万冲次以上连续高速冲裁引发刃口疲劳崩刃与废料跳屑",
         "更换钨钢精密冲头，凹模平面精磨 0.05mm 并检查负角防跳屑落料孔",
         ["PRT-PN-045 钨钢精密冲头 ×2"], 95),
        ("ORG-PLT-A", None, "MLD-ASM-0301", "ASSEMBLY", "轻小治具", "防错检测-接近传感器", "传感器漂移/误报",
         "高频插拔振动导致 M8 传感器锁紧螺母松动及检测距偏移",
         "更换 M8 接近传感器并涂覆螺纹防松胶，使用标准限位块重新标定感应距离",
         ["PRT-SN-18 电感式防错接近传感器 ×1"], 25),
        ("ORG-PLT-B", None, "MLD-PB-8001", "INJECTION", "PA66+30%GF", "热流道-热嘴/加热圈", "温控异常/温差漂移",
         "热嘴加热圈局部烧蚀与热电偶接触松动导致浇口拉丝冷料",
         "成对更换热嘴加热圈与 J 型热电偶，重做 PID 温控自整定",
         ["PRT-HT-220 热嘴加热圈 ×1", "PRT-TC-J01 J型热电偶 ×1"], 60),
    ]
    for org_id, rid, mcode, proc, mat, part, mode, cause, act, spares, mins in kbs_spec:
        summary = f"{proc} {mat} {part} {mode} {cause} {act}"
        db.add(DefectKnowledge(
            org_id=org_id, source_repair_id=rid, mold_code=mcode, process_type=proc,
            material_tag=mat, fault_part=part, fault_mode=mode, root_cause=cause,
            corrective_action=act, recommended_spares=spares, avg_fix_minutes=mins,
            summary_text=summary, embedding_vec=embed_text(summary),
        ))

    # 14. Lessons Learned (3 Approved Cross-Org Shared + 1 Draft)
    lls_spec = [
        ("LL-2026-001", "ORG-PLT-A", True, "AUTO_REPEAT", ["INJECTION"],
         {"material": "PA66+30%GF", "fault_part": "顶出系统-顶针"},
         "【注塑·含玻纤PA66】多套模具在 2.5–2.8 万次高频出现顶针磨耗拉伤与产品顶白（累计 6 次）",
         "维修时须成组更换 SKH51 耐磨顶针，禁止单换一根，同步查验顶针避空与型腔抛光。",
         "新模设计含玻纤 ≥20% 塑料件时，顶针标配 SKH51/氮化处理，顶出平衡布局并预留快换顶针结构。",
         ["REP-20261118-014", "REP-20261005-009"], 6, True, "APPROVED", "张主管", "质量工程师(QE)"),
        ("LL-2026-002", "ORG-PLT-A", True, "MAJOR_LOSS", ["STAMPING"],
         {"material": "黄铜", "fault_part": "冲裁部-冲头"},
         "【冲压·高速连续模】冲裁 4.5 万次后易发刃口微崩与废料跳屑压伤料带（累计 4 次）",
         "按 4.5 万次强制安排刃磨检查，换冲头同步核对落料孔防跳屑倒锥。",
         "新连续模凹模落料孔必须设计防跳屑倒锥/吹气吸废结构，细小冲头采用钨钢材质加防反键。",
         ["REP-20261210-033"], 4, True, "APPROVED", "张主管", "质量工程师(QE)"),
        ("LL-2026-003", "ORG-PLT-A", True, "CROSS_MOLD", ["ASSEMBLY", "PACKAGING"],
         {"material": "轻小治具", "fault_part": "防错检测-接近传感器"},
         "【组立/包装轻小治具】高频插拔振动导致定位销磨损及接近传感器偏移误报（累计 5 次）",
         "每 30 天周期点检必查传感器锁紧防松漆标记与定位销通止规。",
         "新治具定位销采用渗碳硬质快换套设计，所有传感器支架加设防松限位槽与防呆标定块。",
         ["REP-20261128-019"], 5, False, "APPROVED", "张主管", "质量工程师(QE)"),
        ("LL-2026-004", "ORG-PLT-A", False, "AUTO_REPEAT", ["INJECTION"],
         {"material": "PA66+30%GF", "fault_part": "冷却系统-水路/密封圈"},
         "【注塑·高温水路】高温模温工况普通 O 型圈老化渗水（累计 3 次，待主管与 QE 审核）",
         "保养时一律升级换装 220℃ 耐高温氟胶 O 型圈并执行 0.6MPa 保压测试。",
         "模温 ≥100℃ 的注塑模水路密封槽按耐高温氟胶 O 型圈公差标准设计并标明耐温等级。",
         ["REP-20261202-021"], 3, False, "DRAFT", "", ""),
    ]
    for (
        code, sorg, shared, trig, procs, feats, pat, mguide, drule, rnos, occ, tight, status, sup, qe
    ) in lls_spec:
        db.add(LessonLearned(
            ll_code=code, source_org_id=sorg, is_group_shared=shared, trigger_type=trig,
            applicable_processes=procs, match_features=feats, sanitized_problem_pattern=pat,
            maintenance_guidance=mguide, design_prevention_rule=drule, source_repair_nos=rnos,
            occurrence_count=occ, suggest_tighten_cycle=tight, approval_status=status,
            supervisor_approved_by=sup, qe_approved_by=qe,
            embedding_vec=embed_text(f"{' '.join(procs)} {pat} {drule}"),
        ))
    db.flush()

    # 15. Sample Design Review for ORG-MOLD-CTR (showing cross-org shared LL hitting Mold Division!)
    dr = DesignReviewRecord(
        org_id="ORG-MOLD-CTR", review_no="DFM-20261225-001", project_name="高速连接器8穴热流道新模",
        review_type="NEW_MOLD", mold_id=mold_map["MLD-MC-9001"].id, process_type="INJECTION",
        material_spec="PA66+30%GF", structure_features=["热流道", "8穴薄壁", "深筋位"],
        target_life_shots=600000, design_summary="8穴针阀式热流道高速连接器壳体，PA66加30%玻纤，需防顶白与烧焦",
        designer="陈设计", status="IN_REVIEW",
    )
    db.add(dr)
    db.flush()
    db.add_all([
        DesignReviewItem(
            review_id=dr.id, source_layer="PLANT_VERIFIED", risk_level="HIGH",
            source_ref_code="LL-2026-001", occurrence_count=6,
            prompt_title="[LL-2026-001·跨厂脱敏实证] PA66+30%GF 含玻纤料在2.5-2.8万次高频顶针拉伤顶白",
            prevention_advice="顶针标配 SKH51/氮化耐磨处理，优化顶出平衡布局并预留快换顶针结构。",
            disposition="MITIGATED", designer_response="3D图已将全部顶针升级为SKH51并增加0.02mm避空，见总装图A3区域",
        ),
        DesignReviewItem(
            review_id=dr.id, source_layer="PLANT_VERIFIED", risk_level="MEDIUM",
            source_ref_code="KB-002", occurrence_count=3,
            prompt_title="[历史故障实证·冷却系统-水路/密封圈] 高温模温工况水路O型圈老化渗漏",
            prevention_advice="水路密封圈槽按220℃耐高温氟胶规格设计，图纸BOM强制标明氟胶材质。",
            disposition="PENDING", designer_response="",
        ),
        DesignReviewItem(
            review_id=dr.id, source_layer="AI_INDUSTRY_REF", risk_level="INFO",
            source_ref_code="AI-REF", occurrence_count=0,
            prompt_title="[AI行业参考·非本厂历史] 深腔薄壁排气与冷却平衡",
            prevention_advice="连接器深筋位易困气烧焦，建议在分型面与镶拼处增设0.015–0.02mm排气槽。",
            disposition="PENDING", designer_response="",
        ),
    ])

    # 16. Recent Shot Records & ERP Reconciliation Ready Data
    for days_back, mcode, delta, pcode in [
        (3, "MLD-INJ-0101", 1450, "PRD-CONN-6920"),
        (2, "MLD-INJ-0101", 1520, "PRD-CONN-6920"),
        (1, "MLD-INJ-0101", 1380, "PRD-CONN-6920"),
        (2, "MLD-INJ-0104", 1200, "PRD-BOX-4611"),
        (1, "MLD-INJ-0104", 1150, "PRD-BOX-4611"),
        (1, "MLD-STP-0201", 18500, "PRD-TRM-0801"),
    ]:
        m = mold_map[mcode]
        db.add(ShotCountRecord(
            org_id=m.org_id, mold_id=m.id, work_date=today - timedelta(days=days_back),
            shift_code="DAY", source_type="EXCEL", input_mode="DELTA_SHIFT",
            raw_input_value=delta, delta_shots=delta, total_shots_after=m.total_shots,
            product_code=pcode, recorded_by="计划员A",
        ))

    # 17. Pre-planned Dispatch Order (PLANNED -> doesn't alter physical status until PDA pick!)
    db.add(MoldDispatchOrder(
        org_id="ORG-PLT-A", order_no="DSP-20261225-001", mold_id=mold_map["MLD-INJ-0103"].id,
        target_equipment_id=eq_map["EQP-INJ-M09"].id, planned_product_code="PRD-LOCK-3108",
        exec_mode="MANUAL", status="PLANNED", created_by="计划员A",
    ))

    # 18. Initial Alerts, Outbox & Audit Log
    db.add_all([
        AlertNotification(org_id="ORG-PLT-A", alert_type="SHOT_RED", severity="CRITICAL", target_roles=["SUPERVISOR", "WAREHOUSE", "PMC"], mold_code="MLD-INJ-0103", title="【红灯强锁】MLD-INJ-0103 达 30,400/30,000 次未保养", message="模具已下模并进入超周期锁定，PDA 领用将强拦，请立即安排保养。"),
        AlertNotification(org_id="ORG-PLT-A", alert_type="SHOT_ORANGE", severity="ORANGE", target_roles=["PMC", "SUPERVISOR"], mold_code="MLD-INJ-0101", title="【橙灯预保养】MLD-INJ-0101 已达 28,450/30,000 次", message="已自动生成预保养单 MNT-20261225-001 并完成顶针×2 软预占，请排定下模窗口。"),
        AlertNotification(org_id="ORG-PLT-A", alert_type="SPARE_SHORTAGE", severity="CRITICAL", target_roles=["WAREHOUSE", "PMC"], mold_code="MLD-INJ-0104", title="【备件缺口】SKH51 耐磨顶针可用仅 2 根（安全库存 10）", message="MLD-INJ-0103 与 MLD-INJ-0104 保养共需顶针 8 根，当前净缺口 6 根，请通过企业 OA 请购。"),
        AlertNotification(org_id="ORG-PLT-A", alert_type="LOST_MOLD", severity="WARNING", target_roles=["WAREHOUSE", "LINE_LEADER"], mold_code="MLD-ASM-0303", title="【失联风险】轻小治具 MLD-ASM-0303 出库超 4 小时未上机", message="当前登记在 1 号模具料车 CRT-01-S1，最后经手人：赵班长。"),
        AlertNotification(org_id="ORG-PLT-A", alert_type="VENDOR_OVERDUE", severity="CRITICAL", target_roles=["SUPERVISOR", "WAREHOUSE"], mold_code="MLD-DIE-0501", title="【委外超期】MLD-DIE-0501 委外去应力回火已超回厂日 1 天", message="委外厂商：协力精密热处理厂，原预计回厂日已过。"),
        AlertNotification(org_id="ORG-PLT-A", alert_type="SILENT_48H", severity="WARNING", target_roles=["CLERK", "LINE_LEADER"], mold_code="MLD-INJ-0105", title="【PK-05 静默催办】MLD-INJ-0105 在机超 54 小时无模次记录", message="请核查 11 号注塑机是否正常生产或漏报班次模次。"),
    ])

    db.add_all([
        IntegrationOutboxEvent(org_id="ORG-PLT-A", target_system="CORP_MAIL", event_type="ALERT_ORANGE", payload={"mold_code": "MLD-INJ-0101", "shots": 28450, "to": "pmc@company.local"}, status="SIMULATED"),
        IntegrationOutboxEvent(org_id="ORG-PLT-B", target_system="MES_EXT", event_type="READONLY_SHOT_SYNC", payload={"mold_code": "MLD-PB-8001", "synced_shots": 26800, "source": "外部MES"}, status="SENT"),
        IntegrationOutboxEvent(org_id="ORG-PLT-A", target_system="OA", event_type="PR_DRAFT_READY", payload={"part_code": "PRT-EJ-30150", "suggest_qty": 10}, status="PENDING"),
    ])

    db.add(AuditLog(
        org_id="ORG-PLT-A", operator="系统初始化(admin)", operator_roles="ADMIN",
        action="SYSTEM_BOOTSTRAP", entity_type="PLATFORM", entity_code="v2.0",
        reason="初始化集团联邦多组织演示台账（制造一厂+集团模具中心+试点制造厂）",
    ))

    db.commit()
