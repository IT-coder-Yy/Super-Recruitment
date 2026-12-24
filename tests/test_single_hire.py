"""同名同手机号允许多投，同一报到年和招聘类型只发放一份有效录用。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier

import pytest

from app.accounts import assign_data, transfer_conflicts
from app.models import Application, ApplicationStatus, Candidate, Notification, NotificationStatus, Offer, OfferStatus, User, utc_now
from app.ownership import account_scope
from app.services import offers
from tests.test_account_isolation import secure_env
from tests.test_candidate_scope import import_for_job
from tests.test_demo_contracts import post


def prepare(env, who, title, *, year=None, kind="autumn", phone="13900000001"):
    client, headers, factory, uid = env[who], env[who + 2], env[4], env[5][who]
    job = post(client, headers, "/api/jobs", title=title, jd_raw="软件测试", recruitment_type=kind)
    app_id = import_for_job(client, headers, job["job_id"], phone=phone)["application_id"]
    now = utc_now()
    today = offers.beijing_time(now).date()
    with account_scope(uid), factory.begin() as db:
        db.get(Application, app_id).status = ApplicationStatus.OFFER_PENDING
        offer = offers.create_offer(db, app_id)
        offers.save_offer_terms(db, offer.id, dict(company_name="虚构公司", job_title=title, salary="300 元/天",
            subsidy="无", office_location="研发楼", report_location="前台", report_time=f"{year}-01-01" if year else today.isoformat(),
            expires_at=(now + timedelta(days=2)).isoformat()), version=0)
        offers.approve_offer(db, offer.id, version=1)
    return offer


@pytest.mark.parametrize("phone", ["13900000001", "1390000000١"])
def test_phone_correction_rejects_a_conflict_without_disabling_either_link(secure_env, phone):
    a, b, ha, hb, factory, _ = secure_env
    first = prepare(secure_env, 0, "甲")
    second = prepare(secure_env, 1, "乙", phone="13900000002")
    urls = [post(client, headers, f"/api/offers/{item.id}/share", version=1)["offer_url"]
            for client, headers, item in [(a, ha, first), (b, hb, second)]]
    with factory() as db:
        person = db.get(Application, second.application_id).candidate
    path = f"/api/candidates/{person.id}/profile"
    change = dict(phone=phone, version=person.structured_data["revision"])
    result = b.post(path, headers=hb, data=change)
    assert result.status_code == 409 and "报到年份" in result.text and "owner-a" not in result.text
    with factory() as db:
        assert db.get(Candidate, person.id).phone == "13900000002"
    assert all("接受 Offer" in a.get(url).text for url in urls)
    assert a.post(urls[0] + "/respond", data={"accepted": "false"}).status_code == 200
    assert b.post(path, headers=hb, data=change).status_code == 200
    assert b.post(urls[1] + "/respond", data={"accepted": "true"}).status_code == 200


@pytest.mark.parametrize("legacy_first", [True, False])
def test_legacy_phone_digits_match_in_both_directions(secure_env, legacy_first):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    one, two = prepare(secure_env, 0, "甲"), prepare(secure_env, 1, "乙")
    with factory.begin() as db:
        old = db.get(Application, (one if legacy_first else two).application_id).candidate
        old.normalized_phone = old.phone = "1390000000١"
    post(a, ha, f"/api/offers/{one.id}/share", version=1)
    assert b.post(f"/api/offers/{two.id}/share", headers=hb, data={"version": 1}).status_code == 409
    for partial in (True, False):
        with pytest.raises(ValueError, match="冲突"), factory.begin() as db:
            assign_data(db, db.get(User, bid), source=db.get(User, aid), skip_conflicts=partial)


def test_legacy_phone_conflicts_do_not_block_other_applications(secure_env):
    a, b, ha, hb, factory, (aid, bid) = secure_env
    first, second = prepare(secure_env, 0, "甲"), prepare(secure_env, 1, "乙")
    safe = prepare(secure_env, 0, "丙", phone="13900000002")
    with factory.begin() as db:
        src, dst = db.get(User, aid), db.get(User, bid)
        person = db.get(Application, second.application_id).candidate
        extra = Candidate(owner_user_id=bid, normalized_name=person.normalized_name, normalized_phone="1390000000١")
        db.add(extra)
        db.flush()
        old = db.get(Application, first.application_id).candidate_id
        assert transfer_conflicts(db, src, dst) == [(old, person.id), (old, extra.id)]
        assign_data(db, dst, source=src, skip_conflicts=True)
    with factory() as db:
        assert db.get(Application, first.application_id).owner_user_id == aid
        assert db.get(Application, safe.application_id).owner_user_id == bid


def test_week_date_uses_calendar_year_for_registration_and_existing_hires(secure_env, monkeypatch):
    a, b, ha, hb, factory, _ = secure_env
    year = next(y for y in range(utc_now().year + 1, utc_now().year + 12) if date(y, 1, 1).isocalendar().year != y)
    day = date(year, 1, 1)
    week = "%04d-W%02d-%d" % day.isocalendar()
    first, other = prepare(secure_env, 0, "甲", year=year), prepare(secure_env, 1, "乙", year=year)
    url = post(a, ha, f"/api/offers/{first.id}/share", version=1)["offer_url"]
    assert a.post(url + "/respond", data={"accepted": "true"}).status_code == 200
    path = f"/api/applications/{first.application_id}/onboarding"
    for version, action in enumerate(("update", "defer")):
        post(a, ha, path, action=action, version=version, expected_date=week, location="一楼", note="本人确认")
        with factory() as db:
            assert db.get(Application, first.application_id).extra_data["onboarding"]["expected_date"] == day.isoformat()
        assert b.post(f"/api/offers/{other.id}/share", headers=hb, data={"version": 1}).status_code == 409
    for task in a.get("/api/onboarding").json():
        post(a, ha, f"/api/onboarding/{task['id']}/complete")
    now = utc_now().replace(year=year, month=1, day=1, hour=2)
    monkeypatch.setattr("app.services.onboarding.utc_now", lambda: now)
    for actual in (week, day.isoformat()):
        assert post(a, ha, path, action="join", version=2, actual_date=actual, note="现场确认")["status"] == "joined"
    with factory.begin() as db:
        row = db.get(Application, first.application_id)
        assert row.extra_data["onboarding"]["actual_date"] == day.isoformat()
        row.extra_data = {"onboarding": {"actual_date": week}}  # 旧版直接保存周日期
    assert b.post(f"/api/offers/{other.id}/share", headers=hb, data={"version": 1}).status_code == 409


def test_link_checks_legacy_joined_records_before_moving_anything(secure_env):
    factory, (aid, bid) = secure_env[4:]
    one, two = prepare(secure_env, 0, "甲"), prepare(secure_env, 1, "乙")
    with factory.begin() as db:
        people = []
        for item in (one, two):
            offer = db.get(Offer, item.id)
            offer.status, offer.application.status = OfferStatus.ACCEPTED, ApplicationStatus.JOINED
            offer.application.extra_data = {"onboarding": {"actual_date": "2026-02-01"}}
            people.append(offer.application.candidate_id)
    with pytest.raises(ValueError, match="录用"), factory.begin() as db:
        assign_data(db, db.get(User, bid), source=db.get(User, aid), links={people[0]: people[1]})
    with factory.begin() as db:
        assert db.get(Candidate, people[0]).owner_user_id == aid
        assert db.get(Offer, one.id).owner_user_id == aid
        db.get(Application, two.application_id).extra_data = {"onboarding": {"actual_date": "2025-12-01"}}
    with factory.begin() as db:
        assign_data(db, db.get(User, bid), source=db.get(User, aid), links={people[0]: people[1]})
    with factory() as db:
        assert len(db.get(Candidate, people[1]).applications) == 2


def test_replaced_manual_token_no_longer_reserves_a_hire(secure_env):
    a, b, ha, hb, factory, _ = secure_env
    one, two = prepare(secure_env, 0, "甲"), prepare(secure_env, 1, "乙")
    post(a, ha, f"/api/offers/{one.id}/share", version=1)
    with factory.begin() as db:
        db.get(Offer, one.id).candidate_token = "no-longer-the-issued-link"
    assert a.get("/offer/no-longer-the-issued-link").status_code == 404
    assert post(b, hb, f"/api/offers/{two.id}/share", version=1)["offer_url"]


def test_concurrent_release_blocks_only_same_year_and_type(secure_env):
    a, b, ha, hb, factory, _ = secure_env
    first, second = prepare(secure_env, 0, "研发一岗"), prepare(secure_env, 1, "研发二岗")
    barrier = Barrier(2)

    def share(args):
        client, headers, item = args
        barrier.wait(timeout=10)
        return client.post(f"/api/offers/{item.id}/share", headers=headers, data={"version": 1})

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(share, [(a, ha, first), (b, hb, second)]))
    assert sorted(r.status_code for r in results) == [200, 409]
    error = next(r.text for r in results if r.status_code == 409)
    assert "报到年份" in error and "研发" not in error and "owner-" not in error
    with factory() as db:
        assert sum(bool(db.get(Offer, i.id).candidate_token) for i in (first, second)) == 1
    for offer in (prepare(secure_env, 0, "实习", kind="internship"),
                  prepare(secure_env, 0, "次年秋招", year=offers.beijing_time(utc_now()).year + 1),
                  prepare(secure_env, 0, "同名不同人", phone="13900000002")):
        assert post(a, ha, f"/api/offers/{offer.id}/share", version=1)["offer_url"]


def test_recheck_existing_offers_and_onboarding(secure_env):
    a, b, ha, hb, factory, _ = secure_env
    one, two = prepare(secure_env, 0, "甲"), prepare(secure_env, 1, "乙")
    link = post(a, ha, f"/api/offers/{one.id}/share", version=1)["offer_url"]
    blocked = b.post(f"/api/offers/{two.id}/send", headers=hb,
                     data={"version": 1, "recipient": two.candidate_email})
    assert blocked.status_code == 422 and "报到年份" in blocked.text
    assert a.post(link + "/respond", data={"accepted": "true"}).status_code == 200
    path = f"/api/applications/{one.application_id}/onboarding"
    post(a, ha, path, action="update", version=0, expected_date=one.report_time, location="一楼")
    for task in a.get("/api/onboarding").json():
        post(a, ha, f"/api/onboarding/{task['id']}/complete")
    # 升级前另一个账号已发放的记录，不能绕过答复与到岗复核。
    with factory.begin() as db:
        legacy = db.get(Offer, two.id)
        legacy.status, legacy.candidate_token = OfferStatus.SENT, "legacy-issued"
        legacy.application.status = ApplicationStatus.OFFER_SENT
    page = b.get("/offer/legacy-issued").text
    assert "核实" in page and "接受 Offer" not in page and "拒绝 Offer" in page
    assert b.post("/offer/legacy-issued/respond", data={"accepted": "true"}).status_code == 422
    join = dict(action="join", version=1, actual_date=one.report_time, note="现场核实")
    assert a.post(path, headers=ha, data=join).status_code == 409
    assert b.post("/offer/legacy-issued/respond", data={"accepted": "false"}).status_code == 200
    assert post(a, ha, path, **join)["status"] == "joined"


def test_mail_reserves_a_place_until_confirmed_failed(secure_env):
    _, b, _, hb, factory, (uid, _) = secure_env
    one, two = prepare(secure_env, 0, "甲"), prepare(secure_env, 1, "乙")
    with account_scope(uid), factory.begin() as db:
        db.get(Offer, one.id).candidate_token = "sending"
        mail = Notification(channel="email", target_type="offer", target_id=one.id, content="发送中",
                            template=offers.offer_email_template(one), status=NotificationStatus.SENDING)
        db.add(mail)
    path = f"/api/offers/{two.id}/share"
    for status in (NotificationStatus.SENDING, NotificationStatus.UNKNOWN, NotificationStatus.SENT):
        with factory.begin() as db:
            db.get(Notification, mail.id).status = status
        assert b.post(path, headers=hb, data={"version": 1}).status_code == 409
    with factory.begin() as db:
        db.get(Notification, mail.id).status = NotificationStatus.FAILED
    assert post(b, hb, path, version=1)["offer_url"]
