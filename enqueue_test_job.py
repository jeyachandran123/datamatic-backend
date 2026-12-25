import asyncio
import json
from pathlib import Path

from app.redis_client import enqueue_index_job

# Index this checkout itself — never a path in another copy.
_THIS_REPO = str(Path(__file__).resolve().parent)

async def enqueue_test_job():
    job_data = {
        "job_id": "test-job-123",
        "repo_id": "0132f57f-8cf5-4e4a-92b7-f71014feb4a0",
        "repo_path": _THIS_REPO,
        "job_type": "incremental"
    }
    
    print(f"Enqueueing job: {job_data}")
    await enqueue_index_job(job_data)
    print("Job enqueued successfully!")

if __name__ == "__main__":
    asyncio.run(enqueue_test_job())
