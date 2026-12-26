"""python -m issuelens"""
import argparse
import csv
import json
import os
import signal
import sys
import threading
from pathlib import Path

from . import config
from .config import PROJECT_ROOT
from .data_io import InputValidationError
from .pipeline import PipelineError


class _TerminationRequested(Exception):
    """SIGTERM 处理器请求主线程安全退出 serve_forever（不在服务线程调用 shutdown）。"""


# 固定、无输入、单行 JSON：仅由真实 SIGTERM 处理分支写入 stderr，供 Docker 门禁
# 在 stop 前确认尚未出现、stop 后确认出现；任何请求/响应字段都不会进入该标记。
SIGTERM_HANDLED_MARKER_BYTES = b'{"event":"shutdown_signal","signal":"SIGTERM"}\n'


def _handle_sigterm(signum, _frame) -> None:
    try:
        os.write(2, SIGTERM_HANDLED_MARKER_BYTES)
    except OSError:
        pass
    raise _TerminationRequested(signum)


def _install_sigterm_handler() -> dict:
    """在主线程安装 SIGTERM 处理器；返回旧处理器映射以便退出时恢复。"""
    if threading.current_thread() is not threading.main_thread():
        return {}
    try:
        previous = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (AttributeError, OSError, ValueError):
        return {}
    return {signal.SIGTERM: previous}


def _restore_signal_handlers(previous: dict) -> None:
    for signum, handler in previous.items():
        try:
            signal.signal(signum, handler)
        except (AttributeError, OSError, ValueError):
            pass


def _configure_stdio() -> None:
    """在 Windows PowerShell 管道下固定 UTF-8 且不因字符集抛错。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):
            pass


def _write_json_file(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _add_real_options(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument(
        "--real",
        action="store_true",
        help="附加本地 data/processed 快照上的真实分区基线指标（需要已运行 build）",
    )
    cmd.add_argument(
        "--real-split",
        choices=("train", "validation"),
        default="validation",
        help="真实快照评测分区，默认 validation",
    )


def _add_storage_options(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="数据目录（含 processed/reports.jsonl）；默认当前目录 data/ 或 ISSUELENS_DATA_DIR",
    )
    cmd.add_argument(
        "--fixtures-dir",
        type=Path,
        default=None,
        help=(
            "夹具目录（含 corpus.jsonl/suite.jsonl/gate_policy.json）；"
            "默认当前目录 benchmarks/ 或 ISSUELENS_FIXTURES_DIR，安装版回退 wheel 内置夹具"
        ),
    )


def _add_review_options(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument(
        "--input",
        type=Path,
        default=None,
        help="人工复核 JSONL；默认夹具目录下 human_review_fixture.jsonl",
    )
    cmd.add_argument(
        "--corpus",
        type=Path,
        default=None,
        help="用于版本哈希、cutoff 与可见性校验的语料；默认夹具目录下 corpus.jsonl",
    )
    cmd.add_argument(
        "--fixtures-dir",
        type=Path,
        default=None,
        help="夹具目录（含 corpus.jsonl 与 human_review_fixture.jsonl）；默认当前目录 benchmarks/ 或打包夹具",
    )
    cmd.add_argument(
        "--retriever",
        choices=("stage2", "bm25"),
        default="stage2",
        help="版本哈希绑定的检索器：stage2 为默认 qtf_char_tb_rrf_eq，bm25 为回退基线",
    )


def _resolve_corpus(args) -> Path:
    data_override = getattr(args, "data_dir", None)

    def _checked(candidate: Path) -> Path:
        config.reject_private_path(candidate, data_dir=data_override)
        return candidate

    if getattr(args, "corpus", None) is not None:
        return _checked(Path(args.corpus))
    if data_override is not None:
        raw_data = config._reject_private_raw_override(data_override, label="--data-dir")
        if os.path.lexists(raw_data):
            config.reject_reparse_ancestors(raw_data, label="--data-dir ")
        candidate = _checked(raw_data / "processed" / "reports.jsonl")
        if not candidate.is_file():
            raise ValueError("未找到语料（--data-dir 应包含 processed/reports.jsonl）")
        return candidate
    env_data = os.environ.get(config.ENV_DATA_DIR)
    if env_data:
        raw_data = config._reject_private_raw_override(env_data, label=config.ENV_DATA_DIR)
        if os.path.lexists(raw_data):
            config.reject_reparse_ancestors(raw_data, label=config.ENV_DATA_DIR)
        candidate = _checked(raw_data / "processed" / "reports.jsonl")
        if not candidate.is_file():
            raise ValueError("未找到语料（请检查 ISSUELENS_DATA_DIR 是否包含 processed/reports.jsonl）")
        return candidate
    fixtures_override = getattr(args, "fixtures_dir", None)
    if fixtures_override is not None:
        raw_fixtures = config._reject_private_raw_override(fixtures_override, label="--fixtures-dir")
        if os.path.lexists(raw_fixtures):
            config.reject_reparse_ancestors(raw_fixtures, label="--fixtures-dir ")
        candidate = _checked(raw_fixtures / "corpus.jsonl")
        if candidate.is_file():
            return candidate
        raise ValueError("未找到夹具语料（--fixtures-dir 应包含 corpus.jsonl）")
    default_candidate = Path.cwd() / "data" / "processed" / "reports.jsonl"
    if default_candidate.is_file():
        return _checked(default_candidate)
    project_candidate = PROJECT_ROOT / "data" / "processed" / "reports.jsonl"
    if project_candidate.is_file():
        return _checked(project_candidate)
    raise ValueError(
        "未找到默认语料；请使用 --data-dir（含 processed/reports.jsonl）、--corpus 或 "
        "ISSUELENS_DATA_DIR。若只想用合成夹具，可加 --fixtures-dir <fixtures> 或 --corpus <corpus.jsonl>"
    )


def main(argv=None):
    _configure_stdio()
    cli = argparse.ArgumentParser(description="IssueLens · Firefox 工单时间回放与检索基准")
    commands = cli.add_subparsers(dest="action", required=True)
    fetch = commands.add_parser("fetch", help="校验原始文件，指定 --download 可下载缺失文件")
    build_cmd = commands.add_parser("build", help="离线重建所有派生数据")
    for cmd in (fetch, build_cmd):
        cmd.add_argument("--raw-dir", type=Path, default=PROJECT_ROOT / "data/raw")
    fetch.add_argument("--download", action="store_true")
    replay = commands.add_parser("replay", help="查看当时可见的工单数量和指定 ID")
    replay.add_argument("query_id")
    replay.add_argument("--check", nargs="+", default=[], metavar="ID")
    replay.add_argument("--corpus", type=Path, default=None)
    _add_storage_options(replay)

    bench = commands.add_parser("bench", help="运行可复跑检索基准并输出 JSON 报告")
    bench.add_argument(
        "--variant",
        choices=("reference", "shrunk_pool"),
        default="reference",
        help="reference 为参考基线；shrunk_pool 为故意缩小候选池的故障版本",
    )
    bench.add_argument("--output", type=Path, default=None, help="可选：同时写入 JSON 报告文件")
    _add_real_options(bench)
    _add_storage_options(bench)

    compare = commands.add_parser("compare", help="验证集逐查询配对比较与 95%% CI")
    compare.add_argument("--candidate-rankings", type=Path, help="候选排序 JSON，省略时用 BM25 自比")
    compare.add_argument("--output", type=Path, help="同时将聚合比较报告写入文件")
    _add_storage_options(compare)

    holdout = commands.add_parser("final-holdout", help="冻结候选模型和策略后的最终留出集评估")
    holdout.add_argument("--candidate-rankings", type=Path, required=True)
    holdout.add_argument("--frozen-candidate-sha256", required=True, help="候选模型与策略清单预先冻结的 SHA-256")
    holdout.add_argument("--output", type=Path, help="同时将聚合最终报告写入文件")
    _add_storage_options(holdout)

    gate = commands.add_parser("gate", help="运行发布门禁；默认自检参考通过且故障版本被拦截")
    gate.add_argument(
        "--variant",
        choices=("reference", "shrunk_pool"),
        default=None,
        help="只评估指定变体（shrunk_pool 预期返回 1）",
    )
    gate.add_argument("--report", type=Path, default=None, help="评估已有的 bench JSON 报告")
    gate.add_argument(
        "--no-probe",
        action="store_true",
        help="只运行参考版本门禁，不运行缩小候选池的回退探针",
    )
    gate.add_argument("--output", type=Path, default=None, help="可选：同时写入门禁结果文件")
    _add_real_options(gate)
    _add_storage_options(gate)

    query = commands.add_parser("query", help="对处理后的语料执行一次时间回放检索查询")
    query.add_argument("query_id")
    query.add_argument("--top-k", type=int, default=None, dest="top_k")
    query.add_argument("--corpus", type=Path, default=None)
    _add_storage_options(query)
    query.add_argument("--no-text", action="store_true", help="只返回 ID 与分数，不返回标题和正文")
    query.add_argument(
        "--retriever",
        choices=("stage2", "bm25"),
        default="stage2",
        help="检索器：stage2 为通过验证的 BM25F+字符 n-gram RRF 融合，bm25 为回退基线",
    )

    search = commands.add_parser("search", help="对新工单文本按显式 UTC cutoff 执行一次 triage 检索")
    search.add_argument("--title", required=True, help="新工单标题")
    search.add_argument("--body", default="", help="新工单正文（可选，默认空）")
    search.add_argument("--cutoff", required=True, help="必填，ISO 8601 UTC 截止时间，如 2024-01-01T00:00:00Z")
    search.add_argument("--top-k", type=int, default=None, dest="top_k")
    search.add_argument("--include-evidence", action="store_true", help="附加最小证据（标题与正文片段）")
    search.add_argument("--corpus", type=Path, default=None)
    _add_storage_options(search)
    search.add_argument(
        "--retriever",
        choices=("stage2", "bm25"),
        default="stage2",
        help="检索器：stage2 为通过验证的 BM25F+字符 n-gram RRF 融合，bm25 为回退基线",
    )

    serve = commands.add_parser("serve", help="启动本地只读 HTTP 查询与 triage 检索 API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--corpus", type=Path, default=None)
    _add_storage_options(serve)
    serve.add_argument("--top-k", type=int, default=None, dest="top_k")
    serve.add_argument(
        "--retriever",
        choices=("stage2", "bm25"),
        default="stage2",
        help="检索器：stage2 为通过验证的 BM25F+字符 n-gram RRF 融合，bm25 为回退基线",
    )
    serve.add_argument(
        "--no-access-log",
        action="store_true",
        help="关闭 stderr 访问日志（默认只记录方法/路径/状态码，不记录正文或标签）",
    )

    workbench = commands.add_parser(
        "workbench",
        help="启动第一阶段用户工作台（本机同源 live，默认只挂载合成夹具并支持自由输入）",
    )
    workbench.add_argument("--host", default="127.0.0.1")
    workbench.add_argument("--port", type=int, default=8765)
    workbench.add_argument(
        "--local-reviews", action="store_true",
        help="启用本机复核历史与本地数据集导入（仅回环；SQLite 与导入数据集保存在本机应用数据目录）",
    )
    workbench.add_argument(
        "--fixtures-dir",
        type=Path,
        default=None,
        help="合成夹具目录（含 corpus.jsonl）；默认当前目录 benchmarks/ 或 wheel 内置夹具",
    )
    workbench.add_argument(
        "--dataset",
        type=Path,
        default=None,
        help="本机自有历史工单文件（.jsonl/.json/.csv，字段 id/created_utc/title/body）；不可与 --fixtures-dir 同用，不进入公开静态包",
    )
    workbench.add_argument(
        "--retriever",
        choices=("stage2", "bm25"),
        default="stage2",
        help="检索器：stage2 为默认 qtf_char_tb_rrf_eq，bm25 为回退基线",
    )
    workbench.add_argument(
        "--no-access-log",
        action="store_true",
        help="关闭 stderr 访问日志（默认只记录方法/固定路由模板与状态码）",
    )

    bench_api = commands.add_parser(
        "bench-api",
        help="本地回环 HTTP 服务端到端 P50/P95 与吞吐可复跑测量（结果随本机环境变化）",
    )
    bench_api.add_argument("--corpus", type=Path, default=None)
    _add_storage_options(bench_api)
    bench_api.add_argument("--retriever", choices=("stage2", "bm25"), default="stage2")
    bench_api.add_argument("--mode", choices=("search", "query", "mixed"), default="search")
    bench_api.add_argument("--requests", type=int, default=100, dest="requests_count")
    bench_api.add_argument("--warmup", type=int, default=10)
    bench_api.add_argument("--concurrency", type=int, default=1)
    bench_api.add_argument("--top-k", type=int, default=5, dest="top_k")
    bench_api.add_argument("--include-evidence", action="store_true")
    bench_api.add_argument("--output", type=Path, default=None)

    review_eval = commands.add_parser(
        "review-eval",
        help="校验并离线评估脱敏人工复核 JSONL（只读，输出分层指标与结果哈希）",
    )
    _add_review_options(review_eval)
    review_eval.add_argument("--output", type=Path, default=None, help="可选：同时写入评估报告文件")

    review_validate = commands.add_parser(
        "review-validate",
        aliases=("review-import",),
        help="仅校验人工复核 JSONL 的导入契约（只读，不写回任何数据）",
    )
    _add_review_options(review_validate)

    err_analysis = commands.add_parser(
        "error-analysis",
        help="基于 validation/train 可用 qrels 与检索结果执行只读离线错误分析（禁止读取 holdout）",
    )
    err_analysis.add_argument(
        "--split",
        choices=("validation", "train", "both"),
        default="validation",
        help="分析分区：仅支持 validation、train 或 both，禁止 holdout",
    )
    err_analysis.add_argument(
        "--retriever",
        choices=("stage2", "bm25"),
        default="stage2",
        help="检索器：stage2 为默认 qtf_char_tb_rrf_eq，bm25 为回退基线",
    )
    err_analysis.add_argument("--corpus", type=Path, default=None)
    err_analysis.add_argument("--qrels-dir", type=Path, default=None)
    _add_storage_options(err_analysis)
    err_analysis.add_argument(
        "--rankings",
        type=Path,
        default=None,
        help="可选：复用已有 issuelens-candidate-rankings/v1 排序文件（仅单分区）",
    )
    err_analysis.add_argument(
        "--review-input",
        type=Path,
        default=None,
        help="可选：人工复核 JSONL；若为合成夹具或未提供，真实人工状态仍标注 unavailable",
    )
    err_analysis.add_argument(
        "--depth",
        type=int,
        default=100,
        help="实时打分时用于 miss 深度诊断的检索深度（默认 100，官方主指标仍为 top-20）",
    )
    err_analysis.add_argument("--output", type=Path, default=None, help="可选：写入可复跑 JSON 报告")
    err_analysis.add_argument("--markdown", type=Path, default=None, help="可选：写入脱敏 Markdown 报告")

    args = cli.parse_args(argv)
    try:
        exit_code = 0
        if args.action == "fetch":
            from .fetch import fetch_raw
            out = fetch_raw(args.raw_dir, allow_download=args.download)["files"]
        elif args.action == "build":
            from .build import build
            m = build(PROJECT_ROOT, args.raw_dir)
            p = m["post_clean"]
            out = {"reports": p["report_counts"]["usable_reports"],
                   "queries": {k: v["usable_queries"] for k, v in p["edge_counts"]["splits"].items()},
                   "reference_mismatches": m["reference_checks"]["mismatch_count"]}
        elif args.action == "replay":
            from .replay import ReplayCorpus
            corpus = ReplayCorpus.from_reports_jsonl(_resolve_corpus(args))
            out = corpus.query_meta(args.query_id)
            out["visible"] = {t: corpus.is_visible(args.query_id, t) for t in args.check}
        elif args.action == "bench":
            from . import benchmark
            fixtures = config.resolve_fixtures_dir(args.fixtures_dir)
            data_root = config.resolve_data_dir(args.data_dir)
            out = benchmark.run_benchmark(
                variant=args.variant,
                real=args.real,
                real_split=args.real_split,
                fixtures_dir=fixtures,
                snapshot_corpus=data_root / "processed" / "reports.jsonl",
                snapshot_qrels=data_root / "private" / "qrels",
            )
            if args.output is not None:
                _write_json_file(args.output, out)
        elif args.action in {"compare", "final-holdout"}:
            from .comparison import compare
            fixtures = config.resolve_fixtures_dir(args.fixtures_dir)
            data_root = config.resolve_data_dir(args.data_dir)
            out = compare(
                corpus_path=data_root / "processed" / "reports.jsonl",
                qrels_dir=data_root / "private" / "qrels",
                protocol_path=fixtures / "comparison_protocol.json",
                candidate_path=args.candidate_rankings,
                frozen_candidate_sha256=getattr(args, "frozen_candidate_sha256", None),
            )
            if args.output is not None:
                _write_json_file(args.output, out)
        elif args.action == "gate":
            from . import gate as gate_module
            fixtures = config.resolve_fixtures_dir(args.fixtures_dir)
            data_root = config.resolve_data_dir(args.data_dir)
            policy_path = fixtures / "gate_policy.json"
            snapshot_corpus = data_root / "processed" / "reports.jsonl"
            snapshot_qrels = data_root / "private" / "qrels"
            if args.report is not None:
                if args.variant is not None or args.real or args.no_probe:
                    raise ValueError("--report 不能与 --variant/--real/--no-probe 同时使用")
                report = json.loads(Path(args.report).read_text(encoding="utf-8"))
                policy = gate_module.load_policy(policy_path)
                result = gate_module.evaluate_gate(
                    report,
                    policy,
                    fixtures_dir=fixtures,
                    snapshot_corpus=snapshot_corpus,
                    snapshot_qrels=snapshot_qrels,
                )
                out = {"passed": result["passed"], "gate": result}
                exit_code = 0 if result["passed"] else 1
            elif args.variant is not None:
                if args.real:
                    raise ValueError("--variant 不能与 --real 同时使用")
                res = gate_module.run_gate(
                    variant=args.variant,
                    fixtures_dir=fixtures,
                    policy_path=policy_path,
                    snapshot_corpus=snapshot_corpus,
                    snapshot_qrels=snapshot_qrels,
                )
                out = {
                    "passed": res["gate"]["passed"],
                    "variant": args.variant,
                    "gate": res["gate"],
                    "summary": res["report"]["summary"],
                }
                exit_code = 0 if res["gate"]["passed"] else 1
            elif args.no_probe:
                res = gate_module.run_gate(
                    real=args.real,
                    real_split=args.real_split,
                    fixtures_dir=fixtures,
                    policy_path=policy_path,
                    snapshot_corpus=snapshot_corpus,
                    snapshot_qrels=snapshot_qrels,
                )
                out = {"passed": res["gate"]["passed"], "gate": res["gate"],
                       "summary": res["report"]["summary"]}
                exit_code = 0 if res["gate"]["passed"] else 1
            else:
                out = gate_module.run_gate_selftest(
                    real=args.real,
                    real_split=args.real_split,
                    fixtures_dir=fixtures,
                    policy_path=policy_path,
                    snapshot_corpus=snapshot_corpus,
                    snapshot_qrels=snapshot_qrels,
                )
                exit_code = 0 if out["passed"] else 1
            if args.output is not None:
                _write_json_file(args.output, out)
        elif args.action == "query":
            from .api import RetrievalService
            corpus_path = _resolve_corpus(args)
            service = RetrievalService.from_corpus_path(corpus_path, retriever=args.retriever)
            out = service.query(args.query_id, top_k=args.top_k, include_text=not args.no_text)
        elif args.action == "search":
            from .api import RetrievalService
            corpus_path = _resolve_corpus(args)
            service = RetrievalService.from_corpus_path(corpus_path, retriever=args.retriever)
            out = service.search(
                args.title,
                args.body,
                cutoff=args.cutoff,
                top_k=args.top_k,
                include_evidence=args.include_evidence,
            )
        elif args.action == "bench-api":
            from .api import run_api_benchmark
            corpus_path = _resolve_corpus(args)
            out = run_api_benchmark(
                corpus_path=corpus_path,
                retriever=args.retriever,
                mode=args.mode,
                requests_count=args.requests_count,
                warmup=args.warmup,
                concurrency=args.concurrency,
                top_k=args.top_k,
                include_evidence=args.include_evidence,
            )
            if args.output is not None:
                _write_json_file(args.output, out)
        elif args.action in {"review-validate", "review-import", "review-eval"}:
            from . import review
            if args.fixtures_dir is not None:
                raw_fixtures = Path(args.fixtures_dir).expanduser()
                config.reject_reparse_ancestors(raw_fixtures, label="--fixtures-dir ")
                config.reject_private_path(raw_fixtures)
                fixtures = raw_fixtures
            else:
                fixtures = config.resolve_fixtures_dir(None)
            input_path = (
                Path(args.input).expanduser()
                if args.input is not None
                else fixtures / review.DEFAULT_FIXTURE_NAME
            )
            corpus_path = (
                Path(args.corpus).expanduser()
                if args.corpus is not None
                else fixtures / "corpus.jsonl"
            )
            config.reject_reparse_ancestors(input_path, label="人工复核")
            config.reject_reparse_ancestors(corpus_path, label="校验语料")
            config.reject_private_path(input_path)
            config.reject_private_path(corpus_path)
            if args.action == "review-eval":
                out = review.evaluate_review_file(
                    input_path, corpus_path=corpus_path, retriever=args.retriever
                )
                if args.output is not None:
                    _write_json_file(args.output, out)
            else:
                out = review.validate_review_file(
                    input_path, corpus_path=corpus_path, retriever=args.retriever
                )
        elif args.action == "error-analysis":
            from . import error_analysis
            raw_data_dir = (
                Path(args.data_dir).expanduser() if args.data_dir is not None else None
            )
            if raw_data_dir is not None:
                config.reject_reparse_ancestors(raw_data_dir, label="--data-dir ")
                config.reject_private_path(raw_data_dir, data_dir=raw_data_dir)
                raw_data_root = raw_data_dir
            else:
                env_data = os.environ.get(config.ENV_DATA_DIR)
                if env_data:
                    raw_data_root = Path(env_data).expanduser()
                    config.reject_reparse_ancestors(raw_data_root, label=config.ENV_DATA_DIR)
                    config.reject_private_path(raw_data_root, data_dir=raw_data_root)
                else:
                    raw_data_root = config.resolve_data_dir(None)
            if args.fixtures_dir is not None:
                raw_fixtures = Path(args.fixtures_dir).expanduser()
                config.reject_reparse_ancestors(raw_fixtures, label="--fixtures-dir ")
                config.reject_private_path(raw_fixtures, data_dir=raw_data_root)
                protocol_path = raw_fixtures / "comparison_protocol.json"
            else:
                protocol_path = config.resolve_fixtures_dir(None) / "comparison_protocol.json"
            if args.corpus is not None:
                corpus_path = Path(args.corpus).expanduser()
                config.reject_reparse_ancestors(corpus_path, label="语料")
                config.reject_private_path(corpus_path, data_dir=raw_data_root)
            else:
                corpus_path = raw_data_root / "processed" / "reports.jsonl"
                config.reject_reparse_ancestors(corpus_path, label="语料")
                config.reject_private_path(corpus_path, data_dir=raw_data_root)
            qrels_dir = (
                Path(args.qrels_dir).expanduser()
                if args.qrels_dir is not None
                else raw_data_root / "private" / "qrels"
            )
            splits = ("validation", "train") if args.split == "both" else (args.split,)
            out = error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                splits=splits,
                retriever=args.retriever,
                data_dir=raw_data_dir,
                protocol_path=protocol_path,
                rankings_path=args.rankings,
                review_input=args.review_input,
                depth=args.depth,
            )
            if args.output is not None:
                _write_json_file(args.output, out)
            if args.markdown is not None:
                md_path = Path(args.markdown)
                md_path.parent.mkdir(parents=True, exist_ok=True)
                md_path.write_text(
                    error_analysis.render_markdown(out),
                    encoding="utf-8",
                    newline="\n",
                )
        elif args.action == "workbench":
            from .api import create_server
            from . import local_datasets
            from .workbench import default_fixture_corpus
            from .workbench_reviews import default_path as review_path

            def _access_log(event: dict) -> None:
                print(json.dumps(event, ensure_ascii=True, separators=(",", ":")), file=sys.stderr, flush=True)

            previous_handlers = _install_sigterm_handler()
            server = None
            try:
                if args.dataset is not None and args.fixtures_dir is not None:
                    raise ValueError("--dataset 与 --fixtures-dir 不能同时使用")
                dataset_name = None
                review_file = review_path() if args.local_reviews else None
                if args.dataset is not None:
                    parsed = local_datasets.parse_dataset_file(args.dataset)
                    datasets_root = (
                        review_file.parent / "datasets"
                        if review_file is not None
                        else local_datasets.default_dir()
                    )
                    corpus_path, meta = local_datasets.store_dataset(parsed, datasets_root)
                    dataset_name = meta["dataset_name"]
                else:
                    fixtures = config.resolve_fixtures_dir(args.fixtures_dir)
                    config.reject_private_path(fixtures)
                    corpus_path = default_fixture_corpus()
                    if args.fixtures_dir is not None:
                        corpus_path = fixtures / "corpus.jsonl"
                        config.reject_private_path(corpus_path)
                        if not corpus_path.is_file():
                            raise ValueError("未找到合成夹具语料（--fixtures-dir 应包含 corpus.jsonl）")
                server = create_server(
                    corpus_path=corpus_path,
                    host=args.host,
                    port=args.port,
                    retriever=args.retriever,
                    access_log=None if args.no_access_log else _access_log,
                    review_path=review_file,
                    dataset_name=dataset_name,
                )
                host, port = server.server_address[:2]
                source_meta = server.query_service.source_metadata()
                synthetic = source_meta["synthetic"]
                if synthetic:
                    warning = "仅挂载 canonical 合成夹具的本机工作台；无鉴权、无 TLS；请只绑定回环地址"
                elif args.local_reviews:
                    warning = (
                        "挂载本机自有工单数据集（非公开演示）；复核与当前数据集绑定并保存在本机 SQLite；"
                        "无鉴权、无 TLS；请只绑定回环地址"
                    )
                else:
                    warning = (
                        "挂载非 canonical 自定义语料的本机工作台（非公开演示）；无鉴权、无 TLS；"
                        "请只绑定回环地址；复核仅页内、不保存、不导出"
                    )
                endpoints = [
                    "GET /",
                    "GET /<static assets>",
                    "GET /health",
                    "GET /ready",
                    "POST /search",
                ]
                if args.local_reviews:
                    endpoints += [
                        "GET /workbench/reviews",
                        "POST /workbench/reviews",
                        "GET /workbench/datasets",
                        "POST /workbench/dataset",
                        "POST /workbench/dataset/select",
                    ]
                print(json.dumps({
                    "status": "serving",
                    "service": "issuelens-query",
                    "mode": "workbench",
                    "fixtures_only": synthetic,
                    "local_reviews": args.local_reviews,
                    **source_meta,
                    "host": host,
                    "port": port,
                    "reports": server.query_service.reports,
                    "retriever": server.query_service.retriever,
                    "retrieval_version": server.query_service.retrieval_version,
                    "retrieval_sha256": server.query_service.retrieval_sha256,
                    "retrieval_config": server.query_service.retrieval_metadata(),
                    "dataset": server.query_service.dataset_info(),
                    "endpoints": endpoints,
                    "warning": warning,
                }, ensure_ascii=True), flush=True)
                server.serve_forever()
            except (_TerminationRequested, KeyboardInterrupt):
                pass
            finally:
                if server is not None:
                    server.server_close()
                _restore_signal_handlers(previous_handlers)
            return 0
        elif args.action == "serve":
            from .api import create_server

            def _access_log(event: dict) -> None:
                print(json.dumps(event, ensure_ascii=True, separators=(",", ":")), file=sys.stderr, flush=True)

            previous_handlers = _install_sigterm_handler()
            server = None
            try:
                corpus_path = _resolve_corpus(args)
                server = create_server(
                    corpus_path=corpus_path,
                    host=args.host,
                    port=args.port,
                    top_k=args.top_k,
                    retriever=args.retriever,
                    access_log=None if args.no_access_log else _access_log,
                )
                host, port = server.server_address[:2]
                source_meta = server.query_service.source_metadata()
                print(json.dumps({
                    "status": "serving",
                    "service": "issuelens-query",
                    **source_meta,
                    "host": host,
                    "port": port,
                    "reports": server.query_service.reports,
                    "retriever": server.query_service.retriever,
                    "retrieval_version": server.query_service.retrieval_version,
                    "retrieval_sha256": server.query_service.retrieval_sha256,
                    "retrieval_config": server.query_service.retrieval_metadata(),
                    "endpoints": [
                        "GET /health",
                        "GET /ready",
                        "GET /query/<query_id>",
                        "POST /query",
                        "POST /search",
                    ],
                    "warning": "只读本地服务，无鉴权、无 TLS；请只绑定回环地址供本机使用",
                }, ensure_ascii=True), flush=True)
                server.serve_forever()
            except (_TerminationRequested, KeyboardInterrupt):
                # SIGTERM/SIGINT 由主线程异常中断 serve_forever，finally 中安全关闭监听；
                # 不调用 server.shutdown()，避免在 serve_forever 线程上等待自身而自锁。
                pass
            finally:
                if server is not None:
                    server.server_close()
                _restore_signal_handlers(previous_handlers)
            return 0
        else:
            raise ValueError(f"未知命令：{args.action}")
        # ASCII 转义输出在任何 Windows 代码页下都能被 PowerShell 正确解析。
        print(json.dumps(out, indent=2, ensure_ascii=True))
        return exit_code
    except (OSError, KeyError, ValueError, InputValidationError, PipelineError, csv.Error) as exc:
        print(f"IssueLens 执行失败，{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
