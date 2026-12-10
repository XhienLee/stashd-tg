FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY config.py tg_client.py bot.py ./
RUN useradd -r -u 10001 bot && mkdir /data && chown -R bot /app /data
VOLUME /data
USER bot
CMD ["python", "bot.py"]
