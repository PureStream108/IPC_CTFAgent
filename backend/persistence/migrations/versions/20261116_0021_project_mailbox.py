"""Share the competition durable mailbox with standalone project sessions."""

from alembic import op
from backend.competition.collaboration_schema import COLLABORATION_SCHEMA

revision = "20261116_0021"
down_revision = "20261114_0020"
branch_labels = None
depends_on = None


def upgrade():
    for statement in COLLABORATION_SCHEMA:
        op.execute(statement)


def downgrade():
    # A downgrade must not silently discard unconsumed project mail.
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM competition_messages WHERE run_id IS NULL)
               THEN RAISE EXCEPTION 'export project messages before downgrading'; END IF; END $$""")
    op.execute("DROP TABLE member_message_sessions")
    op.execute(
        "ALTER TABLE competition_message_cursors DROP COLUMN fragment_sequence, DROP COLUMN fragment_offset"
    )
    op.execute("DROP INDEX IF EXISTS uq_project_message_request")
    op.execute("DROP INDEX IF EXISTS ix_message_receiver_sequence")
    op.execute("ALTER TABLE competition_messages DROP COLUMN project_id")
    op.execute("ALTER TABLE competition_messages ALTER COLUMN run_id SET NOT NULL")
    op.execute(
        "ALTER TABLE competition_messages ALTER COLUMN challenge_id SET NOT NULL"
    )
    op.execute(
        "DELETE FROM competition_message_cursors WHERE session_id NOT IN (SELECT id FROM competition_sessions)"
    )
    op.execute(
        "ALTER TABLE competition_message_cursors ADD CONSTRAINT competition_message_cursors_session_id_fkey FOREIGN KEY(session_id) REFERENCES competition_sessions(id)"
    )
