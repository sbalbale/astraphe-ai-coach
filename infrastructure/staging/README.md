# Staging API (Stripe test mode)

`astraphe-api-staging`: one pod of the production API image with a Stripe **test-mode**
key, for testing web checkout with test cards. Applied by hand, never by Flux or CI; not
running unless someone applies it.

| File | What |
|---|---|
| `astraphe-api-staging.yaml` | Deployment + ClusterIP Service. The safety switches (`BACKGROUND_LOOPS_ENABLED=false`, `PUSH_DELIVERY_ENABLED=false`, `EMAIL_DELIVERY=off`, `STRIPE_REQUIRE_TEST_MODE=true`, no Redis) are set in `env`, so no Secret can undo them |
| `astraphe-staging-env.secret.example.yaml` | Template for Secret `astraphe-staging-env` (test key, test webhook secret, test price ids, staging URLs). Placeholders only; not a kustomize resource |
| `kustomization.yaml` | `kubectl apply -k infrastructure/staging` / `kubectl delete -k infrastructure/staging` |

`scripts/validate-k8s.sh` schema-checks these files. Setup, safety analysis and how to test:
[docs/PAYMENTS_TESTING.md](../../docs/PAYMENTS_TESTING.md).
