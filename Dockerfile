FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp ICLOUD_IMMICH_DATA=/data
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --disable-pip-version-check \
      --require-hashes --only-binary=:all: -r requirements.lock
COPY icloud_immich ./icloud_immich

USER 1000:1000
ENTRYPOINT ["python", "-m", "icloud_immich"]
CMD ["serve"]
