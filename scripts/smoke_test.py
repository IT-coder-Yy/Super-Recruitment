from __future__ import annotations

import json
import os
import re

import httpx


BASE_URL = os.getenv("SMOKE_BASE_URL", "http://127.0.0.1:8000")
USERNAME = os.getenv("SMOKE_USERNAME")
PASSWORD = os.getenv("SMOKE_PASSWORD")


def csrf_token(client: httpx.Client, path: str = "/") -> str:
    response = client.get(path)
    response.raise_for_status()
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    if not match:
        match = re.search(r'name="csrf-token" content="([^"]+)"', response.text)
    if not match:
        raise RuntimeError(f"CSRF token not found on {path}")
    return match.group(1)


def csrf_headers(client: httpx.Client) -> dict[str, str]:
    return {"X-CSRF-Token": csrf_token(client)}


def main() -> None:
    if not USERNAME or not PASSWORD:
        raise SystemExit("请设置隔离验收账号 SMOKE_USERNAME 和 SMOKE_PASSWORD")
    with httpx.Client(base_url=BASE_URL, timeout=15) as client:
        health = client.get("/health")
        health.raise_for_status()

        if health.headers.get("X-TalentFlow-Test") != "workflow":
            raise RuntimeError("此脚本会确认预约，只能在 tests/serve_workflow.py 的隔离实例上运行")

        login = client.post(
            "/login",
            data={
                "username": USERNAME,
                "password": PASSWORD,
                "csrf_token": csrf_token(client, "/login"),
            },
            follow_redirects=False,
        )
        if login.status_code != 303 or login.headers.get("location") != "/":
            raise RuntimeError("隔离验收账号登录失败")

        applications = client.get("/api/candidates").json()
        target = next(
            (item for item in applications if item["status"] == "evaluation_review" and item["recruitment_type"] == "internship"),
            None,
        )
        needs_decision = target is not None
        if target is None:
            target = next(
                (item for item in applications if item["status"] == "interview_pending"),
                None,
            )
            needs_decision = False

        workflow: dict[str, object] = {
            "health": health.json(),
            "authentication": "ok",
            "adapter_boundaries": {
                "database": "SQLite is the source of truth",
                "ai": "OpenAI-compatible endpoint when configured",
                "meeting": "Tencent Meeting MCP when configured",
                "wecom": "configured WeCom webhook",
                "tencent_docs": "XLSX/CSV file export",
            },
        }

        if target:
            if needs_decision:
                decision = client.post(
                    f"/api/applications/{target['id']}/decision",
                    headers=csrf_headers(client),
                    data={
                        "status": "interview_pending",
                        "reason": "端到端冒烟测试：HR 人工通过",
                    },
                )
                decision.raise_for_status()
                workflow["decision"] = decision.json()

            schedule = client.post(
                f"/api/applications/{target['id']}/schedule",
                headers=csrf_headers(client),
            )
            schedule.raise_for_status()
            schedule_data = schedule.json()

            booking_url = schedule_data["booking_url"].removeprefix(BASE_URL)
            booking_page = client.get(booking_url)
            booking_page.raise_for_status()
            match = re.search(
                r'name="slot_id"\s+value="(\d+)"',
                booking_page.text,
            )
            if not match:
                raise RuntimeError("booking page has no confirmable slot")

            confirm = client.post(
                f"{booking_url}/confirm",
                data={"slot_id": match.group(1)},
            )
            confirm.raise_for_status()
            candidate = client.get(f"/api/candidates/{target['candidate_id']}").raise_for_status().json()
            booked = next(item for item in candidate["applications"] if item["id"] == target["id"])
            if booked["status"] != "interview_confirmed" or booked["meeting_status"] != "real_created":
                raise RuntimeError("预约尚未确认，请检查会议服务与排期记录")
            workflow.update(
                {
                    "target_application_id": target["id"],
                    "schedule_slot_count": len(schedule_data["slots"]),
                    "booking_page_status": booking_page.status_code,
                    "confirm_status": confirm.status_code,
                }
            )
        else:
            workflow["note"] = (
                "No evaluation_review or interview_pending application; "
                "state-changing loop skipped."
            )

        xlsx = client.get("/api/exports/recruitment.xlsx")
        csv = client.get("/api/exports/recruitment.csv")
        xlsx.raise_for_status()
        csv.raise_for_status()
        workflow.update(
            {
                "dashboard": client.get("/api/dashboard/summary").json(),
                "xlsx_bytes": len(xlsx.content),
                "csv_bytes": len(csv.content),
            }
        )
        print(json.dumps(workflow, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
