# Observability on AWS

The local stack's configuration (`infra/compose`), changed for one ECS task in which the
collector, Prometheus, Alertmanager, Loki, Tempo, and Grafana reach each other on localhost
(`infra/terraform/env/observability.tf`). The alert rules and the dashboards aren't copied:
the image (`infra/docker/observability.Dockerfile`) takes them from `infra/compose`, so they
stay one source.

What differs from the local files:
- Every address is `localhost`; Tempo's OTLP receiver is on 4319 and Loki's and Tempo's gRPC
  ports are moved, since the collector has 4317 and the two would share 9095.
- No Langfuse: the collector sends traces to Tempo only.
- Alertmanager's mail server is the environment's Mailpit, filled in when the task starts
  (`@MAILPIT_HOST@`).
- Grafana reads the dashboards from the shared volume, and has an Alertmanager data source
  so its alert pages show what fired.
