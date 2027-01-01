FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY *.py ./
# The bot can write to /data and nowhere else.
RUN useradd --uid 1000 --create-home bot && mkdir /data && chown bot /data
USER bot
ENV DB_PATH=/data/incidents.db
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s CMD ["python", "health.py"]
CMD ["python", "app.py"]
