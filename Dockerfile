FROM python:3.13-slim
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
