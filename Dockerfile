# Packs LaneSure assistant and data room into one container for Cloud Run / Render / Railway / Fly.
FROM python:3.12-slim

# Tesseract + poppler enable local OCR fallback for new scanned PDFs/images if needed.
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr poppler-utils \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

COPY app/requirements.txt app/requirements.txt
RUN pip install --no-cache-dir -r app/requirements.txt

COPY . .

# Build cached RAG index at image build time (idempotent; auto-rebuilds if DATA_DIR changes).
RUN python -m app.ingest

# Set API keys and LLM_CHAIN as host environment variables / secrets, never in this file.
ENV PORT=8000
ENV DEBUG_TRACE=false
ENV LLM_CHAIN="https://api.groq.com/openai/v1|openai/gpt-oss-20b|GROQ_API_KEY,https://openrouter.ai/api/v1|google/gemma-4-31b-it:free|OPENROUTER_API_KEY"

EXPOSE 8000
CMD ["python", "app/app.py"]
