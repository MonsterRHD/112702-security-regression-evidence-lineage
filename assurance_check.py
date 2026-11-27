"""核验安全修复证明：保证覆盖、缓存复用、闭合与重开、交付回归报告。"""
import argparse
import json
import re
from pathlib import Path

from records_view import load_sources

PASS = "pass"
VERIFIED = {"verified_direct", "verified_cached"}


def natural_key(revision):
    parts = re.split(r"(\d+)", revision)
    return tuple((0, int(part)) if part.isdigit() else (1, part) for part in parts)


def require(record, fields, kind):
    missing = [field for field in fields if field not in record]
    if missing:
        raise ValueError(f"{kind} {record.get('id')!r} 缺少字段: {missing}")


def split_assurance(rows):
    """保证来源拆为审核结论（带 case）与闭合登记（带 accepted）。"""
    cases, closures = [], []
    for row in rows:
        if "case" in row:
            require(row, ["case", "claims", "applicable_profiles"], "结论")
            cases.append(row)
        elif "accepted" in row:
            require(row, ["branch", "claims", "accepted"], "闭合")
            closures.append(row)
        else:
            raise ValueError(f"保证来源记录 {row.get('id')!r} 无法归类")
    if not cases:
        raise ValueError("保证来源缺少审核结论")
    return cases, closures


def split_runs(rows):
    """测试来源拆为查验记录（带 checked）与交付登记（带 release）。"""
    runs, releases = [], []
    for row in rows:
        if "checked" in row:
            require(row, ["revision", "profile", "checked", "result"], "查验")
            runs.append(row)
        elif "release" in row:
            require(row, ["release", "profiles"], "交付")
            releases.append(row)
        else:
            raise ValueError(f"测试来源记录 {row.get('id')!r} 无法归类")
    return runs, releases


def prepare(sources):
    missing = {"assurance", "changes", "runs"} - set(sources)
    if missing:
        raise ValueError(f"缺少来源: {sorted(missing)}")
    cases, closures = split_assurance(sources["assurance"])
    changeset = ChangeSet(sources["changes"])
    runs, releases = split_runs(sources["runs"])
    return cases, closures, changeset, runs, releases


class ChangeSet:
    """变更登记：分支内的版本序列、声明的保证与依赖。"""

    def __init__(self, rows):
        self.by_branch = {}
        self.by_revision = {}
        for row in rows:
            require(row, ["branch", "revision", "claims", "dependency"], "变更")
            self.by_branch.setdefault(row["branch"], []).append(row)
            self.by_revision.setdefault(row["revision"], []).append(row)
        for branch, items in self.by_branch.items():
            items.sort(key=lambda item: natural_key(item["revision"]))
            revisions = [item["revision"] for item in items]
            if len(set(revisions)) != len(revisions):
                raise ValueError(f"分支 {branch} 的版本重复")

    def current(self, branch):
        items = self.by_branch.get(branch)
        if not items:
            raise ValueError(f"分支 {branch} 没有变更登记")
        return items[-1]

    def between(self, branch, older, newer):
        lo, hi = natural_key(older), natural_key(newer)
        return [item for item in self.by_branch.get(branch, [])
                if lo < natural_key(item["revision"]) <= hi]


def reuse_problem(step, claim, base_deps):
    """缓存证明跨此变更复用时，策略与依赖是否仍相符；列出全部不符之处。"""
    problems = []
    if claim not in step.get("preserves", []):
        problems.append(f"{step['id']} 改变了策略且未保留 {claim}")
    if step["dependency"] not in base_deps:
        problems.append(
            f"{step['id']} 的依赖由 {sorted(base_deps)} 变为 {step['dependency']}")
    return "；".join(problems) if problems else None


def applicability(run, claim, changeset, branch, target_revision):
    """判断 run 对 claim 的证明在目标分支的目标版本上是否仍成立。

    返回 (direct | cached | rejected, 说明)。
    """
    origins = changeset.by_revision.get(run["revision"], [])
    if not origins:
        return "rejected", f"版本 {run['revision']} 没有变更登记"
    base_deps = {item["dependency"] for item in origins}
    own_branch = [item for item in origins if item["branch"] == branch]
    if run["revision"] == target_revision and own_branch:
        return "direct", "受检版本即目标版本"
    if own_branch:
        if not natural_key(run["revision"]) < natural_key(target_revision):
            return "rejected", "证明来自更新的版本"
        for step in changeset.between(branch, run["revision"], target_revision):
            problem = reuse_problem(step, claim, base_deps)
            if problem:
                return "rejected", problem
        return "cached", "策略与依赖相符，缓存证明复用"
    for item in changeset.by_branch.get(branch, []):
        if item.get("backport_from") == run["revision"] \
                and natural_key(item["revision"]) <= natural_key(target_revision):
            problem = reuse_problem(item, claim, base_deps)
            if problem:
                return "rejected", problem
            return "cached", f"经 {item['id']} 移植且策略与依赖相符"
    return "rejected", "证明所属版本与目标分支无关"


def claim_status(claim, profile, changeset, branch, target_revision, runs):
    """一条保证在一个环境下的核验状态：只看查验了该保证本身的记录。"""
    evidence, failures, rejections = [], [], []
    for run in runs:
        if run.get("profile") != profile or claim not in run.get("checked", []):
            continue
        state, reason = applicability(run, claim, changeset, branch, target_revision)
        if state == "rejected":
            rejections.append({"run": run["id"], "reason": reason})
        elif run.get("result") != PASS:
            failures.append({"run": run["id"], "result": run.get("result"), "via": state})
        else:
            evidence.append({"run": run["id"], "via": state})
    if failures:
        status = "failed"
    elif any(item["via"] == "direct" for item in evidence):
        status = "verified_direct"
    elif evidence:
        status = "verified_cached"
    else:
        status = "missing"
    return {"claim": claim, "profile": profile, "status": status,
            "evidence": evidence, "failures": failures, "rejections": rejections}


def irrelevant_passes(claims, revision, runs):
    """目标版本上与保证无关的通过：不能挪作旧缺口已修。"""
    claims = set(claims)
    return [{"run": run["id"], "profile": run.get("profile"),
             "checked": run.get("checked", []),
             "note": "通过的行为与保证无关，不能充作缺口已修"}
            for run in runs
            if run.get("revision") == revision and run.get("result") == PASS
            and not claims & set(run.get("checked", []))]


def matrix_for(case, changeset, runs, branch):
    """分支当前版本上，每条保证 × 每个适用环境的核验状态。"""
    current = changeset.current(branch)
    revision = current["revision"]
    cells = [claim_status(claim, profile, changeset, branch, revision, runs)
             for claim in case["claims"] for profile in case["applicable_profiles"]]
    return {
        "case": case["case"],
        "branch": branch,
        "revision": revision,
        "claimed_by_patch": [c for c in case["claims"] if c in current["claims"]],
        "unclaimed_by_patch": [c for c in case["claims"] if c not in current["claims"]],
        "rechecked": [{"claim": c["claim"], "profile": c["profile"], "via": c["status"]}
                      for c in cells if c["status"] in VERIFIED],
        "cells": cells,
        "irrelevant_passes": irrelevant_passes(case["claims"], revision, runs),
    }


def build_matrix(cases, changeset, runs, branch=None):
    branches = [branch] if branch else sorted(changeset.by_branch)
    return [matrix_for(case, changeset, runs, name)
            for name in branches for case in cases]


def closure_view(case, closure, changeset, runs):
    """闭合范围内每个（保证 × 适用环境）是否有被接受的证明支撑。"""
    branch = closure["branch"]
    revision = changeset.current(branch)["revision"]
    run_by_id = {run["id"]: run for run in runs}
    unknown = [rid for rid in closure["accepted"] if rid not in run_by_id]
    if unknown:
        raise ValueError(f"闭合 {closure['id']} 接受了不存在的证明: {unknown}")
    scope = []
    for claim in closure["claims"]:
        for profile in case["applicable_profiles"]:
            proofs = []
            for rid in closure["accepted"]:
                run = run_by_id[rid]
                if run.get("profile") != profile or claim not in run.get("checked", []):
                    continue
                state, _ = applicability(run, claim, changeset, branch, revision)
                if state != "rejected" and run.get("result") == PASS:
                    proofs.append({"run": rid, "via": state})
            scope.append({"claim": claim, "profile": profile,
                          "covered": bool(proofs), "proofs": proofs})
    covered = [part for part in scope if part["covered"]]
    if len(covered) == len(scope):
        status = "confirmed"
    elif covered:
        status = "partial"
    else:
        status = "unsupported"
    return {"closure": closure["id"], "case": case["case"], "branch": branch,
            "revision": revision, "status": status,
            "accepted": list(closure["accepted"]), "scope": scope}


def closure_views(cases, closures, changeset, runs):
    views = []
    for closure in closures:
        matches = [case for case in cases
                   if set(closure["claims"]) <= set(case["claims"])]
        if not matches:
            raise ValueError(f"闭合 {closure['id']} 的保证没有审核结论")
        views.extend(closure_view(case, closure, changeset, runs) for case in matches)
    return views


def reopen_view(view, claim=None, profile=None):
    """重开已闭合的一部分；原闭合记录与证明保留，不改动来源资料。"""
    def selected(part):
        return (claim is None or part["claim"] == claim) \
            and (profile is None or part["profile"] == profile)

    reopened = [part for part in view["scope"] if selected(part)]
    if not reopened:
        raise ValueError("重开范围为空")
    still_closed = [part for part in view["scope"]
                    if not selected(part) and part["covered"]]
    return {"closure": view["closure"], "case": view["case"],
            "reopened": [{"claim": p["claim"], "profile": p["profile"]}
                         for p in reopened],
            "still_closed": still_closed,
            "retained_proof": view["accepted"],
            "note": "原闭合记录与证明保留，重开部分恢复为待证"}


def release_report(cases, intended, changeset, runs):
    """交付回归报告：制品、遗漏的保证与环境、不能挪用的无关通过。"""
    revision = intended["release"]
    origins = changeset.by_revision.get(revision, [])
    if not origins:
        raise ValueError(f"交付版本 {revision} 没有变更登记")
    if len(origins) > 1:
        raise ValueError(f"交付版本 {revision} 出现在多个分支")
    patch = origins[0]
    branch = patch["branch"]
    reports = []
    for case in cases:
        cells = [claim_status(claim, profile, changeset, branch, revision, runs)
                 for claim in case["claims"] for profile in intended["profiles"]]
        unclaimed = [c for c in case["claims"] if c not in patch["claims"]]
        failed = sorted({c["claim"] for c in cells if c["status"] == "failed"})
        unverified = sorted({c["claim"] for c in cells
                             if c["status"] not in VERIFIED} - set(unclaimed))
        env_missing = sorted({c["profile"] for c in cells
                              if c["status"] not in VERIFIED})
        ready = not (unclaimed or unverified or env_missing)
        reports.append({
            "case": case["case"],
            "artifact": {"branch": branch, "revision": revision,
                         "patch": patch["id"], "dependency": patch["dependency"]},
            "intended_profiles": intended["profiles"],
            "guarantees_absent_from_artifact": unclaimed,
            "guarantees_unverified": unverified,
            "guarantees_failed": failed,
            "environments_missing": env_missing,
            "cells": cells,
            "irrelevant_passes": irrelevant_passes(case["claims"], revision, runs),
            "verdict": "ready" if ready else "blocked",
        })
    return {"release": revision, "reports": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=Path,
                        default=Path(__file__).with_name("records"))
    sub = parser.add_subparsers(dest="command")
    matrix_p = sub.add_parser("matrix", help="各分支当前版本的保证覆盖")
    matrix_p.add_argument("--branch")
    sub.add_parser("closures", help="闭合范围与证明核对")
    reopen_p = sub.add_parser("reopen", help="重开已闭合的一部分，保留原证明")
    reopen_p.add_argument("closure_id")
    reopen_p.add_argument("--claim")
    reopen_p.add_argument("--profile")
    release_p = sub.add_parser("release", help="交付回归报告")
    release_p.add_argument("release")
    args = parser.parse_args()
    try:
        sources = load_sources(args.records)
        cases, closures, changeset, runs, releases = prepare(sources)
        if args.command == "matrix":
            result = build_matrix(cases, changeset, runs, args.branch)
        elif args.command == "closures":
            result = closure_views(cases, closures, changeset, runs)
        elif args.command == "reopen":
            views = [v for v in closure_views(cases, closures, changeset, runs)
                     if v["closure"] == args.closure_id]
            if not views:
                raise ValueError(f"闭合 {args.closure_id} 不存在")
            result = [reopen_view(v, args.claim, args.profile) for v in views]
        elif args.command == "release":
            intended = next((r for r in releases
                             if args.release in (r["id"], r["release"])), None)
            if intended is None:
                raise ValueError(f"交付 {args.release} 没有登记")
            result = release_report(cases, intended, changeset, runs)
        else:
            result = {"matrix": build_matrix(cases, changeset, runs),
                      "closures": closure_views(cases, closures, changeset, runs),
                      "releases": [release_report(cases, r, changeset, runs)
                                   for r in releases]}
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
