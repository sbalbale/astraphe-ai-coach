# Third-party dashboards

These dashboards are vendored from grafana.com or from the exporter's repository. Only their data source references, uid and title were changed, plus the edits noted below.

| File | Source | License |
|---|---|---|
| node-exporter-full.json | grafana.com/dashboards/1860, github.com/rfmoz/grafana-dashboards | LGPL-3.0 |
| k8s-global.json, k8s-namespaces.json, k8s-nodes.json, k8s-pods.json | grafana.com/dashboards/15757-15760, github.com/dotdc/grafana-dashboards-kubernetes | Apache-2.0 |
| redis.json | grafana.com/dashboards/763 (revision 6), published by the exporter's author; same panels as `contrib/grafana_prometheus_redis_dashboard.json` in github.com/oliver006/redis_exporter | MIT |
| postgres.json | `postgres_mixin/dashboards/postgres-overview.json` in github.com/prometheus-community/postgres_exporter at v0.21.1 (derived from grafana.com/dashboards/455) | Apache-2.0 |

To update, download the latest revision from grafana.com (or the file from the repo tag), then re-apply the same edits: replace `${DS_PROMETHEUS}` (or `${DS_PROM}`) with `prometheus`, drop `__inputs`, set `id` to null, and keep the uid and title. Where the dashboard has a datasource variable, set its current value to `prometheus`.

Extra edit: in postgres.json, the `db` variable no longer hides the `postgres` database (upstream filters `datname!~"template.*|postgres"`), because Supabase keeps everything there.

The Longhorn dashboard (grafana.com/dashboards/17626) used to be vendored here. It was removed because it carries no license, so it can't be redistributed. Import it by ID in Grafana instead (see the observability README).

These third-party files keep their own licenses, listed above. ASTRAPHE's own license (see `/LICENSE` and `/LICENSING.md`) does not apply to them.
