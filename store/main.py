import os
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse

from common import MAX_ARTIFACT_BYTES, Artifact

app = FastAPI(title="Store")
ARTIFACTS = Path(os.getenv("ARTIFACT_DIR", "data/artifacts"))


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}


@app.post("/artifacts", status_code=201)
def store_artifact(file: UploadFile) -> Artifact:
    content = file.file.read(MAX_ARTIFACT_BYTES + 1)
    if len(content) > MAX_ARTIFACT_BYTES:
        raise HTTPException(413, "File size exceeds 5 MiB")

    ARTIFACTS.mkdir(parents=True, exist_ok=True)

    artifact_id = uuid4()
    path = ARTIFACTS / str(artifact_id)
    temp = path.with_suffix(".tmp")

    try:
        temp.write_bytes(content)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    
    return Artifact(artifact_id=artifact_id)


@app.get("/artifacts/{artifact_id}", response_class=FileResponse, responses={
    200: {"content": {"application/octet-stream": {}}},
    404: {"description": "Artifact not found"},
})
def get_artifact(artifact_id: UUID) -> FileResponse:
    path = ARTIFACTS / str(artifact_id)
    if not path.is_file():
        raise HTTPException(404, "Artifact not found")
    return FileResponse(path, media_type="application/octet-stream")

