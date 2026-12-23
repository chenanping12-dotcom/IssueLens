"""IssueLens / Stage 1 集中配置。

所有暂定业务规则与清洗规则都放在本文件。修改前请阅读旁边的
TODO(HUMAN) 与「改动影响」。本文件不读取任何工单文本。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent

# 数据与夹具目录可显式覆盖：命令行 --data-dir / --fixtures-dir 优先于环境变量；
# 未提供时依次看当前工作目录、源码仓库根目录，夹具最后回退到 wheel 内打包副本。
ENV_DATA_DIR = "ISSUELENS_DATA_DIR"
ENV_FIXTURES_DIR = "ISSUELENS_FIXTURES_DIR"
_FIXTURE_REQUIRED_FILES = ("corpus.jsonl", "suite.jsonl", "gate_policy.json")


def is_reparse_or_link(path: Path) -> bool:
    """判断路径节点是否为 symlink、Windows junction 或 reparse point。"""
    try:
        st = os.lstat(path)
    except OSError:
        raise ValueError("无法检查文件路径安全性（I/O 错误）") from None
    if stat.S_ISLNK(st.st_mode):
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None and is_junction(path):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and (attrs & reparse_flag))


def reject_reparse_ancestors(
    path: object,
    *,
    label: str = "文件",
    reject_dotdot: bool = True,
) -> Path:
    """在解析任何别名前检查调用方原始路径的每个祖先节点，拒绝 symlink/junction/reparse。

    说明：Windows 句柄校验（GetFinalPathNameByHandleW / GetFileInformationByHandle /
    samestat）与 POSIX O_NOFOLLOW 只保护最终打开对象及打开前词法检查，无法对具备特权的
    并发本地攻击者提供“祖先目录永不被替换”的内核级保证；本校验明确限定于可信本地目录，
    并主动拒绝可疑别名、重解析点与目录逃逸。
    """
    raw_text = os.fspath(Path(str(path)).expanduser())
    raw_path = Path(raw_text)
    if not os.path.lexists(raw_path):
        raise ValueError(f"未找到{label}文件")
    if raw_path.is_absolute():
        checked_raw = Path(raw_path.anchor)
        parts = raw_path.parts[1:]
    else:
        checked_raw = Path.cwd()
        parts = raw_path.parts
    if is_reparse_or_link(checked_raw):
        raise ValueError(f"{label}路径或其祖先目录不允许使用符号链接或重解析点")
    for part in parts:
        if reject_dotdot and part == "..":
            raise ValueError(f"{label}路径不允许包含上级目录跳转")
        checked_raw = checked_raw / part
        if is_reparse_or_link(checked_raw):
            raise ValueError(f"{label}路径或其祖先目录不允许使用符号链接或重解析点")
    cur = Path(os.path.abspath(raw_text))
    for node in (cur, *cur.parents):
        if is_reparse_or_link(node):
            raise ValueError(f"{label}路径或其祖先目录不允许使用符号链接或重解析点")
    try:
        resolved = cur.resolve(strict=True)
    except OSError:
        raise ValueError(f"无法解析{label}路径（I/O 错误）") from None
    if os.path.normcase(os.fspath(resolved)) != os.path.normcase(os.fspath(cur)):
        raise ValueError(f"{label}路径存在目录重映射或逃逸")
    return cur


def _verify_windows_handle(fd: int, expected_path: Path, *, label: str) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    handle = msvcrt.get_osfhandle(fd)
    kernel32 = ctypes.windll.kernel32

    class _ByHandleInfo(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    info = _ByHandleInfo()
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleInfo),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    if not kernel32.GetFileInformationByHandle(wintypes.HANDLE(handle), ctypes.byref(info)):
        raise ValueError(f"无法核验{label}文件句柄属性")
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if reparse_flag and (info.dwFileAttributes & reparse_flag):
        raise ValueError(f"{label}文件句柄指向重解析点")

    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    buf = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetFinalPathNameByHandleW(wintypes.HANDLE(handle), buf, len(buf), 0)
    if length == 0 or length >= len(buf):
        raise ValueError(f"无法解析{label}文件句柄最终路径")
    final_path = buf.value
    if final_path.startswith("\\\\?\\UNC\\"):
        final_path = "\\\\" + final_path[8:]
    elif final_path.startswith("\\\\?\\"):
        final_path = final_path[4:]
    if os.path.normcase(final_path) != os.path.normcase(os.fspath(expected_path)):
        raise ValueError(f"{label}文件句柄路径在打开时发生变化")


def read_regular_file_bytes(
    path: object,
    *,
    label: str = "文件",
    reject_reparse: bool = True,
) -> bytes:
    """安全单次打开并读取常规文件字节；绑定检查与已打开句柄，I/O 错误不回显绝对路径。"""
    candidate = Path(str(path)).expanduser()
    fd = -1
    try:
        if reject_reparse:
            candidate = reject_reparse_ancestors(candidate, label=label)
        elif not os.path.lexists(candidate):
            raise ValueError(f"未找到{label}文件")
        lstat_before = os.lstat(candidate)
        if not stat.S_ISREG(lstat_before.st_mode):
            raise ValueError(f"{label}不是常规文件")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(candidate, flags)
        fstat_after = os.fstat(fd)
        if not stat.S_ISREG(fstat_after.st_mode):
            raise ValueError(f"{label}不是常规文件")
        if not os.path.samestat(lstat_before, fstat_after):
            raise ValueError(f"{label}在打开期间发生变更")
        if os.name == "nt":
            _verify_windows_handle(fd, candidate, label=label)
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return stream.read()
    except ValueError:
        raise
    except OSError:
        raise ValueError(f"无法读取{label}文件（I/O 错误）") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _reject_private_raw_override(raw_value: object, *, label: str) -> Path:
    """在任何 resolve/is_file 前检查调用方原始路径的 private 段、.. 跳转与已有祖先重解析点。"""
    raw_text = str(raw_value)
    if any(part.casefold() == "private" for part in raw_text.replace("\\", "/").split("/")):
        raise ValueError(f"{label}不允许指向 private 目录")
    raw = Path(raw_text).expanduser()
    if raw.is_absolute():
        checked = Path(raw.anchor)
        parts = raw.parts[1:]
    else:
        checked = Path.cwd()
        parts = raw.parts
    if os.path.lexists(checked) and is_reparse_or_link(checked):
        raise ValueError(f"{label}路径或其祖先目录不允许使用符号链接或重解析点")
    for part in parts:
        if part == "..":
            raise ValueError(f"{label}路径不允许包含上级目录跳转")
        checked = checked / part
        if os.path.lexists(checked) and is_reparse_or_link(checked):
            raise ValueError(f"{label}路径或其祖先目录不允许使用符号链接或重解析点")
    return raw


def resolve_data_dir(override: object | None = None) -> Path:
    """返回私有/处理后数据所在目录；先对原始路径做 private/reparse 校验再解析。"""
    if override is not None:
        raw = _reject_private_raw_override(override, label="--data-dir")
        return raw.resolve()
    env_value = os.environ.get(ENV_DATA_DIR)
    if env_value:
        raw = _reject_private_raw_override(env_value, label=ENV_DATA_DIR)
        return raw.resolve()
    for candidate in (Path.cwd() / "data", PROJECT_ROOT / "data"):
        if candidate.is_dir():
            return candidate.resolve()
    return (Path.cwd() / "data").resolve()


def resolve_fixtures_dir(override: object | None = None) -> Path:
    """返回合成基准夹具目录；先对原始路径做 private/reparse 校验再解析。"""
    if override is not None:
        raw = _reject_private_raw_override(override, label="--fixtures-dir")
        return raw.resolve()
    env_value = os.environ.get(ENV_FIXTURES_DIR)
    if env_value:
        raw = _reject_private_raw_override(env_value, label=ENV_FIXTURES_DIR)
        return raw.resolve()
    for candidate in (Path.cwd() / "benchmarks", PROJECT_ROOT / "benchmarks"):
        if all((candidate / name).is_file() for name in _FIXTURE_REQUIRED_FILES):
            return candidate.resolve()
    bundled = PACKAGE_DIR / "resources" / "benchmarks"
    if bundled.is_dir():
        return bundled.resolve()
    return (PROJECT_ROOT / "benchmarks").resolve()


def data_dir() -> Path:
    return resolve_data_dir()


def fixtures_dir() -> Path:
    return resolve_fixtures_dir()


def reject_private_path(path: object, *, data_dir: object | None = None) -> None:
    """在加载语料前用规范化/解析后的路径拒绝任何 private 目录。

    ``issuelens/replay.py`` 被冻结在 Stage 1 比较协议与运行时身份哈希中；
    这里先检查调用方原始词法路径段，再复用 ``replay`` 的唯一判定实现，
    并额外保护当前生效数据目录（显式 ``data_dir`` 优先于 ``ISSUELENS_DATA_DIR``）下的 ``private/``。
    """
    from . import replay

    raw_text = str(path)
    if any(part.casefold() == "private" for part in raw_text.replace("\\", "/").split("/")):
        raise ValueError(replay._PRIVATE_MESSAGE)
    raw = Path(raw_text)
    replay._reject_private_path(raw)
    effective_data_dir = resolve_data_dir(data_dir)
    resolved_private = (effective_data_dir / "private").resolve()
    prefix = replay._normalized_path_text(resolved_private)
    for candidate in (Path(os.path.abspath(os.fspath(raw))), raw.resolve()):
        candidate_text = replay._normalized_path_text(candidate)
        if candidate_text == prefix or candidate_text.startswith(prefix + "/"):
            raise ValueError(replay._PRIVATE_MESSAGE)

PIPELINE_NAME = "IssueLens"
STAGE = "Stage 1"
PIPELINE_VERSION = "1.0.0"

# 数据来源固定到 commit，下载入口与离线校验共用同一份常量。
SOURCE = {
    "repo": "av9ash/gitbugs",
    "commit": "eadf2d6794990a1aaa26d0ae15391f29f8969301",
    "folder": "firefox",
    "base_url": "https://raw.githubusercontent.com/av9ash/gitbugs/"
    "eadf2d6794990a1aaa26d0ae15391f29f8969301/firefox/",
    "files": {
        "Firefox_bugs.csv.zip": {
            "bytes": 12254272,
            "sha256": "14e914032ea41f3299144c33b6c2462b23d19c9e1ca06e135bd66007b8c81e56",
        },
        "Firefox_bugs-combined.csv": {
            "bytes": 113216,
            "sha256": "5444f1ff71380331557526f2687547f9e7c6b370998445df088ee92d991d37ce",
        },
    },
    "zip_member": "Firefox_bugs.csv",
    "attribution": "Avinash Patil（上游 gitbugs 仓库）",
    "license": "CC BY 4.0（上游标示）",
    "handling_changes": (
        "仅校验并使用固定提交的原始文件；从 ZIP 中只读取 Firefox_bugs.csv；"
        "未改动原始文件，派生数据只写入本地 data/ 与 reports/，不提交到 Git，"
        "不发送给外部模型。"
    ),
}

REPORT_FIELDS = (
    "Summary",
    "Issue id",
    "Status",
    "Priority",
    "Resolution",
    "Created",
    "Resolved",
    "Description",
)
ASSOC_FIELDS = ("Issue id", "Duplicate id")

# ---------------------------------------------------------------------------
# A · 一个查询的正确目标
# TODO(HUMAN) [A-1] 是否只接受 q.Resolution == DUPLICATE 的直接边。
#   改动影响：放宽会把未标重复的边纳入正例，放大错标；收紧会减少样本量。
# 回放契约固定为严格更早、同边去重、保留多目标。未标注工单只记未知。
# ---------------------------------------------------------------------------
A_RULES = {
    "duplicate_resolution": "DUPLICATE",
}

# ---------------------------------------------------------------------------
# B · 哪些监督信号在截止时可用
# TODO(HUMAN) [B-1] 三个时间区间与 UTC 零时边界；调整会改变各分区样本数。
# TODO(HUMAN) [B-2] 训练/验证要求 Created <= Resolved < 区间终点（终点不含）。
#   改动影响：放宽会把区间终点后才到达的标签用于训练；收紧会进一步减少样本。
# TODO(HUMAN) [B-3] 留出按快照最终状态离线计分，不设标签上限，但要求 Resolved >= Created；
#   解决时间缺失、格式异常、无时区或早于创建时间的边单独计账。
#   改动影响：留出口径过松会引入右删失/异常时间；单列规则决定排除原因与样本量。
# TODO(HUMAN) [B-4] 晚到标签保留审计、不挪入下一区间；Resolved 只近似标签到达时刻。
#   改动影响：挪入下一区间等于用未来标签训练，破坏时间切分。
# ---------------------------------------------------------------------------
B_RULES = {
    "train_start": "2020-01-01T00:00:00Z",
    "validation_start": "2023-01-01T00:00:00Z",
    "holdout_start": "2024-01-01T00:00:00Z",
}

# ---------------------------------------------------------------------------
# C · 模型可见的文本
# TODO(HUMAN) [C-1] 默认只用标题与正文，白名单字段不得扩展状态/解决时间/目标 ID。
#   改动影响：暴露任何标签字段都会造成直接泄漏。
# TODO(HUMAN) [C-2] 清除明确的答案线索：Bugzilla 工单链接、bug/issue 编号引用、
#   duplicate of #编号、关联标记行；保留版本号、普通数字、错误码与换行。
#   改动影响：规则放宽会残留线索；规则收紧会损失正常文本与召回信号。
# TODO(HUMAN) [C-3] 对所有报告一致执行，不按目标 ID 定向清洗；邮箱统一替换为 [EMAIL]。
#   改动影响：定向清洗会引入标签相关偏差与泄漏。
# TODO(HUMAN) [C-4] 独立残余扫描规则命中（残余链接、明确引用、5 位以上 #ID）即隔离整条记录。
#   改动影响：扫描过严会损失样本；过松会保留线索。命中记录不进入语料与标签。
# TODO(HUMAN) [C-5] 裸数字与已知目标 ID 的重合只在离线审计统计，绝不改文本或候选。
#   改动影响：用审计结果反向改文本会破坏规则一致性与可复现性。
# TODO(HUMAN) [C-6] 快照文本可能经后续编辑，无法恢复提交时全文，必须写入报告限制。
# ---------------------------------------------------------------------------
C_RULES = {
    # 先按整行删除关联标记行；保留其它行的原始换行。
    "marker_line_patterns": (
        r"^(?:this\s+)?(?:bug|issue)(?:\s+\d+)?\s+has\s+been\s+marked\s+as\s+(?:a\s+)?duplicate(?:\s+of\s+.*)?$",
        r"^(?:duplicate|dupe|dup)\s+of\s+(?:(?:bug|issue)\s*)?#?\s*\d+\.?$",
    ),
    # 按顺序替换，替换串默认空串。
    "remove_patterns": (
        {
            "name": "bugzilla_url",
            "pattern": r"(?<![\w.-])(?:https?://)?(?:[\w.-]+\.)?bugzilla\.[\w.-]+/(?:show_bug\.cgi|bug/)[^\s<>()\[\]]*",
            "flags": "i",
            "replacement": "",
        },
        {
            "name": "duplicate_ref",
            "pattern": r"\b(?:duplicate|dupe|dup)\s+of\s+(?:(?:bug|issue)\s*)?#?\s*\d+\b(?!\.\d)",
            "flags": "i",
            "replacement": "",
        },
        {
            "name": "bug_ref",
            "pattern": r"\b(?:bug|issue)\s*(?:(?:number|no?\.|no)\s*)?#?\s*\d+\b(?!\.\d)",
            "flags": "i",
            "replacement": "",
        },
        {
            "name": "email",
            "pattern": r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
            "flags": "",
            "replacement": "[EMAIL]",
        },
        {
            "name": "local_username",
            "pattern": r"((?:[a-z]:)?[\\/](?:Users|home)[\\/])[^\\/\s]+",
            "flags": "i",
            "replacement": r"\1[USER]",
        },
    ),
    # 独立于清洗规则的残余扫描；命中任一条即把整条记录隔离。
    "residual_scan_patterns": (
        {
            "name": "residual_bugzilla_link",
            "pattern": r"bugzilla\.[\w.-]+/(?:show_bug|bug/)|show_bug\.cgi\?[^\s]*\bid=\d+",
            "flags": "i",
        },
        {
            "name": "residual_bug_ref",
            "pattern": r"\b(?:bug|issue)[ \t]*(?:number|no\.?|#)?[ \t]*\d+\b(?!\.\d)",
            "flags": "i",
        },
        {
            "name": "residual_dup_ref",
            "pattern": r"\b(?:duplicate|dupe|dup)[ \t]*(?:of|to)?[ \t]*(?:bug[ \t]*)?#?[ \t]*\d+\b(?!\.\d)",
            "flags": "i",
        },
        {
            "name": "residual_explicit_ref",
            "pattern": r"\b(?:see also|see|same as|similarly to|reopen|cf\.?|relates? to|reference[sd]?)[ \t]+#?\d{6,}\b(?!\.\d)",
            "flags": "i",
        },
        {
            "name": "residual_hash_id",
            "pattern": r"(?<![\w])#\d{5,}(?![\w])",
            "flags": "",
        },
    ),
    "bare_number_pattern": r"(?<![\w.\-])\d+(?![\w\-])(?!\.\d)",
}

# 辅助集合（related_ids）规则：
# TODO(HUMAN) [辅助] 仅扩展一步：若 q→t 与 s→t 都是 A/B/C 可用边，且
#   s.Created <= s.Resolved < q.Created，才把 s 加入 q 的 related_ids。
#   改动影响：放宽时间条件会把未来确认的重复单放进辅助集；沿全图传递会扩大噪声。
#   辅助集合只用于离线诊断，禁止用于训练、特征或候选构造。
RELATED_RULES = {
    "enabled": True,
}

# 排除主原因优先级：首次命中即唯一主原因。
REPORT_REASON_ORDER = (
    "id_invalid",
    "id_conflict",
    "duplicate_folded",
    "created_invalid",
    "raw_text_unusable",
    "cleaned_text_empty",
    "residual_reference",
)
EDGE_REASON_ORDER = (
    "id_invalid",
    "duplicate_edge",
    "endpoint_missing",
    "endpoint_unavailable",
    "self_loop",
    "future",
    "same_time",
    "q_not_duplicate",
    "created_out_of_range",
    "resolved_missing_or_abnormal",
    "late_label",
    "usable",
)

REPORT_STAGE_BY_REASON = {
    "id_invalid": "report_id",
    "id_conflict": "report_group",
    "duplicate_folded": "report_fold",
    "created_invalid": "report_time",
    "raw_text_unusable": "report_text",
    "cleaned_text_empty": "report_clean",
    "residual_reference": "report_residual",
}
EDGE_STAGE_BY_REASON = {
    "id_invalid": "assoc_id",
    "duplicate_edge": "assoc_dedup",
    "endpoint_missing": "assoc_endpoint",
    "endpoint_unavailable": "assoc_endpoint",
    "self_loop": "assoc_self",
    "future": "assoc_time_order",
    "same_time": "assoc_time_order",
    "q_not_duplicate": "assoc_status",
    "created_out_of_range": "assoc_split",
    "resolved_missing_or_abnormal": "assoc_resolved",
    "late_label": "assoc_late",
}

# ---------------------------------------------------------------------------
# 检索基线（第一版：可复跑检索基准、发布门禁、查询 API）
# TODO(HUMAN) [R-1] BM25 超参数 k1/b 与默认返回数；影响词频饱和、长度归一化和响应体积。
# TODO(HUMAN) [R-2] 同义词组只在查询侧扩展，扩展权重默认 0.5；放宽会提高召回也提高误报。
# TODO(HUMAN) [R-3] benchmarks/gate_policy.json 的阈值只用于固定合成夹具的契约回归。
# 已冻结 BM25 的配置见 benchmarks/comparison_protocol.json。新候选应单独配置。
# 检索层只读取 ReplayRecord 的 id/title/body，并用查询时刻的可见前缀统计打分，
# 不使用全库未来统计量，也不读取任何标签字段。
# ---------------------------------------------------------------------------
RETRIEVAL_RULES = {
    "bm25_k1": 1.2,
    "bm25_b": 0.75,
    "default_top_k": 10,
    "max_top_k": 50,
    "synonym_weight": 0.5,
    "stop_words": (
        "a", "an", "and", "are", "as", "at", "be", "been", "but", "by", "for",
        "from", "had", "has", "have", "i", "if", "in", "into", "is", "it", "its",
        "my", "no", "not", "of", "on", "or", "our", "so", "than", "that", "the",
        "their", "them", "then", "there", "these", "they", "this", "to", "was",
        "we", "were", "when", "where", "which", "while", "who", "will", "with",
        "you", "your",
    ),
    # 每组内的词视为可互相改写；索引前会做轻量词干归一，扩展只发生在查询侧。
    "synonym_groups": (
        ("vanish", "disappear", "lost", "gone", "missing"),
        ("crash", "freeze", "hang"),
        ("audio", "sound", "music"),
        ("switch", "change"),
        ("restart", "reopen", "relaunch"),
        ("login", "signin", "logon"),
        ("sync", "synchronize"),
    ),
}

BENCHMARK_VERSION = "1.0.0"
GATE_POLICY_SCHEMA = "issuelens-gate-policy/v1"
BENCHMARK_REPORT_SCHEMA = "issuelens-retrieval-report/v1"
SUITE_SCHEMA = "issuelens-retrieval-cases/v1"

SNAPSHOT_LIMITATIONS = (
    "原表含双向关系。状态和创建时间筛出的直接目标是弱标签，无法保证每个目标都是最初的主工单。",
    "快照文本可能经过后续编辑，无法恢复工单提交时的全文；回放只能使用当前快照的清洗后文本。",
    "Resolved 只能近似标签到达时间，不能证明真实标注时刻。",
    "清洗与残余扫描按固定规则对全部报告一致执行，仍可能存在未识别的线索或个人信息，文本仅限本地使用。",
    "辅助集合 related_ids 仅用于离线诊断，禁止用于训练、特征或候选构造。",
    "裸数字与已知目标 ID 的重合只在离线审计统计，未据此修改任何文本或候选。",
)


def effective_config() -> dict:
    """返回可写入 manifest 的配置快照。"""
    return {
        "pipeline_name": PIPELINE_NAME,
        "stage": STAGE,
        "pipeline_version": PIPELINE_VERSION,
        "A": A_RULES,
        "B": B_RULES,
        "C": C_RULES,
        "related": RELATED_RULES,
        "report_reason_order": REPORT_REASON_ORDER,
        "edge_reason_order": EDGE_REASON_ORDER,
        "report_fields": REPORT_FIELDS,
        "assoc_fields": ASSOC_FIELDS,
    }


def config_sha256() -> str:
    payload = json.dumps(effective_config(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
