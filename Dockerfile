FROM python:3.12-slim-bookworm AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache --no-python-downloads

FROM python:3.12-slim-bookworm
# PDFium、字体查找与 Pillow 图片解码。编译工具和 uv 留在构建阶段。
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 libfontconfig1 libjpeg62-turbo zlib1g \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app \
    && install -d -m 0700 -o app -g app /var/cache/bid-precheck

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# 统一镜像内权限。X 只给目录和原有可执行文件补执行位，app 不能改写代码或依赖。
COPY --from=dependencies --chown=0:0 --chmod=a+rX,go-w /app/.venv /app/.venv
COPY --chown=0:0 --chmod=a+rX,go-w src/bid_precheck/ src/bid_precheck/
USER app
RUN test -r src/bid_precheck/routes/__init__.py && test ! -w src/bid_precheck/routes/__init__.py \
    && test -x .venv/bin/uvicorn && test ! -w .venv/bin/uvicorn \
    && python -c "from bid_precheck import app, worker, pdf_parser; from argon2 import PasswordHasher; from io import BytesIO; from PIL import Image; Image.new('RGB', (1, 1)).save(BytesIO(), 'JPEG')" \
    && test -r src/bid_precheck/static/index.html && test -w /var/cache/bid-precheck
EXPOSE 8000
CMD ["uvicorn", "--factory", "bid_precheck.app:create_app", "--host", "0.0.0.0", "--port", "8000"]
