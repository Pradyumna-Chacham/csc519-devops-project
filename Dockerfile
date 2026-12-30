# syntax=docker/dockerfile:1
# DocsQA API image. Multi-stage: dependencies and ONNX models are installed in the builder,
# and only the virtualenv, the models and the app code are copied into the runtime image.
# Models are baked in so containers start without internet access and every replica of a
# release runs the exact same model files.

ARG PYTHON_IMAGE=python:3.11-slim

FROM ${PYTHON_IMAGE} AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt

# Must match the defaults in docsqa/config.py (or the env you deploy with).
ARG DENSE_MODEL=BAAI/bge-small-en-v1.5
ARG SPARSE_MODEL=Qdrant/bm25
ARG RERANK_MODEL=Xenova/ms-marco-MiniLM-L-6-v2
ENV FASTEMBED_CACHE_PATH=/opt/models
RUN python -c "\
from fastembed import TextEmbedding, SparseTextEmbedding; \
from fastembed.rerank.cross_encoder import TextCrossEncoder; \
TextEmbedding('${DENSE_MODEL}'); SparseTextEmbedding('${SPARSE_MODEL}'); \
TextCrossEncoder('${RERANK_MODEL}')"

FROM ${PYTHON_IMAGE} AS runtime
ARG GIT_SHA=unknown
LABEL org.opencontainers.image.title="docsqa" \
      org.opencontainers.image.revision="${GIT_SHA}"
RUN useradd --system --uid 10001 --no-create-home app
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder --chown=app /opt/models /opt/models
ENV PATH=/opt/venv/bin:$PATH \
    FASTEMBED_CACHE_PATH=/opt/models \
    HF_HUB_OFFLINE=1 \
    PYTHONUNBUFFERED=1 \
    RELEASE=${GIT_SHA}
WORKDIR /app
COPY docsqa ./docsqa
COPY eval ./eval
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"
CMD ["uvicorn", "docsqa.main:app", "--host", "0.0.0.0", "--port", "8000"]
