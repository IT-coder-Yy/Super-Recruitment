"""同名同手机号允许多投，同一报到年和招聘类型只发放一份有效录用。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from app.models import Application, ApplicationStatus, Notification, NotificationStatus, Offer, OfferStatus, utc_now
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
