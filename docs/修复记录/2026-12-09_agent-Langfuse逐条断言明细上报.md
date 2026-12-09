# 修复记录：Langfuse 逐条断言明细上报（Trace 可回放判定过程）

## 元数据

| 项 | 值 |
|---|---|
| 日期 | 2026-12-09 |
| 类型 | feat |
| scope | agent |
| 关联 commit | 待提交 |

## 问题（为什么要动）

文献解读单轮用例（`test-cases/agent/test_cases/paper_interpret/test_single_round.py`）终端会打印
26 条断言的期望/实际/结果/原因，但 Langfuse Trace 上这些明细**全部缺失**，且比"只有汇总"更缺：

1. `AssertReporter.check()` 只做 `print` 与计数（`passed/failed/warned`），**不保存逐条记录**——
   控制台输出打印即丢，用例结束后无处消费；
2. `LangfuseReporter.add_test_result()` 虽有 `assert_passed`/`assert_failed` 两条 Score 的写入
   逻辑，但全仓唯一调用点（`conftest.py` 的 `pytest_runtest_makereport` 钩子）**没有传
   `assert_reporter` 参数**（钩子拿不到测试体内的 reporter 局部变量）——连汇总计数实际都没上报；
3. 失败时 Trace 上只有 `test_passed=0` 与一句「N 个硬断言未通过」的「测试失败」事件，
   **不知道挂的是哪条断言、期望什么、实际是什么**，必须回本地翻控制台输出才能定位。

影响面：所有走 Langfuse 的真实环境用例（文献解读单轮/追问/OOC 拒答等）。典型场景：2026-12-08
一次运行中「Markdown 章节语义验证」FAIL（缺"结论"主题）而「黄金要点覆盖率」PASS（命中"结论"），
两条断言口径不一致的问题在 Trace 上完全不可见。

## 修复（动了什么）

对象类型裁决：单条断言用 **Event**（时间点判定，无持续时间）；**不逐条写 Score**（几十个布尔
分数会淹没评分面板与 Judge 维度趋势图），计数汇总仍走 Score；不用 Span（断言评估毫秒级，无耗时
可测）。形态为"全量明细一个 Event + 未通过项逐条独立 Event"，兼顾可回放与一眼定位。

reporter 传递走**构造时自注册**（与既有 `_current_trace` 同套路的模块级注册表）：makereport 钩子
拿不到测试体内的 reporter 局部变量，若改用例代码显式传参则要动三个用例文件、违背本模块
"用例代码无需修改"的设计哲学；`pytest_runtest_setup` 每次尝试先清 None 再等用例构造覆盖，
防上一条用例/上一轮尝试的 reporter 串入。

| 文件 | 变更 | 说明 |
|---|---|---|
| `test-cases/agent/core/assertions/assert_tools.py` | 修改 | `AssertReporter` 新增 `records` 逐条结构化留痕（seq/name/status/soft/expect/actual/reason，`TEXT_LIMIT=500` 截断）；`check/warn/info` 均落记录；`__init__` 尾部惰性自注册到上报层（异常静默，不引入硬依赖）；`raise_if_failed` 消息附失败断言名列表 |
| `test-cases/agent/core/clients/langfuse_integration.py` | 修改 | 新增 `add_assertion_details()`（①Event「断言明细」承载全量 records；②fail/warn 逐条独立 Event「断言失败·{name}」「断言警告·{name}」，metadata 带 seq/soft/node_type，重试走 `_n()`/`_attempt_md` 既有后缀机制）；`add_test_result` 的 `assert_reporter` 分支补 `assert_warned` Score 并调用明细上报；模块级新增 `set/get_current_assert_reporter` 注册表 |
| `test-cases/agent/conftest.py` | 修改 | `pytest_runtest_setup` 开头清空气注册表；`pytest_runtest_makereport` 调用 `add_test_result` 时补传 `assert_reporter=get_current_assert_reporter()`（同时修复汇总计数从未上报的缺口） |

## 验证（怎么证明修好了）

| 命令 | 结果 |
|---|---|
| `python -X utf8 test_output/_smoke_assert_details.py`（临时哑 trace 冒烟，验后已删） | 5 项全过：records 留痕与自注册；`add_test_result` → 事件名 `['断言明细','断言失败·断言B','断言警告·断言C','断言警告·评估后端','测试失败']` 与三条计数 Score；attempt=2 时节点名带 `·#2` 后缀且 metadata.attempt=2；`raise_if_failed` 消息含失败断言名；超长文本截断至 500 |
| `python -X utf8 -m pytest --collect-only -q` | 249 tests collected，无导入错误 |
| `python -X utf8 -m pytest -m offline -q` | 240 passed, 9 deselected in 3.86s，offline 批无回归（offline 用例不建 Trace，按既有约定不受影响） |
| 真实用例复验（`test_paper_interpret_agent_trace`，Langfuse 容器启动后重跑） | Trace 树末尾出现「断言明细」Event；本次运行无失败/警告，故无独立红点节点；Scores 区新增 `assert_passed/assert_failed/assert_warned` 计数 |

节点顺序裁决：「断言明细」位于执行摘要→执行过程→Judge 评分之后、树末位——makereport 上报天然发生在全场最后，判定类节点收口在末尾符合阅读直觉，经评审维持现状不改。

另记一次运行态事故：当日首次真实跑（新代码已生效）在 Langfuse 上零痕迹，直连 REST 查证当天无 Trace——根因是 langfuse 容器未启动，`start_trace` 失败触发 session 级熔断（既有静默降级设计，不影响用例结果），容器由 `E:\uniresearch-test\agent-test\docker\docker-compose.yml` 编排，`docker compose up -d` 拉起后重跑即正常。

## 遗留 / 后续

- 操作约束：跑真实用例前先确认 `docker-langfuse-1` 处于 Up（`docker ps` 可见），否则该轮运行在
  Langfuse 上整体隐身且无事后补报机制（熔断是 session 级的）。
- `test_paper_interpret_follow_up` 单 reporter 横跨 q1/q2，records 序号连续但无轮次标记；如需
  区分轮次，可后续给 `check()` 加可选 `phase` 参数（增强项，非必须）。
- OOC 拒答等其余用例文件同样经 `AssertReporter`，自动受益，未单独验证真实跑。
