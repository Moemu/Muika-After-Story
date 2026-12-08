# ---- WebUI 构建阶段 ----
FROM node:22-bookworm-slim AS webui
WORKDIR /app/webui
COPY webui/package*.json ./
RUN npm ci
COPY webui/ ./
COPY assets/muika-icon.webp /app/assets/muika-icon.webp
RUN npm run build && npm prune --omit=dev

# ---- 构建阶段 ----
FROM python:3.12-slim AS builder

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 安装最小化构建工具（某些 wheels 需要编译）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# 创建虚拟环境
RUN python -m venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"

# 先复制元数据以充分利用 Docker 层缓存
COPY pyproject.toml uv.lock README.md alembic.ini ./
COPY muika/ ./muika/

# 按 uv.lock 安装 muika 包（Core 所需的 standard、Bot 所需的 nonebot，以及 dev 里的 pytest：
# 容器以源码形态运行时，版本工作区的探针门禁需要 pytest）
RUN /usr/local/bin/pip install uv && \
    uv export --frozen --extra standard --extra nonebot --extra dev --no-dev --no-hashes --no-emit-project -o /tmp/requirements.txt && \
    pip install --upgrade pip setuptools wheel && \
    pip install -r /tmp/requirements.txt ".[standard,nonebot,dev]"

# 个人适配器等额外依赖，用锁文件约束版本，避免覆盖默认依赖
ARG BOT_EXTRA_DEPENDENCIES=""
RUN if [ -n "$BOT_EXTRA_DEPENDENCIES" ]; then \
    pip install -c /tmp/requirements.txt ${BOT_EXTRA_DEPENDENCIES}; fi


# ---- 运行阶段 ----
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Keep IANA timezone data available for PLAYER_TIMEZONE at runtime.
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

# 从构建阶段复制已安装的虚拟环境
COPY --from=builder /app/.venv /app/.venv
COPY --from=webui /usr/local/bin/node /usr/local/bin/node
COPY --from=webui /app/webui /app/webui
ENV MUIKA_WEBUI_ROOT=/app/webui
ENV PATH="/app/.venv/bin:$PATH"

# 复制 Bot 应用代码（入口在容器内，Core/Gateway 由 Compose 覆盖命令）
COPY muika_bot/ ./muika_bot/
COPY bot.py ./

# 创建运行时数据目录
RUN mkdir -p /app/data /app/configs /app/plugins

EXPOSE 8080

CMD ["python", "bot.py"]
