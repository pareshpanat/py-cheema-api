"""How job handlers receive the payload, the job and the queue."""
import asyncio

from cheema.jobs import JobRecord, RetryPolicy, _call_job_handler


def call(handler, payload="P"):
    job = JobRecord(id="1", name="j", payload=payload, run_at=0.0, retry_policy=RetryPolicy())
    return asyncio.run(_call_job_handler(handler, payload, job=job, queue="Q"))


def test_payload_and_extras_by_name():
    assert call(lambda payload: payload) == "P"
    assert call(lambda payload, job, queue: (payload, job.id, queue)) == ("P", "1", "Q")
    assert call(lambda data: data) == "P"
    assert call(lambda: "none") == "none"


def test_handlers_with_keyword_catch_alls():
    assert call(lambda data, **kw: (data, sorted(kw))) == ("P", ["job", "queue"])
    assert call(lambda **kw: sorted(kw)) == ["job", "payload", "queue"]
    assert call(lambda payload, **kw: (payload, sorted(kw))) == ("P", ["job", "queue"])
