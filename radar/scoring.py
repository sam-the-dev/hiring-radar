"""Score = Intent (0-40) + Fit (0-40) + Reach (0-20) = 0-100.

  Intent = are they spending on this problem right now?      (how many jobs, how fresh)
  Fit    = are they the kind of company you want?             (the AI's 0-10 rating x 3, plus a size bonus)
  Reach  = can you get to the right person?                   (who we found; see reach_points in config.yaml)
The weights are a starting point. Once you have replies, raise what predicted replies and lower what didn't.
"""

from __future__ import annotations

from datetime import date, timedelta

from .models import Company

# Used when config.yaml has no reach_points. Persona name -> points. 0 means "never pick this person".
DEFAULT_REACH = {"founder": 20, "ceo": 20, "head_sales": 18, "head_growth": 18, "revops": 14, "sales_manager": 14,
                 "talent": 0, "hr": 0, "other": 8, "backup_bonus": 2}


def intent_score(c: Company, today: date | None = None) -> int:
    today = today or date.today()
    n = len(c.jobs)
    pts = 35 if n >= 5 else 30 if n >= 3 else 22 if n == 2 else 15 if n == 1 else 8
    if c.newest_post and c.newest_post >= (today - timedelta(days=7)).isoformat():
        pts += 5                                                      # fresh = urgent
    return min(pts, 40)


def fit_score(c: Company, size_min: int, size_max: int) -> int:
    size_pts = 5 if c.size is None else 10 if size_min <= c.size <= size_max else 0
    return (c.gtm_fit or 0) * 3 + size_pts


def reach_points(points: dict | None) -> dict:
    return {**DEFAULT_REACH, **(points or {})}


def reach_score(c: Company, points: dict | None = None) -> int:
    """Points for the PRIMARY contact's role (founder > head of sales > manager > anyone), plus a small bonus
    for a backup. No contact = 0."""
    p = reach_points(points)
    if not c.primary:
        return 0
    base = p.get(c.primary.persona, p["other"])
    return min(20, base + (p["backup_bonus"] if c.backup else 0))
