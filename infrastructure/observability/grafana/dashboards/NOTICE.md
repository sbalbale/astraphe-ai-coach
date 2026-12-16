# Third-party dashboards

These dashboards are vendored from grafana.com. Only their data source references, uid and title were changed.

| File | Source | License |
|---|---|---|
| node-exporter-full.json | grafana.com/dashboards/1860, github.com/rfmoz/grafana-dashboards | LGPL-3.0 |
| k8s-global.json, k8s-namespaces.json, k8s-nodes.json, k8s-pods.json | grafana.com/dashboards/15757-15760, github.com/dotdc/grafana-dashboards-kubernetes | Apache-2.0 |

To update, download the latest revision from grafana.com, then re-apply the same edits: replace `${DS_PROMETHEUS}` with `prometheus`, drop `__inputs`, and keep the uid and title.
