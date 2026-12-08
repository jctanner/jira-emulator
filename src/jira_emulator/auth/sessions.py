"""In-memory login sessions shared by the browser UI and ``/rest/auth/1/session``.

The cookie is Jira's ``JSESSIONID``. Sessions do not survive a restart or a
database reset; users sign in again. The value is an unguessable random id,
never a credential.
"""

import secrets
import time
from dataclasses import dataclass

SESSION_COOKIE = "JSESSIONID"


@dataclass
class Session:
    user_id: int
    expires_at: float


_sessions: dict[str, Session] = {}


def create_session(user_id: int, max_age_seconds: int) -> str:
    session_id = secrets.token_urlsafe(32)
    _sessions[session_id] = Session(user_id=user_id, expires_at=time.time() + max_age_seconds)
    return session_id


def session_user_id(session_id: str | None) -> int | None:
    if not session_id:
        return None
    session = _sessions.get(session_id)
    if session is None:
        return None
    if session.expires_at < time.time():
        _sessions.pop(session_id, None)
        return None
    return session.user_id


def delete_session(session_id: str | None) -> None:
    if session_id:
        _sessions.pop(session_id, None)


def delete_user_sessions(user_id: int) -> None:
    for session_id in [sid for sid, s in _sessions.items() if s.user_id == user_id]:
        _sessions.pop(session_id, None)


def clear_sessions() -> None:
    _sessions.clear()
