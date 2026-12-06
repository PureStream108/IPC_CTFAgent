"""Post-verdict flag accounting and rejection gates.

Ported from the AtkBrain supervisor's post-rejection checks.  Upstream,
``flag_submission_stats`` counted distinct accepted and rejected candidates and
``claimed_secret_disproved`` turned that count into a verdict about whether a
worker's "I already have the flag" claim can still be believed.  IPC keeps the
same evidence in ``flag_submissions`` (a rejected candidate is a durable row),
so the checks run directly on that table and need no event fallback.

Three consumers share this module:

* the Member context lists rejected candidates and the verified/rejected tally;
* the orchestrator records when accumulated rejections disprove a claim;
* ``submit_flag_candidate`` refuses a candidate the platform already rejected.
"""

from __future__ import annotations

from dataclasses import dataclass

VERIFIED = "verified"
REJECTED = "rejected"
PENDING = ("pending", "judging")
UNRESOLVED = ("unknown", "error")

#: Two distinct rejected candidates with nothing verified are enough to treat a
#: "we already have it" claim as disproved; this mirrors the upstream threshold.
DISPROVED_AFTER_REJECTIONS = 2

#: Keep injected context bounded even on a long-lived project.
MAX_LISTED_VALUES = 8


@dataclass(frozen=True)
class FlagAccount:
    """Distinct verified and rejected candidates for one project."""

    verified: int
    rejected: int
    pending: int
    unresolved: int
    verified_values: tuple[str, ...]
    rejected_values: tuple[str, ...]

    def disproves_claim(self, threshold: int = DISPROVED_AFTER_REJECTIONS) -> bool:
        """True when no flag is verified but rejected candidates keep piling up.

        A verified candidate always wins: a project that already solved one
        flag of a multi-flag challenge is making real progress, not inventing
        credentials.
        """

        if self.verified > 0:
            return False
        return self.rejected >= threshold


def account_for_project(connection, project_id: str) -> FlagAccount:
    """Read one project's ``flag_submissions`` rows into an accounting view.

    A value counts once no matter how many times it was queued, and a value that
    was verified is never counted as rejected.
    """

    rows = connection.execute(
        """
        SELECT normalized_flag, status FROM flag_submissions
        WHERE project_id = %s
        ORDER BY id
        """,
        (project_id,),
    ).fetchall()
    verified: set[str] = set()
    rejected: set[str] = set()
    pending = 0
    unresolved = 0
    for row in rows:
        value = str(row["normalized_flag"] or "").strip()
        status = str(row["status"] or "")
        if status == VERIFIED:
            if value:
                verified.add(value)
        elif status == REJECTED:
            if value:
                rejected.add(value)
        elif status in PENDING:
            pending += 1
        elif status in UNRESOLVED:
            unresolved += 1
    rejected -= verified
    return FlagAccount(
        verified=len(verified),
        rejected=len(rejected),
        pending=pending,
        unresolved=unresolved,
        verified_values=tuple(sorted(verified)[:MAX_LISTED_VALUES]),
        rejected_values=tuple(sorted(rejected)[:MAX_LISTED_VALUES]),
    )


def flag_account(db, project_id: str) -> FlagAccount:
    """Open a short-lived connection and read one project's accounting."""

    with db.connect() as connection:
        return account_for_project(connection, project_id)


def flag_was_rejected(connection, project_id: str, flag: str) -> bool:
    """True when this exact candidate already earned a platform rejection."""

    value = str(flag or "").strip()
    if not value:
        return False
    row = connection.execute(
        """
        SELECT 1 FROM flag_submissions
        WHERE project_id = %s AND normalized_flag = %s AND status = %s
        LIMIT 1
        """,
        (project_id, value, REJECTED),
    ).fetchone()
    return row is not None


def rejection_notes(
    account: FlagAccount,
    *,
    legacy_values: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """Render the context lines a worker reads before deriving another flag.

    ``legacy_values`` carries rejected candidates recovered from older memory
    records, so an upgraded project still sees the strings it was already told
    not to resubmit.
    """

    notes: list[str] = []
    if account.verified or account.rejected or account.pending:
        notes.append(
            "Flag accounting for this project: "
            f"verified={account.verified}, rejected={account.rejected}, "
            f"pending={account.pending}, unresolved={account.unresolved}."
        )
    rejected = list(dict.fromkeys(
        [*account.rejected_values, *(str(v).strip() for v in legacy_values if str(v).strip())]
    ))
    if rejected:
        notes.append(
            "Platform already REJECTED these flag strings for this challenge — "
            f"do NOT resubmit them: {', '.join(rejected)}. "
            "Re-derive the complete flag from the challenge material (check every "
            "file/resource, including binary XML and encoded blobs; recombine ALL "
            "fragments) and only report a flag that reads as a coherent whole."
        )
    if account.disproves_claim():
        notes.append(
            f"No candidate has been accepted while {account.rejected} distinct flag strings "
            "were rejected. Treat any claim that the access code was already obtained as "
            "unverified: change the derivation, not the spelling of the same guess."
        )
    return notes
