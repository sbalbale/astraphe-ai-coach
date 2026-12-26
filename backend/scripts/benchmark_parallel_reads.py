"""
Wall time of the dashboard / analysis / biometrics endpoints with every database call
slowed to 30 ms, using the in-memory fake client from tests/test_parallel_reads.py.
The wall time divided by 30 ms is roughly the number of serial round trips.

    cd backend && python scripts/benchmark_parallel_reads.py
"""
import os, sys, time, statistics
os.environ["BACKGROUND_LOOPS_ENABLED"]="false"; os.environ["ASTRAPHE_IGNORE_DOTENV"]="1"; os.environ.setdefault("APP_ENV","development")
import logging; logging.disable(logging.CRITICAL)
_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(_root, "tests"), _root]
import test_parallel_reads as t
from app.main import app
from app.dependencies import get_current_athlete, get_current_user_tier, get_current_gemini_analysis_model, get_user_db
from fastapi.testclient import TestClient
DELAY=0.03
cases = [
 ("dashboard-summary, default day (no row yet today -> carry-forward lookup)", True, "/v1/analysis/dashboard-summary"),
 ("dashboard-summary, ?day= with today's row", True, "/v1/analysis/dashboard-summary?day=2026-11-02"),
 ("recovery, default day (incl. _get_or_compute cache read + upsert)", True, "/v1/analysis/recovery"),
 ("strain, default day (incl. _get_or_compute)", True, "/v1/analysis/strain"),
 ("/v1/biometrics, default page (cache miss)", True, "/v1/biometrics"),
]
holder = {}
app.dependency_overrides[get_current_athlete] = lambda: t.ATHLETE
app.dependency_overrides[get_current_user_tier] = lambda: "free"
app.dependency_overrides[get_current_gemini_analysis_model] = lambda: "m"
app.dependency_overrides[get_user_db] = lambda: holder["db"]
print("| endpoint | db calls | median wall | ≈ serial waits |\n|---|---|---|---|")
with TestClient(app) as c:
    for name, rec, path in cases:
        walls=[]; calls=0
        for i in range(8):
            db = t.FakeDb(t.make_tables(rec), delay_s=DELAY); holder["db"]=db
            t0=time.perf_counter(); r=c.get(path); w=time.perf_counter()-t0
            assert r.status_code==200, r.text
            if i: walls.append(w)
            calls=len(db.calls)
        med=statistics.median(walls)
        print(f"| {name} | {calls} | {med*1000:.0f} ms | {med/DELAY:.1f} |")
