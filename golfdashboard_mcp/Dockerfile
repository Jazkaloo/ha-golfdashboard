FROM python:3.13-slim-trixie
RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium-headless-shell fonts-liberation ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "mcp==2.3.0" "playwright==1.63.0" "uvicorn==0.55.0" "starlette==1.7.0"
WORKDIR /app
COPY lezer.py server.py /app/
ENV PYTHONUNBUFFERED=1 CHROMIUM=/usr/bin/chromium-headless-shell
CMD ["python", "/app/server.py"]
