# 安全修复回归证明的适用范围复核

保证编号和测试结果都是合成资料，不含测试请求或测试目标。 资料均为本地合成记录。

以 Python 3.11.2 运行，无第三方依赖。`records/` 中的 `assurance`、`changes`、`runs` 对应独立来源。每份材料是 JSON 对象数组，`id` 在同一来源内唯一。报告和观察的时间以各原始记录给出的字段为准。

```sh
python3 -m unittest -v
python3 records_view.py
```

资料入口列出来源、记录标识及条数。通过 `--source` 指定来源，`--offset` 和 `--limit` 限定读取的位置与数量。`--records` 可指定同样结构的其他资料目录。

## 核验工具

`assurance_check.py` 只读取上述合成资料，回答当前版本上哪些防御保证被真正重新检查过。`--records` 同样可指向评审接受的独立回归材料。

```sh
python3 assurance_check.py            # 总览：覆盖 + 闭合 + 交付
python3 assurance_check.py matrix [--branch stable-a]
python3 assurance_check.py closures
python3 assurance_check.py reopen close-a --profile partner
python3 assurance_check.py release b3
```

- 保证覆盖：`matrix` 按分支当前版本列出每条保证 × 每个适用环境的状态。`verified_direct` 为当前版本直接查验通过，`verified_cached` 为缓存证明复用，`failed` 为相关查验未通过，`missing` 为缺少有效证明。`rechecked` 汇总仍成立的保证，`unclaimed_by_patch` 列出制品未声明的保证。
- 缓存复用：较早版本的通过，只有在其后每个变更都保留该保证（`preserves`）且依赖一致时才可复用；移植（`backport_from`）同样要求策略保留且依赖相符。与保证无关的通过列入 `irrelevant_passes`，不能充作旧缺口已修。
- 闭合与重开：`closures` 核对闭合范围内每个（保证 × 适用环境）是否有被接受的证明支撑，状态为 `confirmed` / `partial` / `unsupported`。`reopen` 按保证或环境重开已闭合的一部分，原闭合记录与证明保留，不改动来源资料。
- 交付核对：`release <版本>` 给出制品（分支、版本、依赖）、制品未包含的保证、声明但未验证的保证、缺失的环境；每个单元格附带证据或被拒绝的证明及原因。
