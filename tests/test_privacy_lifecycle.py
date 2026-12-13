"""清除与旧页面、并发写入及遗留副本之间的边界。"""
from pathlib import Path

from app import main
from app.models import Candidate, ImportTask
from tests.test_account_isolation import csrf, secure_env, upload


def preview(client, headers, name="虚构新候选人", phone="13900009991"):
    content = f"姓名：{name}\n手机号：{phone}\n邮箱：test@example.test"
    response = client.post("/api/import/files", headers=headers,
        data={"job_title": "测试岗位", "jd_text": "Python", "recruitment_type": "autumn"},
        files={"files": ("resume.txt", content.encode(), "text/plain")})
    tid = response.json()["task"]["id"]
    return client.post(f"/api/import/tasks/{tid}/parse", headers=headers).json()["task"]


def remove(client, headers, path):
    return client.post("/api/" + path, headers=headers, data={"confirm": "DELETE"})


def test_pre_upgrade_forms_require_refresh_without_logging_out(request, monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(main, "CSRF_SESSION_KEY", "csrf_token", raising=False)
        client, _, headers, _, _, _ = request.getfixturevalue("secure_env")
        record = upload(client, headers)
        pending = preview(client, headers)
    path = f"candidates/{record['candidate_id']}/delete"
    url = f"/api/import/tasks/{pending['id']}/supplement"
    form = {"version": pending["preview"]["revision"], "name": "核对资料"}
    assert remove(client, headers, path).status_code == 403
    refreshed = {"X-CSRF-Token": csrf(client, "/import")}
    assert client.post(url, headers=headers, data=form).status_code == 403
    assert client.post(url, headers=refreshed, data=form).status_code == 200
    assert remove(client, refreshed, path).status_code == 200


def test_stale_candidate_form_cannot_delete_next_resume(secure_env):
    client, _, headers, _, factory, _ = secure_env
    old = upload(client, headers)
    path = f"candidates/{old['candidate_id']}/delete"
    assert "/api/" + path in client.get(f"/candidates/{old['candidate_id']}").text
    assert remove(client, headers, path).status_code == 200
    new = upload(client, headers, name="后来的人", phone="13900009992")
    stale = remove(client, headers, path)
    with factory() as db:
        task = db.get(ImportTask, new["task_id"])
        assert stale.status_code in (404, 409) and task and Path(task.files[0].file_path).is_file()
        assert db.get(Candidate, new["candidate_id"]).name == "后来的人"
        assert new["application_id"] != old["application_id"]


def test_stale_preview_cannot_edit_or_confirm_another_import(secure_env):
    client, _, headers, _, _, _ = secure_env
    old = upload(client, headers)
    url = f"/api/import/tasks/{old['task_id']}"
    revision = client.get(url).json()["preview"]["revision"]
    assert remove(client, headers, f"candidates/{old['candidate_id']}/delete").status_code == 200
    new = preview(client, headers)
    for action in ("supplement", "confirm", "reject", "parse"):
        response = client.post(f"{url}/{action}", headers=headers, data={"version": revision, "name": "旧页面资料"})
        assert response.status_code in (404, 409, 422), action
    current = client.get(f"/api/import/tasks/{new['id']}").json()
    assert current["preview"] == new["preview"] and current["status"] == "needs_review"
