# The Python SDK and its standard extensions, for workers: `entelia worker ...`. Put your agents
# and effects under /app (mounted, or an image `FROM` this one that copies them). The examples
# are included for trying it out (/opt/entelia/examples).
#
#   docker build -f deploy/docker/Dockerfile -t entelia:local .
#   docker run -e ENTELIA_URL=http://engine:8080 -e ENTELIA_TOKEN=... entelia:local \
#     worker --path /opt/entelia/examples --agents quickstart --effects quickstart
FROM python:3.12-slim
WORKDIR /opt/entelia
COPY pyproject.toml README.md ./
COPY entelia ./entelia
RUN pip install --no-cache-dir ".[all]" && rm -rf /root/.cache
COPY examples/quickstart.py ./examples/quickstart.py
RUN useradd --uid 10001 --create-home entelia && mkdir -p /app && chown entelia /app
USER entelia
WORKDIR /app
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1
EXPOSE 9000
ENTRYPOINT ["entelia"]
CMD ["--help"]
