# Cloud image (Render, Hugging Face Spaces, any Docker host). USB is not used in the cloud.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY data ./data
COPY web ./web
ENV PORT=8000 DB_PATH=/tmp/threadsafe.db
EXPOSE 8000
# one worker: device state lives in memory
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers --forwarded-allow-ips=*"]
