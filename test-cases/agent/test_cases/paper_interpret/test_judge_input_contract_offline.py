"""评估输入口径离线契约：锁死"裁判只评 AI 真正说出的话"。

为什么要有这个文件（2026-12-08 真实轨迹取证，响应侧回归完全覆盖不到）：
    文献解读首次提问（INT-001）把 SSE 流里 messages 事件的**全部** content 拼成一个
    字符串当作"AI 回答"，交给 Judge 打分、也喂给字数/章节/数据点/要点四类内容断言。
    但 messages 事件里混着四类并非 AI 回答的内容：用户附件说明（<uploaded_files>）、
    系统提示、Agent 自己的技能说明书（read_file 回执里的英文提示词全文）、read_file
    读出的论文英文原文。实测一次真实执行：

        混合口径 46,855 字 = AI 回答 610 字 + 工具回执 44,140 字 + 注入元数据 2,105 字
        → 评估输入里 94.2% 不是 AI 的回答

    两个后果都被真实产物证实：
    1) 裁判评错了对象：相关性给 3.6，评语点名的"语言约束、格式要求、基准任务列表"
       全在技能说明书段落里，产品输出的解读正文中根本没有这些东西。
    2) 内容断言失去判别力（比评错分数更危险）：断言 3「AI 回答 ≥200 字」数的是混合
       体 46,855 字，恒 PASS——哪怕产品只回一句"抱歉，目前还没有提供具体的论文"，
       只要工具回执还在，这条断言照样绿。章节语义/数据点命中/要点覆盖三条走 SSE 文本
       兜底时同样被噪音撑绿。

修复口径：评估与内容类断言一律取 AI-only 文本（extract_ai_final_response 的角色白名单
+ 噪音剔除），混合体只保留在 chunks.json 里供人工排查。本文件把该口径钉成可执行断言：
第 3 条用例的负样本同时断言"新口径判红"与"旧口径会误绿"，任何把口径改回混合体的
重构都会立刻踩红。

维护约定：改动 extract_ai_final_response 的角色白名单/剔除判据、_build_judge_content
的采样策略、或任何用例把混合 text 重新用于评估/内容断言时，必须同步更新本文件。

运行（秒级、不连真服务、不消耗 Judge token）：
    python -m pytest test_cases/paper_interpret/test_judge_input_contract_offline.py -q
    python -m pytest -m offline -q
"""
from typing import Any, Dict, List

import pytest

from core.assertions.assert_tools import extract_ai_final_response
from core.clients.sse_client import SseClient
from test_cases.paper_interpret.test_paper_common import (
    _ai_answer_text,
    _build_judge_content,
    _extract_judge_content,
)

pytestmark = [pytest.mark.paper, pytest.mark.offline]

# ── 合成轨迹素材：逐字取自 2026-12-08 真实落盘 chunks.json 的片段特征 ──
# 附件注入元数据（human 消息里的 <uploaded_files> 大纲块，非 AI 回答）
UPLOAD_META = (
    "<uploaded_files>\n== attachment ==\n\nUploaded in this message:\n"
    "- df7cdd06-3cef-4376-95ac-e2ca4dfa5075.pdf (386.7 KB)\n"
    "  Path: /mnt/user-data/uploads/df7cdd06-3cef-4376-95ac-e2ca4dfa5075.pdf\n"
    "  Document outline:\n    L961: Tables\n    L1043: Conclusion\n</uploaded_files>\n"
    "\n请解读这篇论文的核心贡献、方法与结论。"
)
# 系统提示（system 消息，非 AI 回答）
SYSTEM_PROMPT = "You are a research assistant. Follow the assembled skills strictly."
# 技能说明书全文（read_file 的 tool 回执，非 AI 回答；真实轨迹中约 3,600 字英文提示词）
SKILL_RECEIPT = (
    "---\nname: academic-paper-interpreter\n"
    "description: Use this skill whenever the user wants to interpret academic papers.\n"
    "---\n"
    "# Academic Paper Interpreter\n\n"
    "## Language Matching (CRITICAL)\n"
    "Always reply in the same language as the user's input.\n\n"
    "## Output Format\n"
    "1. 核心贡献 2. 方法 3. 结论\n\n"
    "## Base Task List\n- 读取全文 - 抽取要点 - 生成文档\n"
)
# 论文英文原文（read_file 的 tool 回执；>1000 字且含 Abstract/Introduction 标记）
PAPER_RECEIPT = (
    "# Attention Is All You Need\n\n## Abstract\n"
    "We propose Transformer, a sequence transduction model based on "
    "attention mechanisms. " * 40
    + "\n\n## Introduction\n" + "The dominant recurrent architecture. " * 40
)
# AI 实际说出的解读（流式分片，这才是该被评的内容）
AI_ANSWER_PARTS = [
    "这篇论文提出了",
    "完全基于注意力机制的 Transformer 架构，",
    "去掉了循环与卷积结构，",
    "在 WMT 2014 英德翻译任务上取得 28.4 的 BLEU 分数，",
    "同时把训练并行度提升到新的高度。",
]
AI_ANSWER = "".join(AI_ANSWER_PARTS)

# 裁判/内容断言**不应看到**的噪音特征（命中任一即说明口径被打穿）
NOISE_MARKERS = [
    "name: academic-paper-interpreter",
    "Language Matching",
    "Base Task List",
    "<uploaded_files>",
    "You are a research assistant",
]


# ── 合成轨迹构造（严格对齐真实 LangGraph messages-tuple 形态：data=[message, metadata]）──

def _msg_event(message: Dict[str, Any], ts_ms: float = 0.0) -> Dict[str, Any]:
    return {
        "event": "messages",
        "data": [message, {"thread_id": "f11e8e25", "langgraph_node": "model"}],
        "id": None,
        "ts_ms": ts_ms,
    }


def _human(content: str) -> Dict[str, Any]:
    return {"content": content, "type": "human", "name": None, "id": "human-1", "additional_kwargs": {}}


def _system(content: str) -> Dict[str, Any]:
    return {"content": content, "type": "system", "name": None, "id": "sys-1", "additional_kwargs": {}}


def _ai(text: str, chunk_id: str) -> Dict[str, Any]:
    return {
        "content": text, "type": "AIMessageChunk", "id": chunk_id,
        "additional_kwargs": {}, "response_metadata": {"model_provider": "openai"},
    }


def _tool(content: str, tool_name: str) -> Dict[str, Any]:
    return {
        "content": content, "type": "tool", "name": tool_name,
        "id": f"tool-{tool_name}", "tool_call_id": f"call-{tool_name}", "status": "success",
    }


def _real_trajectory() -> List[Dict[str, Any]]:
    """真实执行的事件顺序：附件说明 → 系统提示 → 读技能 → AI 分片 → 读论文原文 → AI 分片。"""
    chunks: List[Dict[str, Any]] = [{"event": "start", "data": {"status": "started"}, "id": None, "ts_ms": 0.0}]
    chunks.append(_msg_event(_human(UPLOAD_META), 100.0))
    chunks.append(_msg_event(_system(SYSTEM_PROMPT), 200.0))
    chunks.append(_msg_event(_tool(SKILL_RECEIPT, "read_file"), 13532.0))
    for idx, part in enumerate(AI_ANSWER_PARTS[:2]):
        chunks.append(_msg_event(_ai(part, f"lc_run--a{idx}"), 8365.0 + idx))
    chunks.append(_msg_event(_tool(PAPER_RECEIPT, "read_file"), 20000.0))
    for idx, part in enumerate(AI_ANSWER_PARTS[2:]):
        chunks.append(_msg_event(_ai(part, f"lc_run--b{idx}"), 30000.0 + idx))
    chunks.append({"event": "end", "data": {"status": "completed"}, "id": None, "ts_ms": 40000.0})
    return chunks


def _refusal_only_trajectory() -> List[Dict[str, Any]]:
    """负样本：AI 只回一句拒绝语（没真正解读），但工具回执照旧满坑满谷。

    这就是断言 3 原本该抓、却被混合口径永久放过的场景。
    """
    refusal = "抱歉，目前还没有提供具体的论文。"
    chunks = [_msg_event(_human(UPLOAD_META), 100.0)]
    chunks.append(_msg_event(_tool(SKILL_RECEIPT, "read_file"), 200.0))
    chunks.append(_msg_event(_ai(refusal, "lc_run--r0"), 300.0))
    # 回执体量对齐真实轨迹（44,140 字量级），确保旧口径被撑过 200 字阈值
    chunks.append(_msg_event(_tool(PAPER_RECEIPT * 3, "read_file"), 400.0))
    return chunks


def _legacy_mixed_text(chunks: List[Dict[str, Any]]) -> str:
    """旧口径：客户端把 messages 事件里所有角色的 content 无差别拼接（事故现场复现）。

    直接调用生产代码 SseClient._extract_delta_text 而不是在本文件重写一份，
    否则用例锁的是"我自己想的旧行为"，锁不住真实链路。
    """
    client = SseClient(base_url="http://127.0.0.1:9", timeout=1)
    parts: List[str] = []
    for block in chunks:
        if block.get("event") != "messages":
            continue
        parts.append(client._extract_delta_text(block.get("event"), block.get("data")))
    return "".join(part for part in parts if part)


# ── 用例 ──

class TestJudgeInputScope:
    """评估输入只含 AI 回答，不含编排噪音。"""

    def test_ai_only_text_equals_ai_chunks(self):
        """新口径逐字等于 AI 分片拼接（不多不少）。"""
        chunks = _real_trajectory()
        assert _ai_answer_text(chunks) == AI_ANSWER

    def test_ai_only_text_excludes_orchestration_noise(self):
        """技能说明书 / 论文原文 / 附件注入 / 系统提示一律不进评估口径。"""
        ai_text = _ai_answer_text(_real_trajectory())
        for marker in NOISE_MARKERS:
            assert marker not in ai_text, f"评估口径混入了非 AI 回答内容：{marker!r}"

    def test_legacy_mixed_text_is_dominated_by_tool_receipts(self):
        """事故现场留证：混合口径里工具回执占绝对多数（这就是裁判评错对象的根因）。"""
        chunks = _real_trajectory()
        mixed = _legacy_mixed_text(chunks)
        ai_text = _ai_answer_text(chunks)
        assert len(mixed) > len(ai_text) * 10, f"混合体应远大于 AI 回答（实测 mixed={len(mixed)}, ai={len(ai_text)}）"
        assert "name: academic-paper-interpreter" in mixed
        assert len(ai_text) / len(mixed) < 0.1, "AI 回答占比应低于一成（真实轨迹为 610/46,855）"


class TestAssertionDiscriminatingPower:
    """字数断言恢复判别力：改前会漏、改后抓得住，两条一起锁。"""

    MIN_LEN_THRESHOLD = 200  # INT-001 断言 3 的阈值

    def test_new_policy_catches_refusal(self):
        """改后：AI 只回一句拒绝语 → 字数判红（断言 3 能抓到"没真正解读"）。"""
        ai_len = len(_ai_answer_text(_refusal_only_trajectory()))
        assert ai_len < self.MIN_LEN_THRESHOLD, (
            f"AI-only 口径下拒绝语应短于阈值才能被判红，实测 {ai_len} 字（阈值 {self.MIN_LEN_THRESHOLD}）"
        )

    def test_legacy_policy_would_falsely_pass(self):
        """改前：同一份轨迹的混合体远超阈值 → 旧口径恒绿，正是这条把问题藏住的。"""
        mixed_len = len(_legacy_mixed_text(_refusal_only_trajectory()))
        assert mixed_len >= self.MIN_LEN_THRESHOLD, (
            f"混合口径应撑过阈值以证明旧断言无判别力，实测 {mixed_len} 字"
        )

    def test_empty_ai_messages_yield_empty_not_mixed(self):
        """无 AI 回答时返回空串而非回退混合体（回退会把噪音重新请回评估现场）。"""
        chunks = [_msg_event(_human(UPLOAD_META)), _msg_event(_tool(SKILL_RECEIPT, "read_file"))]
        assert _ai_answer_text(chunks) == ""
        assert extract_ai_final_response(chunks) == ""


class TestJudgeContentAssembly:
    """裁判实际拿到的被评内容：AI 段逐字保留，采样起点不再落进技能段落。"""

    def test_ai_segment_is_verbatim(self):
        """AI 回答短于预算时逐字进入被评内容（不被截断、不被替换）。"""
        document = "# 论文解读\n\n## 核心贡献\n提出 Transformer 架构。"
        combined, source = _build_judge_content(AI_ANSWER, document)
        assert source == "AI回答+文档"
        assert "【AI 回答】\n" + AI_ANSWER in combined, f"AI 段未逐字保留：{combined[:200]}"
        assert document in combined

    def test_combined_content_free_of_noise(self):
        """组合后的被评内容全文不含编排噪音。"""
        combined, _ = _build_judge_content(AI_ANSWER, "# 解读文档\n正文")
        for marker in NOISE_MARKERS:
            assert marker not in combined, f"被评内容混入噪音：{marker!r}"

    def test_sampling_starts_at_ai_own_heading(self):
        """超长 AI 回答的采样起点是它自己的第一个标题，而非前置噪音里的标题。

        _extract_judge_content 的"第一个 Markdown 标题"启发式在混合口径下会命中
        技能说明书的 `# Academic Paper Interpreter`（真实轨迹里 content_start 落在
        第 2,828 字，正是 skill 回执内部）；喂纯 AI 文本后该起点必然是回答自身内容。
        """
        long_ai = "本节先给出总体判断，不含标题。" * 20 + "\n\n# 核心贡献\n" + "方法细节描述。" * 4000
        assert len(long_ai) > 12000, f"需超出采样预算才能触发截断路径，实测 {len(long_ai)}"
        sampled = _extract_judge_content(long_ai, max_chars=12000)
        # 开头允许若干空行（起点正则会吃掉标题前的换行），但不能出现其它正文或噪音
        assert sampled.lstrip().startswith("# 核心贡献"), (
            f"采样起点应为 AI 自己的标题，实际开头：{sampled[:80]!r}"
        )
        for marker in NOISE_MARKERS:
            assert marker not in sampled
