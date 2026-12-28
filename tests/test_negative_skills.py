import json

import pytest

from app.models import Application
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
