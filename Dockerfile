FROM python:3.12-slim

# o extrator dos .ts (tools/ts_para_registros.mjs) precisa do Node 20+; o do Debian é o 18
COPY --from=docker.io/library/node:22-slim /usr/local/bin/node /usr/local/bin/node

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# torch CPU antes do resto: sem isso o pip puxa a wheel CUDA (~1,5 GB a mais)
RUN pip install torch --index-url https://download.pytorch.org/whl/cpu

COPY pyproject.toml README.md ./
COPY *.py ./
COPY rag_v2 ./rag_v2
COPY tools ./tools
RUN pip install .

EXPOSE 8000
# --proxy-headers: o IP do cliente vem do X-Forwarded-For do Caddy (o limite por IP depende dele).
# Seguro porque o Caddy 2 sobrescreve esse cabeçalho com o IP real.
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
