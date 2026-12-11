"""Job memory helper. The memory itself lives in the store (hidden "_seen_jobs" tab, or seen_jobs.json
next to leads.csv), so a job fetched once, by Apify or the free mode, is never handled again."""

from __future__ import annotations


def job_key(job) -> str:
    """LinkedIn job id when we have it (unique per posting), else the job's link."""
    return job.job_id or job.url
