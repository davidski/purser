"""Disabling and enabling a person (issue #1711, decision 465).

An administrator disables someone who should no longer have access. Their
record and everything they entered stay; every way in ends:

- **The one check** is ``service.token_is_live``: a token of a disabled
  person is dead, whatever its row says. Each path that hands out a
  credential refuses a disabled person too (password and single sign-on, a
  one-time code, a device's code exchange and refresh).
- **Disabling also revokes for good**: the password, an administrator's
  unused code, every sign-in and device, and every API token. So enabling
  gives nothing back.

Both take ``service.lock_people``: the caller's row and the person's, in id
order, before any other row, and then a second look at whether the caller's own
sign-in is live. That second look is what keeps an administrator: of two who
disable each other, one waits, finds its sign-in ended and is refused; and a
request of the disabled person that was already under way cannot enable them.
With "nobody disables themselves", whoever succeeds is an enabled
administrator, so no "last administrator" rule is needed. Every other
administrator's action that gives or changes access takes the same step.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from purser import audit
from purser.admin import password, security, service
from purser.models import ApiToken, PasswordReset, User

OWN_ACCOUNT = "You cannot disable your own account."
NOT_DISABLED = "{email} is not disabled."
HOST_CODE = (
    "A reset of {email} was started on the server Purser runs on (purser reset-password), so "
    "only the server can enable them until that code lapses, within an hour: whoever runs Purser "
    "runs the command again with --enable."
)


class DisablingError(Exception):
    """A request this module refuses, with the words to show the person."""


def live_api_tokens(session: Session, user_id: uuid.UUID | None = None) -> list[ApiToken]:
    """The API tokens that have not expired or been revoked, oldest first: one
    person's, or everyone's."""
    stmt = (
        select(ApiToken)
        .where(
            ApiToken.kind != "session",
            or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > datetime.now(UTC)),
        )
        .order_by(ApiToken.created_at, ApiToken.id)
    )
    if user_id is not None:
        stmt = stmt.where(ApiToken.user_id == user_id)
    return list(session.execute(stmt).scalars())


def _lock(session: Session, user_id: uuid.UUID, caller: ApiToken | None) -> User:
    """Lock (``service.lock_people``) and return the person as committed now."""
    service.lock_people(session, user_id, caller=caller)
    # Over whatever this session loaded before the lock: a stale copy would
    # decide wrongly, and setting a value it already holds writes nothing.
    return session.get_one(User, user_id, populate_existing=True)


def _end_access(session: Session, user_id: uuid.UUID, actor: uuid.UUID | None) -> dict[str, object]:
    """End every sign-in and revoke every API token (one ``token.revoke`` row
    each, with the token's id)."""
    sessions = password.end_sessions(session, user_id)
    tokens = live_api_tokens(session, user_id)
    for token in tokens:
        service.revoke_token(session, token=token, actor_token_id=actor)
    return {"sessions_ended": sessions, "tokens_revoked": len(tokens)}


def disable(session: Session, *, user_id: uuid.UUID, caller: ApiToken) -> User:
    """Disable a person (``user.disable``). Someone disabled already is left as
    they are, and nothing is written. The caller commits.

    A code ``purser reset-password`` issued stays: it does not work while the
    person is disabled, and it keeps an administrator from enabling them and
    taking the code instead of the one the server gave (#870)."""
    if user_id == caller.user_id:
        raise DisablingError(OWN_ACCOUNT)
    unusable = security.unusable_password_hash()  # hashed before the lock
    user = _lock(session, user_id, caller)
    if user.disabled_at is not None:
        return user
    codes = session.execute(
        delete(PasswordReset)
        .where(PasswordReset.user_id == user_id, PasswordReset.issued_via != "host")
        .returning(PasswordReset.user_id)
    ).all()
    # Before ``disabled_at`` is set, so the count is of what was signed in.
    ended = _end_access(session, user_id, caller.id)
    if user.password_hash:
        user.password_hash = unusable
    user.disabled_at = datetime.now(UTC)
    audit.record(
        session,
        actor_token_id=caller.id,
        action="user.disable",
        entity_type="user",
        entity_id=user_id,
        after={**ended, "code_ended": bool(codes)},
    )
    session.flush()
    return user


def enable(
    session: Session, *, user_id: uuid.UUID, caller: ApiToken | None
) -> tuple[User, password.IssuedReset | None]:
    """Let a disabled person sign in again (``user.enable``): the person, and
    the one-time code to choose a new password with, or ``None`` for one who
    signs in only through SSO. ``caller`` is the administrator's session, or
    ``None`` for the host command. The caller commits.

    Everything of theirs ends once more first: a request already under way
    when they were disabled can have written a token or session just after,
    dead until now, that would otherwise come alive."""
    unusable = security.unusable_password_hash()  # hashed before the lock
    user = _lock(session, user_id, caller)
    if user.disabled_at is None:
        raise DisablingError(NOT_DISABLED.format(email=user.email))
    actor = caller.id if caller is not None else None
    via = "admin" if caller is not None else "host"
    user.disabled_at = None
    session.flush()
    ended = _end_access(session, user_id, actor)
    after: dict[str, object] = {"via": via, **ended}
    if caller is None:
        after["command"] = "purser reset-password"
    audit.record(
        session,
        actor_token_id=actor,
        action="user.enable",
        entity_type="user",
        entity_id=user_id,
        after=after,
    )
    if not user.password_hash:
        session.flush()
        return user, None
    try:
        issued = password.issue_reset(session, user=user, caller=caller, unusable=unusable)
    except password.HostCodeOutstanding:
        raise DisablingError(HOST_CODE.format(email=user.email)) from None
    return user, issued
