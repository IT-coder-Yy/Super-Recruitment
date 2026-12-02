"""流程回归使用真实业务代码，只在外部服务的传输边界提供受控响应。"""
import json
from secrets import randbits
import smtplib

import httpx

from app.ai.prompts import build_evaluation_messages


def provision_account(factory, username, password, **permissions):
    from app.accounts import create_account
    from app.ownership import account_scope
    with account_scope(None), factory(info={"account_id": None}) as session, session.begin():
        return create_account(session, username, password, **permissions).id


def evaluation_response(data):
    request = json.loads(build_evaluation_messages(data)[-1]["content"])
    return evaluation_reply(request)


def evaluation_reply(request):
    response = request["output_template"]
    data = request["structured_data"]
    skills = data["candidate"].get("skills") or []
    catalog = data.get("evidence_catalog", {})
    for dimension, contract in zip(response["dimensions"], request["scoring_contract"], strict=True):
        dimension["confidence"] = 0.5
        for criterion, requirement in zip(dimension["criteria"], contract["requirements"] if contract["applicable"] else [], strict=True):
            criterion.update(status="unknown", score=0)
            # 样例服务仅返回简历中明确列出的单项技能自述。
            term = requirement["text"]
            if dimension["name"] == "required_skills" and term in skills:
                refs = [{"id": key, "quote": term} for key, value in catalog.items() if term in value]
                criterion.update(status="self_report", score=30, resume_evidence=term, references=refs[:1])
    return response


def install_transports(patch):
    settings = {
        "LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "workflow-test",
        "LLM_BASE_URL": "https://model.example.test/v1", "LLM_API_KEY": "workflow-test-key",
        "SMTP_HOST": "smtp.example.test", "SMTP_FROM": "hr@example.test", "SMTP_SSL": "true",
        "SMTP_USERNAME": "", "SMTP_PASSWORD": "", "WECOM_WEBHOOK_URL": "",
        "MEETING_PROVIDER": "tencent_mcp", "TENCENT_MEETING_TOKEN": "workflow-test-token",
    }
    for key, value in settings.items():
        patch.setenv(key, value)

    def model_post(url, **kwargs):
        assert url == "https://model.example.test/v1/chat/completions"
        payload = json.loads(kwargs["json"]["messages"][-1]["content"])
        reply = evaluation_reply(payload)
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps(reply, ensure_ascii=False)}}],
        })

    from app.adapters.tencent_meeting import ENDPOINT

    def meeting_reply(request):
        assert str(request.url) == ENDPOINT
        params = json.loads(request.content)["params"]
        assert params["name"] == "schedule_meeting"
        args = params["arguments"]
        number = str(randbits(63))
        meeting = {key: args[key] for key in ("subject", "start_time", "end_time")}
        meeting.update(meeting_id=number, meeting_code=number[-9:].zfill(9), join_url=f"https://meeting.tencent.com/dm/test-{number}")
        wrapped = {"status_code": 200, "body": json.dumps({"meeting_info_list": [meeting]})}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps(wrapped)}]}})

    messages = []

    class Mailbox:
        def __init__(self, host, port, **kwargs):
            assert host == "smtp.example.test"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def starttls(self, **kwargs):
            pass

        def send_message(self, message):
            messages.append(message)
            return {}

    patch.setattr(httpx, "post", model_post)
    patch.setattr(httpx, "HTTPTransport", lambda **kwargs: httpx.MockTransport(meeting_reply))
    patch.setattr(smtplib, "SMTP", Mailbox)
    patch.setattr(smtplib, "SMTP_SSL", Mailbox)
    return messages
