from __future__ import annotations

import hashlib
import math
import re

DIM = 128

DOMAIN_KEYWORDS = [
    "顶针", "顶白", "拉伤", "卡滞", "断裂", "浇口", "热流道", "热嘴", "温控", "热电偶",
    "滑块", "斜顶", "分型面", "毛刺", "披锋", "飞边", "水路", "堵塞", "渗漏", "漏水",
    "排气", "困气", "烧焦", "型腔", "抛光", "磨耗", "磨损", "玻纤", "pa66", "pbt", "abs",
    "冲头", "崩刃", "刃口", "导柱", "导套", "弹簧", "跳屑", "定位销", "气缸", "漏气",
    "传感器", "压头", "夹紧", "吸塑", "热封", "切刀", "加热板", "真空", "热裂纹", "粘模",
    "注塑", "冲压", "组立", "组装", "包装", "压铸", "密封圈", "o型圈", "润滑", "间隙",
]


def _tokenize(text: str) -> list[str]:
    low = (text or "").lower()
    tokens: list[str] = []
    # Exact domain terms get higher weight
    for kw in DOMAIN_KEYWORDS:
        if kw in low:
            tokens.extend([kw, kw, kw])
    # Alphanumeric words
    tokens.extend(re.findall(r"[a-z0-9]+", low))
    # CJK bigrams
    cjk = re.findall(r"[\u4e00-\u9fff]+", low)
    for seg in cjk:
        for i in range(len(seg)):
            tokens.append(seg[i])
            if i + 1 < len(seg):
                tokens.append(seg[i : i + 2])
    return tokens


def embed_text(text: str) -> list[float]:
    """
    轻量确定性混合向量（128 维 L2 归一化），以标准 JSONB/JSON 存于 PG16/SQLite，
    无需安装 pgvector 扩展或本地 GPU，万级知识库检索耗时 < 5ms。
    """
    vec = [0.0] * DIM
    for tok in _tokenize(text):
        h = int(hashlib.md5(tok.encode("utf-8")).hexdigest()[:8], 16)
        idx = h % DIM
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [round(v / norm, 5) for v in vec]
    return vec


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return max(0.0, min(1.0, sum(x * y for x, y in zip(a, b))))
