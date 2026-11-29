# entelia: the runtime, its server and console, PostgreSQL and S3 adapters, the agentic and MCP
# extensions. Applications put their packages under /app (mounted, or `FROM entelia` and COPY)
# and their configuration at /app/entelia.yaml.
#
#   docker build -f deploy/docker/Dockerfile -t entelia:0.0.2 .
#   docker run -p 8080:8080 -v $PWD/app:/app -e ENTELIA_TOKEN=... entelia:0.0.2
#   docker run ... entelia:0.0.2 console      # the console instead of the server
FROM python:3.12-slim

WORKDIR /opt/entelia
COPY pyproject.toml README.md ./
COPY entelia ./entelia
COPY packages ./packages
RUN pip install --no-cache-dir . ./packages/entelia-agentic ./packages/entelia-mcp \
      ./packages/entelia-console ./packages/entelia-postgres ./packages/entelia-s3 \
 && rm -rf /opt/entelia/packages /root/.cache
COPY deploy/docker/entrypoint.sh /usr/local/bin/entelia-entrypoint
RUN chmod 0755 /usr/local/bin/entelia-entrypoint && useradd --uid 10001 --create-home entelia \
 && mkdir -p /app /data && chown entelia /app /data

USER entelia
WORKDIR /app
ENV PYTHONPATH=/app ENTELIA_CONFIG=/app/entelia.yaml PYTHONUNBUFFERED=1
EXPOSE 8080 8790
ENTRYPOINT ["entelia-entrypoint"]
CMD ["server"]
