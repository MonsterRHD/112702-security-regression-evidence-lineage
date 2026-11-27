# 安全修复回归证明的适用范围复核

保证编号和测试结果都是合成资料，不含测试请求或测试目标。 资料均为本地合成记录。

以 Python 3.11.2 运行，无第三方依赖。`records/` 中的 `assurance`、`changes`、`runs` 对应独立来源。每份材料是 JSON 对象数组，`id` 在同一来源内唯一。报告和观察的时间以各原始记录给出的字段为准。

```sh
python3 -m unittest -v
python3 records_view.py
```

资料入口列出来源、记录标识及条数。通过 `--source` 指定来源，`--offset` 和 `--limit` 限定读取的位置与数量。`--records` 可指定同样结构的其他资料目录。

---

## 核验工具：当前版本上哪些防御保证被真正重新检查过

核验引擎在 `assurance_review.py`（`records_view.py` 也导出同一套 API，并提供
`review` / `release` / `branch` 等子命令；`review.py`、`verify.py` 等是兼容入口）。
它只读取本地合成的保证陈述、变更登记和测试结果，不访问网络。

```sh
# 中文可读结论（推荐先看）
python3 assurance_review.py summary

# 完整 JSON 核验报告（分支矩阵、关闭证明评估、发布/回归报告、发现项）
python3 assurance_review.py report
python3 records_view.py --review

# 单个分支当前版本
python3 assurance_review.py branch stable-a
python3 records_view.py branch stable-a

# 发布负责人核对制品与环境（目标可以是 intended 记录 id 或版本号）
python3 assurance_review.py release intended
python3 assurance_review.py release b3 --profile site --profile partner
```

`--strict` 时若仍有未闭合分支或不可发布制品，进程以退出码 `1` 结束，可接 CI 卡口。

### 判定口径

证据按 `(安全保证 claim, 环境 profile)` 单元评估：

- 只有 `result` 为通过、且 `checked` **明确包含该保证标识**的运行才算证据。
  `run-2` 只检查 `ordered_happy`（顺序操作正常路径），其绿色通过**不能**挪作
  `single_confirmation` 旧缺口已修的证明，状态为 `guarantee_not_checked`。
- 旧版本证明仅在“原查验涉及的**策略**和**依赖**仍相符”时可缓存复用：
  - 依赖标识必须一致（`dependency_mismatch` 是否决原因码）；
  - 途经的策略结构变更（`changes`）必须在 `preserves` 中明确保留该保证
    （否则记 `policy_not_preserved_after_change`）。
- `backport_from` 只提供跨分支谱系；来源依赖 `d1` 与目标依赖 `d2` 不符时，
  `run-1` 不能借用来证明 `b3`，报告会给出 `foreign_proof_rejected` 发现项。
- 目标制品在某环境没有任何同谱系回归时记 `missing_environment`（遗漏环境）；
  有回归痕迹却没检查该保证时记 `missing_guarantee`（遗漏安全保证）。两者分开汇总：
  `missing_claims` 与 `missing_profiles` / `missing_environments`。

### 对当前合成资料的结论

- **G3（`assertions-a`）** 要求 `single_confirmation`（重复提交/确认）与
  `parallel_consistency`（并行变更/写入）两项保证，在 `site`、`partner` 两个环境成立。
- **stable-a 当前 `a4`**：`a4` 同时登记覆盖两项保证；`run-1`（`a3/site`）检查了
  `single_confirmation`，依赖仍是 `d1`，且 `reconcile` 策略变更在 `preserves` 中保留了
  `single_confirmation`，因此该 `(保证, 环境)` 单元可缓存复用、先闭合；
  `parallel_consistency` 在 `site` 从未被检查（遗漏保证），`partner` 整个环境无回归
  （遗漏环境）。没有任何保证在 `a4` 上当版直接重跑通过。
- **close-a 原始关闭证明**：原样保留在报告的 `closures[].original_record`。
  其接受的 `run-1` 只覆盖 `site` 且在 `a4` 仍有效（`proof_still_valid=true`，
  `needs_reopen=false`，`upheld_scope=[single_confirmation@site]`）；对照 G3 的适用环境，
  `single_confirmation@partner` 属于“关闭结论宽于证据范围”的
  `uncovered_applicable_scope`，应由评审补证或单独重开。
- **stable-b / `b3`**：`patch-b` 只登记 `single_confirmation`，依赖改为 `d2`；
  `run-2`（`b3/partner`）虽通过但只检查 `ordered_happy`，与两项保证无关；
  `site` 环境完全没有 `b3` 回归；借 `a3/run-1` 的证明又因依赖 `d1→d2` 被拒绝。
- **拟发布 `b3` 到 `site+partner`（`intended`）：不可发布**。partner 的回归遗漏
  `single_confirmation`、`parallel_consistency` 两项保证；site 是被遗漏的环境。
  每份 `regression_reports` / `environment_reports` 都用中文说明遗漏了哪项保证或哪个环境。

### 评审人：接受独立材料、部分重开/关闭（保留原关闭证明）

评审动作写入追加式台账（JSON），**不会改写 `records/` 中的原始关闭记录**；
重开与新关闭只追加事件，原始 `close-a` 始终可在报告中核对。

```sh
STATE=review-state.json

# 接受一份独立回归材料（对象、数组或 {"runs": [...]} 均可），可重复 --material
python3 assurance_review.py --state "$STATE" accept \
    examples/independent-regression-a4.json --by reviewer-li

# 重开已关闭范围的一部分（可 --profile 指定环境，可重复）
python3 assurance_review.py --state "$STATE" reopen \
    --branch stable-a --claim single_confirmation --profile partner \
    --closure-id close-a --reason "partner 环境需要独立重跑"

# 凭新运行关闭某一部分
python3 assurance_review.py --state "$STATE" close \
    --branch stable-a --claim parallel_consistency \
    --profile site --profile partner --run run-3 --run run-4

python3 assurance_review.py --state "$STATE" ledger
python3 assurance_review.py --state "$STATE" summary
```

接受随附的合成材料 `examples/independent-regression-a4.json`（`run-3/run-4` 在 `a4`
的两个环境检查两项保证并通过）后，stable-a 的证据矩阵全部转为当版直接验证，
`complete_branches` 包含 `stable-a`。

### 程序化 API

```python
from assurance_review import build_review, build_release_report, ReviewLedger

report = build_review()                 # 默认读取 ./records
report = build_review(directory="path/to/records",
                      materials=[...],   # 独立回归材料记录
                      state="review-state.json")
release = build_release_report(model_or_sources, "b3")
```

关键输出块：`branches.<branch>.assertions / cells / missing_claims /
missing_profiles / rechecked / carried_cached`、`closures[].original_record /
upheld_scope / reopen_scope / uncovered_applicable_scope`、`releases[].shippable /
missing_claims / missing_profiles / regression_reports / environment_reports`、
`findings[]` 与 `summary`。所有报告均为 JSON 可序列化的原生结构。

### 测试

`test_records_view.py` 覆盖来源读取、分页与来源内 id 唯一；
`test_assurance_review.py` 覆盖无关通过、缓存的依赖/策略条件、backport 拒绝、
漏保证/漏环境、发布结论、原始关闭证明保留，以及接受材料与重开/关闭台账。
