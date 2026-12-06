"""Give competition assignments a real start time.

``_run_summary`` computed remote slot utilisation as
``now() - a.created_at``, but ``competition_assignments`` never had a
``created_at`` column. The query raised, was swallowed by the summary's
defensive ``suppress``, and every run reported 0 utilisation. The assignment
start is also useful on its own, so add it explicitly and backfill existing
rows from the best available evidence (the 300-second initial lease).
"""

from alembic import op

revision = "20261113_0019"
down_revision = "20261113_0018"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE competition_assignments "
        "ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ"
    )
    # The first lease is 300 seconds (store.assign); derive the start from it.
    op.execute(
        """
        UPDATE competition_assignments
           SET created_at = COALESCE(
                 released_at,
                 lease_expires_at - interval '300 seconds',
                 now()
               )
         WHERE created_at IS NULL
        """
    )
    op.execute(
        "ALTER TABLE competition_assignments "
        "ALTER COLUMN created_at SET DEFAULT now()"
    )
    op.execute(
        "ALTER TABLE competition_assignments "
        "ALTER COLUMN created_at SET NOT NULL"
    )


def downgrade():
    op.execute(
        "ALTER TABLE competition_assignments DROP COLUMN IF EXISTS created_at"
    )