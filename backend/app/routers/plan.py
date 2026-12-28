import asyncio

from fastapi import APIRouter, Depends, HTTPException
from typing import Optional
from datetime import date, timedelta
from app.dependencies import get_current_athlete, get_current_user_tier, get_user_db
from app.services.tiers import has_premium_access

router = APIRouter(prefix="/v1/plan", tags=["Training Plan"])

# The columns the response below reads. All exist, so each row has the same keys (and the
# .get calls the same values) as with select("*").
_PLAN_SELECT = "planned_date,sport,title,duration_min,target_tss,status,description"

@router.get("")
async def get_training_plan(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    db = Depends(get_user_db)
):
    """Returns the athlete's training plan for a date range."""
    if not has_premium_access(tier):
        raise HTTPException(status_code=403, detail="Premium membership required for Training Plan.")
    if not start_date or not end_date:
        from app.services.time_utils import athlete_local_date

        today = await asyncio.to_thread(athlete_local_date, db, athlete_id)
        start_date = start_date or today
        end_date = end_date or (today + timedelta(days=7))
    
    plan_res = await asyncio.to_thread(db.table("training_plans").select(_PLAN_SELECT).eq("athlete_id", athlete_id).gte("planned_date", start_date.isoformat()).lte("planned_date", end_date.isoformat()).order("planned_date").execute)

    workouts = []
    plan_dict = {}

    for row in plan_res.data:
        d = date.fromisoformat(row["planned_date"])
        day = str(d.day)
        
        workouts.append({
            "type": row["sport"],
            "title": row["title"],
            "date": d.strftime("%a"),
            "duration": f'{row.get("duration_min", 0)}m',
            "load": row.get("target_tss", 0)
        })
        
        plan_dict[day] = {
            "type": row["sport"],
            "title": row["title"],
            "duration": f'{row.get("duration_min", 0)} min',
            "tss": row.get("target_tss", 0),
            "status": row["status"],
            "note": row.get("description", "")
        }

    return {
        "workouts": workouts,
        "plan": plan_dict
    }