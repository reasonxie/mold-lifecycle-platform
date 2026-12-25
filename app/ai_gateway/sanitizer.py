from __future__ import annotations

import os
import re

DEFAULT_SENSITIVE_TERMS = [
    ("示例主机厂A", "[客户A]"),
    ("SampleOEM", "[Client-A]"),
    ("示例客户B", "[客户B]"),
    ("ClientBeta", "[Client-B]"),
    ("主机厂A", "[客户A]"),
    ("主机厂B", "[客户B]"),
]

_DRAWING_RE = re.compile(r"\b(DWG|DRW|CAD|UG)-[A-Z0-9_-]{3,}\b", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\b1[3-9]\d{9}\b")


def _load_terms() -> list[tuple[str, str]]:
    terms = list(DEFAULT_SENSITIVE_TERMS)
    extra = os.getenv("MOLD_SANITIZER_KEYWORDS", "").strip()
    if extra:
        for idx, raw in enumerate([x.strip() for x in extra.split(",") if x.strip()], start=1):
            terms.insert(0, (raw, f"[敏感词{idx}]"))
    return terms


def sanitize_text(text: str) -> tuple[str, list[str]]:
    """
    外发大模型或跨厂共享 Lesson Learn 前的强制脱敏网关：
    自动掩码客户名称（支持环境变量 MOLD_SANITIZER_KEYWORDS 扩展）、涉密图号、邮箱及手机号。
    """
    if not text:
        return "", []
    cleaned = text
    masked: list[str] = []
    for raw, token in _load_terms():
        if raw.lower() in cleaned.lower():
            cleaned = re.sub(re.escape(raw), token, cleaned, flags=re.IGNORECASE)
            masked.append(f"{raw}→{token}")

    if _DRAWING_RE.search(cleaned):
        cleaned = _DRAWING_RE.sub("[涉密图号已脱敏]", cleaned)
        masked.append("图号→[已脱敏]")
    if _EMAIL_RE.search(cleaned):
        cleaned = _EMAIL_RE.sub("[邮箱已脱敏]", cleaned)
        masked.append("邮箱→[已脱敏]")
    if _PHONE_RE.search(cleaned):
        cleaned = _PHONE_RE.sub("[手机已脱敏]", cleaned)
        masked.append("手机→[已脱敏]")
    return cleaned, masked
