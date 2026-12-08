"""In-memory login sessions shared by the browser UI and ``/rest/auth/1/session``.

The cookie is Jira's ``JSESSIONID``. Sessions do not survive a restart or a
database reset; users sign in again. The value is an unguessable random id,
never a credential.

Each session records the owner's *session epoch* (see
``models/session_epoch.py``). The server compares it against the database on
every request, so a password rotation performed by another process (the
admin CLI) ends live sessions without a restart.
"""

import secrets
import time
from dataclasses import dataclass

SESSION_COOKIE = "JSESSIONID"


@dataclass
class Session:
    user_id: int
    expires_at: float
    epoch: int = 0


_sessions: dict[str, Session] = {}


def create_session(user_id: int, max_age_seconds: int, epoch: int = 0) -> str:
    session_id = secrets.token_urlsafe(32)
    _sessions[session_id] = Session(user_id=user_id, expires_at=time.time() + max_age_seconds, epoch=epoch)
    return session_id


def get_session(session_id: str | None) -> Session | None:
    """The live session record, or None (expired sessions are dropped)."""
    if not session_id:
        return None
    session = _sessions.get(session_id)
    if session is None:
        return None
    if session.expires_at < time.time():
        _sessions.pop(session_id, None)
        return None
    return session


def session_user_id(session_id: str | None) -> int | None:
    session = get_session(session_id)
    return session.user_id if session is not None else None


def delete_session(session_id: str | None) -> None:
    if session_id:
        _sessions.pop(session_id, None)


def delete_user_sessions(user_id: int) -> None:
    for session_id in [sid for sid, s in _sessions.items() if s.user_id == user_id]:
        _sessions.pop(session_id, None)


def clear_sessions() -> None:
    _sessions.clear()
