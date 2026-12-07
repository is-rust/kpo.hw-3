import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, TypeAdapter

from common import (
    MAX_ARTIFACT_BYTES,
    Artifact,
    AssignmentId,
    BuildReport,
    BuildRequest,
    ErrorResponse,
    Student,
    Submission,
    database,
    initialize_database,
    read_service_response,
    service_request,
)

DB_PATH = Path(os.getenv("GATEWAY_DB", "data/submissions.sqlite3"))
STORE_URL = os.getenv("STORE_URL", "http://localhost:8001").rstrip("/")
ANALYZE_URL = os.getenv("ANALYZE_URL", "http://localhost:8002").rstrip("/")
SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (
    submission_id TEXT PRIMARY KEY,
    assignment_id TEXT NOT NULL,
    student TEXT NOT NULL,
    artifact_id TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    submitted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS submissions_assignment ON submissions (assignment_id, submitted_at);
"""
UPSTREAM_ERRORS = {
    502: {"model": ErrorResponse, "description": "Сбой зависимого сервиса"},
    503: {"model": ErrorResponse, "description": "Зависимый сервис недоступен"},
    504: {"model": ErrorResponse, "description": "Зависимый сервис не ответил вовремя"},
}
NOT_FOUND = {404: {"description": "Сдача не найдена"}}


class SubmissionResult(BaseModel):
    submission: Submission
    status: Literal["pending", "passed", "failed"]
    report: BuildReport | None


class Summary(BaseModel):
    total: int
    passed: int
    failed: int
    pending: int


class AssignmentReports(BaseModel):
    assignment_id: AssignmentId
    summary: Summary
    submissions: list[SubmissionResult]


artifact_response = TypeAdapter(Artifact)
report_response = TypeAdapter(BuildReport)
optional_report_response = TypeAdapter(BuildReport | None)
reports_response = TypeAdapter(list[BuildReport])


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize_database(DB_PATH, SCHEMA)
    async with httpx.AsyncClient(timeout=8.0) as client:
        app.state.client = client
        yield


app = FastAPI(title="ВышBuild API", lifespan=lifespan)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}


def get_submission(submission_id: UUID) -> Submission:
    with database(DB_PATH) as connection:
        row = connection.execute(
            "SELECT * FROM submissions WHERE submission_id = ?", (str(submission_id),)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Submission not found")
    return Submission.model_validate(dict(row))


def submission_result(submission: Submission, report: BuildReport | None) -> SubmissionResult:
    return SubmissionResult(
        submission=submission, status=report.status if report else "pending", report=report
    )


async def run_build(client: httpx.AsyncClient, submission: Submission) -> SubmissionResult:
    build = BuildRequest.model_validate(submission.model_dump())
    try:
        response = await service_request(
            client, "analyze", "POST", f"{ANALYZE_URL}/reports", json=build.model_dump(mode="json")
        )
        report = read_service_response(report_response, response, "analyze")
    except HTTPException as exc:
        exc.detail["submission_id"] = str(submission.submission_id)
        raise
    return submission_result(submission, report)


@app.post("/submissions", status_code=201, summary="Принять и проверить сдачу", responses={
    **UPSTREAM_ERRORS,
    413: {"description": "Файл больше 5 МиБ"},
})
async def submit(
    request: Request,
    student: Annotated[Student, Form()],
    assignment_id: Annotated[AssignmentId, Form()],
    file: UploadFile,
) -> SubmissionResult:
    content = await file.read(MAX_ARTIFACT_BYTES + 1)
    if len(content) > MAX_ARTIFACT_BYTES:
        raise HTTPException(413, "File size exceeds 5 MiB")

    client = request.app.state.client
    response = await service_request(
        client, "store", "POST", f"{STORE_URL}/artifacts",
        files={"file": ("artifact", content, "application/octet-stream")},
    )
    artifact = read_service_response(artifact_response, response, "store")
    submission = Submission(
        submission_id=uuid4(), artifact_id=artifact.artifact_id, assignment_id=assignment_id,
        student=student, filename=file.filename or "artifact", submitted_at=datetime.now(UTC),
    )
    with database(DB_PATH) as connection:
        connection.execute(
            """
            INSERT INTO submissions (submission_id, assignment_id, student, artifact_id, filename, submitted_at)
            VALUES (:submission_id, :assignment_id, :student, :artifact_id, :filename, :submitted_at)
            """,
            submission.model_dump(mode="json"),
        )
    return await run_build(client, submission)


@app.get("/submissions/{submission_id}", summary="Получить сдачу и её отчёт",
         responses=NOT_FOUND | UPSTREAM_ERRORS)
async def read_submission(submission_id: UUID, request: Request) -> SubmissionResult:
    submission = get_submission(submission_id)
    response = await service_request(
        request.app.state.client, "analyze", "GET", f"{ANALYZE_URL}/reports/{submission_id}"
    )
    report = read_service_response(optional_report_response, response, "analyze")
    return submission_result(submission, report)


@app.post("/submissions/{submission_id}/build", summary="Запустить проверку сохранённой сдачи",
          responses=NOT_FOUND | UPSTREAM_ERRORS)
async def retry_build(submission_id: UUID, request: Request) -> SubmissionResult:
    return await run_build(request.app.state.client, get_submission(submission_id))


@app.get("/submissions/{submission_id}/artifact", summary="Скачать исходный файл", responses={
    **NOT_FOUND, **UPSTREAM_ERRORS,
    200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}},
})
async def download_artifact(submission_id: UUID, request: Request) -> Response:
    submission = get_submission(submission_id)
    response = await service_request(
        request.app.state.client, "store", "GET", f"{STORE_URL}/artifacts/{submission.artifact_id}"
    )
    return Response(
        response.content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(submission.filename, safe='')}"},
    )


@app.get("/assignments/{assignment_id}/reports", summary="Получить сводку и отчёты по заданию",
         responses=UPSTREAM_ERRORS)
async def assignment_reports(assignment_id: AssignmentId, request: Request) -> AssignmentReports:
    with database(DB_PATH) as connection:
        rows = connection.execute(
            """
            SELECT * FROM submissions WHERE assignment_id = ?
            ORDER BY submitted_at DESC, submission_id
            """,
            (assignment_id,),
        ).fetchall()

    reports = {}
    if rows:
        response = await service_request(
            request.app.state.client, "analyze", "GET",
            f"{ANALYZE_URL}/assignments/{quote(assignment_id, safe='')}/reports",
        )
        reports = {
            report.submission_id: report
            for report in read_service_response(reports_response, response, "analyze")
        }
    submissions = []
    counts = {"passed": 0, "failed": 0, "pending": 0}
    for row in rows:
        submission = Submission.model_validate(dict(row))
        result = submission_result(submission, reports.get(submission.submission_id))
        submissions.append(result)
        counts[result.status] += 1
    return AssignmentReports(
        assignment_id=assignment_id,
        summary=Summary(total=len(submissions), **counts),
        submissions=submissions,
    )


@app.get("/assignments/{assignment_id}/view", response_class=HTMLResponse,
         summary="Открыть HTML-сводку по заданию", responses=UPSTREAM_ERRORS)
async def assignment_view(assignment_id: AssignmentId, request: Request) -> HTMLResponse:
    data = await assignment_reports(assignment_id, request)
    return templates.TemplateResponse(request, "reports.html", {"data": data})
