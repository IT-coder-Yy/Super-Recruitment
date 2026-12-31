import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from docx import Document

from app.ai.service import AIService, _weekly_days
from app.services.imports import build_rule_parse, extract_text_from_file
from app.services.redaction import extract_contact_info, redact_data


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("path,name,missing", [
    ("samples/resumes/ai_app_intern_luo_yunxi.md", "罗云溪", None),
    ("samples/resumes/qa_intern_xu_zhiyao.md", "许知遥", None),
    ("tests/fixtures/demo/r09.docx", "唐星", "email"),
    ("tests/fixtures/demo/r10.pdf", "宋溪", "phone"),
])
def test_bundled_resumes_keep_identity_and_evidence(path, name, missing):
    path = ROOT / path
    raw = extract_text_from_file(path, path.suffix[1:])
    parsed = build_rule_parse(raw)
    person = parsed["candidate"]
    assert person["name"] == name
    for field in ("phone", "email"):
        assert (not person[field]) == (field == missing)
    assert len(person["education"]) == 1
    assert person["education"][0]["evidence"] in raw
    assert person["project_experience"]
    assert all("沟通摘要" not in item["evidence"] for item in person["project_experience"])


def test_docx_table_separates_labels_values_and_columns(tmp_path):
    document = Document()
    table = document.add_table(rows=2, cols=4)
    for row, values in zip(table.rows, [
        ["姓 名", "林小月", "性别", "女"],
        ["手机号", "0086 139 0000 0123", "邮箱", "lin@example.test"],
    ]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    path = tmp_path / "table.docx"
    document.save(path)
    raw = extract_text_from_file(path, "docx")
    person = build_rule_parse(raw)["candidate"]
    assert (person["name"], person["phone"], person["email"]) == ("林小月", "13900000123", "lin@example.test")


def test_docx_first_page_header_can_hold_personal_contacts(tmp_path):
    document = Document()
    section = document.sections[0]
    section.different_first_page_header_footer = True
    section.header.paragraphs[0].text = "证明人：陈昊 手机：13900000130"
    section.first_page_header.paragraphs[0].text = "林小月 13900000123 lin@example.test"
    document.add_paragraph("技能：Python")
    path = tmp_path / "header.docx"
    document.save(path)
    person = build_rule_parse(extract_text_from_file(path, "docx"))["candidate"]
    assert (person["name"], person["phone"], person["skills"]) == ("林小月", "13900000123", ["Python"])


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "gb18030"])
def test_inline_fullwidth_contacts_normalized_and_masked(tmp_path, encoding):
    raw = "姓名：林月 性别：女 手机：＋８６ １３９－００００－０１２３ 邮箱ｌｉｎ＋cv＠example．test（常用）"
    path = tmp_path / "contact.txt"
    path.write_text(raw, encoding=encoding)
    text = extract_text_from_file(path, "txt")
    assert text == raw
    person = build_rule_parse(text)["candidate"]
    assert (person["name"], person["phone"], person["email"]) == ("林月", "13900000123", "lin+cv@example.test")
    assert person["summary"] == raw
    safe = redact_data({"person": person, "raw": [raw]})
    assert safe["person"]["phone"] == "139****0123"
    assert safe["person"]["email"] == "l***@example.test"
    assert "139****0123" in safe["raw"][0] and "l***@example.test" in safe["raw"][0]


def test_corrupt_bytes_are_not_silently_removed_from_an_identity(tmp_path):
    path = tmp_path / "bad.txt"
    path.write_bytes(b"Phone: 1390\xff0000123")
    with pytest.raises(ValueError, match="UTF-8"):
        extract_text_from_file(path, "txt")


def test_same_line_contacts_are_normalized_and_masked_together():
    raw = "电话 139\t0000\t0123，邮箱foo @ example.test（工作），备用 0086139-0000-0124"
    assert extract_contact_info(raw) == {"phone": "13900000123", "email": "foo@example.test", "id_card": None}
    assert redact_data(raw) == "电话 139****0123，邮箱f***@example.test（工作），备用 139****0124"


@pytest.mark.parametrize("line,expected", [
    ("- **姓名**：王宁 | **电话**：13900000123", "王宁"),
    ("| 姓名 | 李晴 | 手机 | 13900000123 |", "李晴"),
    ("基本资料 姓名：杨柳手机号：13900000123", "杨柳"),
    ("姓名：林帆 13900000123 lin@example.test", "林帆"),
    ("姓名：张明 学历：大专", "张明"),
    ("候选人姓名：宋冉 女 28 岁", "宋冉"),
    ("简历\n李晓\n手机号：13900000123", "李晓"),
    ("Name: Ada Lee   Email: ada@example.test", "Ada Lee"),
    ("姓名：\n手机号：13900000123", None),
    ("姓名：未填写", None),
    ("工作经历\n任职：甲公司", None),
    ("求职意向\n测试工程师", None),
])
def test_name_stops_at_the_next_field(line, expected):
    assert build_rule_parse(line)["candidate"]["name"] == expected


def test_refs_and_email_digits_are_not_personal_mobile_numbers():
    text = "紧急联系人：王明 电话：13900000123 邮箱：other@example.test\n姓名：林月\n邮箱：13900000124@example.test"
    parsed = build_rule_parse(text)
    assert parsed["candidate"]["phone"] is None
    assert "candidate.phone" in parsed["quality"]["missing_fields"]
    assert parsed["candidate"]["email"] == "13900000124@example.test"
    assert parsed["candidate"]["name"] == "林月"
    assert not extract_contact_info("邮箱：13900000123|cv@example.test")["phone"]


def test_reference_heading_ends_personal_contacts():
    info = build_rule_parse("姓名：林月\n## 紧急联系人\n姓名：陈杰\n手机号：13900000123\n邮箱：chen@example.test")
    assert info["candidate"]["name"] == "林月"
    assert info["candidate"]["phone"] is None and info["candidate"]["email"] is None


@pytest.mark.parametrize("separator", ["\n手机号：", " / "])
def test_conflicting_contacts_keep_first_and_warn_without_exposing_values(separator):
    text = f"姓名：王明\n手机号：13900000123{separator}139-0000-0124\n邮箱：wang@example.test"
    parsed = build_rule_parse(text)
    assert parsed["candidate"]["phone"] == "13900000123"
    assert any("手机号" in item and "139" not in item for item in parsed["quality"]["warnings"])


def test_markdown_headings_end_experience_and_intent_does_not_create_skills():
    raw = "# 张晓 - React 工程师\n## 求职意向\nJava 工程师，每周可实习四天\n## 工作经历\n- 工作内容：本人维护 Python 脚本\n## 自我评价\n善于沟通"
    person = build_rule_parse(raw)["candidate"]
    assert person["skills"] == ["Python"]
    assert [item["evidence"] for item in person["work_experience"]] == ["工作内容：本人维护 Python 脚本"]
    assert _weekly_days(raw)[0] == 4


def test_explicit_tools_do_not_imply_similarly_named_skills():
    person = build_rule_parse("技能：SQLAlchemy、REST API、Pandas、接口测试\n项目：队友负责数据清洗，本人未做 Prompt Engineering")["candidate"]
    assert set(person["skills"]) == {"SQLAlchemy", "REST API", "Pandas", "接口测试"}


@pytest.mark.parametrize("address", ["joséluis@example.test", "anna@example.com.中国", "jose\u0301luis@example.test",
                                     "alice|cv@example.test", "alice｜cv@example.test",
                                     "alice| cv@example.test", "alice｜\tcv@example.test", "alice|\ncv@example.test",
                                     "alice | <cv@example.test>", "13900000123| cv@example.test",
                                     "\nemail| cv@example.test", "\t13900000123| cv@example.test",
                                     "\t13900000123 | cv@example.test",
                                     "user@-example.test", "user@example-.test", "user@" + "a" * 64 + ".test"])
def test_unsupported_address_is_not_silently_shortened(address):
    raw = f"Email: {address}"
    parsed = build_rule_parse(raw)
    assert parsed["candidate"]["email"] is None and extract_contact_info(raw)["email"] is None
    assert "candidate.email" in parsed["quality"]["missing_fields"]
    assert any("邮箱" in item and "核对" in item for item in parsed["quality"]["warnings"])
    assert address not in redact_data(raw)
    mixed = raw + "\n项目维护人邮箱：maintainer@example.test"
    assert build_rule_parse(mixed)["candidate"]["email"] is None and extract_contact_info(mixed)["email"] is None


@pytest.mark.parametrize("first", ["bad@example", "bad@example..test", "bad@@example.test", "@example.test", "bad＠"])
def test_unrecognized_first_address_blocks_later_recipients(first):
    raw = f"邮箱：{first}，备用邮箱：other@example.test"
    parsed = build_rule_parse(raw)
    assert parsed["candidate"]["email"] is None and extract_contact_info(raw)["email"] is None
    assert "candidate.email" in parsed["quality"]["missing_fields"]
    assert any("邮箱" in item and "核对原文" in item for item in parsed["quality"]["warnings"])


@pytest.mark.parametrize("first,other,expected", [
    ("无", "项目维护人 邮箱：maintainer@example.test", None),
    ("无", "项目维护人（非本人）邮箱：maintainer@example.test", None),
    ("", "联系人（非本人）：maintainer@example.test", None),
    ("", "非\n本人邮箱：maintainer@example.test", None),
    ("", "maintainer@example.test（非本人）", None),
    ("", "maintainer@example.test（不是\n候选人）", None),
    ("", "项目维护人：小南\n本人未参与维护，邮箱：maintainer@example.test", None),
    ("无", "项目维护人：小南，邮箱：<maintainer@example.test>", None),
    ("无", "项目维护人邮箱：\t\n\tmaintainer@example.test", None),
    ("", "项目维护人：小南\n邮箱：maintainer@example.test", None),
    ("", "项目维护人信息\n邮箱：maintainer@example.test", None),
    ("", "推荐人：小南\n邮箱：maintainer@example.test", None),
    ("", "maintainer@example.test（项目维护人）", None),
    ("", "maintainer@example.test\t项目维护人", None),
    ("", "<maintainer@example.test>\t紧急联系人", None),
    ("", "maintainer@example.test\n（推荐人）", None),
    ("暂无", "其他邮箱：other@example.test", None),
    ("bad@example..test", "项目维护人邮箱：maintainer@example.test", None),
    ("owner+cv@example.test", "项目维护人邮箱：maintainer@example.test", "owner+cv@example.test"),
])
def test_project_address_cannot_replace_the_applicant_email(first, other, expected):
    raw = f"邮箱：{first}\n{other}"
    parsed = build_rule_parse(raw)
    assert parsed["candidate"]["email"] == extract_contact_info(raw)["email"] == expected
    assert any("邮箱" in item and "核对" in item for item in parsed["quality"]["warnings"])


@pytest.mark.parametrize("prefix", [
    "个人信息\n| 姓名 | 林月 | 邮箱 | ", "个人信息\n姓名：林月\n手机：13900000123 | ", "本人邮箱：",
])
def test_explicit_email_column_and_own_contact_are_kept(prefix):
    raw = f"项目维护人：小南\n{prefix}owner+cv@example.test |"
    assert build_rule_parse(raw)["candidate"]["email"] == extract_contact_info(raw)["email"] == "owner+cv@example.test"


@pytest.mark.parametrize("account,expected", [
    ("alice|", "a***@example.test"), ("alice|cv", "a***@example.test"),
    ("alice｜ cv", "a***@example.test"), ("|alice", "|***@example.test"), ("a***", "***"),
])
def test_evaluation_masks_email_in_fields_and_resume_text(account, expected):
    email = f"{account}@example.test"
    data = {"candidate": {"email": email, "summary": f"| 邮箱 | {email} | 技能 | Python |"},
            "job": {"raw_jd": "要求 Python 和 FastAPI"}}
    client = Mock()
    client.generate_json.side_effect = StopIteration
    with pytest.raises(StopIteration):
        AIService(client).evaluate_candidate(data)
    body = client.generate_json.call_args.kwargs["messages"][-1]["content"]
    assert email not in body and data["candidate"]["email"] == email
    safe = json.loads(body)["structured_data"]["candidate"]
    assert safe == {"email": expected, "summary": f"| 邮箱 | {expected} | 技能 | Python |"}


def test_contact_masking_preserves_fullwidth_evidence_and_masks_numeric_email_once():
    raw = "电话 １３９０００００１２３，本人实现 Ｐｙｔｈｏｎ 接口，耗时降低２０％。邮箱13900000124@example.test"
    assert redact_data(raw) == "电话 139****0123，本人实现 Ｐｙｔｈｏｎ 接口，耗时降低２０％。邮箱1***@example.test"
    assert redact_data("alice@example.test，a***@example.test") == "***，***"
    assert "alice.cv@example.test" not in redact_data("x@alice.cv@example.test")


def test_email_sentence_punctuation_and_invalid_suffixes():
    raw = "Email: hello@example.test. Ｐｙｔｈｏｎ"
    assert extract_contact_info(raw)["email"] == "hello@example.test"
    assert redact_data(raw) == "Email: h***@example.test. Ｐｙｔｈｏｎ"
    assert redact_data("foo@example.test/13900000123") == "f***@example.test/139****0123"
    assert build_rule_parse("-lin@example.test")["candidate"]["email"] == "-lin@example.test"
    assert build_rule_parse("**lin@example.test**")["candidate"]["email"] == "lin@example.test"
    assert not build_rule_parse("lin**yu@example.test")["candidate"]["email"]
    for bad in ("hello@example.test@other.test", "hello@example.test.中国", "hello@example.test+more"):
        assert not extract_contact_info(bad)["email"]


@pytest.mark.parametrize("contact", [
    "+86 13900000123/anna@example.test",
    "lin@example.test手机13900000124",
])
def test_overlapping_contacts_are_both_masked(contact):
    safe = redact_data(f"联系：{contact}，技能：Ｐｙｔｈｏｎ")
    assert all(value not in safe for value in ("13900000123", "13900000124", "anna@example.test", "lin@example.test"))
    assert safe.startswith("联系：") and safe.endswith("，技能：Ｐｙｔｈｏｎ")


def test_english_resume_stops_at_next_section():
    raw = "Education\nBS, Mathematics\nSKILLS\nPython, SQL\nWork Experience\nJunior Developer\nProjects\nDemo"
    person = build_rule_parse(raw)["candidate"]
    assert [row["evidence"] for row in person["education"]] == ["BS, Mathematics"]
    assert [row["evidence"] for row in person["work_experience"]] == ["Junior Developer"]
    assert [row["evidence"] for row in person["project_experience"]] == ["Demo"]
