# Build from repository root: docker build -f containers/tools/Dockerfile -t deepsearch-tools:1 .
# The host resolves the local image to an immutable digest before each execution.
FROM python:3.11.14-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/worker
COPY containers/tools/requirements.txt /tmp/worker-requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r /tmp/worker-requirements.txt \
    && rm /tmp/worker-requirements.txt
COPY sandbox_worker /opt/worker/sandbox_worker
USER 10001:10001
ENTRYPOINT ["python", "-m", "sandbox_worker"]
