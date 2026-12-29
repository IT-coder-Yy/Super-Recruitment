import json

import pytest
from sqlalchemy import select

from app.ai.service import _weekly_days
from app.models import Application, ImportTask, ResumeParseRun
from app.services import imports
from app.services.evaluations import matching_input
from app.services.imports import build_rule_parse
from tests.test_acceptance_remaining import upload
from tests.test_demo_contracts import env, post


@pytest.mark.parametrize("text,expected", [
    ("只会 SQL，不会 Python, Java, Redis。", ["SQL"]),
    ("只会 SQL，不会 Python，Java，Redis。", ["SQL"]),
    ("只会 SQL，不会 Python、Java、Redis。", ["SQL"]),
    ("Python、Java、Redis 都不会", []),
    ("本人对 Python、Java、Redis 均不了解", []),
    ("熟悉 Python、SQL，Java、Redis 都不会", ["Python", "SQL"]),
    ("只会 SQL、不会 Python、Java、Redis", ["SQL"]),
    ("熟悉 SQL、队友负责 Python", ["SQL"]),
    ("不会 Python、Java 已掌握", ["Java"]),
    ("只会 SQL，Python, Java, Redis 均未掌握。", ["SQL"]),
    ("Python，Java，Redis 都不熟悉，擅长 SQL", ["SQL"]),
    ("不会 Python，Java 已掌握", ["Java"]),
    ("不会 Python，Java、Redis 都已掌握", ["Java", "Redis"]),
    ("只会 SQL，不会 Python，Java、Redis 都没真正用过", ["SQL"]),
    ("只会 SQL，不会 Python，Java、Redis 都不曾使用", ["SQL"]),
    ("会 SQL，Python、Java 都谈不上熟悉", ["SQL"]),
    ("会 SQL，Python, Java, Redis 没独立用过", ["SQL"]),
    ("只会 SQL，不会 Python，Java、Redis 仅由组长使用", ["SQL"]),
    ("只会 SQL，不会 Python，Java、Redis 都是团队成员使用", ["SQL"]),
    ("SQL 由本人维护，Java，Redis 由同学负责", ["SQL"]),
    ("我和其他成员都会用 SQL，但不会 Python", ["SQL"]),
    ("我和其他同事使用 SQL，Java 是同组成员使用", ["SQL"]),
    ("组长写 Python，我写 Java 和 Redis", ["Java", "Redis"]),
    ("SQL 是我写的，Java 是同事写的", ["SQL"]),
    ("SQL 是我用的，Java、Redis 从来都没用过", ["SQL"]),
    ("我使用 SQL 并不熟悉 Java", ["SQL"]),
    ("我会 SQL，Java、Redis 一窍不通", ["SQL"]),
    ("组长使用 Java，本人与同事都用 SQL", ["SQL"]),
    ("我和其他成员都不会 Python，队友会用 Java", []),
    ("不会 Python，Java、Redis 都会写", ["Java", "Redis"]),
    ("不会 Python, Java, Redis 都能写", ["Java", "Redis"]),
    ("不会 Python，项目中使用 SQL 开发接口", ["SQL"]),
    ("我在学习 Python 的同时使用 SQL", ["SQL"]),
    ("我使用 SQL 并在学习 Java", ["SQL"]),
    ("我使用 SQL 而非 Python、Java", ["SQL"]),
    ("不会 Python，Java，Redis 我已掌握", ["Redis"]),
    ("不会 Python，Java，Redis 我都已掌握", ["Java", "Redis"]),
    ("SQL，其他成员都在使用 Java", ["SQL"]),
    ("组长使用 Java，负责 Redis 维护，本人负责 SQL", ["SQL"]),
    ("我作为组长使用 SQL，而同事负责 Java", ["SQL"]),
    ("以下技术没真正用过：\n- Java\n- Python\n本人熟悉 SQL", ["SQL"]),
    ("Java、Redis 都不太熟悉", []),
    ("Java、Redis 并非我擅长的技能，工作中只用 SQL", ["SQL"]),
    ("熟悉 SQL，Java，Redis 都不是特别熟悉", ["SQL"]),
    ("Java，Redis，不太熟悉", []),
    ("Java，Redis 我不太会", []),
    ("只会 SQL，Java，Redis 不太熟悉", ["SQL"]),
    ("只会 SQL、Java，Redis 都不太熟悉", ["SQL"]),
    ("会 Python、Java，Redis 不了解", ["Python", "Java"]),
    ("不会 Python，Java，SQL 已掌握", ["SQL"]),
    ("我在学习 Java，未掌握 Redis，只会 SQL", ["SQL"]),
    ("我在学习平台使用 Java", ["Java"]),
    ("熟悉 SQL，Java、Redis 不太熟悉", ["SQL"]),
    ("本人有 SQL 项目经验，Java、Redis 都不太熟悉", ["SQL"]),
    ("Java，Redis 均不是很熟练，但会用 SQL", ["SQL"]),
    ("Java、Redis 都不太会用，SQL 掌握了", ["SQL"]),
    ("只会 SQL，Java，Redis 由同事负责", ["SQL"]),
    ("不会 Python，Java、Redis 都会用", ["Java", "Redis"]),
    ("不会 Python、Java，Redis 都会用", ["Java", "Redis"]),
    ("不会 Python、Java，Redis 和 SQL 都会用", ["SQL", "Redis"]),
    ("不会 Python、Java，我平时都使用 Redis", ["Redis"]),
    ("不会 Python，Java、Redis 都会用来做后端开发", ["Java", "Redis"]),
    ("不会 Python，Java、Redis 都有项目经验", ["Java", "Redis"]),
    ("不会 Python, Java, Redis 都会用", ["Java", "Redis"]),
    ("不会 Python，Java，Redis 均能熟练使用", ["Java", "Redis"]),
    ("不会 Python，Java、Redis 都不会用，SQL 会用", ["SQL"]),
    ("不会 Python，参加 Java 技术交流会", []),
    ("不熟悉 Python，Java，使用 SQL 开发安全系统", ["SQL"]),
    ("以下技能都不太熟悉：\n- Python\n- Java\n- Redis\n熟悉 SQL", ["SQL"]),
    ("不会 Python，Java 未掌握，SQL 已掌握", ["SQL"]),
    ("不会 Python，但会 Java", ["Java"]),
    ("不会 Python，熟悉 Java，Redis。", ["Java", "Redis"]),
    ("不会 Python, Java。掌握 SQL", ["SQL"]),
    ("以下技能均不会：\n- Python；\n- Java。\n- Redis\n项目：使用 SQL", ["SQL"]),
    ("以下技能均不会。\n- Java\n- Python\n- 已掌握 SQL", ["SQL"]),
    ("以下技能均不会\nPython\nJava\n会 SQL", ["SQL"]),
    ("不会 Python,\nJava,\nRedis\n技能：SQL", ["SQL"]),
])
def test_negation_covers_the_list_but_not_a_new_statement(text, expected):
    assert build_rule_parse("技能：" + text)["candidate"]["skills"] == expected


@pytest.mark.parametrize("skills,expected", [
    ("只会 SQL，不会 Python，Java、Redis 都没真正用过", ["SQL"]),
    ("只会 SQL，Python、Java、Redis 都不会", ["SQL"]),
    ("Java、Redis 都不太熟悉", ["SQL"]),
    ("不会 Python，Java、Redis 都会用", ["Java", "SQL", "Redis"]),
])
def test_confirmed_skills_match_preview_and_evaluation_input(env, skills, expected):
    client, headers, factory = env
    raw = ("姓名：程果\n手机号：13900009991\n邮箱：fruit@example.test\n"
           f"技能：{skills}。\n项目：使用 SQL 统计销售量")
    task, version = upload(client, headers, raw)
    path = f"/api/import/tasks/{task}"
    preview = client.get(path).json()["preview"]
    assert preview["candidate"]["skills"] == preview["human_summary"]["skills"] == expected
    result = post(client, headers, path + "/confirm", version=version)
    assert client.get(result["candidate_url"]).context["profile"]["skills"] == expected
    with factory() as db:
        record = db.get(Application, result["application_id"])
        data = matching_input(record)
        assert data["candidate"]["skills"] == expected
        assert json.loads(data["evidence_catalog"][f"facts:{data['revision']}:skills"]) == expected
        assert record.source.raw_resume == raw


def test_learning_a_skill_does_not_erase_experience_or_attendance():
    project = "项目：在学习 Python 期间，我独立实现 SQL 查询页面"
    internship = "实习：在学习 Java 的同时负责维护订单模块"
    schedule = "每周可实习4天并在学习 Redis"
    candidate = build_rule_parse("\n".join([project, internship, schedule]))["candidate"]
    assert candidate["skills"] == ["SQL"]
    assert candidate["project_experience"][0]["evidence"] == project
    assert candidate["internship_experience"][0]["evidence"] == internship
    assert _weekly_days(schedule)[0] == 4


@pytest.mark.parametrize("edits,expected", [
    ({"email": "fixed@example.test"}, ["SQL"]),
    ({"skills": "SQL；Linux", "experience": "独立核对订单"}, ["SQL", "Linux"]),
    ({"skills": "", "experience": ""}, []),
])
def test_reparse_refreshes_defaults_and_keeps_actual_edits(env, monkeypatch, edits, expected):
    client, headers, factory = env
    project = "项目：在学习 Python 期间，我独立实现 SQL 查询页面"
    original = "项目：使用 SQL 统计销售量"
    raw = f"姓名：程果\n手机号：13900009991\n邮箱：fruit@example.test\n技能：只会 SQL，不会 Python, Java, Redis。\n{original}\n{project}"

    def old_parser(*args, **kwargs):
        parsed = build_rule_parse(*args, **kwargs)
        parsed["candidate"]["skills"] = ["Java", "SQL", "Redis"]
        parsed["candidate"]["project_experience"].pop()
        return parsed

    with monkeypatch.context() as old:
        old.setattr(imports, "build_rule_parse", old_parser)
        old.setattr(imports, "PARSER_VERSION", "local-rule-2.5")
        task, version = upload(client, headers, raw)
        path = f"/api/import/tasks/{task}"
        form = dict(name="程果", phone="13900009991", email="fruit@example.test", skills="Java；SQL；Redis", experience=original)
        form.update(edits)
        saved = post(client, headers, path + "/supplement", version=version, **form)["task"]["preview"]
        assert saved["manual_fields"] == sorted(edits)
    # 旧客户端整表回传，旧版服务把所有字段标成人工修改。
    with factory.begin() as db:
        db.get(ImportTask, task).preview_json = {**saved, "manual_fields": list(form)}
    blocked = client.post(path + "/confirm", headers=headers, data={"version": saved["revision"]})
    assert blocked.status_code == 422 and "重新解析" in blocked.text
    for _ in range(2):
        view = post(client, headers, path + "/parse")["task"]["preview"]
        facts = view["candidate"]
        assert view["manual_fields"] == sorted(edits)
        assert facts["skills"] == view["human_summary"]["skills"] == expected
        assert facts["email"] == form["email"]
        projects = [item["description"] for item in facts["project_experience"]]
        assert projects == edits.get("experience", original + "\n" + project).splitlines()
    result = post(client, headers, path + "/confirm", version=view["revision"])
    assert client.get(result["candidate_url"]).context["profile"]["skills"] == expected
    with factory() as db:
        data = matching_input(db.get(Application, result["application_id"]))
        assert data["candidate"]["skills"] == expected
        latest = db.scalar(select(ResumeParseRun).filter_by(task_id=task, parser_name="resume_rule_parser")
                           .order_by(ResumeParseRun.id.desc()))
        assert latest.output_json["candidate"]["skills"] == ["SQL"]
