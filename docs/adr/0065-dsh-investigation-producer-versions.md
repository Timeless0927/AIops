---
status: accepted
date: 2026-11-10
---

# ADR-0065：Investigation producer 版本与有界格式修正

2026-11-10 独立设计审查无阻断，主管接受；本文不是实现、上线或 P1 主方案准入记录。

## 问题与边界

migration92 将新回执及发布固定到一个 prompt digest；当前消费者又拿回执与进程常量比较。
直接换 prompt 会拒绝 INSERT，并可能误拒仍在途的旧结果。版本演进必须保留原回执解释。
继承 ADR-0061 的原生执行、父凭据和精确终态证明，ADR-0063 的授权及事实边界不变。

## 决策

1. **descriptor 不可变。** 代码持有每版 prompt 原字节、完整结果 schema 闭包（含引用组件）、parser 规则及实现版本、
   唯一结果 transport、schema/evidence generation，以及字节、深度、数量和修正约束。
   任一解释性规则变化产生新 digest；不能只登记 schema 名称或可变 parser 别名。
   新版摘要为 `sha256(canonical_json(descriptor))`，复用现有 UTF-8、键排序、紧凑分隔及禁 NaN 算法；
   descriptor 使用 JSON 基本类型，预算用整数，prompt 不做空白或 Unicode 归一化。
2. **旧算法独立保留。** `d00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c`
   仍按 `sha256(原 OUTPUT_INSTRUCTION UTF-8)` 自检；绑定原 strict `final_text`：直接 JSON 解码、拒重复键、
   严格 schema 与 fact refs 校验，不剥围栏、不补字段。它不是新版 descriptor hash，不回填历史 digest。
3. **代码解释，DB 准入。** Gateway-owned `dsh_producer_versions` 保存 digest、canonical descriptor、
   `state`、`created_at`、`state_changed_at`。代码加载自检，运行时逐 receipt 核对 DB 与代码 descriptor。
   未知 digest、缺任一侧或内容不符分别明确报 `producer_version_unknown` / `producer_descriptor_mismatch`；
   新输入不写入，旧待处理回执不解析、不投影、不发布；配置错误不能伪装模型 `invalid_output`。
4. **生命周期固定。** `active` 接普通新输入及自身合法修正；`draining` 禁普通新输入，只接该版本原链修正、
   处理既有在途及发布；`retired` 只读已存历史，不接输入、不重新解析或发布。
   禁 DELETE/REPLACE、禁改 digest/descriptor；部分唯一索引保证最多一个 active；只许 `active→draining→retired`。
   登记为 active、切换及退役仅 forward migrations；没有运行时管理 API、环境开关或自动升级版本。
5. **先 registry 后演进。** 首期仅登记 d00 为 active 即可交付，不依赖尚未证明的 P1 工具 contract。
   新版切换须先有同时认识新旧版的代码，再以独立 migration 将旧 active 改 draining、登记新 active。
   退役另用后续 migration；不得把 switch 与 retire 打包为启动时连续自动执行的同一升级。
6. **精确继承。** 普通 input 取唯一 active；修正新 input 的 `retry_of` 必须唯一指向同 Investigation 原链父 receipt，
   继承其 active/draining digest，不能升级到当前 active。须有原 input completed 的精确证明、白名单格式错误、
   未终态 Investigation 及未耗尽的原链预算；父、根、预算消费和新回执在同一事务校验。
   retired 一律不准入。普通输入不得冒用修正原因绕过 active 限制。
7. **退役须排空。** 对 digest 检查所有 pending dispatch/native、未完成 tools、待 publication、
   retained repair opportunity；任一存在或不能证明已排空就中止退役。只看 receipt 终态不够。
   已 published / invalid_output 历史字节及 cutover members 保持；不为排空抹除 unknown 或强行消耗修正预算。
8. **两 trigger 同事务重建。** 重建 `dsh_v2_input_contract` 与 `dsh_v2_publication_contract`，只替换 digest 准入条件。
   INSERT 保留 schema/evidence generation gate，加入 active / 精确继承修正约束。
   发布保留现有 `NEW.projected=1 AND OLD.projected=0`、`NEW.publication='published'`、schema/generation、
   cutover member 禁发布等 gate；digest 仅可 active/draining，不套 INSERT 的修正条件。
   不改 migration92、`x_investigation_v2` 或其封闭 member 集合。
9. **所有入口按 receipt 解释。** `project_model_result`、`check_tool_context_in`、`model_fact_refs`（含独立预解析）
   和输入 prompt/transport 选择均通过同一 producer Interface；不能保留“等于当前常量”的旁路。
   每版只有一种结果来源；不在工具失败后自动读 final text。

## 对 ADR-0030 的显式有界补充

仅对后续获准、明确携带修正规则的 descriptor 生效；d00 及既有失败历史不因此取得重试权。
每条原始 input 链共用最多一次耐久格式修正机会，duplicate 同内容幂等返回，不消耗预算。
白名单只有 `not_json`（文本）、`no_submission`（工具）、`duplicate_key`、`additional_property`、
`missing_required`、`type_mismatch`；由确定性校验器分类，只返回类别和 JSON 路径，不回显原文或引导取值。
enum、action_reference、fact/Step 引用语义、空或重复 refs、长度/数量/总字节/深度越界不修正。

同 input 的工具补交发生在 native completed **之前**，不建新 receipt；新 input 修正发生在精确 native completed
**之后**、Investigation 终态之前，只由处理终态的内部转换发起。两方式二选一，共用原链预算，不能互相续命。
当前 `analysis()` 也调用 `_reconcile`；实施必须隔离读投影与有权发起修正的转换，GET/history/读 reconcile 不派发。
新轮复用原轮已接受且已给模型的完整 `fact_json`、tool facts、Steps、refs 和观测时间，不签发取证 capability、
不新增 ResourceRead/取证；若工具版本获准，只准结果提交。原 receipt 留 invalid_output，修正 receipt 记录 retry_of。
failed/interrupted/unknown/uncertain 不自动重放；一次仍失败即终止，之后依 ADR-0030 仅允许人显式重试。

## 尚未准入与权衡

P1 工具 transport 必须在 P1A 的精确 input 归属、参数完整/预算、预拒可观察性和唯一终态候选证明通过后另行准入。
本文不判断 rc2 是否可行，不预定提交 wire/上限，也不要求 registry 等它；不通过不自动启用文本兜底。
文本包装容错也须独立 descriptor、独立接受与 migration，不能暗改 d00。
代价是旧解释器需保留到排空及历史策略允许退出；收益是切换不重解释历史，不新增 Runtime 通用 loop/Job 系统。
