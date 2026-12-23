# IssueLens 本地检索/triage API 的最小容器镜像。
# 只用 Python 标准库；不把 data/ 或 reports/ 打进镜像，运行时以只读卷挂载本地数据。
# 基础镜像锁定 Docker Hub 官方多架构 OCI image index digest（2026-12-22 校验响应
# Docker-Content-Digest 与 manifest 字节 SHA-256 一致）；升级时同步 docs/ci-docker-gate.md
# 与 scripts/docker_gate_check.py，避免静默漂移。
FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 构建元数据：与 API /health 的 retrieval_config 保持同一检索配置版本与身份哈希。
# sha256 是绑定 tokenizer/回放依赖后的运行时身份，candidate.sha256 是冻结候选身份。
LABEL org.opencontainers.image.title="issuelens" \
      org.opencontainers.image.version="1.0.0" \
      issuelens.retrieval.default="qtf_char_tb_rrf_eq" \
      issuelens.retrieval.version="issuelens-stage2-qtf_char_tb_rrf_eq/v1" \
      issuelens.retrieval.sha256="bc56d8fd5fe0f488e0f9f28aaa5c73e1d4b9a7d43dab61a15f49611aa6d5f583" \
      issuelens.retrieval.candidate.sha256="ea72b7a4524a5949325ca8e48033a3b89216be963fc45fea9f7f3a632c953538"

COPY issuelens ./issuelens
COPY pyproject.toml README.md ./

# 以无特权数字 UID 运行；镜像内无需写入代码目录。
USER 65532:65532

EXPOSE 8765

# 容器内绑定 0.0.0.0 仅用于 Docker 端口转发；请务必只发布到宿主机回环地址：
#   docker run --rm -p 127.0.0.1:8765:8765 \
#     -v "${PWD}/data/processed:/app/data/processed:ro" issuelens:local
# 服务无鉴权、无 TLS，禁止直接发布到公网或不可信网络。
# Stage 2 索引在首次启动时构建（完整快照约需数十秒），因此给足 start-period。
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/ready', timeout=4)"]

CMD ["python", "-m", "issuelens", "serve", "--host", "0.0.0.0", "--port", "8765", "--data-dir", "/app/data"]
