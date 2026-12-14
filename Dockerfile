FROM python:3.14-slim

# Minimal system deps
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg tini curl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install the server dependencies from the metadata with an empty package, so
# this layer stays cached on the Pi when only the code changes.
COPY pyproject.toml ./
RUN mkdir -p pythowncloud && touch pythowncloud/__init__.py && \
    pip install --no-cache-dir '.[server]'

# Copy app code and reinstall it without touching the dependencies
COPY pythowncloud/ ./pythowncloud/
COPY entrypoint.py .
RUN pip install --no-cache-dir --no-deps .

# Create default data dir
RUN mkdir -p /data

# Run as non-root
RUN useradd -r -s /bin/false poc && chown -R poc:poc /app /data
USER poc

EXPOSE 8000

HEALTHCHECK --interval=300s --timeout=10s --start-period=30s --retries=3 \
  CMD curl -f http://localhost:8000/health || exit 1

# tini handles PID 1 + signal forwarding properly
ENTRYPOINT ["tini", "--"]
# POC_WORKERS (default 1) sets the number of uvicorn workers
CMD ["python", "-m", "pythowncloud"]
