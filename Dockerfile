FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFIG_ROOT=/data \
    PIN_NAME=routes.json

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

# /data is a bind mount owned by the invoking host user; the image only needs
# the mountpoints to exist for the non-root run.
RUN mkdir -p /data/volume /data/pinned

ENV HOME=/tmp

EXPOSE 8000

# --proxy-headers keeps the page's own links correct behind a reverse proxy.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
