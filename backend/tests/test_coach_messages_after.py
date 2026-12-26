"""GET /conversations/{id}/messages: the `after` cursor and the narrow attachment projection."""

CID = "00000000-0000-4000-8000-0000000000fc"


def _record_message_queries(fake_db):
    """Wrap the coach_messages query so the test can see select()/gt() arguments."""
    calls: list[tuple] = []
    orig_table = fake_db.table

    def table(name):
        q = orig_table(name)
        if name != "coach_messages":
            return q
        orig_select, orig_gt = q.select, q.gt

        def select(*a, **k):
            calls.append(("select", a))
            return orig_select(*a, **k)

        def gt(*a, **k):
            calls.append(("gt", a))
            return orig_gt(*a, **k)

        q.select, q.gt = select, gt
        return q

    fake_db.table = table
    return calls


def test_messages_without_after_has_no_cursor_filter(coach_client, fake_db):
    calls = _record_message_queries(fake_db)
    fake_db._table_seeds["coach_messages"] = [
        {"id": "m1", "role": "user", "content": "hi", "created_at": "2026-05-25T19:00:00+00:00"},
    ]
    res = coach_client.get(f"/v1/coach/conversations/{CID}/messages")
    assert res.status_code == 200, res.text
    assert [c for c in calls if c[0] == "gt"] == []
    assert res.json()["messages"][0]["attachments"] == []


def test_messages_after_filters_on_created_at(coach_client, fake_db):
    calls = _record_message_queries(fake_db)
    res = coach_client.get(
        f"/v1/coach/conversations/{CID}/messages",
        params={"after": "2026-05-25T19:00:00.123456+00:00"},
    )
    assert res.status_code == 200, res.text
    gts = [c[1] for c in calls if c[0] == "gt"]
    assert gts == [("created_at", "2026-05-25T19:00:00.123456+00:00")]


def test_messages_after_naive_timestamp_is_utc(coach_client, fake_db):
    calls = _record_message_queries(fake_db)
    res = coach_client.get(f"/v1/coach/conversations/{CID}/messages", params={"after": "2026-05-25T19:00:00"})
    assert res.status_code == 200, res.text
    assert [c[1] for c in calls if c[0] == "gt"] == [("created_at", "2026-05-25T19:00:00+00:00")]


def test_messages_after_rejects_garbage(coach_client, fake_db):
    res = coach_client.get(f"/v1/coach/conversations/{CID}/messages", params={"after": "not-a-date"})
    assert res.status_code == 422


def test_messages_select_never_pulls_document_text(coach_client, fake_db):
    calls = _record_message_queries(fake_db)
    fake_db._table_seeds["coach_messages"] = [
        {
            "id": "m1",
            "role": "user",
            "content": "my plan",
            "created_at": "2026-05-25T19:00:00+00:00",
            "att0_name": "plan.docx",
            "att0_kind": "docx",
            "att1_name": None,
            "att1_kind": "pdf",
            "att2_name": None,
            "att2_kind": None,
        }
    ]
    res = coach_client.get(f"/v1/coach/conversations/{CID}/messages")
    assert res.status_code == 200, res.text
    (select_args,) = [c[1] for c in calls if c[0] == "select"]
    columns = select_args[0].split(",")
    # Only JSON-path projections of name/kind; never the raw attachments column.
    assert "attachments" not in columns
    assert "att0_name:attachments->0->>name" in columns
    msg = res.json()["messages"][0]
    assert msg["attachments"] == [{"name": "plan.docx", "kind": "docx"}, {"name": "document", "kind": "pdf"}]
    assert not any(k.startswith("att") and k != "attachments" for k in msg)


def test_messages_raw_attachments_still_stripped(coach_client, fake_db):
    fake_db._table_seeds["coach_messages"] = [
        {
            "id": "m1",
            "role": "user",
            "content": "x",
            "created_at": "2026-05-25T19:00:00+00:00",
            "attachments": [{"name": "a.pdf", "kind": "pdf", "content": "SECRET TEXT"}, "junk"],
        }
    ]
    res = coach_client.get(f"/v1/coach/conversations/{CID}/messages")
    assert res.json()["messages"][0]["attachments"] == [{"name": "a.pdf", "kind": "pdf"}]
    assert "SECRET TEXT" not in res.text
