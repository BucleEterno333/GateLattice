FROM python:3.10-slim

WORKDIR /app

# 🔧 Playwright 1.65+ (Node driver) requiere libatomic.so.1.
# python:3.10-slim no la incluye, y `playwright install --with-deps`
# no puede instalarla porque el driver se ejecuta antes.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

COPY . .

ENV PORT=8080
ENV HEADLESS=true
ENV PYTHONUNBUFFERED=1

EXPOSE 8080

CMD ["python", "server.py"]