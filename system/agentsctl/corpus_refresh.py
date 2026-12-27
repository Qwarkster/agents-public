"""Scheduled refresh of the Track 2 decision-point corpus.

The differential harness in ``corpus_harness`` gates guard, prompt and result
behaviour on ``runtime/corpus``. That corpus is runtime data, not tracked in
git, and the differential unittest modules skip when it is absent; without a
refresh it can silently go stale. This zero-LLM scheduler job re-extracts the
last seven days with :func:`agentsctl.corpus.extract`, verifies the written
manifest with :func:`agentsctl.corpus.load_manifest` and audits the new
``manifest_sha256`` and per-decision-point counts as ``corpus.refresh``.

The job is run by ``sched_corpus_refresh`` (weekly, home only) and never calls
a model, changes a flag or writes outside the corpus output directory.
"""

from __future__ import annotations

from pathlib import Path

from . import corpus, db

JOB_NAME = "corpus-refresh"
AUDIT_ACTION = "corpus.refresh"


def refresh(
    conn,
    settings,
    *,
    days: int = corpus.DEFAULT_DAYS,
    now=None,
) -> dict:
    """Extract the corpus, verify its manifest and audit the new sha256."""
    runtime = Path(settings.runtime_dir)
    manifest = corpus.extract(runtime, days=days)
    verified = corpus.load_manifest(runtime / "corpus")
    written_sha = str(manifest.get("manifest_sha256") or "")
    detail = {
        "job": JOB_NAME,
        "window_days": int(manifest.get("window_days") or days),
        "manifest_sha256": written_sha,
        "verified": verified.get("manifest_sha256") == written_sha,
        "counts": {
            name: int(
                ((manifest.get("decision_points") or {}).get(name) or {}).get("count")
                or 0
            )
            for name in corpus.DECISION_POINTS
        },
        "windows": {
            name: dict(
                ((manifest.get("decision_points") or {}).get(name) or {}).get("window")
                or {}
            )
            for name in corpus.DECISION_POINTS
        },
    }
    db.audit(conn, JOB_NAME, AUDIT_ACTION, None, detail)
    return detail


def run(conn, org, settings, now=None) -> dict:
    """Scheduler entry point for the ``corpus-refresh`` job."""
    return refresh(conn, settings, days=corpus.DEFAULT_DAYS, now=now)
