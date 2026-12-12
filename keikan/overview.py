"""The dashboard's headline counts, in one query.

Lives outside keikan.web so the recon pass can read the queue snapshot without
importing the dashboard package.
"""

from __future__ import annotations

import sqlite3


def overview(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """
        SELECT
          (SELECT COUNT(*) FROM targets WHERE state = 'active')                    AS targets,
          (SELECT COUNT(*) FROM targets WHERE state = 'active'
             AND deferred_at IS NULL)                                              AS scannable,
          (SELECT COUNT(*) FROM targets WHERE state = 'active'
             AND deferred_at IS NOT NULL)                                          AS deferred,
          (SELECT COUNT(*) FROM targets WHERE state = 'ignored')                   AS removed,
          (SELECT COUNT(*) FROM targets WHERE state = 'active' AND lane = 'user'
             AND deferred_at IS NULL)                                              AS user_lane,
          (SELECT COUNT(*) FROM targets WHERE state = 'active' AND lane = 'agent'
             AND deferred_at IS NULL)                                              AS agent_lane,
          (SELECT COUNT(*) FROM jobs
             WHERE state NOT IN ('done','failed','cancelled'))                     AS jobs_open,
          (SELECT COUNT(*) FROM jobs WHERE state = 'done')                         AS jobs_done,
          (SELECT COUNT(*) FROM findings
             WHERE triage_state IN ('pending','uncertain','reachable'))            AS findings_open,
          (SELECT COUNT(*) FROM findings WHERE triage_state = 'reachable')         AS findings_reachable,
          (SELECT COALESCE(SUM(tokens_in + tokens_out), 0) FROM llm_calls
             WHERE created_at >= unixepoch('now','start of day') * 1000)           AS tokens_today,
          (SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls
             WHERE created_at >= unixepoch('now','start of day') * 1000)           AS cost_today
        """
    ).fetchone()
    return dict(row)
