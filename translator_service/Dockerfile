FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgl1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . /app/translator_service

ENV PYTHONPATH=/app
ENV HOME=/tmp
ENV PORT=7860
# Calibrated for Hugging Face Spaces free tier (2 vCPU / 16 GB RAM)
ENV INFERENCE_CONCURRENCY=2
ENV ONNX_INTRA_THREADS=2
ENV ONNX_INTER_THREADS=1
ENV ONNX_MEM_ARENA=true
ENV RAW_IMAGE_CACHE_MB=128

# Compatible with Hugging Face Spaces non-root runtime (uid 1000) & pre-bake ONNX models (RT-DETR, LaMa, PP-OCRv6) for fast wake-ups
RUN mkdir -p /app/translator_service/models /tmp/rapidocr && \
    chmod -R 777 /app/translator_service/models /tmp/rapidocr && \
    python -c "from translator_service.bubble_detector import _ensure_detector_file; from translator_service.lama_inpainter import _ensure_model_file; from translator_service.ocr_engine import get_ocr_engine; _ensure_detector_file(); _ensure_model_file(); get_ocr_engine('default')" && \
    chmod -R 777 /app/translator_service/models /tmp/rapidocr

EXPOSE 7860

CMD ["sh", "-c", "uvicorn translator_service.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
