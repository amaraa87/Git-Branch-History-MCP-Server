FROM python:3.12-slim

# Install git (needed for branch detection)
RUN apt-get update && apt-get install -y --no-install-recommends git && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source
COPY server.py .

# Create data directory for SQLite
RUN mkdir -p /data

# Environment variables (can be overridden)
ENV HISTORY_DB_DIR=/data
ENV MAX_TOKENS=100000
ENV COMPACT_THRESHOLD=0.75
ENV HOST_MOUNT_PREFIX=""
ENV CONTAINER_MOUNT_POINT=/host

# Run with stdio transport (Docker Desktop MCP uses stdio)
ENTRYPOINT ["python", "server.py"]
