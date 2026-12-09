FROM python:3.11-slim

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -i "${PIP_INDEX_URL}" -r requirements.txt

COPY app ./app
COPY config.yaml .
COPY models ./models

EXPOSE 8099
CMD ["python", "-m", "app.main", "--config", "config.yaml", "--serve", "--port", "8099", "--drive"]
