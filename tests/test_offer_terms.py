from tests.test_demo_contracts import env, post, ready_offer


def test_offer_terms_recognize_only_explicit_placeholders(env):
    client, headers, factory = env
    with factory() as session:
        offer, terms = ready_offer(session)
    path = f"/api/offers/{offer.id}"
    for change in ({"company_name": "   "}, {"job_title": "待补充岗位"}, {"salary": "待填写"}, {"office_location": "待确认"},
                   {"salary": '"待填写"'}, {"salary": "'待填写'"}, {"salary": "‘待填写’"}, {"salary": "＂待填写＂"},
                   {"salary": "【待填写】"}, {"office_location": "（ 待填写 ）"}, {"report_location": "待通知"},
                   {"salary": "待确定"}, {"salary": "[待 HR 确认]"}, {"salary": "「待填写」"}, {"salary": "［ 待填写 ］"}):
        assert client.post(path + "/terms", headers=headers, data=dict(terms, version=1, **change)).status_code == 409
    terms.update(job_title="前台接待专员", office_location="贵宾接待处", report_location="入职确认中心")
    post(client, headers, path + "/terms", version=1, **terms)
    post(client, headers, path + "/approve", version=2)
    url = post(client, headers, path + "/share", version=2)["offer_url"]
    assert "贵宾接待处" in client.get(url).text
