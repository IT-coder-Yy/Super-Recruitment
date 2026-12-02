import os
import subprocess
import sys
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


def check_workflow_server(app, host, port):
    from app.config import public_url
    from scripts import smoke_test

    assert public_url("/schedule/test") == f"http://{host}:{port}/schedule/test"
    with patch.object(smoke_test.httpx, "Client", return_value=TestClient(app)):
        with pytest.raises(RuntimeError, match="没有可预约的投递"):
            smoke_test.main()


def test_empty_smoke_and_resumed_port(tmp_path):
    environment = dict(os.environ, UI_USERNAME="workflow-hr", UI_PASSWORD="workflow-password",
                       SMOKE_USERNAME="workflow-hr", SMOKE_PASSWORD="workflow-password")
    # 运行两个独立的启动进程，让恢复流程重新读取上次保存的配置。
    command = [
        sys.executable, "-X", "utf8", "-B", "-c",
        "from unittest.mock import patch\n"
        "from tests.test_workflow_tools import check_workflow_server\n"
        "from tests.serve_workflow import main\n"
        "with patch('uvicorn.run', check_workflow_server): main()",
        str(tmp_path / "instance"),
    ]
    subprocess.run([*command, "--port", "8012"], env=environment, check=True, timeout=30)
    subprocess.run([*command, "--resume", "--port", "8013"], env=environment, check=True, timeout=30)
