"""Extend the competition mailbox to project sessions without synthetic runs."""

COLLABORATION_SCHEMA = (
    "ALTER TABLE competition_messages ADD COLUMN IF NOT EXISTS project_id TEXT REFERENCES projects(id) ON DELETE CASCADE",
    "ALTER TABLE competition_messages ALTER COLUMN run_id DROP NOT NULL",
    "ALTER TABLE competition_messages ALTER COLUMN challenge_id DROP NOT NULL",
    "ALTER TABLE competition_message_cursors DROP CONSTRAINT IF EXISTS competition_message_cursors_session_id_fkey",
    "ALTER TABLE competition_message_cursors ADD COLUMN IF NOT EXISTS fragment_sequence BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE competition_message_cursors ADD COLUMN IF NOT EXISTS fragment_offset BIGINT NOT NULL DEFAULT 0",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_project_message_request
       ON competition_messages(project_id,request_id) WHERE run_id IS NULL""",
    """CREATE INDEX IF NOT EXISTS ix_message_receiver_sequence
       ON competition_messages((envelope->>'receiver_session_id'),sequence)""",
    """CREATE TABLE IF NOT EXISTS member_message_sessions (
        session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id) ON DELETE CASCADE,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        member TEXT NOT NULL,
        intent_id TEXT NOT NULL,
        owner TEXT NOT NULL,
        writer_epoch BIGINT NOT NULL,
        lease_token TEXT NOT NULL,
        FOREIGN KEY(project_id,intent_id) REFERENCES intents(project_id,id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS ix_member_message_project ON member_message_sessions(project_id,member)",
)
