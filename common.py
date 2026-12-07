import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, StringConstraints, TypeAdapter

MAX_ARTIFACT_BYTES = 5 * 1024 * 1024
ASSIGNMENT_PATTERN = r"^[\p{L}\p{N}_-]+$"
AssignmentId = Annotated[str, StringConstraints(max_length=80, pattern=ASSIGNMENT_PATTERN)]
Student = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class Artifact(BaseModel):
    artifact_id: UUID


class BuildRequest(Artifact):
    submission_id: UUID
    assignment_id: AssignmentId


class Submission(BuildRequest):
    student: Student
    filename: str
    submitted_at: datetime


class BuildReport(BaseModel):
    submission_id: UUID
    status: Literal["passed", "failed"]
    success: bool
    details: str
    size_bytes: int
    checked_at: datetime


class ServiceError(BaseModel):
    service: str
    message: str
    submission_id: UUID | None = None


class ErrorResponse(BaseModel):
    detail: ServiceError


@contextmanager
def database(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def initialize_database(path: Path, schema: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(schema)


async def service_request(
    client: httpx.AsyncClient, service: str, method: str, url: str, **kwargs
) -> httpx.Response:
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        raise HTTPException(504, {"service": service, "message": "Service timed out"}) from exc
    except httpx.RequestError as exc:
        raise HTTPException(503, {"service": service, "message": "Service unavailable"}) from exc

    if response.is_success:
        return response

    if response.status_code in {502, 503, 504}:
        try:
            error = ErrorResponse.model_validate_json(response.content)
        except ValueError:
            pass
        else:
            raise HTTPException(
                response.status_code, error.detail.model_dump(mode="json", exclude_none=True)
            )

    raise HTTPException(502, {
        "service": service,
        "message": f"Service returned HTTP {response.status_code}",
    })


def read_service_response[T](model: TypeAdapter[T], response: httpx.Response, service: str) -> T:
    try:
        return model.validate_json(response.content)
    except ValueError as exc:
        raise HTTPException(502, {
            "service": service,
            "message": "Invalid service response",
        }) from exc
