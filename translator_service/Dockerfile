FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgl1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . /app/translator_service

# Compatible with Hugging Face Spaces non-root runtime (uid 1000)
RUN mkdir -p /app/translator_service/models /tmp/rapidocr && chmod -R 777 /app/translator_service/models /tmp/rapidocr

ENV HOME=/tmp
ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "uvicorn translator_service.main:app --host 0.0.0.0 --port ${PORT}"]
