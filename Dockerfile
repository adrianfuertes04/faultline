FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DBT_SEND_ANONYMOUS_USAGE_STATS=false \
    PYTHONPATH=/app/src \
    FAULTLINE_HOST=0.0.0.0 \
    PORT=8731

WORKDIR /app

COPY requirements ./requirements
RUN pip install --no-cache-dir -r requirements/api.txt

COPY pyproject.toml index.html ./
COPY src ./src
COPY examples ./examples
COPY reports ./reports
COPY warehouse ./warehouse
COPY enterprise_warehouse ./enterprise_warehouse

RUN pip install --no-cache-dir --no-deps -e .

RUN useradd --create-home --shell /bin/sh faultline \
    && mkdir -p /app/runs \
    && chown -R faultline:faultline /app

USER faultline
EXPOSE 8731

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '8731')}/healthz\")"]

CMD ["python", "-m", "faultline.serving.server"]
