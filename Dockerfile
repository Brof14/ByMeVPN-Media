FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py storage.py bot_emojis.py emoji-style.json ./
RUN mkdir -p /app/data

CMD ["python", "main.py"]
