"""Premium gates outside the coach router: background coach notes, the readiness push,
and cached AI analysis for accounts that lost premium."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.dependencies import (
    get_current_athlete,
    get_current_gemini_analysis_model,
    get_current_user_tier,
    get_user_db,
)
from app.main import app
from app.routers import analysis
from app.services import coach_notifications as cn
from app.services import notification_prefs as np
from app.services import notification_scheduler as ns


# --- background coach notes ------------------------------------------------------------------

def _recent_workout():
    now = datetime.now(timezone.utc)
    return {"id": "w1", "sport": "bike", "title": "Loop", "started_at": (now - timedelta(hours=2)).isoformat(),
            "ended_at": (now - timedelta(minutes=30)).isoformat(), "duration_seconds": 5100, "tss": 92, "notified_at": None}


def test_free_account_gets_no_debrief():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [_recent_workout()]
    with patch.object(cn, "load_prefs", return_value=np.effective(None)), patch.object(cn, "_photon_configured", return_value=False), patch.object(
        cn, "admin_db"
    ), patch("app.services.tiers.athlete_has_premium", return_value=False) as premium, patch.object(cn, "claim") as claim, patch.object(
        cn, "_compose_debrief"
    ) as compose:
        assert asyncio.run(cn.post_workout_debrief(db, "ath-1", "w1")) is None
    premium.assert_called_once()
    claim.assert_not_called()
    compose.assert_not_called()


def test_free_account_held_debriefs_are_not_pushed():
    db = MagicMock()
    q = db.table.return_value.select.return_value.eq.return_value.eq.return_value.eq.return_value
    q.gte.return_value.not_.is_.return_value.order.return_value.execute.return_value.data = [
        {"id": "l1", "conversation_id": "c1", "created_at": "x"}
    ]
    prefs = np.effective({"types": {"debrief": {"opt": "evening"}}})
    with patch.object(ns.cn, "admin_db"), patch("app.services.tiers.athlete_has_premium", return_value=False), patch.object(
        ns.cn, "claim"
    ) as claim, patch.object(ns.cn, "push_thread") as push:
        ns.send_held_debriefs(db, "a1", prefs, datetime(2026, 11, 3, 19, 5), datetime(2026, 11, 4, 0, 5, tzinfo=timezone.utc))
    claim.assert_not_called()
    push.assert_not_called()


def test_free_account_gets_no_weekly_summary():
    with patch.object(ns.cn, "admin_db"), patch("app.services.tiers.athlete_has_premium", return_value=False), patch.object(
        ns.cn, "claim"
    ) as claim, patch.object(ns, "_compose") as compose:
        ns.send_weekly(MagicMock(), "a1", np.effective(None), datetime(2026, 11, 8, 18, 5))
    claim.assert_not_called()
    compose.assert_not_called()


class _Q:
    def __init__(self, rows):
        self.rows = rows

    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        return SimpleNamespace(data=self.rows)


def test_readiness_push_for_free_has_no_plan_session():
    db = MagicMock()
    tables = {
        "biometrics": [{"readiness_score": 74, "sleep_duration_min": 450}],
        "training_plans": [{"title": "Easy spin", "duration_min": 45, "status": "planned"}],
    }
    db.table.side_effect = lambda name: _Q(tables[name])
    with patch.object(ns.cn, "admin_db"), patch("app.services.tiers.athlete_has_premium", return_value=False), patch.object(
        ns.cn, "claim", return_value="log"
    ), patch("app.services.push.send_push_to_athlete") as push:
        ns.send_readiness(db, "a1", datetime(2026, 11, 4, 6, 10))
    body = push.call_args.kwargs["body"]
    assert "Easy spin" not in body and "planned" not in body.lower()
    assert push.call_args.kwargs["title"] == "Readiness 74 · ready to train"


# --- cached AI analysis ----------------------------------------------------------------------

def test_free_account_gets_fallback_instead_of_cached_ai_text():
    cached = {"content": "AI text from the trial", "fingerprint": "fp", "model": "gemini-x"}
    with patch.object(analysis, "get_cached_analysis", return_value=cached), patch.object(
        analysis, "analysis_cache_is_valid", return_value=True
    ), patch.object(analysis, "_fallback_content", return_value="rule-based text"), patch.object(
        analysis, "upsert_analysis"
    ) as upsert:
        free = analysis._get_or_compute(MagicMock(), "a", "free", "sleep", "2026-11-02", {}, "m")
        premium = analysis._get_or_compute(MagicMock(), "a", "premium", "sleep", "2026-11-02", {}, "m")
    assert free["content"] == "rule-based text" and free["model"] == "fallback"
    upsert.assert_not_called()  # the AI text stays cached for an upgrade
    assert premium["content"] == "AI text from the trial" and premium["cached"] is True


def test_free_account_keeps_its_cached_fallback():
    cached = {"content": "old rule-based", "fingerprint": "fp", "model": "fallback"}
    with patch.object(analysis, "get_cached_analysis", return_value=cached), patch.object(
        analysis, "analysis_cache_is_valid", return_value=True
    ):
        out = analysis._get_or_compute(MagicMock(), "a", "free", "sleep", "2026-11-02", {}, "m")
    assert out["content"] == "old rule-based" and out["cached"] is True


def _dashboard(tier, cached):
    app.dependency_overrides[get_current_athlete] = lambda: "a"
    app.dependency_overrides[get_current_user_tier] = lambda: tier
    app.dependency_overrides[get_current_gemini_analysis_model] = lambda: "m"
    app.dependency_overrides[get_user_db] = lambda: MagicMock()
    try:
        with patch.object(analysis, "_resolve_day_and_offset", return_value=(date(2026, 11, 2), 0)), patch.object(
            analysis, "_load_dashboard_context", return_value={}
        ), patch.object(analysis, "get_cached_analysis", return_value=cached), patch.object(
            analysis, "_fallback_content", return_value="rule-based text"
        ), patch.object(analysis, "_sanitize_analysis_content", side_effect=lambda _t, _c, text: text), patch.object(
            analysis, "_claim_regen", return_value=False
        ):
            with TestClient(app) as c:
                return c.get("/v1/analysis/dashboard-summary").json()["analysis"]
    finally:
        app.dependency_overrides = {}


def test_dashboard_summary_hides_cached_ai_text_from_free():
    cached = {"content": "AI summary", "fingerprint": "fp", "model": "gemini-x"}
    assert _dashboard("free", cached)["content"] == "rule-based text"
    assert _dashboard("premium", cached)["content"] == "AI summary"
    assert _dashboard("free", {**cached, "content": "rule cached", "model": "fallback"})["content"] == "rule cached"
