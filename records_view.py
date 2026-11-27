"""读取独立的本地来源资料，并提供安全修复证明适用范围核验入口。"""
import argparse
import json
import sys
from pathlib import Path


def load_sources(directory):
    directory = Path(directory)
    sources = {}
    for path in sorted(directory.glob("*.json")):
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"{path.name} 需要对象数组")
        identifiers = [row.get("id") for row in rows]
        if any(not isinstance(key, str) or not key for key in identifiers):
            raise ValueError(f"{path.name} 缺少记录标识")
        if len(identifiers) != len(set(identifiers)):
            raise ValueError(f"{path.name} 的记录标识重复")
        sources[path.stem] = rows
    if not sources:
        raise ValueError("没有本地资料")
    return sources


def describe(sources):
    return [{"source": name, "count": len(rows), "ids": [row["id"] for row in rows]}
            for name, rows in sources.items()]


def read_page(sources, name, offset, limit):
    if offset < 0 or not 1 <= limit <= 50:
        raise ValueError("分页范围无效")
    if name not in sources:
        raise ValueError("来源不存在")
    rows = sources[name]
    end = offset + limit
    return {"source": name, "records": rows[offset:end],
            "next_offset": end if end < len(rows) else None}


# 核验引擎的公共 API 也从本模块导出，便于 `from records_view import ...`。
from assurance_review import *  # noqa: E402,F401,F403
from assurance_review import (  # noqa: E402
    SCHEMA,
    ReviewLedger,
    ReviewModel,
    assess_closure,
    build_branch_report,
    build_release_report,
    build_review,
    cache_assessment,
    change_protects_both,
    evaluate_cell,
    render_text,
    review_directory,
    run_covers_claim,
    run_passed,
)

# 常见命名别名。
verify_records = build_review
review_records = build_review
run_review = build_review
build_report = build_review
generate_report = build_review
regression_report = build_release_report
release_report = build_release_report
check_release = build_release_report
cache_reusable = cache_assessment
reuse_cached_proof = cache_assessment


_REPORT_COMMANDS = {"review", "verify", "report", "assurance", "check", "audit", "gaps"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?",
                        help="可选：review/verify/report 输出核验报告；branch/release/accept/reopen/close/ledger 见 assurance_review.py")
    parser.add_argument("rest", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument("--records", type=Path, default=Path(__file__).with_name("records"))
    parser.add_argument("--source")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=20)
    # 核验相关参数（与 assurance_review.py 的 CLI 保持同义）。
    parser.add_argument("--review", "--verify", "--report", dest="review_flag",
                        action="store_true", help="输出完整安全保证核验报告")
    parser.add_argument("--release", dest="release_target", default=None,
                        help="核对指定发布制品/intended 记录")
    parser.add_argument("--branch", dest="branch_name", default=None)
    parser.add_argument("--profile", "--profiles", dest="profiles", action="append", default=[])
    parser.add_argument("--material", "--accept-material", dest="materials",
                        action="append", default=[])
    parser.add_argument("--state", type=Path, default=None)
    parser.add_argument("--strict", action="store_true")
    args, _unknown = parser.parse_known_args(argv)
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)

    try:
        # 子命令风格：records_view.py review / release b3 ...
        if args.command in _REPORT_COMMANDS or args.review_flag:
            result = _review_with_args(args)
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            if args.strict and result.get("summary", {}).get("finding_count"):
                return 1
            return 0

        if args.command in ("release", "ship"):
            target = args.release_target or (args.rest[0] if args.rest else None)
            result = review_directory(
                args.records, state=args.state, material_paths=args.materials,
                release=target,
                profiles=args.profiles or None)
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return 0

        if args.command in ("branch", "branches"):
            name = args.branch_name or (args.rest[0] if args.rest else None)
            result = review_directory(
                args.records, state=args.state, material_paths=args.materials,
                branch=name)
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return 0

        if args.command in ("reopen", "close", "accept", "ledger"):
            # 完整台账操作委托给 assurance_review 的 CLI 解析，保持一套参数口径。
            from assurance_review import _cli as review_cli
            forwarded = [args.command]
            command_index = raw_argv.index(args.command)
            forwarded.extend(token for i, token in enumerate(raw_argv) if i != command_index)
            return review_cli(forwarded)

        sources = load_sources(args.records)
        result = (describe(sources) if args.source is None
                  else read_page(sources, args.source, args.offset, args.limit))
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _review_with_args(args):
    materials = []
    for path in args.materials:
        materials.append(json.loads(Path(path).read_text(encoding="utf-8")))
    ledger = ReviewLedger.load(args.state) if args.state and args.state.exists() else None
    return build_review(
        directory=args.records,
        materials=materials,
        ledger=ledger,
        release_target=args.release_target,
        release_profiles=args.profiles or None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
