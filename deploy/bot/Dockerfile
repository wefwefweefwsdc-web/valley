# The referral bot: same code as the web image, long polling instead of uvicorn.
# Built from a folder assembled by scripts/deploy_ustama_bot.sh.
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y gcc libpq-dev && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml constraints.txt ./
RUN mkdir app && touch app/__init__.py
RUN pip install --no-cache-dir -c constraints.txt -e .

COPY app ./app

RUN adduser --disabled-password --gecos '' appuser && chown -R appuser:appuser /app
USER appuser

CMD ["python", "-m", "app.bot"]
