FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
RUN useradd -m bot && mkdir /data && chown bot /data
USER bot
ENV DB_PATH=/data/incidents.db
VOLUME /data
CMD ["python", "app.py"]
