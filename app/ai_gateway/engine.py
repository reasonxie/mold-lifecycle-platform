from __future__ import annotations

import json
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from app.ai_gateway.sanitizer import sanitize_text
from app.ai_gateway.vectors import cosine_similarity, embed_text
from app.config import AI_ENABLED, DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_MODEL
from app.domain.spare_service import compute_14day_net_shortage
from app.domain.state_machine import STATUS_LABELS
from app.models import (
    DefectKnowledge,
    LessonLearned,
    LocationNode,
    MoldAsset,
    RepairOrder,
)


def _call_deepseek_json(system_prompt: str, user_prompt: str) -> Optional[dict]:
    if not (AI_ENABLED and DEEPSEEK_API_KEY):
        return None
    clean_user, _ = sanitize_text(user_prompt)
    try:
        resp = httpx.post(
            f"{DEEPSEEK_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": DEEPSEEK_MODEL,
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": clean_user},
                ],
            },
            timeout=15.0,
        )
        if resp.status_code == 200:
            content = resp.json()["choices"][0]["message"]["content"]
            return json.loads(content)
    except Exception:
        return None
    return None


# ---------------- A1: 语音/简述免打字提取标准化四元组 ----------------

_PART_RULES = [
    ("顶针", "顶出系统-顶针"), ("司筒", "顶出系统-司筒"), ("浇口", "浇注系统-浇口套"),
    ("热嘴", "热流道-热嘴/加热圈"), ("热流道", "热流道-温控系统"), ("热电偶", "热流道-热电偶"),
    ("滑块", "侧抽芯-滑块/斜导柱"), ("斜顶", "侧抽芯-斜顶"), ("分型面", "成型部-分型面"),
    ("型腔", "成型部-型腔/型芯"), ("水路", "冷却系统-水路/密封圈"), ("o型圈", "冷却系统-O型圈"),
    ("排气", "排气系统-排气槽"), ("冲头", "冲裁部-冲头"), ("刃口", "冲裁部-凹模刃口"),
    ("导柱", "导向部-导柱导套"), ("弹簧", "弹性件-压缩弹簧"), ("定位销", "定位部-定位销"),
    ("气缸", "气动执行-气缸"), ("传感器", "防错检测-接近传感器"), ("加热板", "热封部-加热板"),
    ("切刀", "裁切部-切刀"),
]

_MODE_RULES = [
    ("拉伤", "拉伤/划痕"), ("顶白", "顶出拉伤/产品顶白"), ("卡滞", "卡滞/运动不畅"),
    ("发卡", "卡滞/运动不畅"), ("断裂", "断裂/崩裂"), ("崩刃", "刃口崩刃/钝化"),
    ("磨损", "磨耗超差"), ("磨耗", "磨耗超差"), ("毛刺", "飞边/毛刺超标"),
    ("披锋", "飞边/毛刺超标"), ("飞边", "飞边/毛刺超标"), ("漏水", "水路渗漏"),
    ("渗漏", "水路渗漏"), ("堵塞", "水路/真空堵塞"), ("漏气", "气缸漏气/压力不足"),
    ("烧焦", "困气烧焦/发黑"), ("温差", "温控异常/温差漂移"), ("误报", "传感器漂移/误报"),
    ("松动", "紧固松动/定位偏移"), ("龟裂", "热疲劳龟裂"),
]

_CAUSE_RULES = [
    ("玻纤", "含纤塑胶料高频冲刷磨耗"), ("加纤", "含纤塑胶料高频冲刷磨耗"),
    ("pa66", "PA66+GF高温高磨蚀工况磨损"), ("润滑", "滑动面润滑不足导致干磨"),
    ("间隙", "装配配合间隙偏小/热膨胀卡死"), ("疲劳", "高模次交变载荷引发金属疲劳"),
    ("水垢", "冷却水结垢堵塞/密封圈老化"), ("老化", "耐高温密封件/橡胶件热老化"),
    ("异物", "压模异物或废料跳屑磕伤"), ("偏载", "装夹偏心或冲裁侧向力过大"),
]


def extract_repair_4tuple(raw_text: str, process_type: str = "INJECTION") -> dict:
    sanitized, masked = sanitize_text(raw_text)
    llm_res = _call_deepseek_json(
        "你是汽车零部件模具维修助手。请从维修技师口述文本提取JSON字段："
        "fault_part, fault_mode, root_cause, corrective_action, involves_spare_parts(bool), involves_cavity_work(bool)。",
        f"工艺：{process_type}\n口述内容：{sanitized}",
    )
    if llm_res and all(k in llm_res for k in ("fault_part", "fault_mode", "root_cause", "corrective_action")):
        llm_res["engine_mode"] = "DEEPSEEK_API"
        llm_res["sanitized_text"] = sanitized
        llm_res["masked_items"] = masked
        return llm_res

    low = sanitized.lower()
    part = next((v for k, v in _PART_RULES if k in low), f"{process_type}-常规工作部")
    mode = next((v for k, v in _MODE_RULES if k in low), "功能异常/磨损")
    cause = next((v for k, v in _CAUSE_RULES if k in low), "周期磨损及工况波动，待进一步复核")

    involves_spare = any(k in low for k in ("换", "更换", "新装", "顶针", "弹簧", "密封圈", "o型圈", "热电偶", "气缸", "传感器", "冲头", "加热"))
    involves_cavity = any(k in low for k in ("型腔", "型芯", "焊补", "烧焊", "机加工", "磨削", "改尺寸", "分型面修整"))

    # Derive crisp corrective action from text
    action = sanitized.strip()
    if len(action) < 6:
        action = f"针对{part}执行拆检清理、修复并试运行验证"

    return {
        "fault_part": part,
        "fault_mode": mode,
        "root_cause": cause,
        "corrective_action": action,
        "involves_spare_parts": involves_spare,
        "involves_cavity_work": involves_cavity,
        "engine_mode": "LOCAL_RULE_FALLBACK",
        "sanitized_text": sanitized,
        "masked_items": masked,
    }


# ---------------- A2: 原生向量 RAG 相似故障秒级诊断 ----------------

def rag_diagnose_fault(
    db: Session,
    org_id: str,
    process_type: str,
    symptom_text: str,
    material: str = "",
    mold_code: str = "",
    top_k: int = 3,
) -> dict:
    sanitized_query, masked = sanitize_text(f"{process_type} {material} {symptom_text}")
    q_vec = embed_text(sanitized_query)

    # Search DefectKnowledge (own org + cross-org safe patterns)
    kbs = db.query(DefectKnowledge).all()
    scored_cases = []
    for kb in kbs:
        vec = kb.embedding_vec or embed_text(kb.summary_text)
        sim = cosine_similarity(q_vec, vec)
        if kb.process_type == process_type:
            sim += 0.12
        if material and kb.material_tag and material.lower()[:4] in kb.material_tag.lower():
            sim += 0.08
        if mold_code and kb.mold_code == mold_code:
            sim += 0.08
        sim = min(0.99, sim)
        if sim >= 0.18:
            scored_cases.append((sim, kb))
    scored_cases.sort(key=lambda x: x[0], reverse=True)

    # Search approved Lessons Learned (own org OR is_group_shared=True!)
    lls = (
        db.query(LessonLearned)
        .filter(
            LessonLearned.approval_status == "APPROVED",
            (LessonLearned.source_org_id == org_id) | (LessonLearned.is_group_shared.is_(True)),
        )
        .all()
    )
    matched_lls = []
    for ll in lls:
        ll_vec = ll.embedding_vec or embed_text(f"{ll.sanitized_problem_pattern} {ll.design_prevention_rule}")
        sim = cosine_similarity(q_vec, ll_vec)
        if process_type in (ll.applicable_processes or []):
            sim += 0.12
        if sim >= 0.22:
            matched_lls.append((min(0.99, sim), ll))
    matched_lls.sort(key=lambda x: x[0], reverse=True)

    return {
        "engine_mode": "DEEPSEEK_RAG" if (AI_ENABLED and DEEPSEEK_API_KEY) else "LOCAL_VECTOR_RAG",
        "sanitized_query": sanitized_query,
        "masked_items": masked,
        "matched_lessons": [
            {
                "ll_code": ll.ll_code,
                "similarity": round(sim * 100),
                "is_group_shared": ll.is_group_shared,
                "source_org_id": ll.source_org_id,
                "problem_pattern": ll.sanitized_problem_pattern,
                "maintenance_guidance": ll.maintenance_guidance,
                "occurrence_count": ll.occurrence_count,
            }
            for sim, ll in matched_lls[:2]
        ],
        "similar_cases": [
            {
                "kb_id": kb.id,
                "mold_code": kb.mold_code if kb.org_id == org_id else "[跨厂脱敏模具]",
                "similarity": round(sim * 100),
                "fault_part": kb.fault_part,
                "fault_mode": kb.fault_mode,
                "root_cause": kb.root_cause,
                "corrective_action": kb.corrective_action,
                "recommended_spares": kb.recommended_spares or [],
                "avg_fix_minutes": kb.avg_fix_minutes,
            }
            for sim, kb in scored_cases[:top_k]
        ],
    }


# ---------------- A5: 新模设计双溯源防错顾问 ----------------

_INDUSTRY_COLD_START_TIPS = {
    "INJECTION": [
        ("含纤塑料浇口与顶针耐磨强化", "对 PA66+GF / PBT+GF 等含玻纤料，浇口套建议采用硬质合金/粉末高速钢，顶针改用 SKH51 并核查防磨避空设计。"),
        ("深腔薄壁排气与冷却平衡", "连接器深筋位易困气烧焦，建议在分型面与镶拼处增设 0.015–0.02mm 排气槽并采用随形/隔片水路保证模温均匀。"),
        ("热流道温控冗余与防漏胶密封", "热嘴端面配合公差需预留热膨胀量，每路热嘴配备双偶冗余热电偶及快速更换维修窗口。"),
    ],
    "STAMPING": [
        ("高步距连续模废料跳屑防呆", "凹模落料孔加设防跳屑负角或真空吸废通道，小冲头增加防反装定位键与快换导套。"),
        ("精密端子刃口抗崩刃选材", "铜合金高速连续冲压建议关键冲头/凹模采用钨钢（硬质合金）并标注周期刃磨基准面。"),
    ],
    "ASSEMBLY": [
        ("轻小定位治具快换耐磨销设计", "高频插拔定位销采用可快换渗碳硬质销钉，增设光学/接近开关防漏装与防装反检测。"),
    ],
    "PACKAGING": [
        ("热封/吸塑温控均匀性与切刀防粘", "加热板分区测温防边缘虚封，裁切刃口增加防粘涂层并预留免拆模快速换刀间隙。"),
    ],
    "DIECASTING": [
        ("压铸型芯热疲劳龟裂与去应力规划", "高热负荷型芯采用 H13 优质电渣重熔钢并规范首 1 万次及每 3 万次去应力回火周期。"),
    ],
}


def generate_dfm_checklist_items(
    db: Session,
    org_id: str,
    process_type: str,
    material_spec: str,
    structure_features: list[str],
    design_summary: str,
    include_cold_start_ai: bool = True,
) -> list[dict]:
    """
    严格双溯源拆分（对齐 IATF 16949）：
    - Layer 1 (PLANT_VERIFIED)：仅来自本厂或跨厂共享的已生效 LessonLearned / 历史故障实证，强制必检！
    - Layer 2 (AI_INDUSTRY_REF)：明确标明“AI 行业通用冷启动参考，非本厂历史记录”，绝不伪造历史！
    """
    query_text = f"{process_type} {material_spec} {' '.join(structure_features)} {design_summary}"
    sanitized_q, _ = sanitize_text(query_text)
    q_vec = embed_text(sanitized_q)
    items: list[dict] = []

    # Layer 1A: Approved Lessons Learned (own org + is_group_shared)
    lls = (
        db.query(LessonLearned)
        .filter(
            LessonLearned.approval_status == "APPROVED",
            (LessonLearned.source_org_id == org_id) | (LessonLearned.is_group_shared.is_(True)),
        )
        .all()
    )
    for ll in lls:
        ll_vec = ll.embedding_vec or embed_text(f"{ll.sanitized_problem_pattern} {ll.design_prevention_rule}")
        sim = cosine_similarity(q_vec, ll_vec)
        proc_hit = process_type in (ll.applicable_processes or [])
        mat_hit = bool(material_spec and (ll.match_features or {}).get("material", "").lower()[:4] in material_spec.lower())
        if proc_hit or sim >= 0.25 or mat_hit:
            items.append({
                "source_layer": "PLANT_VERIFIED",
                "risk_level": "HIGH" if (ll.occurrence_count >= 3 or mat_hit) else "MEDIUM",
                "source_ref_code": ll.ll_code,
                "occurrence_count": ll.occurrence_count,
                "prompt_title": f"[{ll.ll_code}·厂内实证] {ll.sanitized_problem_pattern[:65]}",
                "prevention_advice": ll.design_prevention_rule,
            })

    # Layer 1B: Top historical DefectKnowledge if not covered by LL
    if len(items) < 3:
        kbs = db.query(DefectKnowledge).filter(DefectKnowledge.process_type == process_type).all()
        scored = sorted(
            [(cosine_similarity(q_vec, kb.embedding_vec or embed_text(kb.summary_text)), kb) for kb in kbs],
            key=lambda x: x[0],
            reverse=True,
        )
        for sim, kb in scored[:2]:
            if sim >= 0.15:
                items.append({
                    "source_layer": "PLANT_VERIFIED",
                    "risk_level": "MEDIUM",
                    "source_ref_code": f"KB-{kb.id:03d}",
                    "occurrence_count": 1,
                    "prompt_title": f"[历史故障实证·{kb.fault_part}] 曾发生「{kb.fault_mode}」",
                    "prevention_advice": f"历史根因：{kb.root_cause}；建议设计阶段参考对策：{kb.corrective_action}",
                })

    # Layer 2: Optional clearly-labeled industry cold-start guidance
    if include_cold_start_ai:
        for title, advice in _INDUSTRY_COLD_START_TIPS.get(process_type, _INDUSTRY_COLD_START_TIPS["INJECTION"]):
            items.append({
                "source_layer": "AI_INDUSTRY_REF",
                "risk_level": "INFO",
                "source_ref_code": "AI-REF",
                "occurrence_count": 0,
                "prompt_title": f"[AI行业参考·非本厂历史] {title}",
                "prevention_advice": advice,
            })

    return items


# ---------------- A6: 三层安全围栏只读问数助手（三层只读白名单范式） ----------------

def copilot_readonly_query(db: Session, org_id: str, question: str) -> dict:
    """
    三层安全围栏：
    1. 绝不接受/拼接/执行任意 SQL；
    2. 仅允许路由至白名单只读业务查询函数，强制限定当前 org_id；
    3. 严禁暴露用户口令/系统凭据，外发大模型润色前强制脱敏。
    """
    q = (question or "").strip()
    low = q.lower()
    if any(bad in low for bad in ("drop ", "delete ", "update ", "insert ", "alter ", "password", "密码", "secret")):
        return {
            "answer": "安全围栏已拦截：AI 问数助手仅支持受控只读业务查询，不支持数据修改或查询敏感账号凭据。",
            "tool_used": "GUARDRAIL_BLOCK",
            "data_rows": [],
            "engine_mode": "SAFE_GUARDRAIL",
        }

    # Tool 1: Specific mold lookup
    molds = db.query(MoldAsset).filter(MoldAsset.org_id == org_id).all()
    for m in molds:
        if m.mold_code.lower() in low or (len(m.name) >= 3 and m.name.lower() in low):
            loc = db.query(LocationNode).filter(LocationNode.id == m.current_location_id).first()
            repairs = db.query(RepairOrder).filter(RepairOrder.mold_id == m.id).order_by(RepairOrder.created_at.desc()).limit(5).all()
            rules_txt = "；".join(
                f"{r.rule_name}({r.current_cycle_shots:,}/{r.cycle_shots:,}, {r.alert_level})" for r in m.rules
            )
            locks = []
            if m.quality_frozen:
                locks.append("QE质量冻结")
            if m.overdue_locked:
                locks.append("超周期锁定")
            if m.life_expired_locked:
                locks.append("设计总寿命锁")
            ans = (
                f"模具 **{m.mold_code}（{m.name}）** 当前位于 **{loc.location_code if loc else '未定位'}**，"
                f"状态为 **{STATUS_LABELS.get(m.lifecycle_status, m.lifecycle_status)}**，"
                f"拦截锁：**{'、'.join(locks) if locks else '无'}**，累计总模次 **{m.total_shots:,}**。\n"
                f"保养规则：{rules_txt or '未配置'}。\n"
                f"近期维修记录（{len(repairs)} 条）：" +
                ("；".join(f"{r.order_no}({r.fault_part}:{r.fault_mode})" for r in repairs) if repairs else "暂无故障维修记录。")
            )
            return {
                "answer": ans,
                "tool_used": "readonly_mold_dossier",
                "data_rows": [{"mold_code": m.mold_code, "location": loc.location_code if loc else "", "status": m.lifecycle_status, "total_shots": m.total_shots}],
                "engine_mode": "SAFE_TOOL_CALL",
            }

    # Tool 2: Spare shortage + warning molds
    if any(k in q for k in ("缺", "备件", "库存", "顶针", "请购")):
        shortages = compute_14day_net_shortage(db, org_id)
        if not shortages:
            return {"answer": "当前组织暂无 14 天保养备件净缺口或安全库存告急备件。", "tool_used": "readonly_spare_shortage", "data_rows": [], "engine_mode": "SAFE_TOOL_CALL"}
        top_lines = "\n".join(
            f"- {s['part_code']} {s['name']}：库存 {s['stock_qty']} / 预占 {s['reserved_qty']} / 可用 {s['available_qty']}，净缺口 **{s['net_shortage']}**（影响：{', '.join(s['impacted_molds']) or '安全库存'}）"
            for s in shortages[:6]
        )
        return {
            "answer": f"共检出 **{len(shortages)}** 项需关注备件（含黄/橙/红灯保养必换件与安全库存缺口）：\n{top_lines}",
            "tool_used": "readonly_spare_shortage",
            "data_rows": shortages[:8],
            "engine_mode": "SAFE_TOOL_CALL",
        }

    # Tool 3: Shot / maintenance alerts (2.5w / 2.8w / 3.0w / locked)
    if any(k in q for k in ("预警", "模次", "2.5", "2.8", "3万", "3.0", "锁", "保养", "红灯", "橙灯", "黄灯")):
        rows = []
        for m in molds:
            loc = db.query(LocationNode).filter(LocationNode.id == m.current_location_id).first()
            for r in m.rules:
                if r.alert_level in ("YELLOW", "ORANGE", "RED"):
                    rows.append({
                        "mold_code": m.mold_code,
                        "name": m.name,
                        "process": m.process_type,
                        "alert_level": r.alert_level,
                        "progress": f"{r.current_cycle_shots:,}/{r.cycle_shots:,}",
                        "location": loc.location_code if loc else "-",
                        "locked": "是" if (m.overdue_locked or m.quality_frozen) else "否",
                    })
        order = {"RED": 0, "ORANGE": 1, "YELLOW": 2}
        rows.sort(key=lambda x: order.get(x["alert_level"], 9))
        summary = "\n".join(
            f"- [{r['alert_level']}] {r['mold_code']}（{r['name']}）进度 {r['progress']}，位置 {r['location']}，锁定：{r['locked']}"
            for r in rows[:8]
        )
        return {
            "answer": f"当前组织共有 **{len(rows)}** 条模次/周期预警（红灯 {sum(1 for x in rows if x['alert_level']=='RED')} / 橙灯 {sum(1 for x in rows if x['alert_level']=='ORANGE')} / 黄灯 {sum(1 for x in rows if x['alert_level']=='YELLOW')}）：\n{summary or '当前全部处于安全绿灯状态。'}",
            "tool_used": "readonly_shot_alerts",
            "data_rows": rows[:10],
            "engine_mode": "SAFE_TOOL_CALL",
        }

    # Tool 4: Fault KB / Lesson Learned Q&A
    if any(k in q for k in ("故障", "怎么修", "顶白", "毛刺", "漏水", "卡", "知识", "经验", "lesson", "ll", "原因")):
        rag = rag_diagnose_fault(db, org_id, "INJECTION", q)
        lines = []
        for ll in rag["matched_lessons"]:
            lines.append(f"- ★ 【{ll['ll_code']}】{ll['problem_pattern']} → 建议：{ll['maintenance_guidance']}")
        for c in rag["similar_cases"]:
            lines.append(f"- 【相似度 {c['similarity']}%】{c['fault_part']}·{c['fault_mode']}：{c['corrective_action']}（常换件：{', '.join(c['recommended_spares']) or '无'}）")
        return {
            "answer": "从故障知识库与已生效 Lesson Learn 检索到以下最相关处置建议：\n" + ("\n".join(lines) if lines else "暂无高度匹配的厂内记录，请补充故障部位或原料关键词。"),
            "tool_used": "readonly_kb_rag",
            "data_rows": rag["similar_cases"],
            "engine_mode": rag["engine_mode"],
        }

    # Default Tool 5: Global Org Health Overview
    total = len(molds)
    in_prod = sum(1 for m in molds if m.lifecycle_status == "IN_PRODUCTION")
    in_store = sum(1 for m in molds if m.lifecycle_status == "IN_STORAGE")
    in_repair = sum(1 for m in molds if m.lifecycle_status in ("PENDING_REPAIR", "IN_REPAIR"))
    locked = sum(1 for m in molds if m.overdue_locked or m.quality_frozen or m.life_expired_locked)
    return {
        "answer": (
            f"当前组织在管模具/治具共 **{total}** 套：生产在用 **{in_prod}** 套、在库待用 **{in_store}** 套、"
            f"待修/在修 **{in_repair}** 套、处于拦截锁定 **{locked}** 套。\n"
            f"你可以继续问我：「哪些模具快到 2.8 万次预警？」「目前缺哪些保养备件？」「PA66 顶针拉伤怎么修？」「查一下 MLD-INJ-0102 的状态与位置」。"
        ),
        "tool_used": "readonly_org_overview",
        "data_rows": [{"total": total, "in_production": in_prod, "in_storage": in_store, "in_repair": in_repair, "locked": locked}],
        "engine_mode": "SAFE_TOOL_CALL",
    }
