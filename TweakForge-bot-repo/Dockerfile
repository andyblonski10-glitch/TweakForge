FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py ./
COPY banner.png ./

# The ledger lives on a mounted volume so keys survive restarts and redeploys.
ENV KEYS_FILE=/data/keys.json
ENV PORT=8080
RUN mkdir -p /data

EXPOSE 8080
CMD ["python", "-u", "bot.py"]