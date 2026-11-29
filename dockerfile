# ✅ Imagen oficial Python + Playwright (Python preinstalado + Chromium/Firefox/WebKit preinstalados)
# La versión DEBE coincidir con requirements.txt (playwright==1.46.1)
FROM mcr.microsoft.com/playwright/python:v1.46.1-jammy

WORKDIR /app

# Copiar requirements primero (mejor caché de capas)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copiar código
COPY . .

# Verificar que Chromium esté disponible (la imagen ya lo trae, esto es solo sanity check)
RUN python -c "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); print('Chromium path:', p.chromium.executable_path); p.stop()"

EXPOSE 8080
ENV HEADLESS=true
ENV PORT=8080
ENV PYTHONUNBUFFERED=1

# ⚠️ Asegúrate de que tu archivo principal se llame "server.py" — si es "app.py", cámbialo aquí
CMD ["python", "server.py"]