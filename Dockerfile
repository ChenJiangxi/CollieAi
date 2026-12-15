FROM python:3.12-slim
# PG_CLIENT=1 时装上 pg_dump（PostgreSQL 时每天的备份用它；docker-compose.cluster.yml 会设）。装的是 Debian 自带版本，
# 只能备份同版本或更老的 PostgreSQL（比它新时备份失败，会照常私信管理员）
ARG PG_CLIENT=""
RUN if [ -n "$PG_CLIENT" ]; then \
      apt-get update && apt-get install -y --no-install-recommends postgresql-client && rm -rf /var/lib/apt/lists/*; \
    fi
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
VOLUME /app/data
EXPOSE 8790
# 每分钟查一次 /healthz（这个进程做的那部分：飞书长连接、数据库、提醒轮询）；连续 3 次不正常标为 unhealthy。
# 启动时要连飞书、建库，给 60 秒。unhealthy 只是标记，Docker 不会因此重启容器，见 docs/SETUP.md「运维」
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 CMD ["python", "-m", "app.healthcheck"]
CMD ["python", "-m", "app.main"]
