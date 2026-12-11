"""Score = Intent (0-40) + Fit (0-40) + Reachability (0-20) = 0-100.

Same structure GTM teams use for lead scoring:
  Intent        = are they actively spending on this problem right now?  (volume + recency of jobs)
  Fit           = are they the kind of company we want?                   (AI's gtm_fit 0-10 x 3, + size)
  Reachability  = can we actually get to a decision maker?                (contacts found)
Weights are a starting point. Once you have replies, raise what predicted replies, lower what didn't.
"""

from __future__ import annotations

from datetime import date, timedelta

from .models import Company


def intent_score(c: Company, today: date | None = None) -> int:
    today = today or date.today()
    n = len(c.jobs)
    pts = 35 if n >= 5 else 30 if n >= 3 else 22 if n == 2 else 15 if n == 1 else 8   # 8 = "hiring" with no roles
    if c.newest_post and c.newest_post >= (today - timedelta(days=7)).isoformat():
        pts += 5                                                                      # fresh = urgent
    return min(pts, 40)


def fit_score(c: Company, size_min: int, size_max: int) -> int:
    def tri(flag, yes):              # True -> full, unknown -> half, False -> 0
        return yes if flag is True else yes // 2 if flag is None else 0

    size_pts = 5 if c.size is None else 10 if size_min <= c.size <= size_max else 0
    if c.gtm_fit is not None:        # the AI judged real fit: 0-10 -> 0-30 points
        return c.gtm_fit * 3 + size_pts
    return tri(c.is_b2b, 15) + tri(c.sales_led, 15) + size_pts   # old yes/no fallback


def reach_score(c: Company) -> int:
    """Primary 12, backup 4, and 4 more if we know the job poster or at least the company page."""
    return (12 if c.primary else 0) + (4 if c.backup else 0) + (4 if (c.poster or c.linkedin_url) else 0)
