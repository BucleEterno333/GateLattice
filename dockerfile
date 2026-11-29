FROM python:3.10-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

COPY . .

ENV PORT=8080
ENV HEADLESS=true
ENV PYTHONUNBUFFERED=1

EXPOSE 8080

CMD ["python", "app.py"]