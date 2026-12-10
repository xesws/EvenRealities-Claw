FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
WORKDIR /app
RUN mkdir -m 1777 /relay
RUN apt-get update && apt-get install -y --no-install-recommends git tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-agent.txt .
RUN pip install --no-cache-dir --only-binary=sqlcipher3 -r requirements-agent.txt
COPY lens_agent lens_agent
COPY lens_memory lens_memory
