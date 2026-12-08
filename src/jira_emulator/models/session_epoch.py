"""Per-user session epoch: lets a separate process (the admin CLI) end live sessions.

Browser sessions live in the server process's memory; a password rotation
performed by the CLI cannot delete them directly. Every session records the
owner's epoch at sign-in, and the server compares it against this table on
each request, so bumping the epoch signs the user out everywhere.
"""

from sqlalchemy import Integer
from sqlalchemy.orm import Mapped, mapped_column

from jira_emulator.database import Base


class SessionEpoch(Base):
    __tablename__ = "session_epochs"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
