"""Upload a picture, wait for the thumbnail, and check what comes back.

Run inside the API container by smoke-test.sh.
"""

import time
from io import BytesIO

import httpx
from PIL import Image

picture = BytesIO()
Image.new("RGB", (640, 480), "purple").save(picture, format="PNG")

with httpx.Client(base_url="http://localhost:8000", timeout=10) as client:
    response = client.post(
        "/jobs",
        files={"uploaded_file": ("smoke.png", picture.getvalue(), "image/png")},
    )
    response.raise_for_status()
    job_id = response.json()["id"]

    deadline = time.monotonic() + 60
    while (job := client.get(f"/jobs/{job_id}").json())["status"] != "COMPLETED":
        if time.monotonic() > deadline or job["status"] == "DEAD_LETTERED":
            raise SystemExit(f"job did not complete: {job}")
        time.sleep(0.5)

    result = client.get(f"/jobs/{job_id}/result", follow_redirects=True)
    result.raise_for_status()
    thumbnail = Image.open(BytesIO(result.content))
    if (thumbnail.format, thumbnail.size) != ("PNG", (200, 150)):
        raise SystemExit(f"unexpected result: {thumbnail.format} {thumbnail.size}")

print("smoke test passed: uploaded, processed and downloaded one image")
