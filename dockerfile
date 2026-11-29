# ✅ Imagen v1.46.0-focal (existe en el registro de Microsoft)
# La versión DEBE coincidir con requirements.txt (playwright==1.46.0)
FROM mcr.microsoft.com/playwright:v1.46.0-focal

WORKDIR /app

# Instalar Python y pip
RUN apt-get update && apt-get install -y python3 python3-pip && rm -rf /var/lib/apt/lists/*

# Crear enlace simbólico para 'python'
RUN ln -s /usr/bin/python3 /usr/bin/python

# Copiar requirements e instalar
COPY requirements.txt .
RUN pip3 install --no-cache-dir -r requirements.txt

# Copiar código
COPY . .

# Sanity check: verifica que Chromium está disponible
RUN python -c "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); print('Chromium path:', p.chromium.executable_path); p.stop()"

EXPOSE 8080
ENV HEADLESS=true
ENV PORT=8080
ENV PYTHONUNBUFFERED=1

CMD ["python", "server.py"]