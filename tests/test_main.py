from collections.abc import Generator
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.job_queue import InMemoryJobQueue
from app.job_service import JobService
from app.job_store import JobStore
from app.main import (
    MAX_UPLOAD_BYTES,
    app,
    get_job_queue,
    get_job_service,
    get_media_storage,
)
from app.media_storage import LocalMediaStorage, MediaStorage, S3MediaStorage
from app.models import Job, JobStatus
from tests.conftest import MEDIA_BUCKET

client = TestClient(app)


@pytest.fixture(autouse=True)
def install_in_memory_job_service(tmp_path: Path) -> Generator[None, None, None]:
    job_store = JobStore()
    job_service = JobService(job_store=job_store)
    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_job_queue] = InMemoryJobQueue
    # Every test gets private storage, so none can write to the repo's own
    # storage/ directory.
    default_storage = LocalMediaStorage(tmp_path / "default-media")
    app.dependency_overrides[get_media_storage] = lambda: default_storage
    yield
    app.dependency_overrides.clear()


def test_read_health() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_frontend() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "ForgeQueue" in response.text


def test_known_job(tmp_path: Path) -> None:
    job_store = JobStore()
    job_service = JobService(job_store=job_store)
    job = job_service.create_job("uploads/input.png")

    app.dependency_overrides[get_job_service] = lambda: job_service
    response = client.get(f"/jobs/{job.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(job.id)
    assert body["status"] == job.status.value
    assert "input_key" not in body
    assert "output_key" not in body


def test_unknown_job() -> None:
    missing_id = uuid4()
    response = client.get(f"/jobs/{missing_id}")
    assert response.status_code == 404
    assert str(missing_id) in response.json()["detail"]


def test_unknown_job_result() -> None:
    missing_id = uuid4()
    response = client.get(f"/jobs/{missing_id}/result")

    assert response.status_code == 404
    assert str(missing_id) in response.json()["detail"]


def test_valid_png(tmp_path: Path) -> None:
    image_buffer = BytesIO()

    with Image.new("RGB", (400, 200), color="white") as image:
        image.save(image_buffer, format="PNG")

    image_buffer.seek(0)

    job_store = JobStore()
    job_service = JobService(job_store=job_store)
    job_queue = InMemoryJobQueue()

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_job_queue] = lambda: job_queue
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)

    response = client.post(
        "/jobs",
        files={
            "uploaded_file": (
                "input.png",
                image_buffer,
                "image/png",
            )
        },
    )

    assert response.status_code == 201

    body = response.json()
    job = job_service.get_job(UUID(body["id"]))
    input_key = job.input_key

    assert body["status"] == "QUEUED"
    assert "input_key" not in body
    assert "output_key" not in body

    assert job.output_key is None
    assert len(job_queue.messages) == 1
    assert job_queue.messages[0].job_id == job.id
    status_response = client.get(f"/jobs/{job.id}")

    assert status_response.status_code == 200
    assert status_response.json()["status"] == "QUEUED"

    assert input_key.startswith("uploads/") and input_key.endswith(".png")
    assert (tmp_path / input_key).is_file()


def test_format_mismatch_returns_400(tmp_path: Path) -> None:
    image_buffer = BytesIO()

    with Image.new("RGB", (1, 1), color="white") as image:
        image.save(image_buffer, format="PNG")

    image_buffer.seek(0)

    job_store = JobStore()
    job_service = JobService(job_store=job_store)

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)

    response = client.post(
        "/jobs",
        files={
            "uploaded_file": (
                "input.png",
                image_buffer,
                "image/jpeg",
            )
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Declared content type does not match the image bytes"
    )
    assert list(tmp_path.iterdir()) == []


def test_invalid_image_returns_400(tmp_path: Path) -> None:
    job_store = JobStore()
    job_service = JobService(job_store=job_store)

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)

    response = client.post(
        "/jobs",
        files={
            "uploaded_file": (
                "fake.png",
                b"this is not an image",
                "image/png",
            )
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Uploaded file is not a valid image"
    )
    assert list(tmp_path.iterdir()) == []


def test_unsupported_media_type_returns_415(tmp_path: Path) -> None:
    job_store = JobStore()
    job_service = JobService(job_store=job_store)

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)

    response = client.post(
        "/jobs",
        files={
            "uploaded_file": (
                "notes.txt",
                b"plain text content",
                "text/plain",
            )
        },
    )

    assert response.status_code == 415
    assert list(tmp_path.iterdir()) == []


def test_oversized_upload_returns_413(tmp_path: Path) -> None:
    job_store = JobStore()
    job_service = JobService(job_store=job_store)

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)

    oversized_contents = b"x" * (MAX_UPLOAD_BYTES + 1)

    response = client.post(
        "/jobs",
        files={
            "uploaded_file": (
                "large.png",
                oversized_contents,
                "image/png",
            )
        },
    )

    assert response.status_code == 413
    assert response.json()["detail"] == (
        "Uploaded file exceeds the 5 MB limit"
    )

    assert list(tmp_path.iterdir()) == []


def test_completed_png(tmp_path: Path) -> None:
    (tmp_path / "uploads").mkdir()
    with Image.new("RGB", (400, 200), color="white") as image:
        image.save(tmp_path / "uploads" / "input.png", format="PNG")

    job_store = JobStore()
    job_service = JobService(job_store=job_store)
    job = job_service.create_job("uploads/input.png")

    job_service.process_job(
        job_id=job.id,
        storage=LocalMediaStorage(tmp_path),
        output_key="results/output.png",
        max_size=(200, 200),
    )

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)
    response = client.get(f"/jobs/{job.id}/result")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/png")

    with Image.open(BytesIO(response.content)) as result_image:
        assert result_image.format == "PNG"
        assert result_image.size == (200, 100)


def test_pending_job(tmp_path: Path) -> None:
    job_store = JobStore()
    job_service = JobService(job_store=job_store)
    job = job_service.create_job("uploads/input.png")

    app.dependency_overrides[get_job_service] = lambda: job_service
    response = client.get(f"/jobs/{job.id}/result")

    assert response.status_code == 409
    assert response.json()["detail"] == "Job result is not ready"


def test_completed_job_with_missing_result_file(tmp_path: Path) -> None:
    job_store = JobStore()
    job_service = JobService(job_store=job_store)
    (tmp_path / "uploads").mkdir()
    with Image.new("RGB", (400, 200), color="white") as image:
        image.save(tmp_path / "uploads" / "input.png", format="PNG")

    job = job_service.create_job("uploads/input.png")
    job_service.process_job(
        job_id=job.id,
        storage=LocalMediaStorage(tmp_path),
        output_key="results/output.png",
        max_size=(200, 200),
    )

    assert job.output_key is not None
    (tmp_path / job.output_key).unlink()

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)
    response = client.get(f"/jobs/{job.id}/result")

    assert response.status_code == 404
    assert response.json()["detail"] == "Result file not found"


def test_upload_raises_and_leaves_upload_dir_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_buffer = BytesIO()

    with Image.new("RGB", (400, 200), color="white") as image:
        image.save(image_buffer, format="PNG")

    image_buffer.seek(0)

    job_store = JobStore()
    job_service = JobService(job_store=job_store)
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()

    def raise_runtime_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("create_job failed")

    monkeypatch.setattr(job_service, "create_job", raise_runtime_error)

    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: LocalMediaStorage(tmp_path)

    with pytest.raises(RuntimeError, match="create_job failed"):
        client.post(
            "/jobs",
            files={
                "uploaded_file": (
                    "input.png",
                    image_buffer,
                    "image/png",
                )
            },
        )

    uploaded_files = list(upload_dir.iterdir())
    assert uploaded_files == []


def png_bytes() -> bytes:
    buffer = BytesIO()
    with Image.new("RGB", (400, 200), color="white") as image:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg_bytes() -> bytes:
    buffer = BytesIO()
    with Image.new("RGB", (400, 200), color="white") as image:
        image.save(buffer, format="JPEG")
    return buffer.getvalue()


def completed_job(service: JobService, output_key: str = "results/done.png") -> Job:
    job = service.create_job("uploads/in.png")
    job.transition_to(JobStatus.PROCESSING)
    job.output_key = output_key
    job.transition_to(JobStatus.COMPLETED)
    return job


def stored_keys(storage: MediaStorage) -> list[str]:
    if isinstance(storage, LocalMediaStorage):
        if not storage.root.exists():
            return []
        return sorted(
            p.relative_to(storage.root).as_posix()
            for p in storage.root.rglob("*")
            if p.is_file()
        )
    assert isinstance(storage, S3MediaStorage)
    listing = storage.client.list_objects_v2(Bucket=storage.bucket)
    return sorted(item["Key"] for item in listing.get("Contents", []))


@pytest.mark.parametrize(
    ("content_type", "make_bytes", "extension"),
    [("image/png", png_bytes, ".png"), ("image/jpeg", jpeg_bytes, ".jpg")],
)
def test_upload_to_s3_stores_the_object_with_its_content_type(
    s3_storage: S3MediaStorage, content_type: str, make_bytes, extension: str
) -> None:
    job_service = JobService(job_store=JobStore())
    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: s3_storage
    contents = make_bytes()

    response = client.post(
        "/jobs", files={"uploaded_file": (f"input{extension}", contents, content_type)}
    )

    assert response.status_code == 201
    job = job_service.get_job(UUID(response.json()["id"]))
    assert job.input_key.startswith("uploads/") and job.input_key.endswith(extension)
    stored = s3_storage.client.get_object(Bucket=MEDIA_BUCKET, Key=job.input_key)
    assert stored["ContentType"] == content_type
    assert stored["Body"].read() == contents


def test_s3_result_redirects_to_a_presigned_url(s3_storage: S3MediaStorage) -> None:
    job_service = JobService(job_store=JobStore())
    job = completed_job(job_service)
    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: s3_storage

    response = client.get(f"/jobs/{job.id}/result", follow_redirects=False)

    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location.netloc == f"{MEDIA_BUCKET}.s3.us-east-2.amazonaws.com"
    assert location.path == "/results/done.png"
    assert parse_qs(location.query)["X-Amz-Expires"] == ["300"]


def test_s3_result_of_unfinished_job_returns_409(s3_storage: S3MediaStorage) -> None:
    job_service = JobService(job_store=JobStore())
    job = job_service.create_job("uploads/in.png")
    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: s3_storage

    response = client.get(f"/jobs/{job.id}/result", follow_redirects=False)

    assert response.status_code == 409


class UnreachableQueue(InMemoryJobQueue):
    def enqueue(self, job_id: UUID, attempt: int = 0) -> str:
        raise ConnectionError("Redis is unreachable")


@pytest.mark.parametrize("backend", ["local", "s3"])
@pytest.mark.parametrize("failure", ["create_job", "enqueue"])
def test_failed_upload_leaves_no_stored_object(
    backend: str,
    failure: str,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: MediaStorage = (
        LocalMediaStorage(tmp_path / "media")
        if backend == "local"
        else request.getfixturevalue("s3_storage")
    )
    job_service = JobService(job_store=JobStore())
    if failure == "create_job":
        def broken_create_job(*args: object, **kwargs: object) -> None:
            raise RuntimeError("database is unreachable")

        monkeypatch.setattr(job_service, "create_job", broken_create_job)
        expected: type[Exception] = RuntimeError
    else:
        app.dependency_overrides[get_job_queue] = UnreachableQueue
        expected = ConnectionError
    app.dependency_overrides[get_job_service] = lambda: job_service
    app.dependency_overrides[get_media_storage] = lambda: storage

    with pytest.raises(expected):
        client.post("/jobs", files={"uploaded_file": ("in.png", png_bytes(), "image/png")})

    assert stored_keys(storage) == []
