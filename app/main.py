import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import (
    Depends,
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, RedirectResponse
from PIL import Image, UnidentifiedImageError

from app.api_models import JobResponse
from app.database import create_database_engine
from app.database_job_store import DatabaseJobStore
from app.job_service import JobNotFoundError, JobService
from app.job_queue import JobQueueProtocol, RedisJobQueue
from app.media_storage import (
    LocalLocation,
    MediaStorage,
    create_media_storage_from_env,
)
from app.models import JobStatus
from app.redis_client import create_redis_client


MAX_UPLOAD_BYTES = 5 * 1024 * 1024

# Declared content type -> (format Pillow must detect, key extension). The
# declared type is only trusted once the bytes are confirmed to match it, and
# is then stored with the object so S3 serves it with the right header.
SUPPORTED_IMAGE_TYPES = {
    "image/png": ("PNG", ".png"),
    "image/jpeg": ("JPEG", ".jpg"),
}

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # First, so a storage misconfiguration stops startup before anything
    # else connects. The API and workers must be given the same settings.
    media_storage = create_media_storage_from_env()
    # ROLLBACK TEST, reverted in the next commit. Real S3 has no endpoint
    # override, so this fails on AWS but passes every check in CI.
    if os.getenv("FORGEQUEUE_STORAGE_BACKEND") == "s3" and not os.getenv(
        "FORGEQUEUE_S3_ENDPOINT_URL"
    ):
        raise RuntimeError("rollback test: this version refuses to start on AWS")
    engine = create_database_engine()
    job_store = DatabaseJobStore(engine)
    job_service = JobService(job_store)
    redis_client = create_redis_client()
    job_queue = RedisJobQueue(redis_client)
    app.state.job_service = job_service
    app.state.job_queue = job_queue
    app.state.media_storage = media_storage

    try:
        yield
    finally:
        redis_client.close()
        engine.dispose()


app = FastAPI(title="ForgeQueue", lifespan=lifespan)


def get_job_service(request: Request) -> JobService:
    return request.app.state.job_service


def get_job_queue(request: Request) -> JobQueueProtocol:
    return request.app.state.job_queue


def get_media_storage(request: Request) -> MediaStorage:
    return request.app.state.media_storage


@app.get("/", response_class=FileResponse, include_in_schema=False)
def read_frontend() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def read_health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/jobs", response_model=JobResponse, status_code=201)
async def create_job(
    uploaded_file: Annotated[UploadFile, File(...)],
    service: Annotated[JobService, Depends(get_job_service)],
    storage: Annotated[MediaStorage, Depends(get_media_storage)],
    queue: Annotated[JobQueueProtocol, Depends(get_job_queue)],
) -> JobResponse:
    expected_type = SUPPORTED_IMAGE_TYPES.get(uploaded_file.content_type)
    if expected_type is None:
        raise HTTPException(
            status_code=415,
            detail="Only PNG and JPEG images are supported",
        )

    contents = await uploaded_file.read(MAX_UPLOAD_BYTES + 1)

    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Uploaded file exceeds the 5 MB limit",
        )

    try:
        with Image.open(BytesIO(contents)) as image:
            image_format = image.format
            image.verify()
    except (UnidentifiedImageError, OSError) as exc:
        raise HTTPException(
            status_code=400,
            detail="Uploaded file is not a valid image",
        ) from exc

    expected_format, extension = expected_type
    if image_format != expected_format:
        raise HTTPException(
            status_code=400,
            detail="Declared content type does not match the image bytes",
        )

    # Store the media before the job row exists, so a job can never point at
    # a missing input. If a later step fails, delete it again.
    input_key = f"uploads/{uuid4()}{extension}"
    storage.put_bytes(input_key, contents, uploaded_file.content_type)

    try:
        job = service.create_job(input_key)
    except Exception:
        storage.delete(input_key)
        raise

    service.queue_job(job.id)
    try:
        queue.enqueue(job.id)
    except Exception as exc:
        service.fail_job(job.id, str(exc))
        storage.delete(input_key)
        raise

    return JobResponse.model_validate(job)


@app.get("/jobs/{job_id}", response_model=JobResponse)
def read_job(
    job_id: UUID,
    service: Annotated[JobService, Depends(get_job_service)],
) -> JobResponse:
    try:
        job = service.get_job(job_id)
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return JobResponse.model_validate(job)


@app.get(
    "/jobs/{job_id}/result",
    response_class=FileResponse,
    response_model=None,
    responses={302: {"description": "Redirect to a short-lived presigned S3 URL"}},
)
def read_result(
    job_id: UUID,
    service: Annotated[JobService, Depends(get_job_service)],
    storage: Annotated[MediaStorage, Depends(get_media_storage)],
) -> FileResponse | RedirectResponse:
    try:
        job = service.get_job(job_id)
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if job.status is not JobStatus.COMPLETED or job.output_key is None:
        raise HTTPException(status_code=409, detail="Job result is not ready")

    location = storage.locate(job.output_key)
    if isinstance(location, LocalLocation):
        if not location.path.is_file():
            raise HTTPException(status_code=404, detail="Result file not found")
        return FileResponse(
            path=location.path, filename=PurePosixPath(job.output_key).name
        )
    # The browser fetches the thumbnail straight from the private bucket.
    # 302 rather than 301: the URL expires, so it must never be cached.
    return RedirectResponse(location.url, status_code=302)
