import pytest
from types import SimpleNamespace

from app.services.ai_coach import (
    _calendar_preface,
    _extract_athlete_message_from_text,
    _extract_athlete_message_from_model_output,
    _extract_non_thought_text_from_response,
    _load_conversation_history,
    load_coach_instructions,
    _extract_grounding_sources,
    _normalize_relative_tool_dates,
)


def test_markdown_prompt_loading():
    # Ensure the coach behavior file is successfully read
    instructions = load_coach_instructions()
    assert "Astraphe AI" in instructions
    assert "Tool Use Discipline" in instructions or "simulate_training_impact" in instructions
    assert "Live Web Search" in instructions
    assert "<response>" in instructions


def test_coach_prompt_discourages_habitual_emoji_use():
    instructions = load_coach_instructions()

    assert "✨" not in instructions
    assert "You may use a relevant emoji" not in instructions
    assert "many responses should have no emoji" in instructions
    assert "default closing flourish" in instructions
    assert "Response Calibration Examples" in instructions


def test_coach_prompt_session_feedback_includes_performance_metrics():
    instructions = load_coach_instructions()
    assert "session performance" in instructions.lower() or "what they actually did" in instructions
    assert "avg_hr" in instructions or "avg HR" in instructions
    assert "Load Only, Ignores What They Did" in instructions


def test_coach_prompt_prefers_selective_data_over_dashboard_dumps():
    instructions = load_coach_instructions()
    assert "selective" in instructions.lower() or "one or two" in instructions.lower()
    assert "metric-heavy" in instructions.lower() or "dashboard dump" in instructions.lower()
    assert "strengthen" in instructions.lower() or "backs up" in instructions.lower()
    assert "Metric Stack" in instructions or "Dashboard Voice" in instructions
    assert "Route / Opinion" in instructions


def test_extract_athlete_message_strips_scratchpad_tags():
    raw = (
        "<scratchpad>Internal planning only.</scratchpad>"
        "<response>Because your HRV dipped, rest today.</response>"
    )
    assert _extract_athlete_message_from_text(raw) == "Because your HRV dipped, rest today."


def test_extract_athlete_message_prefers_final_response_xml():
    raw = (
        "<scratchpad>Internal planning only. <response>Wrong draft.</response></scratchpad>\n"
        "<response>Because your HRV dipped, rest today.</response>"
    )
    assert _extract_athlete_message_from_text(raw) == "Because your HRV dipped, rest today."


def test_extract_model_output_filters_thought_parts():
    response = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(text="THOUGHT: Hidden reasoning.\n\n", thought=True),
                        SimpleNamespace(text="<response>Keep the swim easy today.</response>", thought=False),
                    ]
                )
            )
        ],
        text="THOUGHT: Hidden reasoning.\n\n<response>Fallback should not be needed.</response>",
    )

    assert _extract_non_thought_text_from_response(response) == "<response>Keep the swim easy today.</response>"
    assert _extract_athlete_message_from_model_output(response) == "Keep the swim easy today."


def test_extract_model_output_uses_thought_parts_when_no_visible_text():
    response = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(
                            text="<response>Nice ride — keep tomorrow aerobic.</response>",
                            thought=True,
                        ),
                    ]
                )
            )
        ],
        text="",
    )

    assert _extract_non_thought_text_from_response(response) == (
        "<response>Nice ride — keep tomorrow aerobic.</response>"
    )
    assert _extract_athlete_message_from_model_output(response) == (
        "Nice ride — keep tomorrow aerobic."
    )


def test_extract_model_output_prefers_response_text_over_thought_only_parts():
    response = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(text="THOUGHT: Hidden reasoning.", thought=True),
                    ]
                )
            )
        ],
        text="THOUGHT: Hidden reasoning.",
    )

    assert _extract_non_thought_text_from_response(response) == "THOUGHT: Hidden reasoning."


def test_extract_athlete_message_strips_gemma_proactive_planning_dump():
    raw = (
        "* Trigger: sleep_debt_min is 102.0 (threshold 90).\n"
        "* Athlete: Sean.\n"
        "* Current state: Recovery score is 75 (Recovered), TSB is -5.07 (Productive/Fresh), "
        "but there is a significant sleep debt.\n"
        "* Goal: 2-3 sentences, name the metric, recommend decisive action, no time-of-day greeting, "
        "Astraphe AI voice.\n"
        "* Constraint check: No quotation marks. Use bolding/italics for emphasis.\n"
        "* Metric to cite: Sleep debt (102 minutes).\n"
        "* Action: Prioritize early sleep tonight to clear the debt.\n"
        "* Draft: Your sleep debt has climbed to 102 minutes, which is starting to outweigh your "
        "otherwise solid recovery score of 75. I recommend getting to bed an hour earlier tonight "
        "to clear that deficit and protect your readiness for the weekend. 🔋 Your sleep debt has "
        "climbed to 102 minutes, which is starting to outweigh your otherwise solid recovery score "
        "of 75. I recommend getting to bed an hour earlier tonight."
    )
    out = _extract_athlete_message_from_text(raw)
    assert "* Trigger:" not in out
    assert "Constraint check" not in out
    assert "Metric to cite" not in out
    assert out.startswith("Your sleep debt has climbed")
    assert "102 minutes" in out
    assert out.count("Your sleep debt has climbed") == 1


def test_extract_model_output_sanitizes_thought_only_gemma_planning_dump():
    planning = (
        "* Trigger: sleep_debt_min is 102.0 (threshold 90).\n"
        "* Draft: Your sleep debt has climbed to 102 minutes. Get to bed earlier tonight."
    )
    response = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[SimpleNamespace(text=planning, thought=True)]
                )
            )
        ],
        text="",
    )
    assert _extract_athlete_message_from_model_output(response) == (
        "Your sleep debt has climbed to 102 minutes. Get to bed earlier tonight."
    )


def test_extract_athlete_message_strips_thought_prefix_fallback():
    raw = (
        "THOUGHT: Check TSB, HRV, and recovery before answering.\n\n"
        "That changes things significantly! Keep the ball-machine tennis controlled."
    )
    out = _extract_athlete_message_from_text(raw)
    assert out.startswith("That changes things significantly!")
    assert "THOUGHT:" not in out


def test_extract_athlete_message_strips_thinking_dump_before_ready_marker():
    raw = (
        "The user is asking for advice on training intensity next week.\n"
        "* Current Date: 2026-05-22 (Friday).\n"
        "* Current TSB (Form): -13.86.\n"
        "* Step 1: Simulate the impact of the Pemi Loop.\n"
        "* Wait, I should check if I can use simulate_training_impact.\n"
        "*Ready.*Because the Pemi Loop is going to be such a massive physiological tax, "
        "next week needs to be a dedicated Recovery week.\n"
        "| Day | Discipline | Duration | Intensity/Zone |\n"
        "| Mon | Rest | - | Complete Rest |"
    )
    out = _extract_athlete_message_from_text(raw)
    assert "The user is asking" not in out
    assert "Step 1:" not in out
    assert "Wait, I should" not in out
    assert out.startswith("Because the Pemi Loop")
    assert "Recovery week" in out
    assert "Day | Discipline" in out or "Mon | Rest" in out


def test_extract_athlete_message_strips_scratchpad_without_response_tags():
    raw = (
        "<scratchpad>\n"
        "Plan the deload week.\n"
        "* Constraint Check: cite a metric.\n"
        "</scratchpad>\n"
        "Given how much your HRV has dipped, I would recommend complete rest."
    )
    out = _extract_athlete_message_from_text(raw)
    assert "Constraint Check" not in out
    assert "Plan the deload" not in out
    assert out.startswith("Given how much your HRV")


def test_extract_athlete_message_strips_triathlon_planning_dump():
    raw = (
        "The user is asking about their swimming performance and how to improve front crawl.\n"
        "750m breaststroke at 2:15/100m.\n"
        "* Is this good? For a beginner triathlete, it is a solid baseline.\n"
        "* The search results say the Cohasset swim is a 0.25-mile ocean swim.\n"
        "Plan:\n"
        "Acknowledge the race and the swim effort.\n"
        "Constraint Check:\n"
        "No quotation marks for emphasis.\n"
        "Let's refine the Is it good part.\n"
        "Final response structure:\n"
        "That 750m effort is a fantastic baseline, Sean! To answer your question: "
        "an average of 2:15 per 100m for breaststroke is a very solid starting point.\n"
        "How to Improve Your Front Crawl\n"
        "Start with catch-up drill and fingertip drag drill."
    )
    out = _extract_athlete_message_from_text(raw)
    assert out.startswith("That 750m effort")
    assert "The user is asking" not in out
    assert "Plan:" not in out
    assert "Constraint Check" not in out
    assert "Final response structure" not in out
    assert "Let's refine" not in out
    assert "2:15 per 100m" in out


def test_extract_athlete_message_strips_followup_planning_dump_with_metrics():
    raw = (
        "Remind them of the metrics: Their recovery score (79) and TSB (-5.92) still support this.\n"
        "Ask if they want me to schedule the Threshold Run for Wednesday or if they want to pivot the whole day's plan.\n"
        "Wait, the user's message means this sequence is their plan for Wednesday.\n"
        "Plan:\n"
        "Acknowledge that ball machine work is much lower impact/intensity.\n"
        "Metric Check: TSB -5.92 is Productive.\n"
        "That changes things significantly! Hitting from a ball machine is much more controlled.\n"
        "Since the tennis will be lower intensity, your Wednesday multi-sport day looks much safer."
    )
    out = _extract_athlete_message_from_text(raw)
    assert out.startswith("That changes things significantly!")
    assert "Remind them" not in out
    assert "Ask if" not in out
    assert "Wait, the user's message" not in out
    assert "Plan:" not in out
    assert "Wednesday multi-sport day" in out


def test_calendar_preface_includes_named_weekday_dates():
    calendar = {
        "current_local_weekday": "Monday",
        "current_local_date": "2026-05-25",
        "tomorrow_weekday": "Tuesday",
        "tomorrow_date": "2026-05-26",
        "upcoming_weekdays": {
            "Monday": "2026-05-25",
            "Tuesday": "2026-05-26",
            "Wednesday": "2026-05-27",
        },
    }
    preface = _calendar_preface("This is all for Wednesday.", calendar)
    assert "Wednesday: 2026-05-27" in preface
    assert "preserve the previously discussed workout date" in preface


def test_normalize_schedule_date_from_named_weekday():
    calendar = {
        "current_local_date": "2026-05-25",
        "tomorrow_date": "2026-05-26",
        "upcoming_weekdays": {
            "Monday": "2026-05-25",
            "Tuesday": "2026-05-26",
            "Wednesday": "2026-05-27",
        },
    }
    out = _normalize_relative_tool_dates(
        "schedule_workout",
        {"date": "2026-05-26", "sport": "bike"},
        message="This is all for Wednesday.",
        calendar=calendar,
    )
    assert out["date"] == "2026-05-27"


def test_load_conversation_history_sanitizes_persisted_ai_reasoning(fake_db, test_athlete_id):
    fake_db._table_seeds["coach_messages"] = [
        {
            "role": "ai",
            "content": (
                "The user is asking about their swimming performance.\n"
                "Plan:\n"
                "Answer directly.\n"
                "That 750m effort is a fantastic baseline, Sean!"
            ),
            "image_urls": [],
            "created_at": "2026-05-25T19:00:00Z",
        }
    ]

    rows = _load_conversation_history(fake_db, test_athlete_id, "00000000-0000-4000-8000-0000000000fc")

    assert rows[0]["content"] == "That 750m effort is a fantastic baseline, Sean!"


def test_get_conversation_messages_sanitizes_persisted_ai_reasoning(coach_client, fake_db):
    fake_db._table_seeds["coach_messages"] = [
        {
            "id": "leaky-message",
            "role": "ai",
            "content": (
                "The user is asking about front crawl.\n"
                "Constraint Check:\n"
                "Cite a metric.\n"
                "That 750m effort is a fantastic baseline, Sean!"
            ),
            "image_urls": [],
            "created_at": "2026-05-25T19:00:00Z",
        }
    ]

    response = coach_client.get("/v1/coach/conversations/00000000-0000-4000-8000-0000000000fc/messages")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["messages"][0]["content"] == "That 750m effort is a fantastic baseline, Sean!"


def test_extract_grounding_sources_dedupes_and_skips_empty():
    web_a = SimpleNamespace(title="Forecast", uri="https://weather.example/a")
    web_b = SimpleNamespace(title="Race", uri="https://race.example/")
    chunk_a = SimpleNamespace(web=web_a)
    chunk_b = SimpleNamespace(web=web_b)
    chunk_nop = SimpleNamespace(web=None)
    gm = SimpleNamespace(grounding_chunks=[chunk_a, chunk_nop, chunk_a, chunk_b])
    cand = SimpleNamespace(grounding_metadata=gm)
    resp = SimpleNamespace(candidates=[cand])
    out = _extract_grounding_sources(resp)
    assert out == [
        {"title": "Forecast", "url": "https://weather.example/a"},
        {"title": "Race", "url": "https://race.example/"},
    ]


def test_coach_api_response(coach_client, test_athlete_id, monkeypatch):
    """
    End-to-end exercise of POST /v1/coach/message with all external services
    (Supabase + Gemini) replaced by in-process fakes. Validates the response
    contract and the route's orchestration of conversation + message persistence.
    """
    from app.routers import coach as coach_router

    # Stub the two Gemini-touching calls inside the route so the agentic loop
    # and the title generator never reach for the real SDK.
    monkeypatch.setattr(
        coach_router,
        "get_coach_response",
        lambda *args, **kwargs: (
            "Light spin only — protect glycogen and CNS for the exam.",
            [{"title": "Pre-exam fueling", "url": "https://example.com/fuel"}],
        ),
    )
    monkeypatch.setattr(
        coach_router,
        "generate_coach_conversation_title",
        lambda *args, **kwargs: "Exam Day Training",
    )

    payload = {
        "message": "I have an exam today, how should I train?",
        "recent_tss": 50.0,
    }
    response = coach_client.post("/v1/coach/message", json=payload)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    assert body["conversation_id"] == "00000000-0000-4000-8000-0000000000fc"
    assert "reply" in body
    assert body["reply"].startswith("Light spin")
    assert body["sources"] == [
        {"title": "Pre-exam fueling", "url": "https://example.com/fuel"}
    ]