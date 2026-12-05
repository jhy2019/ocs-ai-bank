"""本地启动入口：python run.py

等价于：uvicorn app.main:app --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import uvicorn

from app.config import load_settings


def main() -> None:
    settings = load_settings()
    print(f"OCS AI 题库： http://{settings.host}:{settings.port}/admin")
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
