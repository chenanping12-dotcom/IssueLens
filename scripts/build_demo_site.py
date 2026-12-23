"""生成/校验第一阶段用户工作台的合成回放 bundle 与静态发布清单。

默认（无参数）重新生成包内的 ``issuelens/resources/web/data/demo_bundle.json`` 与
``release_manifest.json``；``--output-dir`` 只复制白名单资源到空的发布目录，
供 GitHub Pages 工作流上传产物。全部结果由本机 ``RetrievalService`` 对 canonical
合成夹具真实检索生成，构建前后都会核验固定 SHA-256；自定义/真实语料只能用于本机
live，不能生成公开静态包。不读取真实语料、qrels 或 private 报告。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from issuelens import workbench


def _default_corpus() -> Path:
    return workbench.default_fixture_corpus()


def check_source_artifacts(corpus: Path, retriever: str) -> int:
    from issuelens import webapp

    root = webapp.web_root()
    bundle_path = root / "data" / "demo_bundle.json"
    if not bundle_path.is_file():
        print("缺少已提交的 demo_bundle.json", file=sys.stderr)
        return 1
    try:
        committed = json.loads(bundle_path.read_text(encoding="utf-8"))
        fresh = workbench.build_demo_bundle(corpus, retriever=retriever)
        workbench.validate_demo_bundle(committed, corpus, retriever=retriever)
        workbench.verify_release(root, expected_bundle=fresh)
    except (OSError, ValueError) as exc:
        print(f"工作台静态资源校验失败：{exc}", file=sys.stderr)
        return 1
    print("工作台 demo_bundle 与静态发布清单校验通过")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="生成 IssueLens 第一阶段用户工作台的静态合成回放与发布清单",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="输出到空目录（GitHub Pages 产物）；不指定时写回包内白名单资源目录",
    )
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        default=None,
        help="canonical 合成夹具目录（含 corpus.jsonl，需匹配固定 SHA-256）；默认仓库/内置合成夹具；自定义语料不能构建公开静态包",
    )
    parser.add_argument(
        "--retriever",
        choices=("stage2", "bm25"),
        default="stage2",
        help="生成本地合成回放所用的检索器，默认 stage2",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验已提交的 bundle/manifest 与当前 live 检索逐字段一致，不写文件",
    )
    parser.add_argument(
        "--comparison-report",
        type=Path,
        default=None,
        help="可选：绑定经严格校验的 validation paired comparison JSON（需匹配当前协议/基线/候选身份及 result_sha256）",
    )
    parser.add_argument(
        "--expected-corpus-sha256",
        type=str,
        default=None,
        help="可选：与 --comparison-report 一并核验的快照 corpus_sha256",
    )
    parser.add_argument(
        "--expected-labels-sha256",
        type=str,
        default=None,
        help="可选：与 --comparison-report 一并核验的 validation 标签 SHA-256",
    )
    args = parser.parse_args(argv)
    try:
        if args.fixtures_dir is not None:
            corpus = workbench.config.resolve_fixtures_dir(args.fixtures_dir) / "corpus.jsonl"
            workbench.config.reject_private_path(corpus)
            if not corpus.is_file():
                raise ValueError("未找到合成夹具语料（--fixtures-dir 应包含 corpus.jsonl）")
        else:
            corpus = _default_corpus()
        if args.check:
            if args.comparison_report is not None:
                fresh = workbench.build_demo_bundle(corpus, retriever=args.retriever)
                workbench.load_verified_comparison_metrics(
                    args.comparison_report,
                    expected_candidate_sha256=str(fresh["retrieval"]["candidate_sha256"]),
                    expected_corpus_sha256=args.expected_corpus_sha256,
                    expected_labels_sha256=args.expected_labels_sha256,
                )
            return check_source_artifacts(corpus, args.retriever)
        if args.output_dir is not None:
            manifest = workbench.build_release_dir(
                args.output_dir,
                corpus,
                retriever=args.retriever,
                comparison_report=args.comparison_report,
                expected_corpus_sha256=args.expected_corpus_sha256,
                expected_labels_sha256=args.expected_labels_sha256,
            )
            print(json.dumps({
                "status": "built",
                "output_dir": str(args.output_dir),
                "synthetic_only": manifest["synthetic_only"],
                "case_count": manifest["bundle"]["case_count"],
                "evaluation_status": manifest["evaluation_metrics"]["status"],
                "files": [entry["path"] for entry in manifest["files"]],
            }, ensure_ascii=True))
            return 0
        manifest = workbench.write_source_release(
            corpus_path=corpus,
            retriever=args.retriever,
            comparison_report=args.comparison_report,
            expected_corpus_sha256=args.expected_corpus_sha256,
            expected_labels_sha256=args.expected_labels_sha256,
        )
        print(json.dumps({
            "status": "updated",
            "synthetic_only": manifest["synthetic_only"],
            "case_count": manifest["bundle"]["case_count"],
            "evaluation_status": manifest["evaluation_metrics"]["status"],
            "files": [entry["path"] for entry in manifest["files"]],
        }, ensure_ascii=True))
        return 0
    except (OSError, ValueError) as exc:
        print(f"工作台静态资源生成失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
