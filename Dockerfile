FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
VOLUME /app/data
EXPOSE 8790
# 每分钟查一次 /healthz（飞书长连接、数据库、提醒轮询）；连续 3 次不正常标为 unhealthy。
# 启动时要连飞书、建库，给 60 秒。unhealthy 只是标记，Docker 不会因此重启容器，见 docs/SETUP.md「运维」
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 CMD ["python", "-m", "app.healthcheck"]
CMD ["python", "-m", "app.main"]
