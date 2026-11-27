"""安全修复证明的适用范围核验引擎（仅使用本地合成资料）。

这个模块在 ``records_view`` 的独立来源读取之上，回答一个问题：

    在当前分支版本 / 指定发布制品上，到底有哪些安全保证（claims）
    在哪些环境（profiles）中被真正检查过，哪些仍然缺保证或缺环境？

核验规则（与审核人口径一致）：

1. 只有 ``result == "pass"`` 且 ``checked`` 中包含目标保证标识的运行，
   才可能成为该保证的证据；检查了无关行为（例如 ``ordered_happy``）
   的绿色通过不能挪用作旧缺口已修的证明。
2. 旧版本上的测试证明只有在“原查验涉及的策略与依赖仍相符”时才可缓存复用：
   - 依赖标识必须一致（含 backport 来源之间的依赖）；
   - 途经的策略结构变更（``changes``）必须在 ``preserves`` 中明确保留该保证。
3. 证据按 ``(保证, 环境)`` 单元评估，支持先闭合仍成立的部分范围。
4. 原始关闭记录（如 ``close-a``）一律原样保留；重开 / 接受新材料只追加
   评审事件，不改写原始关闭证明。

模块不访问网络，也不执行资料中的任何内容。
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


def _load_sources(directory):
    # 延迟导入以避免与 records_view 的再导出形成循环导入。
    from records_view import load_sources
    return load_sources(directory)

SCHEMA = "assurance-review/v1"

# 保证标识 -> 对应的业务操作（审核人所说的“适用的操作”）。
CLAIM_OPERATIONS = {
    "single_confirmation": {
        "operation": "duplicate_confirmation",
        "label_zh": "重复提交/重复确认",
    },
    "parallel_consistency": {
        "operation": "parallel_write",
        "label_zh": "并行变更/并行写入",
    },
    "ordered_happy": {
        "operation": "ordered_operation",
        "label_zh": "顺序操作正常路径（无关行为）",
    },
}

# 记录时间可能出现的字段名；时间一律以原始记录为准，不自行编造。
TIME_FIELDS = ("observed_at", "recorded_at", "run_at", "timestamp", "time", "at", "date")

PASS_RESULTS = {"pass", "passed", "ok", "success", "successful", "true", "yes"}
FAIL_RESULTS = {"fail", "failed", "error", "errored", "false", "no"}

# 单元状态。
STATUS_VERIFIED = "verified"                 # 当前修订上的直接通过证据
STATUS_CACHED = "verified_cached"           # 旧证据仍可缓存复用
STATUS_STALE = "stale_proof"               # 旧证据的策略/依赖已不相符
STATUS_GUARANTEE_MISSING = "guarantee_not_checked"  # 有回归，但没检查该保证
STATUS_ENV_MISSING = "missing_environment"          # 该环境根本没有回归
STATUS_FAILED = "failed_run"                        # 有运行但未通过

ASSURED_STATUSES = {STATUS_VERIFIED, STATUS_CACHED}


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def record_time(row):
    """返回原始记录给出的时间字段值；没有则 None（不使用当前时间冒充）。"""
    if not isinstance(row, dict):
        return None
    for key in TIME_FIELDS:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def operation_of(claim):
    meta = CLAIM_OPERATIONS.get(claim)
    if meta:
        return dict(meta)
    return {"operation": claim, "label_zh": claim}


def run_passed(run):
    """测试平台给出的最终结果是否为通过。"""
    return isinstance(run, dict) and _passes(run)


def run_covers_claim(run, claim):
    """该运行是否真正检查了指定保证标识（无关行为不算）。"""
    return isinstance(run, dict) and claim in set(_as_list(run.get("checked")))


def change_protects_both(change_or_claims,
                         both=("single_confirmation", "parallel_consistency")):
    """一项变更登记是否同时覆盖重复确认与并行写入两项保证。"""
    if isinstance(change_or_claims, dict):
        claims = set(_as_list(change_or_claims.get("claims")))
    else:
        claims = set(_as_list(change_or_claims))
    return all(claim in claims for claim in both)


def natural_revision_key(revision):
    """把 ``a10`` 排在 ``a9`` 之后的自然排序键。"""
    text = str(revision)
    parts = re.split(r"(\d+)", text)
    key = []
    for part in parts:
        if part.isdigit():
            key.append((1, int(part)))
        else:
            key.append((0, part))
    return key


def _row_kind(source_name, row):
    """按字段形状判断记录类型，兼容资料被重新分文件存放的情况。"""
    explicit = row.get("kind") or row.get("type")
    aliases = {
        "assertion": "assertion", "assurance": "assertion", "case": "assertion",
        "closure": "closure", "close": "closure", "conclusion": "closure",
        "patch": "patch", "change": "patch",
        "run": "run", "test_run": "run",
        "release": "release_intent", "intent": "release_intent",
        "release_intent": "release_intent",
    }
    if explicit in aliases:
        return aliases[explicit]
    if "accepted" in row:
        return "closure"
    if "release" in row and ("profiles" in row or "profile" in row):
        return "release_intent"
    if "result" in row or ("checked" in row and "revision" in row):
        return "run"
    if "applicable_profiles" in row or ("case" in row and "claims" in row):
        return "assertion"
    if "revision" in row and "branch" in row:
        return "patch"
    # 退回来源名提示。
    if source_name in ("changes",):
        return "patch"
    if source_name in ("runs",):
        return "run"
    if source_name in ("assurance",):
        return "assertion"
    return "unknown"


# ---------------------------------------------------------------------------
# 资料模型
# ---------------------------------------------------------------------------

class ReviewModel:
    """把若干独立来源的记录整理成按类型索引的模型。"""

    def __init__(self, sources=None, materials=None):
        self.sources = dict(sources or {})
        self.assertions = []
        self.closures = []
        self.patches = []
        self.runs = []
        self.release_intents = []
        self.unknown = []
        # 独立接受的回归材料（不回写原始来源）。
        self.materials = list(materials or [])
        self._index_sources()
        for material in self.materials:
            self._ingest_material(material)

    def _index_sources(self):
        for source_name, rows in self.sources.items():
            for index, row in enumerate(rows):
                self._classify_and_store(source_name, row, index)

    def _classify_and_store(self, source_name, row, index=0, origin=None):
        kind = _row_kind(source_name, row)
        tagged = dict(row)
        tagged.setdefault("_kind", kind)
        tagged["_origin"] = origin or f"source:{source_name}"
        tagged["_order"] = index
        if kind == "assertion":
            self.assertions.append(tagged)
        elif kind == "closure":
            self.closures.append(tagged)
        elif kind == "patch":
            self.patches.append(tagged)
        elif kind == "run":
            self.runs.append(tagged)
        elif kind == "release_intent":
            self.release_intents.append(tagged)
        else:
            self.unknown.append(tagged)
        return tagged

    def _ingest_material(self, material):
        """material 可以是记录 dict、记录数组，或 {"runs": [...]} 包装。"""
        if isinstance(material, (str, Path)):
            path = Path(material)
            payload = json.loads(path.read_text(encoding="utf-8"))
            origin = f"material:{path}"
        else:
            payload = material
            origin = "material:inline"
        if isinstance(payload, dict) and isinstance(payload.get("records"), list):
            rows = payload["records"]
            origin = payload.get("origin", origin)
        elif isinstance(payload, dict) and isinstance(payload.get("runs"), list):
            rows = payload["runs"]
        elif isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict) and "id" in payload:
            rows = [payload]
        else:
            raise ValueError("独立回归材料必须是记录对象或对象数组")
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError("回归材料记录必须是 JSON 对象")
            self._classify_and_store(row.get("source", "material"), row, index, origin)

    # -- 查询 -------------------------------------------------------------

    def runs_by_id(self):
        return {run["id"]: run for run in self.runs if "id" in run}

    def closure_by_id(self, closure_id):
        for closure in self.closures:
            if closure.get("id") == closure_id:
                return closure
        return None

    def raw_record(self, record_id):
        """按 id 找回来源中的原始记录（不带内部标签），用于保留原始证明。"""
        for rows in self.sources.values():
            for row in rows:
                if isinstance(row, dict) and row.get("id") == record_id:
                    return row
        return None

    def patches_for_branch(self, branch):
        patches = [p for p in self.patches if p.get("branch") == branch]
        return sorted(patches, key=lambda p: natural_revision_key(p.get("revision", "")))

    def patch_at(self, branch, revision):
        for patch in self.patches:
            if patch.get("branch") == branch and patch.get("revision") == revision:
                return patch
        # 也允许跨分支按 revision 唯一匹配（backport 场景）。
        matches = [p for p in self.patches if p.get("revision") == revision]
        return matches[0] if len(matches) == 1 else None

    def current_revision(self, branch):
        patches = self.patches_for_branch(branch)
        if not patches:
            return None
        explicit = [p for p in patches if p.get("current") is True or p.get("head") is True]
        if explicit:
            return explicit[-1].get("revision")
        return patches[-1].get("revision")

    def branches(self):
        return sorted({p.get("branch") for p in self.patches if p.get("branch")})

    def required_claims(self):
        """所有保证陈述要求的保证标识（排序去重）。"""
        claims = set()
        for assertion in self.assertions:
            claims.update(_as_list(assertion.get("claims")))
        return sorted(claims)

    def profiles_for(self, assertion=None):
        if assertion is not None:
            profiles = _as_list(assertion.get("applicable_profiles")) or _as_list(assertion.get("profiles"))
            if profiles:
                return list(profiles)
        profiles = set()
        for item in self.assertions:
            profiles.update(_as_list(item.get("applicable_profiles")))
        return sorted(profiles)


def build_model(records=None, *, directory=None, sources=None, materials=None, **_ignored):
    """构造模型。

    宽松入参，兼容不同调用习惯：

    - ``records`` / ``directory`` 为资料目录；
    - ``sources`` 为 :func:`records_view.load_sources` 的结果；
    - ``records`` 也可以直接是 sources dict。
    """
    if sources is not None:
        source_map = sources
    elif isinstance(records, ReviewModel):
        return records
    elif isinstance(records, dict) and all(isinstance(v, list) for v in records.values()):
        source_map = records
    else:
        target = Path(directory) if directory else None
        if target is None and isinstance(records, (str, Path)):
            target = Path(records)
        if target is None:
            target = Path(__file__).with_name("records")
        source_map = _load_sources(target)
    return ReviewModel(source_map, materials=materials)


def coerce_model(model_or_sources=None):
    """把 ReviewModel / sources dict / 资料目录统一成 ReviewModel。"""
    if isinstance(model_or_sources, ReviewModel):
        return model_or_sources
    if model_or_sources is None:
        return build_model()
    if isinstance(model_or_sources, dict) and all(
            isinstance(v, list) for v in model_or_sources.values()):
        return ReviewModel(model_or_sources)
    if isinstance(model_or_sources, (str, Path)):
        return build_model(directory=model_or_sources)
    raise TypeError("需要 ReviewModel、sources dict 或资料目录路径")


# ---------------------------------------------------------------------------
# 缓存复用判定：策略与依赖是否仍相符
# ---------------------------------------------------------------------------

def _dependency_chain_values(model, branch, evidence_rev, target_rev, target_patch):
    values = []
    evidence_patch = model.patch_at(branch, evidence_rev)
    if evidence_patch and evidence_patch.get("dependency") is not None:
        values.append(evidence_patch.get("dependency"))
    if target_patch is not None and target_patch.get("dependency") is not None:
        values.append(target_patch.get("dependency"))
    for patch in model.patches_for_branch(branch):
        rev = patch.get("revision")
        if rev is None:
            continue
        if natural_revision_key(evidence_rev) <= natural_revision_key(rev) <= natural_revision_key(target_rev):
            if patch.get("dependency") is not None:
                values.append(patch.get("dependency"))
    return values


def cache_assessment(model, run, claim, *, branch, target_rev, target_patch=None):
    """评估一条旧运行能否作为 ``claim`` 在 ``target_rev`` 上的缓存证据。

    返回结构化判定，始终给出原因码，方便回归报告解释。
    """
    model = coerce_model(model)
    run_rev = run.get("revision")
    result = {
        "run_id": run.get("id"),
        "claim": claim,
        "evidence_revision": run_rev,
        "target_revision": target_rev,
        "usable": False,
        "direct": run_rev == target_rev,
        "reasons": [],
        "dependency": {"matches": None, "evidence": None, "target": None},
        "policy": {"matches": None, "changed_revisions": [], "preserved": []},
        "lineage": "same_branch",
    }
    if run_rev == target_rev:
        result["usable"] = True
        result["dependency"]["matches"] = True
        result["policy"]["matches"] = True
        return result

    if target_patch is None:
        target_patch = model.patch_at(branch, target_rev)

    # backport 谱系：目标变更明确登记 backport_from 指向证据修订。
    backport_from = target_patch.get("backport_from") if target_patch else None
    evidence_patch = model.patch_at(branch, run_rev)
    if evidence_patch is None and backport_from == run_rev:
        evidence_patch = model.patch_at(None, run_rev) if False else _find_patch_any_branch(model, run_rev)
        result["lineage"] = "backport"
    elif backport_from and run_rev == backport_from:
        result["lineage"] = "backport"
        evidence_patch = _find_patch_any_branch(model, run_rev)

    # -- 依赖相符 -------------------------------------------------------
    dep_evidence = evidence_patch.get("dependency") if evidence_patch else None
    dep_target = target_patch.get("dependency") if target_patch else None
    result["dependency"]["evidence"] = dep_evidence
    result["dependency"]["target"] = dep_target
    chain_values = _dependency_chain_values(model, branch, run_rev, target_rev, target_patch)
    if backport_from and run_rev == backport_from and dep_evidence is None:
        source_patch = _find_patch_any_branch(model, run_rev)
        dep_evidence = source_patch.get("dependency") if source_patch else None
        result["dependency"]["evidence"] = dep_evidence
    concrete = [v for v in chain_values if v is not None]
    if dep_evidence is not None:
        concrete.append(dep_evidence)
    if dep_target is not None:
        concrete.append(dep_target)
    distinct = set(concrete)
    if len(distinct) <= 1:
        result["dependency"]["matches"] = True
    else:
        result["dependency"]["matches"] = False
        result["reasons"].append("dependency_mismatch")

    # -- 策略相符：结构变更必须显式保留该保证 ---------------------------
    changed_revisions = []
    preserved = []
    policy_ok = True
    for patch in model.patches_for_branch(branch):
        rev = patch.get("revision")
        if rev is None or run_rev is None:
            continue
        if not (natural_revision_key(run_rev) < natural_revision_key(rev)
                <= natural_revision_key(target_rev)):
            continue
        changes = _as_list(patch.get("changes"))
        if not changes and patch.get("policy_changed") is not True:
            continue
        changed_revisions.append(rev)
        keeps = set(_as_list(patch.get("preserves")))
        if patch.get("preserves_all") is True or "*" in keeps:
            preserved.append(rev)
            continue
        if claim in keeps:
            preserved.append(rev)
        else:
            policy_ok = False
            result["reasons"].append("policy_not_preserved_after_change")
    result["policy"]["changed_revisions"] = changed_revisions
    result["policy"]["preserved_revisions"] = preserved
    result["policy"]["matches"] = policy_ok

    # backport 但依赖/策略资料缺失时，不把跨分支借用当作默认可用；
    # 只有上述两项明确相符才放行。
    result["usable"] = bool(
        result["dependency"]["matches"] is True and result["policy"]["matches"] is True
    )
    if result["usable"]:
        result["reasons"] = ["cache_reusable"]
    return result


def _find_patch_any_branch(model, revision):
    for patch in model.patches:
        if patch.get("revision") == revision:
            return patch
    return None


def _backport_chain(model, target_patch):
    """沿 backport_from 找到来源修订集合（防止环）。"""
    revisions = set()
    patch = target_patch
    seen = set()
    while patch and patch.get("backport_from"):
        source_rev = patch["backport_from"]
        if source_rev in seen:
            break
        seen.add(source_rev)
        revisions.add(source_rev)
        patch = _find_patch_any_branch(model, source_rev)
    return revisions


# ---------------------------------------------------------------------------
# (保证, 环境) 单元评估
# ---------------------------------------------------------------------------

def _result_value(run):
    for key in ("result", "status", "outcome", "verdict"):
        if isinstance(run, dict) and run.get(key) is not None:
            value = run[key]
            if isinstance(value, bool):
                return "pass" if value else "fail"
            return str(value).lower()
    return ""


def _passes(run):
    return _result_value(run) in PASS_RESULTS


def _failed(run):
    return _result_value(run) in FAIL_RESULTS


def evaluate_cell(model, *, claim, profile, branch, revision, assertion_id=None):
    """评估单个 (保证, 环境) 单元在指定制品修订上的证据状态。"""
    model = coerce_model(model)
    target_patch = model.patch_at(branch, revision) if branch else model.patch_at(None, revision)
    implemented = bool(target_patch and claim in _as_list(target_patch.get("claims")))

    same_target_profile = [
        run for run in model.runs
        if run.get("revision") == revision and run.get("profile") == profile
    ]
    profile_runs = [run for run in model.runs if run.get("profile") == profile]

    # 只把“同一分支谱系”内的旧运行算作缓存候选；其它分支的运行不能证明本分支。
    branch_revisions = (
        {p.get("revision") for p in model.patches_for_branch(branch)}
        if branch else set()
    )
    backport_revisions = _backport_chain(model, target_patch)

    history_runs, foreign_runs = [], []
    for run in profile_runs:
        run_rev = run.get("revision")
        if run_rev == revision:
            continue
        if branch and run_rev in branch_revisions:
            history_runs.append(run)
        elif run_rev in backport_revisions:
            foreign_runs.append(run)
        elif not branch:
            history_runs.append(run)
        # 其余是无关分支/无关谱系的运行，不计入环境覆盖。

    direct, cached, stale, unrelated, failed = [], [], [], [], []
    cache_details, foreign_details = [], []

    for run in same_target_profile:
        checked = set(_as_list(run.get("checked")))
        if _failed(run):
            failed.append(run.get("id"))
        if _passes(run) and claim in checked:
            direct.append(run.get("id"))
        elif _passes(run):
            unrelated.append(run.get("id"))

    # 同分支旧证据：按“策略 + 依赖仍相符”决定缓存复用或判为失效。
    for run in history_runs:
        checked = set(_as_list(run.get("checked")))
        if not (_passes(run) and claim in checked):
            continue
        assessment = cache_assessment(
            model, run, claim, branch=branch, target_rev=revision, target_patch=target_patch
        )
        cache_details.append(assessment)
        if assessment["usable"]:
            cached.append(run.get("id"))
        else:
            stale.append(run.get("id"))

    # backport 来源的跨分支证据：可用时可复用，不可用时单独登记为被拒绝的借用，
    # 不把“发布回归遗漏了某环境”与“借用证明失效”混为一个状态。
    rejected_foreign = []
    for run in foreign_runs:
        checked = set(_as_list(run.get("checked")))
        if not (_passes(run) and claim in checked):
            continue
        assessment = cache_assessment(
            model, run, claim, branch=branch, target_rev=revision, target_patch=target_patch
        )
        foreign_details.append(assessment)
        if assessment["usable"]:
            cached.append(run.get("id"))
        else:
            rejected_foreign.append(run.get("id"))

    lineage_run_ids = sorted({r.get("id") for r in history_runs + foreign_runs})
    evidence_ids = direct + cached
    if direct:
        status = STATUS_VERIFIED
    elif cached:
        status = STATUS_CACHED
    elif stale:
        status = STATUS_STALE
    elif unrelated:
        status = STATUS_GUARANTEE_MISSING
    elif failed:
        status = STATUS_FAILED
    elif same_target_profile:
        # 有记录但结果不是可识别的通过/失败，且没有检查该保证。
        status = STATUS_GUARANTEE_MISSING
    elif history_runs:
        # 本分支该环境在旧修订跑过，但从未产生本保证的有效证明。
        status = STATUS_GUARANTEE_MISSING
    else:
        # 目标制品在该环境没有任何同谱系回归：整个环境被遗漏。
        status = STATUS_ENV_MISSING

    lineage_runs = same_target_profile + history_runs + foreign_runs
    checked_behaviors = sorted({
        item for run in same_target_profile for item in _as_list(run.get("checked"))
    })
    checked_behaviors_lineage = sorted({
        item for run in lineage_runs for item in _as_list(run.get("checked"))
    })

    cell = {
        "assertion": assertion_id,
        "claim": claim,
        "operation": operation_of(claim)["operation"],
        "operation_label_zh": operation_of(claim)["label_zh"],
        "profile": profile,
        "branch": branch,
        "revision": revision,
        "status": status,
        "assured": status in ASSURED_STATUSES,
        "rechecked_at_revision": bool(direct),
        "implemented_by_change": implemented,
        "direct_run_ids": direct,
        "cached_run_ids": cached,
        "stale_run_ids": stale,
        "unrelated_pass_run_ids": unrelated,
        "failed_run_ids": failed,
        "history_run_ids": sorted({r.get("id") for r in history_runs}),
        "rejected_foreign_run_ids": rejected_foreign,
        "lineage_run_ids": lineage_run_ids,
        "other_revision_run_ids": sorted({r.get("id") for r in history_runs}),
        "evidence_run_ids": evidence_ids,
        "checked_behaviors_at_revision": checked_behaviors,
        "checked_behaviors_lineage": checked_behaviors_lineage,
        # 兼容旧字段名。
        "checked_behaviors_any_revision": checked_behaviors_lineage,
        "runs_at_revision": [run.get("id") for run in same_target_profile],
        "cache_assessments": cache_details,
        "foreign_evidence_assessments": foreign_details,
        "observed_at": next((record_time(run) for run in same_target_profile if record_time(run)), None),
    }
    cell["detail_zh"] = describe_cell(cell)
    return cell


def describe_cell(cell):
    claim = cell["claim"]
    profile = cell["profile"]
    rev = cell["revision"]
    status = cell["status"]
    if status == STATUS_VERIFIED:
        return f"保证 {claim} 在环境 {profile} 的制品 {rev} 上有直接通过回归（{', '.join(cell['direct_run_ids'])}）。"
    if status == STATUS_CACHED:
        return (f"保证 {claim} 在环境 {profile} 没有 {rev} 的新运行，但旧证明 "
                f"{', '.join(cell['cached_run_ids'])} 的策略与依赖仍相符，可缓存复用。")
    if status == STATUS_STALE:
        reasons = sorted({r for a in cell["cache_assessments"] for r in a["reasons"]
                          if r != "cache_reusable"})
        return (f"保证 {claim} 在环境 {profile} 的旧证明 {', '.join(cell['stale_run_ids'])} "
                f"已不可复用（{', '.join(reasons) or '条件不符'}），必须重开并重测。")
    if status == STATUS_GUARANTEE_MISSING:
        checked = ", ".join(cell["checked_behaviors_at_revision"])
        prefix = f"环境 {profile} 在制品 {rev} 有通过图标，但回归只检查了 [{checked}]" if checked else (
            f"环境 {profile} 在制品 {rev} 没有检查保证 {claim} 的回归"
        )
        other_checked = ", ".join(cell.get("checked_behaviors_any_revision") or [])
        suffix = f"；该环境其它修订也只检查过 [{other_checked}]" if other_checked and not checked else ""
        return (f"{prefix}，遗漏安全保证 {claim}{suffix}；"
                f"无关行为的通过不能挪作旧缺口已修。")
    if status == STATUS_FAILED:
        return f"环境 {profile} 在制品 {rev} 的保证 {claim} 回归未通过（{', '.join(cell['failed_run_ids'])}）。"
    return f"制品 {rev} 在环境 {profile} 没有任何回归记录，遗漏环境 {profile}（保证 {claim} 无从核验）。"


def gap_from_cell(cell):
    if cell["assured"]:
        return None
    if cell["status"] == STATUS_ENV_MISSING:
        kind = "missing_environment"
    elif cell["status"] == STATUS_STALE:
        kind = "stale_proof"
    elif cell["status"] == STATUS_GUARANTEE_MISSING:
        kind = "missing_guarantee"
    elif cell["status"] == STATUS_FAILED:
        kind = "failed_check"
    else:
        kind = "missing_guarantee"
    if cell["implemented_by_change"] is False:
        fix_kind = "fix_not_registered"
    else:
        fix_kind = None
    gap = {
        "kind": kind,
        "code": kind,
        "fix_code": fix_kind,
        "branch": cell["branch"],
        "revision": cell["revision"],
        "assertion": cell["assertion"],
        "claim": cell["claim"],
        "profile": cell["profile"],
        "run_ids": cell["runs_at_revision"],
        "checked_behaviors": cell["checked_behaviors_at_revision"],
        "detail_zh": cell["detail_zh"],
    }
    return gap


# ---------------------------------------------------------------------------
# 分支报告
# ---------------------------------------------------------------------------

def build_branch_report(model, branch, *, ledger_events=None):
    model = coerce_model(model)
    revision = model.current_revision(branch)
    report = {
        "kind": "branch",
        "branch": branch,
        "current_revision": revision,
        "revisions": [p.get("revision") for p in model.patches_for_branch(branch)],
        "head_dependency": (model.patch_at(branch, revision) or {}).get("dependency"),
        "protects_both_at_head": None,
        "assertions": {},
        "cells": [],
        "gaps": [],
        "rechecked": [],
        "carried_cached": [],
        "assured": [],
        "missing_claims": [],
        "missing_profiles": [],
        "closures": [],
        "reopened_scopes": [],
        "closed_scopes": [],
        "review_holds": [],
    }
    head_patch = model.patch_at(branch, revision) if revision else None
    if head_patch is not None:
        head_claims = set(_as_list(head_patch.get("claims")))
        report["protects_both_at_head"] = all(c in head_claims for c in model.required_claims())
        report["registered_claims_at_head"] = sorted(head_claims)

    gap_claims, gap_profiles = set(), set()
    guarantee_gap_claims = set()
    guarantee_gap_detail = {}
    for assertion in model.assertions:
        aid = assertion.get("id")
        claims = _as_list(assertion.get("claims"))
        profiles = model.profiles_for(assertion)
        claim_map = {}
        for claim in claims:
            profile_map = {}
            for profile in profiles:
                cell = evaluate_cell(
                    model, claim=claim, profile=profile, branch=branch,
                    revision=revision, assertion_id=aid,
                ) if revision else _no_revision_cell(claim, profile, branch, aid)
                _apply_ledger(cell, ledger_events or [])
                profile_map[profile] = cell
                report["cells"].append(cell)
                if cell.get("review_state") == "reopened":
                    report["reopened_scopes"].append(_compact(cell))
                    report["review_holds"].append(_compact(cell))
                elif cell.get("review_state") == "closed":
                    report["closed_scopes"].append(_compact(cell))
                if cell["status"] == STATUS_VERIFIED:
                    report["rechecked"].append(_compact(cell))
                elif cell["status"] == STATUS_CACHED:
                    report["carried_cached"].append(_compact(cell))
                if cell["assured"]:
                    report["assured"].append(_compact(cell))
                else:
                    gap = gap_from_cell(cell)
                    if gap:
                        report["gaps"].append(gap)
                        gap_claims.add(claim)
                        if gap["kind"] == "missing_environment":
                            gap_profiles.add(profile)
                        else:
                            guarantee_gap_claims.add(claim)
                            guarantee_gap_detail.setdefault(claim, set()).add(profile)
            assured_profiles = sorted(p for p, c in profile_map.items() if c["assured"])
            claim_map[claim] = {
                "operation": operation_of(claim)["operation"],
                "operation_label_zh": operation_of(claim)["label_zh"],
                "profiles": profile_map,
                "assured_profiles": assured_profiles,
                "gap_profiles": sorted(p for p in profiles if p not in assured_profiles),
                "status": ("assured" if len(assured_profiles) == len(profiles)
                           else "partial" if assured_profiles else "missing"),
            }
        report["assertions"][aid] = {
            "case": assertion.get("case"),
            "claims": claim_map,
            "applicable_profiles": profiles,
        }

    # missing_claims 严格指“保证项本身没有被有效检查/证明失效”；
    # 完全没有回归的环境计入 missing_profiles，避免把“漏环境”误报成“漏保证”。
    report["missing_claims"] = sorted(guarantee_gap_claims)
    report["missing_claim_profiles"] = {
        claim: sorted(profiles) for claim, profiles in sorted(guarantee_gap_detail.items())
    }
    report["unassured_claims"] = sorted(gap_claims)
    report["missing_profiles"] = sorted(gap_profiles)
    report["closures"] = [
        assess_closure(model, closure, ledger_events=ledger_events)
        for closure in model.closures if closure.get("branch") == branch
    ]
    report["evidence_complete"] = not report["gaps"]
    # 显式重开的范围即使机器证据仍在，也不算已闭合。
    report["complete"] = report["evidence_complete"] and not report["review_holds"]
    report["statement_zh"] = _branch_statement(report)
    return report


def _no_revision_cell(claim, profile, branch, assertion_id):
    return {
        "assertion": assertion_id, "claim": claim, "profile": profile,
        "branch": branch, "revision": None, "status": STATUS_ENV_MISSING,
        "assured": False, "rechecked_at_revision": False,
        "implemented_by_change": False,
        "direct_run_ids": [], "cached_run_ids": [], "stale_run_ids": [],
        "unrelated_pass_run_ids": [], "failed_run_ids": [],
        "history_run_ids": [], "rejected_foreign_run_ids": [],
        "lineage_run_ids": [], "evidence_run_ids": [],
        "checked_behaviors_at_revision": [],
        "checked_behaviors_lineage": [],
        "runs_at_revision": [], "cache_assessments": [],
        "foreign_evidence_assessments": [], "observed_at": None,
        "detail_zh": f"分支 {branch} 没有登记任何修订，无法核验保证 {claim}。",
    }


def _compact(cell):
    compact = {
        "assertion": cell.get("assertion"),
        "claim": cell["claim"],
        "profile": cell["profile"],
        "revision": cell["revision"],
        "status": cell["status"],
        "run_ids": cell.get("evidence_run_ids", []),
    }
    if cell.get("review_state"):
        compact["review_state"] = cell["review_state"]
    return compact


def _branch_statement(report):
    if report["complete"]:
        return f"分支 {report['branch']} 当前版本 {report['current_revision']} 的全部保证×环境单元均已核验。"
    parts = []
    if report["missing_claims"]:
        parts.append("遗漏安全保证 " + ", ".join(report["missing_claims"]))
    if report["missing_profiles"]:
        parts.append("遗漏环境 " + ", ".join(report["missing_profiles"]))
    return (f"分支 {report['branch']} 当前版本 {report['current_revision']} 尚未闭合："
            + "；".join(parts) + "。")


# ---------------------------------------------------------------------------
# 关闭记录评估：保留原始证明，标出需要重开的部分
# ---------------------------------------------------------------------------

def closure_scope_profiles(model, closure):
    profiles = _as_list(closure.get("profiles")) or _as_list(closure.get("applicable_profiles"))
    if profiles:
        return profiles, "declared"
    run_index = model.runs_by_id()
    inferred = []
    for run_id in _as_list(closure.get("accepted")):
        run = run_index.get(run_id)
        if run and run.get("profile"):
            inferred.append(run["profile"])
    return sorted(set(inferred)), "accepted_runs"


def assess_closure(model, closure, *, ledger_events=None):
    model = coerce_model(model)
    branch = closure.get("branch")
    head = model.current_revision(branch) if branch else None
    declared_profiles, scope_source = closure_scope_profiles(model, closure)
    claims = _as_list(closure.get("claims"))
    accepted_ids = _as_list(closure.get("accepted"))
    run_index = model.runs_by_id()

    accepted_runs = []
    missing_runs = []
    for run_id in accepted_ids:
        run = run_index.get(run_id)
        if run is None:
            missing_runs.append(run_id)
        else:
            accepted_runs.append(run)

    # 原关闭证明实际覆盖到的环境（接受运行的 profile）。
    evidence_profiles = sorted({r.get("profile") for r in accepted_runs if r.get("profile")})
    original_scope_profiles = declared_profiles or evidence_profiles
    # 保证陈述要求的全部适用环境：用于发现“关闭结论宽于证据范围”的部分。
    applicable_profiles = model.profiles_for() or original_scope_profiles

    cells = []
    upheld, reopen, uncovered = [], [], []
    for claim in claims:
        for profile in sorted(set(original_scope_profiles) | set(applicable_profiles)):
            cell = evaluate_cell(
                model, claim=claim, profile=profile, branch=branch,
                revision=head, assertion_id=closure.get("id"),
            ) if head else _no_revision_cell(claim, profile, branch, closure.get("id"))
            in_original_scope = profile in original_scope_profiles
            cell["in_original_closure_scope"] = in_original_scope
            _apply_ledger(cell, ledger_events or [])
            cells.append(cell)
            compact = _compact(cell)
            compact["closure_id"] = closure.get("id")
            if in_original_scope:
                if cell["assured"]:
                    upheld.append(compact)
                else:
                    reopen.append(compact)
            elif not cell["assured"]:
                uncovered.append(compact)

    proof_valid = not reopen and not missing_runs
    partial_reopen_candidates = reopen + uncovered
    assessment = {
        "closure_id": closure.get("id"),
        "branch": branch,
        "claims": claims,
        "accepted_run_ids": accepted_ids,
        "missing_accepted_run_ids": missing_runs,
        "scope_profiles": original_scope_profiles,
        "declared_profiles": declared_profiles,
        "evidence_profiles": evidence_profiles,
        "applicable_profiles": applicable_profiles,
        "scope_source": scope_source,
        "head_revision": head,
        # 原始记录原样返回，这是“保留原关闭时证明”的关键。
        "original_record": model.raw_record(closure.get("id")) or closure,
        "upheld_scope": upheld,
        "reopen_scope": reopen,
        "uncovered_applicable_scope": uncovered,
        # 原关闭所依据的证明是否仍成立（缓存条件未被破坏）。
        "proof_still_valid": proof_valid,
        # “upheld” 仅指原关闭范围的证明仍有效；适用环境外的覆盖缺口另列。
        "upheld": proof_valid,
        "covers_all_applicable_profiles": not uncovered,
        "needs_reopen": bool(reopen or missing_runs),
        "has_uncovered_applicable_scope": bool(uncovered),
        # 评审可“先闭合已确认部分、再重开/补证其余部分”的候选单元。
        "partial_reopen_candidates": partial_reopen_candidates,
        "cells": cells,
    }
    assessment["statement_zh"] = _closure_statement(assessment)
    return assessment


def _closure_statement(assessment):
    cid = assessment["closure_id"]
    lines = []
    if assessment["proof_still_valid"]:
        lines.append(f"原关闭记录 {cid} 的证明在当前版本仍成立，原关闭证明已原样保留；"
                     f"其实际覆盖范围可继续闭合。")
    else:
        lines.append(f"原关闭记录 {cid} 已原样保留为关闭时证明；原关闭范围内的以下部分"
                     f"策略/依赖已不符，需要重开并重测：")
        for item in assessment["reopen_scope"]:
            lines.append(f"  - [重开] {item['claim']} @ {item['profile']}（{item['status']}）")
    if assessment["uncovered_applicable_scope"]:
        lines.append("对照保证陈述的适用环境，关闭结论还宽于已有证明，以下部分应补证或单独重开：")
        for item in assessment["uncovered_applicable_scope"]:
            lines.append(f"  - [适用范围未覆盖] {item['claim']} @ {item['profile']}（{item['status']}）")
    if assessment["missing_accepted_run_ids"]:
        lines.append("接受的证明缺失：" + ", ".join(assessment["missing_accepted_run_ids"]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 发布 / 回归报告
# ---------------------------------------------------------------------------

def resolve_release_target(model, target=None):
    """把 intended 记录 id、release 版本号解析成 (revision, profiles, intent)。"""
    intent = None
    if target:
        for item in model.release_intents:
            if item.get("id") == target or item.get("release") == target:
                intent = item
                break
    elif model.release_intents:
        intent = model.release_intents[0]
    if intent is not None:
        revision = intent.get("release") or intent.get("revision")
        profiles = _as_list(intent.get("profiles")) or _as_list(intent.get("profile"))
        return revision, profiles, intent
    if target and target not in {i.get("release") for i in model.release_intents}:
        return target, model.profiles_for(), None
    return None, model.profiles_for(), None


def build_release_report(model, target=None, *, profiles=None, ledger_events=None):
    model = coerce_model(model)
    revision, intent_profiles, intent = resolve_release_target(model, target)
    requested_profiles = list(profiles) if profiles else intent_profiles
    requested_profiles = requested_profiles or model.profiles_for()

    patch = _find_patch_any_branch(model, revision) if revision else None
    branch = patch.get("branch") if patch else None

    required_claims = model.required_claims()
    registered_claims = sorted(_as_list(patch.get("claims"))) if patch else []

    report = {
        "kind": "release",
        "target": target or (intent.get("id") if intent else revision),
        "release": revision,
        "artifact": revision,
        "branch": branch,
        "revision": revision,
        "intent_record": intent,
        "profiles": requested_profiles,
        "required_claims": required_claims,
        "registered_claims": registered_claims,
        "dependency": patch.get("dependency") if patch else None,
        "backport_from": patch.get("backport_from") if patch else None,
        "cells": {},
        "environment_reports": [],
        "gaps": [],
        "missing_claims": [],
        "missing_profiles": [],
        "review_holds": [],
        "shippable": False,
    }
    if not revision:
        report["statement_zh"] = "没有可核对的发布制品（缺少 release 标识）。"
        return report

    gap_profiles = set()
    guarantee_group = {}
    unverified_group = {}

    for profile in requested_profiles:
        env_runs = [r for r in model.runs if r.get("revision") == revision and r.get("profile") == profile]
        env_report = {
            "target": revision,
            "artifact": revision,
            "profile": profile,
            "has_regression": bool(env_runs),
            "omitted_environment": not env_runs,
            "run_ids": [r.get("id") for r in env_runs],
            "runs": [
                {
                    "id": r.get("id"),
                    "result": r.get("result", r.get("status")),
                    "passed": _passes(r),
                    "checked": _as_list(r.get("checked")),
                    "observed_at": record_time(r),
                    "origin": r.get("_origin"),
                }
                for r in env_runs
            ],
            # 该环境的回归实际遗漏了哪些保证项。
            "missing_claims": [],
            # 因整个环境没有回归而无法核验的保证项。
            "claims_blocked_by_missing_environment": [],
            "complete": False,
        }
        for claim in required_claims:
            cell = evaluate_cell(
                model, claim=claim, profile=profile, branch=branch, revision=revision,
            )
            _apply_ledger(cell, ledger_events or [])
            report["cells"].setdefault(claim, {})[profile] = cell
            if cell.get("review_state") == "reopened":
                report["review_holds"].append(_compact(cell))
            if not cell["assured"]:
                gap = gap_from_cell(cell)
                report["gaps"].append(gap)
                unverified_group.setdefault(claim, {"guarantee_gap": set(), "environment_gap": set()})
                if gap and gap["kind"] == "missing_environment":
                    gap_profiles.add(profile)
                    unverified_group[claim]["environment_gap"].add(profile)
                    env_report["claims_blocked_by_missing_environment"].append(claim)
                else:
                    guarantee_group.setdefault(claim, set()).add(profile)
                    unverified_group[claim]["guarantee_gap"].add(profile)
                    env_report["missing_claims"].append(claim)
        env_report["complete"] = (
            not env_report["missing_claims"]
            and not env_report["claims_blocked_by_missing_environment"]
        )
        env_report["statement_zh"] = _environment_statement(env_report)
        report["environment_reports"].append(env_report)

    # 严格意义的“遗漏安全保证”：有回归痕迹却没有检查/证明该保证。
    report["missing_claims"] = sorted(guarantee_group)
    report["missing_claim_detail"] = [
        {"claim": claim,
         "profiles": sorted(profs),
         "operation_label_zh": operation_of(claim)["label_zh"]}
        for claim, profs in sorted(guarantee_group.items())
    ]
    # 所有未获有效证据的保证，区分“缺保证检查”和“缺整个环境”。
    report["unverified_claims"] = [
        {"claim": claim,
         "guarantee_gap_profiles": sorted(parts["guarantee_gap"]),
         "environment_gap_profiles": sorted(parts["environment_gap"])}
        for claim, parts in sorted(unverified_group.items())
    ]
    report["missing_profiles"] = sorted(gap_profiles)
    report["missing_environments"] = sorted(gap_profiles)
    report["evidence_shippable"] = not report["gaps"]
    report["shippable"] = report["evidence_shippable"] and not report["review_holds"]
    report["statement_zh"] = _release_statement(report)
    report["regression_reports"] = _aggregate_regression_reports(report)
    return report


def _environment_statement(env_report):
    profile = env_report["profile"]
    rev = env_report["target"]
    if env_report["complete"]:
        return f"环境 {profile} 对制品 {rev} 的回归覆盖了全部要求的安全保证。"
    parts = []
    if env_report["missing_claims"]:
        parts.append("回归遗漏安全保证 " + ", ".join(sorted(set(env_report["missing_claims"]))))
    if env_report["claims_blocked_by_missing_environment"]:
        parts.append("该环境没有任何对应回归，整体属于遗漏环境，保证 "
                     + ", ".join(sorted(set(env_report["claims_blocked_by_missing_environment"])))
                     + " 无从核验")
    runs = env_report["runs"]
    if runs:
        checked = sorted({c for r in runs for c in r["checked"]})
        if checked:
            parts.append("平台仅见通过图标/检查项 [" + ", ".join(checked) + "]")
    return f"环境 {profile} 的回归报告（制品 {rev}）：" + "；".join(parts) + "。"


def _aggregate_regression_reports(release_report):
    """每个发布目标一份总回归报告，明确遗漏的保证或环境。"""
    return [{
        "report": f"regression:{release_report['release']}",
        "target": release_report["release"],
        "artifact": release_report["artifact"],
        "profiles": release_report["profiles"],
        "complete": release_report["shippable"],
        "missing_claims": release_report["missing_claims"],
        "missing_claim_detail": release_report["missing_claim_detail"],
        "unverified_claims": release_report["unverified_claims"],
        "missing_environments": release_report["missing_profiles"],
        "environment_reports": release_report["environment_reports"],
        "statement_zh": release_report["statement_zh"],
    }]


def _release_statement(report):
    rev = report["release"]
    if report["shippable"]:
        return f"发布制品 {rev} 在环境 {', '.join(report['profiles'])} 的全部安全保证均有有效证据，可交付。"
    bits = [f"发布制品 {rev}（拟交付环境 {', '.join(report['profiles'])}）尚不能核对通过："]
    for item in report["missing_claim_detail"]:
        bits.append(f"  - 遗漏安全保证 {item['claim']}：在环境 {', '.join(item['profiles'])} "
                    f"有回归但未检查/证明该项")
    for item in report["unverified_claims"]:
        if item["environment_gap_profiles"]:
            bits.append(f"  - 保证 {item['claim']} 在环境 "
                        f"{', '.join(item['environment_gap_profiles'])} 因整个环境无回归而无法核验")
    if report["missing_profiles"]:
        bits.append("  - 遗漏环境（完全没有对应回归）：" + ", ".join(report["missing_profiles"]))
    return "\n".join(bits)


# ---------------------------------------------------------------------------
# 评审决定（追加式台账：接受独立材料 / 重开 / 关闭）
# ---------------------------------------------------------------------------

class ReviewLedger:
    """追加式评审事件台账。

    原始关闭记录属于来源资料，永远不会被修改；重开与新关闭只作为事件保存，
    因此“重开已关闭的一部分”时仍保留原关闭时证明。
    """

    def __init__(self, path=None, events=None):
        self.path = Path(path) if path else None
        self.events = list(events or [])

    @classmethod
    def load(cls, path):
        p = Path(path)
        if not p.exists():
            return cls(p, [])
        payload = json.loads(p.read_text(encoding="utf-8"))
        events = payload.get("events", []) if isinstance(payload, dict) else payload
        ledger = cls(p, events)
        return ledger

    def save(self, path=None):
        target = Path(path) if path else self.path
        if target is None:
            raise ValueError("没有指定台账路径")
        target.write_text(json.dumps(
            {"schema": "assurance-review-ledger/v1", "events": self.events},
            ensure_ascii=False, indent=2,
        ) + "\n", encoding="utf-8")
        return target

    def _next_id(self):
        return f"event-{len(self.events) + 1}"

    def add_event(self, event):
        event = dict(event)
        event.setdefault("id", self._next_id())
        self.events.append(event)
        if self.path:
            self.save()
        return event

    def accept_material(self, material, *, accepted_by=None, note=None, at=None, material_id=None):
        """登记接受一份独立回归材料；材料内容随后并入证据模型。"""
        records = _material_records(material)
        event = {
            "type": "material_accepted",
            "material_id": material_id or f"material-{len(self.events) + 1}",
            "accepted_by": accepted_by,
            "note": note,
            "at": at or _material_time(records),
            "records": records,
        }
        return self.add_event(event)

    def reopen(self, *, branch, claim=None, claims=None, profile=None, profiles=None,
               closure_id=None, reason=None, at=None):
        profile_list = list(_as_list(profiles))
        if profile:
            profile_list.append(profile)
        claim_list = list(_as_list(claims)) + list(_as_list(claim))
        event = {
            "type": "scope_reopened",
            "branch": branch,
            "claims": sorted(set(claim_list)) or None,
            "claim": claim_list[0] if len(claim_list) == 1 else (claim_list or None),
            "profiles": sorted(set(profile_list)) or None,
            "closure_id": closure_id,
            "reason": reason,
            "at": at,
        }
        return self.add_event(event)

    def close(self, *, branch, claim=None, claims=None, profile=None, profiles=None,
              accepted_runs=None, note=None, closed_by=None, at=None):
        profile_list = list(_as_list(profiles))
        if profile:
            profile_list.append(profile)
        claim_list = list(_as_list(claims)) + list(_as_list(claim))
        event = {
            "type": "scope_closed",
            "branch": branch,
            "claims": sorted(set(claim_list)) or None,
            "claim": claim_list[0] if len(claim_list) == 1 else (claim_list or None),
            "profiles": sorted(set(profile_list)) or None,
            "accepted_runs": list(_as_list(accepted_runs)),
            "closed_by": closed_by,
            "note": note,
            "at": at,
        }
        return self.add_event(event)

    def as_dict(self):
        return {"events": self.events,
                "reopened": [e for e in self.events if e["type"] == "scope_reopened"],
                "closed": [e for e in self.events if e["type"] == "scope_closed"],
                "accepted_materials": [e for e in self.events if e["type"] == "material_accepted"]}


def _material_records(material):
    if isinstance(material, (str, Path)):
        payload = json.loads(Path(material).read_text(encoding="utf-8"))
    else:
        payload = material
    if isinstance(payload, dict) and isinstance(payload.get("records"), list):
        return payload["records"]
    if isinstance(payload, dict) and isinstance(payload.get("runs"), list):
        return payload["runs"]
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        return [payload]
    raise ValueError("材料格式无效")


def _material_time(records):
    for row in records:
        t = record_time(row)
        if t:
            return t
    return None


def _event_claims(event):
    claims = event.get("claims")
    if claims is None:
        claims = event.get("claim")
    return set(_as_list(claims))


def _event_matches_cell(event, cell):
    if event.get("branch") != cell.get("branch"):
        return False
    claims = _event_claims(event)
    if claims and cell.get("claim") not in claims:
        return False
    profiles = event.get("profiles")
    if profiles and cell.get("profile") not in profiles:
        return False
    return True


def _apply_ledger(cell, events):
    """把评审事件叠加到证据单元上。

    机器证据结论 ``assured`` 不被人工事件改写；人工重开/关闭只写
    ``review_state``（后出现的决定覆盖先前的），最终是否可交付由两者共同决定。
    """
    state = None
    for event in events:
        etype = event.get("type")
        if etype not in ("scope_reopened", "scope_closed"):
            continue
        if not _event_matches_cell(event, cell):
            continue
        state = "reopened" if etype == "scope_reopened" else "closed"
        cell["last_review_event_id"] = event.get("id")
    if state:
        cell["review_state"] = state
        # 兼容早期字段名。
        cell["review_decision"] = state
    # 被重开的单元不再视为“已闭合”，即使机器证据本身仍有效。
    cell["closed_in_review"] = state == "closed" and cell.get("assured", False)
    cell["review_hold"] = state == "reopened"


# ---------------------------------------------------------------------------
# 总报告
# ---------------------------------------------------------------------------

def build_review(records=None, *, directory=None, sources=None,
                 materials=None, ledger=None, state=None,
                 release_target=None, release_profiles=None, **_ignored):
    """生成完整核验报告。这是工具的主入口。"""
    ledger_events = []
    accepted_records = list(materials or [])
    if ledger is not None:
        ledger_events = list(ledger.events)
        for event in ledger.events:
            if event.get("type") == "material_accepted":
                accepted_records.append(event.get("records", []))
    elif state is not None:
        ledger_obj = ReviewLedger.load(state)
        ledger_events = ledger_obj.events
        for event in ledger_events:
            if event.get("type") == "material_accepted":
                accepted_records.append(event.get("records", []))

    model = build_model(records, directory=directory, sources=sources,
                        materials=accepted_records)

    branch_reports = {
        branch: build_branch_report(model, branch, ledger_events=ledger_events)
        for branch in model.branches()
    }
    closure_reports = [
        assess_closure(model, closure, ledger_events=ledger_events)
        for closure in model.closures
    ]
    releases = []
    if release_target:
        release_targets = [release_target]
    else:
        # 每份 intended 发布登记各出一份发布/回归报告。
        release_targets = [item.get("id") or item.get("release")
                           for item in model.release_intents]
    for target in release_targets:
        releases.append(build_release_report(
            model, target, profiles=release_profiles, ledger_events=ledger_events,
        ))

    findings = _collect_findings(branch_reports, releases, closure_reports)
    report = {
        "schema": SCHEMA,
        "counts": {
            "assertions": len(model.assertions),
            "closures": len(model.closures),
            "patches": len(model.patches),
            "runs": len(model.runs),
            "release_intents": len(model.release_intents),
        },
        "assurances": model.assertions,
        "branches": branch_reports,
        "closures": closure_reports,
        "releases": releases,
        "findings": findings,
        "ledger": {"events": ledger_events},
        "summary": _summary(branch_reports, releases, closure_reports, findings),
    }
    return report


def _collect_findings(branch_reports, releases, closure_reports):
    findings = []
    for branch, report in branch_reports.items():
        for gap in report["gaps"]:
            findings.append({
                "severity": "high" if gap["kind"] in ("stale_proof", "failed_check") else "medium",
                "area": "branch",
                **gap,
            })
        for cell in report.get("cells", []):
            for assessment in cell.get("foreign_evidence_assessments", []):
                if not assessment.get("usable"):
                    findings.append(_foreign_finding("branch", branch, cell, assessment))
    for release in releases:
        for gap in release["gaps"]:
            findings.append({
                "severity": "high",
                "area": "release",
                "release": release["release"],
                **gap,
            })
        for profile_map in release.get("cells", {}).values():
            for cell in profile_map.values():
                for assessment in cell.get("foreign_evidence_assessments", []):
                    if not assessment.get("usable"):
                        findings.append(_foreign_finding("release", release["release"], cell, assessment))
    for closure in closure_reports:
        if closure["needs_reopen"]:
            findings.append({
                "severity": "high",
                "area": "closure",
                "closure_id": closure["closure_id"],
                "branch": closure["branch"],
                "message_zh": closure["statement_zh"],
                "reopen_scope": closure["reopen_scope"],
            })
    return findings


def _foreign_finding(area, target, cell, assessment):
    reasons = assessment.get("reasons") or ["conditions_mismatch"]
    return {
        "severity": "medium",
        "area": area,
        "code": "foreign_proof_rejected",
        "kind": "foreign_proof_rejected",
        "branch": cell.get("branch"),
        "revision": cell.get("revision"),
        "release": target if area == "release" else None,
        "claim": cell.get("claim"),
        "profile": cell.get("profile"),
        "run_id": assessment.get("run_id"),
        "lineage": assessment.get("lineage"),
        "reasons": reasons,
        "dependency": assessment.get("dependency"),
        "policy": assessment.get("policy"),
        "detail_zh": (
            f"来自 backport 谱系的旧证明 {assessment.get('run_id')} 不能复用为 "
            f"{cell.get('claim')} @ {cell.get('profile')} 的证据：{', '.join(reasons)}。"
        ),
    }


def _summary(branch_reports, releases, closure_reports, findings):
    ready = [r["release"] for r in releases if r.get("shippable")]
    blocked = [r["release"] for r in releases if r.get("release") and not r.get("shippable")]
    reopened_scopes = [
        item for report in branch_reports.values() for item in report.get("reopened_scopes", [])
    ]
    # 直接回答“当前版本上哪些保证在哪些环境被真正检查/缓存确认过”。
    current_version_evidence = []
    for branch, report in branch_reports.items():
        for cell in report.get("cells", []):
            if cell.get("assured"):
                current_version_evidence.append({
                    "branch": branch,
                    "revision": cell.get("revision"),
                    "claim": cell.get("claim"),
                    "profile": cell.get("profile"),
                    "status": cell.get("status"),
                    "rechecked_at_revision": cell.get("rechecked_at_revision"),
                    "run_ids": cell.get("evidence_run_ids", []),
                })
    return {
        "branch_count": len(branch_reports),
        "complete_branches": [b for b, r in branch_reports.items() if r["complete"]],
        "incomplete_branches": [b for b, r in branch_reports.items() if not r["complete"]],
        "current_version_evidence": current_version_evidence,
        "shippable_releases": ready,
        "blocked_releases": blocked,
        "closures_needing_reopen": [c["closure_id"] for c in closure_reports if c["needs_reopen"]],
        "closures_with_uncovered_profiles": [
            c["closure_id"] for c in closure_reports if c["has_uncovered_applicable_scope"]
        ],
        "review_reopened_scopes": reopened_scopes,
        "finding_count": len(findings),
    }


def render_text(report):
    """把完整报告渲染成评审人可读的中文文本。"""
    lines = ["安全修复证明适用范围核验（仅合成资料）", "=" * 40]
    summary = report.get("summary", {})

    lines.append("\n【分支：当前版本上哪些保证被真正检查过】")
    for name, branch in report.get("branches", {}).items():
        lines.append(f"\n● {name}（当前修订 {branch.get('current_revision')}，"
                     f"头部变更同时覆盖两项保证：{branch.get('protects_both_at_head')}）")
        direct = sorted({(x["claim"], x["profile"]) for x in branch.get("rechecked", [])})
        carried = sorted({(x["claim"], x["profile"]) for x in branch.get("carried_cached", [])})
        if direct:
            lines.append("  当版直接重检：" + "；".join(f"{c}@{p}" for c, p in direct))
        if carried:
            lines.append("  旧证明缓存复用（策略/依赖相符）："
                         + "；".join(f"{c}@{p}" for c, p in carried))
        if not direct and not carried:
            lines.append("  没有任何保证在本分支当前版本获得有效证据。")
        lines.append("  " + branch.get("statement_zh", ""))
        for scope in branch.get("reopened_scopes", []):
            lines.append(f"  [已重开] {scope['claim']}@{scope['profile']}")

    lines.append("\n【旧关闭结论与原始证明保留】")
    for closure in report.get("closures", []):
        for text_line in closure.get("statement_zh", "").splitlines():
            lines.append("  " + text_line)

    lines.append("\n【发布核对：环境与制品】")
    for release in report.get("releases", []):
        for text_line in release.get("statement_zh", "").splitlines():
            lines.append("  " + text_line)
        for env_report in release.get("environment_reports", []):
            lines.append("    - " + env_report.get("statement_zh", ""))

    foreign = [f for f in report.get("findings", [])
               if f.get("code") == "foreign_proof_rejected"]
    if foreign:
        lines.append("\n【被拒绝的跨版本/Backport 证明】")
        seen = set()
        for finding in foreign:
            key = (finding.get("run_id"), finding.get("claim"),
                   finding.get("profile"), tuple(finding.get("reasons", [])))
            if key in seen:
                continue
            seen.add(key)
            lines.append("  - " + finding["detail_zh"])

    lines.append("\n【总览】")
    lines.append(f"  未闭合分支：{summary.get('incomplete_branches')}")
    lines.append(f"  不可发布制品：{summary.get('blocked_releases')}")
    lines.append(f"  需重开的关闭记录：{summary.get('closures_needing_reopen')}")
    lines.append(f"  存在适用范围未覆盖的关闭记录："
                 f"{summary.get('closures_with_uncovered_profiles')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 目录便捷入口
# ---------------------------------------------------------------------------

def review_directory(records_dir=None, *, state=None, material_paths=None,
                     branch=None, release=None, profiles=None):
    materials = []
    for path in material_paths or []:
        materials.append(_material_records(path))
    sources = _load_sources(Path(records_dir)) if records_dir else None
    if sources is None:
        report = build_review(directory=Path(__file__).with_name("records"),
                              materials=materials, state=state,
                              release_target=release, release_profiles=profiles)
    else:
        report = build_review(sources=sources, materials=materials, state=state,
                              release_target=release, release_profiles=profiles)
    if branch:
        return report["branches"].get(branch) or {"error": f"没有分支 {branch}",
                                                  "known": sorted(report["branches"])}
    if release:
        for item in report["releases"]:
            if item.get("release") == release or item.get("target") == release:
                return item
        return build_release_report(build_model(sources=sources, materials=materials),
                                   release, profiles=profiles)
    return report


# 常见别名，方便不同调用习惯 / 测试入口。
verify_records = build_review
review_records = build_review
run_review = build_review
generate_report = build_review
build_report = build_review
verify = build_review
review = build_review
assess = build_review
evaluate = build_review
regression_report = build_release_report
release_check = build_release_report
check_release = build_release_report
evaluate_release = build_release_report
cache_reusable = cache_assessment
reuse_cached_proof = cache_assessment
assess_cache = cache_assessment


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _cli(argv=None):
    parser = argparse.ArgumentParser(
        prog="assurance_review",
        description="核验安全修复证明在当前版本/发布制品上的实际适用范围（离线、合成资料）。",
    )
    parser.add_argument("command", nargs="?", default="report",
                        help="report(默认) | summary | branch <名称> | release [目标] | ledger | accept | reopen | close")
    parser.add_argument("positional", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument("--records", type=Path, default=Path(__file__).with_name("records"))
    parser.add_argument("--state", type=Path, default=None, help="追加式评审台账 JSON")
    parser.add_argument("--material", "--accept-material", dest="materials",
                        action="append", default=[], help="独立回归材料 JSON，可重复")
    parser.add_argument("--branch")
    parser.add_argument("--release")
    parser.add_argument("--profile", "--profiles", dest="profiles", action="append", default=[])
    parser.add_argument("--claim", action="append", default=[])
    parser.add_argument("--run", "--accepted-run", dest="runs", action="append", default=[])
    parser.add_argument("--closure-id")
    parser.add_argument("--reason")
    parser.add_argument("--note")
    parser.add_argument("--by", dest="actor")
    parser.add_argument("--at")
    parser.add_argument("--strict", action="store_true",
                        help="存在未闭合缺口时以退出码 1 结束（默认仍输出 JSON 并以 0 结束）")
    parser.add_argument("--format", choices=("json", "text"), default="json",
                        help="json（默认）或中文可读文本")
    args, extras = parser.parse_known_args(argv)

    command = args.command
    # parse_known_args 兜住“选项后再出现位置参数”时 argparse 的分配歧义。
    positional = list(args.positional) + [token for token in extras
                                          if not token.startswith("-")]
    state_path = args.state

    def print_json(value):
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))

    # -- 台账类写操作 ---------------------------------------------------
    if command == "accept":
        ledger = ReviewLedger.load(state_path) if state_path else ReviewLedger()
        targets = args.materials or positional
        if not targets:
            parser.error("accept 需要至少一份材料 JSON 路径")
        events = []
        for target in targets:
            events.append(ledger.accept_material(
                target, accepted_by=args.actor, note=args.note, at=args.at))
        print_json({"accepted": events, "state": str(state_path) if state_path else None})
        return 0

    if command == "reopen":
        if not args.branch or not args.claim:
            parser.error("reopen 需要 --branch 和 --claim")
        ledger = ReviewLedger.load(state_path) if state_path else ReviewLedger()
        event = ledger.reopen(branch=args.branch, claims=args.claim,
                              profiles=args.profiles or None,
                              closure_id=args.closure_id, reason=args.reason, at=args.at)
        print_json({"reopened": event})
        return 0

    if command == "close":
        if not args.branch or not args.claim:
            parser.error("close 需要 --branch 和 --claim")
        ledger = ReviewLedger.load(state_path) if state_path else ReviewLedger()
        event = ledger.close(branch=args.branch, claims=args.claim,
                             profiles=args.profiles or None, accepted_runs=args.runs,
                             note=args.note, closed_by=args.actor, at=args.at)
        print_json({"closed": event})
        return 0

    # -- 只读报告 -------------------------------------------------------
    material_records = [_material_records(p) for p in args.materials]
    ledger = ReviewLedger.load(state_path) if state_path and state_path.exists() else None

    if command in ("summary", "text"):
        full = build_review(directory=args.records, materials=material_records,
                            ledger=ledger, release_target=args.release,
                            release_profiles=args.profiles or None)
        print(render_text(full))
        if args.strict and (full["summary"]["incomplete_branches"]
                            or full["summary"]["blocked_releases"]):
            return 1
        return 0

    if command in ("branch", "branches"):
        branch = args.branch or (positional[0] if positional else None)
        if not branch:
            parser.error("branch 报告需要分支名")
        result = review_directory(args.records, state=state_path,
                                  material_paths=args.materials, branch=branch)
    elif command in ("release", "ship"):
        target = args.release or (positional[0] if positional else None)
        result = review_directory(args.records, state=state_path,
                                  material_paths=args.materials,
                                  release=target, profiles=args.profiles or None)
    elif command == "ledger":
        result = ReviewLedger.load(state_path).as_dict() if state_path else {"events": []}
    else:
        result = build_review(directory=args.records, materials=material_records,
                              ledger=ledger,
                              release_target=args.release,
                              release_profiles=args.profiles or None)

    if args.format == "text" and isinstance(result, dict) and result.get("statement_zh"):
        print(result["statement_zh"])
    elif args.format == "text" and isinstance(result, dict) and result.get("schema") == SCHEMA:
        print(render_text(result))
    else:
        print_json(result)
    if args.strict and isinstance(result, dict):
        if result.get("complete") is False or result.get("shippable") is False:
            return 1
        summary = result.get("summary")
        if summary and (summary.get("incomplete_branches") or summary.get("blocked_releases")):
            return 1
    return 0


def main():  # pragma: no cover - 薄 CLI 包装
    raise SystemExit(_cli())


if __name__ == "__main__":  # pragma: no cover
    main()
