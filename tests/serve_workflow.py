"""在新目录运行浏览器验收服务。用 UI_USERNAME 和 UI_PASSWORD 指定隔离账号。"""
import argparse
import os
from pathlib import Path
import secrets
import sys

from dotenv import dotenv_values
from pytest import MonkeyPatch
import uvicorn


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--port", type=int, default=8012, choices=range(8012, 8020))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    root = args.directory.resolve()
    marker = root / "workflow-test.key"
    if args.resume:
        if not marker.is_file():
            parser.error("只能恢复本工具创建的验收目录")
        if any(dotenv_values(path).get("SMTP_HOST") for path in (root / "users").glob("*/smtp.runtime.env")):
            parser.error("验收目录包含个人 SMTP 邮箱")
    username = os.getenv("UI_USERNAME")
    password = os.getenv("UI_PASSWORD")
    if not username or not password:
        parser.error("请设置隔离账号的 UI_USERNAME 和 UI_PASSWORD")
    if not args.resume:
        root.mkdir(parents=True, exist_ok=False)
        marker.write_text(secrets.token_urlsafe(32), encoding="ascii")
    os.environ.update(APP_ENV="local", APP_DATA_DIR=str(root), APP_RUNTIME_ENV=str(root / "runtime.env"),
                      DATABASE_URL=f"sqlite:///{(root / 'workflow.db').as_posix()}",
                      APP_SECRET_KEY=marker.read_text(encoding="ascii"), FOLLOWUP_ENABLED="false",
                      APP_PUBLIC_BASE_URL=f"http://127.0.0.1:{args.port}")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.workflow_support import install_transports
    with MonkeyPatch.context() as patch:
        install_transports(patch)
        if args.resume:
            from app.config import save_app_setting
            save_app_setting("APP_PUBLIC_BASE_URL", os.environ["APP_PUBLIC_BASE_URL"])
        from app.accounts import create_account
        from app.db import SessionLocal, init_db
        from app.main import app
        if not args.resume:
            init_db()
            with SessionLocal.begin() as session:
                create_account(session, username, password, admin=True, approve_offers=True)

        @app.middleware("http")
        async def identify_test_server(request, call_next):
            response = await call_next(request)
            response.headers["X-TalentFlow-Test"] = "workflow"
            return response

        uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
