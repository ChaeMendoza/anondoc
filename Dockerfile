FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ANONDOC_HOST=0.0.0.0 \
    ANONDOC_PORT=8000 \
    ANONDOC_TEMP_DIR=/tmp/anondoc \
    HF_HOME=/app/.cache/huggingface \
    HF_HUB_CACHE=/app/.cache/huggingface/hub \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1

WORKDIR /app

# Aplica parches de seguridad de Debian e instala el motor OCR local (Tesseract + español + OSD).
# hadolint ignore=DL3005,DL3008
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-spa tesseract-ocr-osd \
    && rm -rf /var/lib/apt/lists/*

# Instala dependencias de runtime fijadas (incluye GLiNER + PyTorch CPU-only sin CUDA).
# Los pesos del modelo NO se empaquetan en la imagen; se preparan en un volumen persistente.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY anondoc ./anondoc

ENV TMPDIR=/tmp/anondoc

# Usuario sin privilegios; el directorio temporal es privado (0700) y se purga al iniciar y al apagar.
# La caché de Hugging Face se prepara con propiedad del usuario 1001 para volúmenes persistentes.
RUN useradd -m -u 1001 anondocuser \
    && mkdir -p /tmp/anondoc /app/.cache/huggingface/hub \
    && chown -R anondocuser:anondocuser /tmp/anondoc /app/.cache \
    && chmod 700 /tmp/anondoc \
    && chmod 755 /app/.cache /app/.cache/huggingface /app/.cache/huggingface/hub
USER 1001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-m", "anondoc.healthcheck"]

CMD ["python", "-m", "anondoc.main"]
