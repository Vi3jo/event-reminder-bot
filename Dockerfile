FROM python:3.11-slim

WORKDIR /app

# Сначала зависимости — чтобы слой кешировался
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

# Непривилегированный пользователь
RUN useradd --create-home botuser && mkdir -p /app/data && chown -R botuser /app
USER botuser

CMD ["python", "bot.py"]