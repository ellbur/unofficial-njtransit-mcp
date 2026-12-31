FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY transit_core ./transit_core
COPY njtransit_mcp ./njtransit_mcp
RUN pip install --no-cache-dir .

# Timetables, tokens and the count of requests: mount a volume here to keep them across restarts.
ENV NJTRANSIT_DATA_DIR=/data \
    MCP_TRANSPORT=http \
    PORT=8000
VOLUME /data
EXPOSE 8000

CMD ["njtransit-mcp"]
