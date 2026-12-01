"""项目级共享常量：维度名称映射、断言阈值等，供多模块统一引用。

2026-11-30 P0 裁决：维度词表从 8 维精简为 5 维（relevance / faithfulness /
completeness / depth / format），消除原 relevance≈instruction_follow、
completeness≈key_concepts、faithfulness⊃data_accuracy 的重复计分。

本模块保留向后兼容别名（SUBJECTIVE_DIMENSIONS / ALL_JUDGE_DIMENSIONS），
实际定义收敛到 core.scoring_policy 单一入口，避免多处维护漂移。
"""
from typing import Dict, List

from core.scoring_policy import (  # 单一真源：维度词表与豁免规则
    DIMENSIONS,
    SUBJECTIVE_DIMENSIONS,
)

# ── Judge 评分维度（5 维精简版）──

# 主观评估 4 维（不依赖参考原文，JudgeClient.evaluate() 单次调用可评）
# 原 6 维中 key_concepts 合并入 completeness、instruction_follow 合并入 relevance
# 保留别名供现有代码引用（judge_client / deepeval_adapter / langfuse_integration）
__all__ = ["SUBJECTIVE_DIMENSIONS", "ALL_JUDGE_DIMENSIONS", "DIMENSION_NAMES"]

# 全维度列表（主观 4 维 + Claim-Level 忠实度 1 维 = 5 维）
ALL_JUDGE_DIMENSIONS: List[str] = list(DIMENSIONS)

# 维度中英文名映射（5 维精简版）
DIMENSION_NAMES: Dict[str, str] = {
    "relevance": "相关性",
    "faithfulness": "忠实度",
    "completeness": "完整性",
    "depth": "分析深度",
    "format": "格式规范",
}
