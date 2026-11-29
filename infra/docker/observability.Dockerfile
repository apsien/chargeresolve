# syntax=docker/dockerfile:1
# The operations task's configuration on AWS (DESIGN.md section 11), built from the repository root:
#   docker build -f infra/docker/observability.Dockerfile .
# Not a service: the task's first container, which copies the files into the volume the
# collector, Prometheus, Alertmanager, Loki, Tempo, and Grafana read (from their own public
# images), fills in the environment's Mailpit, and exits. The AWS files are in
# infra/observability; the alert rules and the dashboards are the local ones.

ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm

FROM ${PYTHON_IMAGE} AS observability
ARG VERSION=dev
LABEL org.opencontainers.image.source="chargeresolve" org.opencontainers.image.version=${VERSION}
COPY infra/observability/otel-collector.yaml /observability/otel-collector/config.yaml
COPY infra/observability/prometheus.yml /observability/prometheus/prometheus.yml
COPY infra/compose/prometheus/rules /observability/prometheus/rules
COPY infra/observability/alertmanager.yml /observability/alertmanager/alertmanager.yml
COPY infra/observability/loki.yaml /observability/loki/loki.yaml
COPY infra/observability/tempo.yaml /observability/tempo/tempo.yaml
COPY infra/observability/grafana/datasources.yaml /observability/grafana/provisioning/datasources/datasources.yaml
COPY infra/observability/grafana/dashboards.yaml /observability/grafana/provisioning/dashboards/dashboards.yaml
COPY infra/compose/grafana/dashboards /observability/grafana/dashboards
USER nobody
CMD ["sh", "-c", "cp -r /observability/. /shared/ && sed -i \"s/@MAILPIT_HOST@/$MAILPIT_HOST/\" /shared/alertmanager/alertmanager.yml"]
