from collections import Counter
from datetime import timedelta

from sqlalchemy import event

from app.models import Application, Evaluation, EvaluationAttempt, Interview, utc_now
from app.ownership import account_scope
from tests.test_account_isolation import secure_env, upload


def test_one_row_loads_only_latest_history(secure_env):
    client, _, headers, _, factory, (owner, _) = secure_env
    record = upload(client, headers)
    with account_scope(owner), factory.begin() as db:
        app = db.get(Application, record["application_id"])
        now = utc_now()
        for i in range(100):
            evaluation = Evaluation(application_id=app.id, job_version_id=app.job_version_id, model="fixture",
                                    reason=str(i), scores=[], total_score=i, created_at=now - timedelta(minutes=i))
            attempt = EvaluationAttempt(application_id=app.id, input_snapshot={}, status="done")
            interview = Interview(application_id=app.id, round=100-i)
            db.add_all([evaluation, attempt, interview])
            if i == 0:
                latest_interview = interview
        db.flush()
        expected = (0, attempt.id, latest_interview.id)
    loaded = Counter()
    def count(obj, _):
        loaded[type(obj).__name__] += 1
    models = (Evaluation, EvaluationAttempt, Interview)
    for model in models:
        event.listen(model, "load", count)
    try:
        [row] = client.get("/api/candidates?limit=1").json()
    finally:
        for model in models:
            event.remove(model, "load", count)
    assert (row["score"], row["evaluation_attempt"]["id"], row["interview_id"]) == expected
    assert loaded == {"Evaluation": 1, "EvaluationAttempt": 1, "Interview": 1}
    assert client.get(f"/candidates/{record['candidate_id']}").text.count("· fixture · 规则") == 100


def test_phone_search_matches_displayed_number(secure_env):
    client, other, headers, _, _, _ = secure_env
    record = upload(client, headers, phone="13900004567")
    response = client.get("/api/candidates", params={"q": "00004567"})
    assert [r["id"] for r in response.json()] == [record["application_id"]]
    assert other.get("/api/candidates?q=00004567").json() == []
