FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DB_PATH=/var/data/tomato.db PORT=8000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir -p /var/data && useradd -u 10001 -M tomato
COPY tomato ./tomato
COPY entrypoint.py .
EXPOSE 8000
CMD ["python", "entrypoint.py"]
