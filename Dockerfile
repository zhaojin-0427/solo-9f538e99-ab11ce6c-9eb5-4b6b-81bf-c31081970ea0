FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DARKROOM_DB=/data/darkroom.db \
    PORT=5000

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 再拷贝应用代码
COPY app /app/app
COPY wsgi.py /app/wsgi.py

# 持久化目录（Compose 挂载命名卷到 /data），以非 root 用户运行
RUN mkdir -p /data && chown -R 1000:1000 /data /app
VOLUME ["/data"]
USER 1000:1000

EXPOSE 5000

HEALTHCHECK --interval=10s --timeout=5s --start-period=6s --retries=6 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=5)" || exit 1

CMD ["gunicorn", "-w", "2", "-k", "gthread", "--threads", "4", \
     "-b", "0.0.0.0:5000", "--timeout", "60", \
     "--access-logfile", "-", "--error-logfile", "-", "wsgi:app"]
