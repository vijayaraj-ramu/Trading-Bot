FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py config.py ./
COPY strategies ./strategies
COPY notifications ./notifications
COPY tracker ./tracker

CMD ["python", "-u", "bot.py"]
