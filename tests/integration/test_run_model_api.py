"""Integration tests for expanded GET /jobs/{id} response and run_id in results."""

from __future__ import annotations

import pytest

from scrapeyard.engine.scraper import TargetResult
from scrapeyard.storage.database import get_db
from tests.integration.conftest import poll_until_ready


def _adhoc_yaml() -> str:
    return """
project: integ
name: run-model-test
execution:
  mode: async
  concurrency: 1
  delay_between: 0
  domain_rate_limit: 0
target:
  url: https://example.com
  fetcher: basic
  selectors:
    title: h1
"""


async def _fake_success_scrape_target(*_args, **_kwargs):
    return TargetResult(
        url="https://example.com",
        status="success",
        data=[{"title": "Hello"}],
        pages_scraped=1,
    )


@pytest.mark.asyncio
async def test_job_with_no_runs_returns_empty_runs(client):
    """A freshly created scheduled job should have no runs and null timestamps."""
    yaml = """
project: integ
name: no-runs-job
schedule:
  cron: "*/10 * * * *"
  enabled: true
target:
  url: https://example.com
  fetcher: basic
  selectors:
    title: h1
"""
    create = await client.post(
        "/jobs",
        content=yaml,
        headers={"content-type": "application/x-yaml"},
    )
    assert create.status_code == 201
    job_id = create.json()["job_id"]

    detail = await client.get(f"/jobs/{job_id}")
    assert detail.status_code == 200
    data = detail.json()

    assert data["runs"] == []
    assert data["run_count"] == 0
    assert data["last_run_at"] is None


@pytest.mark.asyncio
async def test_completed_adhoc_run_populates_job_detail_and_run_scoped_results(
    client,
    monkeypatch,
):
    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _fake_success_scrape_target)

    response = await client.post(
        "/scrape",
        content=_adhoc_yaml(),
        headers={"content-type": "application/x-yaml"},
    )
    assert response.status_code == 202
    job_id = response.json()["job_id"]

    job_resp = await poll_until_ready(
        lambda: client.get(f"/jobs/{job_id}"),
        lambda resp: resp.json()["status"] in ("complete", "partial", "failed"),
        failure_message=f"Timed out waiting for terminal status for {job_id}",
    )
    data = job_resp.json()
    assert data["status"] == "complete"
    assert data["run_count"] == 1
    assert data["last_run_at"] is not None
    assert data["next_run_at"] is None
    assert len(data["runs"]) == 1
    run = data["runs"][0]
    run_id = run["run_id"]
    assert run_id is not None
    assert run["status"] == "complete"
    assert run["trigger"] == "adhoc"
    assert run["config_hash"] is not None
    assert run["started_at"] is not None
    assert run["completed_at"] is not None
    assert run["record_count"] == 1
    assert run["error_count"] == 0

    latest_results = await client.get(f"/results/{job_id}")
    assert latest_results.status_code == 200
    assert latest_results.json()["run_id"] == run_id

    by_run = await client.get(f"/results/{job_id}?latest=false&run_id={run_id}")
    assert by_run.status_code == 200
    assert by_run.json()["run_id"] == run_id
    assert by_run.json()["results"] == latest_results.json()["results"]

    async with get_db("jobs.db") as db:
        await db.execute("UPDATE jobs SET status = 'failed' WHERE job_id = ?", (job_id,))
        await db.commit()

    after_job_mutation = await client.get(f"/results/{job_id}?latest=false&run_id={run_id}")
    assert after_job_mutation.status_code == 200
    assert after_job_mutation.json()["status"] == "complete"
