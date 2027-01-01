FROM python:3.11-slim

# Логи без буферизации (видны в docker logs сразу), .pyc не пишем на диск
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Сначала зависимости — чтобы слой кешировался
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

# Непривилегированный пользователь
RUN useradd --create-home botuser && mkdir -p /app/data && chown -R botuser /app
USER botuser

CMD ["python", "bot.py"]