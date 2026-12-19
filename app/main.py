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
from fastapi.responses import FileResponse
from PIL import Image, UnidentifiedImageError

from app.api_models import JobResponse
from app.database import create_database_engine
from app.database_job_store import DatabaseJobStore
from app.job_service import JobNotFoundError, JobService
from app.job_queue import JobQueueProtocol, RedisJobQueue
from app.models import JobStatus
from app.redis_client import create_redis_client


MAX_UPLOAD_BYTES = 5 * 1024 * 1024

SUPPORTED_IMAGE_TYPES = {
    "image/png": ("PNG", ".png"),
    "image/jpeg": ("JPEG", ".jpg"),
}

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    engine = create_database_engine()
    job_store = DatabaseJobStore(engine)
    job_service = JobService(job_store)
    redis_client = create_redis_client()
    job_queue = RedisJobQueue(redis_client)
    app.state.job_service = job_service
    app.state.job_queue = job_queue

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


def get_media_root() -> Path:
    # Must match the worker's FORGEQUEUE_MEDIA_ROOT. Both resolve to
    # /app/storage in Compose, where the API and workers share a volume.
    return Path("storage")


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
    media_root: Annotated[Path, Depends(get_media_root)],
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

    input_key = f"uploads/{uuid4()}{extension}"
    input_path = media_root / input_key
    input_path.parent.mkdir(parents=True, exist_ok=True)
    input_path.write_bytes(contents)

    try:
        job = service.create_job(input_key)
    except Exception:
        input_path.unlink(missing_ok=True)
        raise

    service.queue_job(job.id)
    try:
        queue.enqueue(job.id)
    except Exception as exc:
        service.fail_job(job.id, str(exc))
        input_path.unlink(missing_ok=True)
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


@app.get("/jobs/{job_id}/result", response_class=FileResponse)
def read_result(
    job_id: UUID,
    service: Annotated[JobService, Depends(get_job_service)],
    media_root: Annotated[Path, Depends(get_media_root)],
) -> FileResponse:
    try:
        job = service.get_job(job_id)
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if job.status is not JobStatus.COMPLETED or job.output_key is None:
        raise HTTPException(status_code=409, detail="Job result is not ready")
    result_path = media_root / job.output_key
    if not result_path.is_file():
        raise HTTPException(status_code=404, detail="Result file not found")

    return FileResponse(path=result_path, filename=PurePosixPath(job.output_key).name)
