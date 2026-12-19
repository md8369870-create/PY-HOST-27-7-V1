FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# tini = reaps stopped bot processes; gcc etc = lets users' pip packages build when they have no ready-made wheel
RUN apt-get update && apt-get install -y --no-install-recommends tini gcc libffi-dev libssl-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .
ENV PORT=8080
EXPOSE 8080
ENTRYPOINT ["tini", "--"]
CMD ["sh", "-c", "exec gunicorn -w 1 --threads 32 --timeout 120 -b 0.0.0.0:${PORT} server:app"]
