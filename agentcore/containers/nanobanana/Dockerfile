# AgentCore Runtime requires linux/arm64 images.
# The base image comes from ECR Public because CodeBuild's shared IPs often hit Docker Hub's pull limit.
ARG BASE_IMAGE=public.ecr.aws/docker/library/python:3.13-slim
FROM --platform=linux/arm64 ${BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# No traces for health checks
ENV OTEL_PYTHON_STARLETTE_EXCLUDED_URLS=ping
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
RUN useradd --uid 10001 --no-create-home runtime && chown -R runtime /srv
USER runtime

# MCP protocol contract for AgentCore Runtime: 0.0.0.0:8000/mcp
EXPOSE 8000
# opentelemetry-instrument (aws-opentelemetry-distro) sends traces to AgentCore Observability; the runtime
# supplies the OTEL_* settings. Run "python -m app.server" directly to skip instrumentation locally.
CMD ["opentelemetry-instrument", "python", "-m", "app.server"]
