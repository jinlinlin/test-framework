"""统一评分策略：维度词表、缺失处理、归一化、及格线、PASS/FAIL 判定的单一入口。

设计原则（对齐 2026-11-30 P0 裁决）：
1. **维度精简为 5 维**（relevance / faithfulness / completeness / depth / format），
   消除原 8 维中 relevance≈instruction_follow、completeness≈key_concepts、
   faithfulness⊃data_accuracy 的重复计分；
2. **缺失维度不剔除分母**——评估失败（Judge 返回 None）时该维度计 0 分，
   分母仍算，防止"少评一项反而抬高均分"；
3. **合理豁免机制**——用例本身没有 reference 时 faithfulness 无法评估，
   属于场景性豁免（不计入分母），与"评估失败"严格区分；
4. **单一入口**——score_sink / orchestrator / JudgeClient / langfuse 全部走
   本模块，消除多处维护漂移。

量纲契约：
- 输入维度分数：5 分制（1~5 浮点）
- 输出归一分数：0~1 比率（与引擎 defaults.agent.default_threshold=0.75 同标度）
"""
from typing import Any, Dict, List, Optional, Set

# ── 5 维评分词表（与 rubric.md 保持一致）──

DIMENSIONS: List[str] = [
    "relevance",     # 相关性（合并原 instruction_follow）
    "faithfulness",  # 忠实度（合并原 data_accuracy，需 reference）
    "completeness",  # 完整性（合并原 key_concepts）
    "depth",         # 分析深度
    "format",        # 格式规范
]

# 主观维度子集：不依赖 reference，JudgeClient.evaluate() 单次调用可评
SUBJECTIVE_DIMENSIONS: List[str] = [
    "relevance", "completeness", "depth", "format",
]

# 场景性豁免规则：{维度名: 豁免条件名}
# 当条件不满足时该维度自动从分母中移除（属"合理豁免"，非"评估失败"）
CONDITIONAL_WAIVERS: Dict[str, str] = {
    "faithfulness": "reference",  # 无 reference 时豁免 faithfulness
}

# 默认及格线（与引擎 defaults.agent.default_threshold 同标度）
DEFAULT_THRESHOLD: float = 0.75

# 5 分制→0~1 归一的分母
DEFAULT_SCALE: float = 5.0


class ScoringPolicy:
    """统一评分策略：管理维度、缺失处理、归一化、及格线、PASS/FAIL 判定。

    使用示例：
        policy = ScoringPolicy()
        score = policy.compute_score(judge_result, has_reference=True)
        passed = policy.pass_fail(score)

        # 无 reference 用例：faithfulness 自动豁免，分母变 4
        score = policy.compute_score(judge_result, has_reference=False)
    """

    def __init__(
        self,
        dimensions: Optional[List[str]] = None,
        threshold: float = DEFAULT_THRESHOLD,
        scale: float = DEFAULT_SCALE,
    ) -> None:
        """构造策略实例。

        Args:
            dimensions: 参与评分的维度列表；None 时使用全局 5 维词表
            threshold: 及格线（0~1 比率制）
            scale: 归一分母（默认 5.0，即 5 分制）
        """
        self.dimensions: List[str] = list(dimensions or DIMENSIONS)
        self.threshold: float = threshold
        self.scale: float = scale

    # ── 豁免解析 ──

    def resolve_waived(
        self,
        has_reference: bool = True,
        waived: Optional[Set[str]] = None,
    ) -> Set[str]:
        """解析实际豁免的维度集合。

        Args:
            has_reference: 用例是否提供参考原文；False 时自动豁免依赖 reference 的维度
            waived: 用例显式声明的豁免维度（如某些用例不评 format）

        Returns:
            最终豁免维度集合（自动豁免 ∪ 显式豁免）
        """
        result: Set[str] = set(waived or set())
        if not has_reference:
            for dim, condition in CONDITIONAL_WAIVERS.items():
                if condition == "reference" and dim in self.dimensions:
                    result.add(dim)
        return result

    # ── 分数计算 ──

    def compute_score(
        self,
        judge_result: Dict[str, Any],
        has_reference: bool = True,
        waived: Optional[Set[str]] = None,
    ) -> float:
        """计算 0~1 归一分数。

        缺失维度（值为 None 或非法）计 0 分，分母仍算——严格执行"缺失不剔除分母"。
        豁免维度不计入分母（合理豁免，如无 reference 时的 faithfulness）。

        Args:
            judge_result: Judge/DeepEval 评估结果字典（5 分制）
            has_reference: 用例是否提供参考原文
            waived: 用例显式豁免的维度集合

        Returns:
            0~1 归一分数（保留 4 位小数）；无有效维度时返回 0.0
        """
        waived_set = self.resolve_waived(has_reference, waived)
        active_dims = [d for d in self.dimensions if d not in waived_set]
        if not active_dims:
            return 0.0

        total = 0.0
        for dim in active_dims:
            val = judge_result.get(dim)
            if val is None:
                continue  # 缺失计 0：不加分，分母仍算
            if isinstance(val, dict):
                val = val.get("score", 0)
            try:
                total += float(val)
            except (TypeError, ValueError):
                pass  # 非法值计 0

        # 先按 5 分制算均分（保留 1 位小数，与 rubric 一致），再归一
        avg_5 = round(total / len(active_dims), 1)
        return round(avg_5 / self.scale, 4)

    def dimension_scores(
        self,
        judge_result: Dict[str, Any],
        has_reference: bool = True,
        waived: Optional[Set[str]] = None,
    ) -> Dict[str, float]:
        """提取各维度分数（用于 junit dimensions JSON 与 Langfuse 上报）。

        豁免维度不出现在结果中；缺失维度计 0.0。

        Args:
            judge_result: 评估结果字典
            has_reference: 是否有 reference
            waived: 显式豁免维度

        Returns:
            {维度英文名: 5 分制数值} 字典
        """
        waived_set = self.resolve_waived(has_reference, waived)
        result: Dict[str, float] = {}
        for dim in self.dimensions:
            if dim in waived_set:
                continue
            val = judge_result.get(dim)
            if val is None:
                result[dim] = 0.0
                continue
            if isinstance(val, dict):
                val = val.get("score", 0)
            try:
                result[dim] = float(val)
            except (TypeError, ValueError):
                result[dim] = 0.0
        return result

    # ── PASS/FAIL 判定 ──

    def pass_fail(self, score: float, threshold: Optional[float] = None) -> bool:
        """PASS/FAIL 判定。

        Args:
            score: 0~1 归一分数
            threshold: 显式阈值；None 时使用策略默认 threshold

        Returns:
            True 表示 PASS
        """
        return score >= (threshold if threshold is not None else self.threshold)


# ── 全局默认策略实例（供 score_sink / orchestrator / langfuse 直接引用）──

DEFAULT_POLICY = ScoringPolicy()
