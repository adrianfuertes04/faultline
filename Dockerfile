FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DBT_SEND_ANONYMOUS_USAGE_STATS=false \
    PYTHONPATH=/app:/app/src \
    FAULTLINE_HOST=0.0.0.0 \
    PORT=8731

WORKDIR /app

COPY requirements.txt requirements-dbt.txt requirements-api.txt ./
RUN pip install --no-cache-dir -r requirements-api.txt

COPY anomaly.py benchmark_eval_v2.py benchmark_suite.py cases.py fetch.py grader.py incident.py models.py otel_exporter.py pr_bot.py pyproject.toml rca.py react_agent.py render.py review_server.py run.py scenarios.py server.py spark_backend.py stats_eval.py warehouse_scale.py ./
COPY index.html viewer.html ./
COPY examples ./examples
COPY fonts ./fonts
COPY reports ./reports
COPY src ./src
COPY ui ./ui
COPY warehouse ./warehouse
COPY enterprise_warehouse ./enterprise_warehouse

RUN useradd --create-home --shell /bin/sh faultline \
    && mkdir -p /app/runs \
    && chown -R faultline:faultline /app

USER faultline
EXPOSE 8731

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '8731')}/healthz\")"]

CMD ["python", "server.py"]
