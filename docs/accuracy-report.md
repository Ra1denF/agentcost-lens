# AgentCost Lens 估算准确率核验报告

核验日期：2026-12-18（Asia/Shanghai）  
范围：v0.3.0 校准后 `heuristic-v2`、旧版 `heuristic-v1`、usage / 费用公式与真实账单可确认边界。

## 结论摘要

1. **确定性部分可以确认**：对于受支持的供应商 usage 结构，输入 / 输出 / 缓存读取 / 缓存写入 / reasoning 的归一化、未使用缓存扣除、价格表匹配、Decimal 费用公式与合计都是确定性代码，不依赖模型自报；自动化测试覆盖并通过。**前提是 usage 与价格表正确**。本次没有真实供应商账单可对账，因此不能确认“最终账单金额完全一致”。
2. **默认 tokenizer 最初不准确，已修复**：旧版 `heuristic-v1` 在本地真实 BPE 参考上，工具 Schema 加权偏差为 **+75.1%**、英文自然文本 **+41.9%**；因此当时报告里的 Schema 占比、未使用 Schema 浪费与估算 Token 存在明显高估。该结论已实际复现，不是理论担忧。
3. **校准后 `heuristic-v2` 明显改善**：同一参考下，工具 Schema 加权偏差降至 **+4.6%**（demo） / **+3.5%**（补充样本），英文自然文本降至 **+6.2%** / **+10.0%**，中文混合技术文本 **−0.5%**；工具 Schema WAPE 约 3.5%–4.9%。demo 聚合 Schema 占比相对偏差由约 +74% 降至 **+4.5%**，未用 Schema 可节省上限相对偏差 **+5.2%**。
4. **仍不能确认的部分**：
   - 参考 tokenizer 是本地开发工具扩展附带的 **32K 字节级 BPE（DeepSeek-Coder 家族）**，**不是 OpenAI cl100k_base / o200k_base**。对 OpenAI、Anthropic、Qwen 等模型的精确偏差**未实测**；不同词表的误差可能不同。
   - 补充的纯中文段落样本显示 v2 仍**高估约 +29.3%**（5 条、参考 222 Token，小样本），说明中文纯散文存在明显模型/领域差异；中文混合技术文本的低偏差不能外推到所有中文。
   - 所有示例 usage 与价格均为合成数据；没有真实 API key、真实响应采集或真实账单可用于端到端金额对账。
   - 无 usage 时的 fallback 仍是**估算**；只有供应商 usage 或与模型匹配的真实 tokenizer 才能作为精确计数依据。

**准确率不是单一数字。** 下表给出按类别的实测偏差与离散度，以及应该怎样解读。

## 参考 tokenizer 与样本

- 参考文件：本地 VS Code 扩展 MarsCode 附带的 `.../tokenizer/codeds/tokenizer.json`。
- 属性：BPE、`vocab_size=32000`、`merges=31757`；SHA-256 `ef48ebdc8546c2d8092349d321f1d162de804a1c8900df2b615c7dc8b02ce141`。
- 该扩展文件**没有**被打包进 AgentCost Lens，也不是运行时依赖；核验脚本要求显式指定参考 `tokenizer.json`，或在开发机本地自动发现该候选路径。
- 由于无法访问 PyPI 且本机没有 `tiktoken` 词表缓存，本次无法用 OpenAI 编码做对照；参考结果不能冒充 OpenAI 精度。
- 样本：
  - `demo_english_prose`：63 条去重英文系统说明、消息与响应（来自合成 demo）；
  - `readme_chinese_prose`：183 条中文技术说明（冻结在 `scripts/accuracy_corpus.json`）；
  - `demo_tool_schemas`：11 个去重工具定义的 canonical compact JSON；
  - `demo_tool_results`：6 条去重工具返回字符串；
  - `supplemental_english`：8 条补充英文技术文本；
  - `supplemental_chinese`：5 条补充中文段落；
  - `supplemental_tool_schemas`：4 个补充工具 Schema。
- 说明：前四组用于调参与主核验；后三组是补充小样本（非严格盲测，样本量小）。英文 / Schema 的补充组结果与主组一致，纯中文组暴露了残余偏差。
- 指标：`weighted_bias = (Σ估算 − Σ参考) / Σ参考`（正数为高估，负数为低估）；`WAPE = Σ|估算 − 参考| / Σ参考`；`MAPE` 为逐样本绝对百分比误差平均。标点与空白差异均按参考 tokenizer 的实际编码计。

## 逐类核验结果

### 校准前 `heuristic-v1`

| 类别 | 样本数 | 参考 Token | v1 估算 Token | 加权偏差 | WAPE |
|---|---:|---:|---:|---:|---:|
| demo 英文自然文本 | 63 | 2,127 | 3,018 | **+41.9%** | 41.9% |
| README 中文技术文本 | 183 | 11,125 | 12,000 | +7.9% | 11.4% |
| demo 工具 Schema（JSON） | 11 | 1,867 | 3,269 | **+75.1%** | 75.1% |
| demo 工具返回 | 6 | 160 | 202 | +26.2% | 26.2% |
| 补充英文 | 8 | 230 | 354 | +53.9% | 53.9% |
| 补充中文（纯中文段落） | 5 | 222 | 288 | +29.7% | 29.7% |
| 补充工具 Schema | 4 | 401 | 740 | +84.5% | 84.5% |

v1 的“每个标点符号 = 1 token、每个短单词 = 1 token”在 JSON Schema 上严重高估；中文混合技术文本恰好因中英文词表差异抵消了部分偏差，但这不是准确，只是误差相消。

### 校准后 `heuristic-v2`

| 类别 | 样本数 | 参考 Token | v2 估算 Token | 加权偏差 | WAPE | 中位 APE | 单样本 APE 范围 |
|---|---:|---:|---:|---:|---:|---:|---:|
| demo 英文自然文本 | 63 | 2,127 | 2,259 | **+6.2%** | 8.0% | 6.9% | 0.0%–27.6% |
| README 中文技术文本 | 183 | 11,125 | 11,064 | **−0.5%** | 9.5% | 9.2% | 0.0%–34.5% |
| demo 工具 Schema（JSON） | 11 | 1,867 | 1,953 | **+4.6%** | 4.9% | 4.7% | 2.0%–8.3% |
| demo 工具返回 | 6 | 160 | 148 | −7.5% | 11.2% | 13.7% | 3.1%–16.7% |
| 补充英文 | 8 | 230 | 253 | +10.0% | 10.0% | 9.7% | 0.0%–23.1% |
| 补充中文（纯中文段落） | 5 | 222 | 287 | **+29.3%** | 29.3% | 26.7% | 20.8%–38.6% |
| 补充工具 Schema | 4 | 401 | 415 | **+3.5%** | 3.5% | 3.8% | 2.5%–4.3% |

**解读**

- 对**工具 Schema**（插件最关键的未用 Schema 与可节省上限来源），v2 在 15 个工具样本上的单样本绝对百分比误差（APE）为 2.0%–8.3%，加权偏差 +3.5%–+4.6%；这是实测可支持的范围，但仍是相对该参考 BPE 的误差，不是对任意模型 tokenizer 的保证。
- **DSH 真实工具二次核验（2026-12-18）**：当前会话实际注入的 88 个 DSH 工具定义，参考 BPE 合计 23,031 Token、heuristic-v2 估算 23,224 Token，加权偏差 **+0.84%**、WAPE **3.59%**、MAPE **3.51%**、中位 APE **3.29%**、单工具最大 APE **13.89%**。明细与限制见 [DSH 真实 usage 模式](dsh-real-mode.md)。
- **英文自然文本**平均高估约 6%–10%，单条最高约 28%；**工具返回**平均低估约 7.5%。
- **中文**不能用单一偏差概括：混合中英技术文本平均接近 0，但纯中文段落高估约 29%。若你的主要负载是高中文占比内容，v2 的绝对值可能偏高。
- v1 和 v2 都仍然只是近似；**不要用它们核对供应商账单**。需要精确时优先用供应商返回的 usage；无 usage 时显式配置与模型匹配的 `tiktoken` 本地缓存或自定义 `TokenCounter`。

## Demo 聚合指标影响

以下使用同一份重新生成的 demo（同一 usage 分母 `total_input_tokens = 27,037`），只替换统计 tokenizer。`reference` 列用上述 32K BPE 重新计算工具 Schema Token；input usage 与价格表分母保持不变。

| 指标 | v1 | v2（当前默认） | reference | v2 相对 reference |
|---|---:|---:|---:|---:|
| 注入工具 Schema Token | 10,677 | 6,407 | 6,129 | +4.5% |
| 工具 Schema 占输入 Token | 39.49% | **23.70%** | 22.67% | +4.5%（相对） |
| 注入但未调用 Schema Token | 7,401 | **4,455** | 4,248 | +4.9% |
| 上下文浪费率（未用 / 输入） | 27.37% | **16.48%** | 15.71% | +4.9%（相对） |
| 未用 Schema 可节省上限（USD，测算） | $0.006228 | **$0.003752** | $0.003565 | +5.2% |

**结论**：v1 会把未使用 Schema 浪费率从参考约 15.7% 夸大到 27.4%（相对高估约 74%）；v2 给出 16.5%，相对偏差约 +4.9%，且保持同方向、未改变定性结论。当前 README / Dashboard / 悬浮窗 / 验收报告已全部切换为 v2 并重新生成。

### 无 usage 的 fallback 请求

demo 中 `sess-report-0412` 的请求缺少 usage，是实际走 tokenizer 估算的示例：

| 指标 | v1 | v2 | reference | v1 相对误差 | v2 相对误差 |
|---|---:|---:|---:|---:|---:|
| 估算输入 Token | 2,774 | 1,988 | 1,860 | +49.1% | **+6.9%** |
| 估算输出 Token | 68 | 49 | 46 | +47.8% | **+6.5%** |

（另一个 `is_estimated=true` 的请求是 429 错误且无 usage，按设计记录 0 Token，不进行 prompt 估算。）

## 可以确认与不能确认的边界

| 项目 | 状态 | 依据 |
|---|---|---|
| usage 字段归一化 | 对已支持形状可确认 | 单元测试覆盖 OpenAI Chat / Responses、Anthropic、Ollama 原生；缓存桶不重复扣减 / 相加；字段缺失或非法时回退估算并标记 |
| 费用算术 | 对“给定用量 + 给定价格表”可确认 | Decimal 计算并量化到 1e-12；缓存缺失费率回退输入价；reasoning 不重复计费；未定价为 null；测试通过 |
| 真实供应商账单金额 | **未确认** | 无真实 API 调用 / 发票 / 真实价格；示例价格为合成演示；实际精度取决于你的价格表和 usages |
| 默认 tokenizer 相对本地 32K BPE 的误差 | 已量化，见上表 | `scripts/verify_accuracy.py` 可复现；v2 在 Schema / 英文主样本上多数误差 <10%，中文/其他模型存在更高误差 |
| OpenAI cl100k/o200k 等模型专属 tokenizer 误差 | **未确认** | 本机无 tiktoken 可用词表，无法离线对照；应显式启用 tiktoken 或自定义 tokenizer |
| 本地小模型 / Ollama 原生 usage | 仅用假模型验证字段与护栏 | 未接真实权重；`ok_estimated` 状态会在引擎无 usage 时使用本地 tokenizer，其准确性受上表约束 |
| 确定性计算复现 | 可确认 | 112 个测试全通过；同一输入与 tokenizer 输出一致；无模型参与统计 |

## 复现方式

```powershell
cd C:\Users\77831\Desktop\lea\clauwork\agentcost-lens
$env:PYTHONPATH = "src"

# 本机自动发现参考 tokenizer；也可显式传 --reference-tokenizer PATH
py -3.11 scripts\verify_accuracy.py --json .agentcost-out\accuracy-probe.json
```

脚本会：

1. 校验参考为 BPE `tokenizer.json` 并输出 SHA-256 / vocab 信息；
2. 在冻结的补充语料与重新生成的 demo 样本上对比 v1 / v2 / reference；
3. 以 reference tokenizer 重算工具 Schema 注入、未调用浪费和可节省上限；
4. 对比 fallback 请求估算值；
5. 输出 JSON 结果（`--json`），并在控制台打印偏差表。

参考文件不在仓库内；如果本机没有该本地扩展或想换别的 tokenizer，需要自备一个匹配你模型系列的 HuggingFace BPE `tokenizer.json` 作为对照，并注意本脚本的 BPE 实现针对该 tokenizer 的预分词结构（Sequence Split/ByteLevel/Digits）。对于 OpenAI tiktoken 模型，建议安装 tiktoken 并缓存对应编码，直接使用 `AGENTCOST_LENS_TOKENIZER=tiktoken`，不要把此参考结果套用到其他模型上。

## 建议

- **做预算和优化优先级判断**：v2 的结果可用于趋势与优先级（尤其工具 Schema 注入大、未调用多、重试循环高的任务），但所有金额/占比继续显示“估算 / 上限”。
- **做账单核对或财务结算**：不要使用估算 tokenizer；用供应商 usage、实际合同价，必要时接入与模型严格匹配的 tokenizer。
- **若你的负载以纯中文或特定模型为主**：先在自己的代表性样本上运行核验脚本对照相应 tokenizer；若偏差不可接受，请配置真实 tokenizer 而不是修改展示口径。
- **保持标牌**：所有 schema、上下文和 fallback 数值必须继续标注为估算；`usage` 实测字段与 tokenizer 估算字段不得混写。 
