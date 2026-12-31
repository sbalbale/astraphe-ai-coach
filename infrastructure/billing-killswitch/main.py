"""Budget kill switch (Cloud Function, Pub/Sub budget alert trigger).

The app is local-only AI by default (backend/app/services/llm_provider.py): it never calls
Gemini unless a self-hoster sets ALLOW_GEMINI=true with a paid key. With Gemini unused this
function is moot: there is no Gemini spend for it to stop. It stays for self-hosters who opt in.

What it does when spend passes the budget: it turns OFF the Generative Language API
(generativelanguage.googleapis.com) for the project, so every Gemini call fails and the app
reports "coach is busy" (it never falls back to anything else).

It deliberately does NOT unlink the billing account any more. Unlinking billing drops the
project onto Gemini's free tier, where Google may use prompts and responses to improve its
products; for athlete health data that is worse than an outage. Re-enable the API by hand
(`gcloud services enable generativelanguage.googleapis.com --project <id>`) after raising the
budget.

This is no longer a hard stop for the project's other Google Cloud spend (Storage, Functions,
egress, ...): billing stays linked. Keep the budget's email alerts on for that.

The function's service account needs `serviceusage.services.disable` on the project
(roles/serviceusage.serviceUsageAdmin).
"""
import base64
import json
import os

from googleapiclient import discovery

PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "astraphe-ai-coach")
GEMINI_SERVICE = "generativelanguage.googleapis.com"


def stop_billing(event, context):
    """Entry point (name kept so the deployed trigger doesn't change)."""
    pubsub_data = base64.b64decode(event["data"]).decode("utf-8")
    budget_data = json.loads(pubsub_data)

    cost = budget_data.get("costAmount", 0)
    budget = budget_data.get("budgetAmount", 0)

    if cost <= budget:
        print(f"Cost ${cost} under budget ${budget}, no action.")
        return

    print(f"Cost ${cost} exceeded budget ${budget}; disabling {GEMINI_SERVICE} (billing stays linked).")
    _disable_gemini_api()


def _disable_gemini_api():
    service = discovery.build("serviceusage", "v1")
    name = f"projects/{PROJECT_ID}/services/{GEMINI_SERVICE}"
    try:
        _disable(service, name)
    except Exception as exc:  # noqa: BLE001 - make a failed kill switch loud in the logs
        print(f"ERROR: could not disable {GEMINI_SERVICE}: {exc!r}. Disable it by hand.")
        raise
    print(f"{GEMINI_SERVICE} disabled for {PROJECT_ID}; Gemini API keys now fail. Billing unchanged.")


def _disable(service, name):
    service.services().disable(
        name=name,
        # Only this API: if another enabled service depends on it the call fails (and is
        # logged below) rather than silently turning off more of the project.
        body={"disableDependentServices": False, "checkIfServiceHasUsage": "SKIP"},
    ).execute()
