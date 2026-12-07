import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import FastAPI, Request

from common import (
    AssignmentId,
    BuildReport,
    BuildRequest,
    database,
    initialize_database,
    service_request,
)

DB_PATH = Path(os.getenv("ANALYZE_DB", "data/reports.sqlite3"))
STORE_URL = os.getenv("STORE_URL", "http://localhost:8001").rstrip("/")
SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    submission_id TEXT PRIMARY KEY,
    assignment_id TEXT NOT NULL,
    status TEXT NOT NULL,
    success INTEGER NOT NULL,
    details TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reports_assignment ON reports (assignment_id);
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize_database(DB_PATH, SCHEMA)
    async with httpx.AsyncClient(timeout=5.0) as client:
        app.state.client = client
        yield


app = FastAPI(title="Analyze", lifespan=lifespan)


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}


def check_artifact(build: BuildRequest, content: bytes) -> BuildReport:
    success = bool(content)
    return BuildReport(
        submission_id=build.submission_id,
        status="passed" if success else "failed",
        success=success,
        details="Файл содержит данные." if success else "Файл пуст.",
        size_bytes=len(content),
        checked_at=datetime.now(UTC),
    )


@app.post("/reports")
async def build_report(build: BuildRequest, request: Request) -> BuildReport:
    with database(DB_PATH) as connection:
        existing = connection.execute(
            "SELECT * FROM reports WHERE submission_id = ?", (str(build.submission_id),)
        ).fetchone()
    if existing is not None:
        return BuildReport.model_validate(dict(existing))

    artifact = await service_request(
        request.app.state.client, "store", "GET", f"{STORE_URL}/artifacts/{build.artifact_id}"
    )
    report = check_artifact(build, artifact.content)
    with database(DB_PATH) as connection:
        connection.execute(
            """
            INSERT INTO reports
                (submission_id, assignment_id, status, success, details, size_bytes, checked_at)
            VALUES (:submission_id, :assignment_id, :status, :success, :details, :size_bytes, :checked_at)
            ON CONFLICT(submission_id) DO NOTHING
            """,
            report.model_dump(mode="json") | {"assignment_id": build.assignment_id},
        )
        saved = connection.execute(
            "SELECT * FROM reports WHERE submission_id = ?", (str(build.submission_id),)
        ).fetchone()
    return BuildReport.model_validate(dict(saved))


@app.get("/assignments/{assignment_id}/reports")
def assignment_reports(assignment_id: AssignmentId) -> list[BuildReport]:
    with database(DB_PATH) as connection:
        rows = connection.execute(
            "SELECT * FROM reports WHERE assignment_id = ?", (assignment_id,)
        ).fetchall()
    return [BuildReport.model_validate(dict(row)) for row in rows]


@app.get("/reports/{submission_id}")
def read_report(submission_id: UUID) -> BuildReport | None:
    with database(DB_PATH) as connection:
        row = connection.execute(
            "SELECT * FROM reports WHERE submission_id = ?", (str(submission_id),)
        ).fetchone()
    return BuildReport.model_validate(dict(row)) if row is not None else None

