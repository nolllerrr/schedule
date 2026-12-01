"""Smoke-check the installed HTTP server and database reader with no external network."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from schedule_bot.repository import ScheduleRepository


def main() -> None:
    with TemporaryDirectory(prefix="schedule-api-smoke-") as temporary:
        database = Path(temporary) / "schedule.db"
        ScheduleRepository(database).initialize()
        origin = "http://127.0.0.1:8000"
        environment = os.environ | {
            "DATABASE_PATH": str(database),
            "SCHEDULE_API_HOST": "127.0.0.1",
            "SCHEDULE_API_PORT": "8000",
        }
        with subprocess.Popen([sys.executable, "-m", "schedule_bot.schedule_api"], env=environment) as server:
            try:
                deadline = time.monotonic() + 15
                while server.poll() is None and time.monotonic() < deadline:
                    try:
                        with urlopen(origin + "/readyz", timeout=1) as response:
                            assert response.status == 200
                            break
                    except HTTPError as error:
                        error.close()
                        if error.code != 503:
                            raise
                    except URLError:
                        pass
                    time.sleep(0.2)
                else:
                    raise RuntimeError("Schedule API did not become ready")

                with urlopen(origin + "/healthz", timeout=2) as response:
                    assert response.status == 200
                with urlopen(origin + "/api/v1/openapi.json", timeout=2) as response:
                    assert "/api/v1/groups" in json.load(response)["paths"]
                with urlopen(origin + "/api/v1/groups", timeout=2) as response:
                    assert response.status == 200
                    json.load(response)
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()


if __name__ == "__main__":
    main()
