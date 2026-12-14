FROM python:3.13-slim
WORKDIR /app
ENV PRICE_BOT_DATA=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py tracker.py sources.py chart.py chrome_bridge.py ./
VOLUME /data
CMD ["python", "bot.py"]
