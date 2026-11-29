FROM python:3.10-slim

WORKDIR /app

# Xvfb + libs para display virtual
RUN apt-get update && apt-get install -y --no-install-recommends \
    libatomic1 \
    xvfb \
    x11-utils \
    x11-xserver-utils \
    fonts-liberation \
    fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

COPY . .

ENV PORT=8080
# 🔥 CLAVE: HEADLESS=false para que Chromium use el display virtual de Xvfb
ENV HEADLESS=false
ENV PYTHONUNBUFFERED=1
ENV DISPLAY=:99

# Otros defaults que puedes override desde Northflank
ENV POST_OTP_REDIRECT_WAIT=45
ENV POST_LOGIN_SETTLE=3
ENV POST_REDIRECT_RETRY_WAIT=10
ENV MAX_RETRIES_PER_CARD=2

EXPOSE 8080

# 🔥 xvfb-run envuelve el proceso: Chromium cree que hay monitor real
CMD ["xvfb-run", "-a", "-s", "-screen 0 1920x1080x24 -ac +extension GLX +render -noreset", "python", "server.py"]