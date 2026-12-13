"""Owner-controlled admission for the shared contact roster."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from app.database.repositories.contacts import ContactRepository


@dataclass(frozen=True)
class ContactGrant:
    repository: ContactRepository
    user_id: int
    approval_id: str

    def current(self) -> bool:
        return self.repository.approval(self.user_id) == self.approval_id

    @contextmanager
    def bind(self) -> Iterator[None]:
        """Child asyncio tasks inherit the original grant, even across removal and re-add."""
        token = _active_grant.set(self)
        try:
            yield
        finally:
            _active_grant.reset(token)


_active_grant: ContextVar[ContactGrant | None] = ContextVar("contact_grant", default=None)


def work_is_current() -> bool:
    """Check inherited work after a suspension. Owner-only tasks have no contact grant."""
    grant = _active_grant.get()
    return grant is None or grant.current()


@contextmanager
def contact_write() -> Iterator[bool]:
    """Serialize a synchronous result write with revocation on the API thread.

    Never await in this section. The grant is bound at the Telegram or API entry point.
    """
    grant = _active_grant.get()
    if grant is None:
        yield True
        return
    with grant.repository.lock:
        yield grant.current()


class ContactAccess:
    def __init__(self, repository: ContactRepository, owners: set[int]) -> None:
        self.repository = repository
        self.owners = owners

    def eligible(self, user_id: int) -> bool:
        return user_id > 0 and user_id not in self.owners

    def discover(self, user_id: int, name: str | None, source: str) -> ContactGrant | None:
        if not self.eligible(user_id):
            return None
        with self.repository.lock:
            self.repository.discover(user_id, name, source)
            return self.grant(user_id)

    def grant(self, user_id: int) -> ContactGrant | None:
        if self.eligible(user_id):
            approval_id = self.repository.approval(user_id)
            if approval_id:
                return ContactGrant(self.repository, user_id, approval_id)
        return None

    def list_contacts(self, *, approved: bool) -> list[dict]:
        if not approved:
            self.repository.import_existing(include_history=False)
        return [
            row for row in self.repository.list_contacts(approved) if self.eligible(row["user_id"])
        ]

    def decide(self, owner_id: int, user_id: int, *, approve: bool) -> bool:
        if owner_id not in self.owners or not self.eligible(user_id):
            return False
        return self.repository.set_approval(user_id, owner_id if approve else None)

    def delete_contact(self, owner_id: int, user_id: int) -> bool:
        """Permanently remove the contact and their data; owner-only and irreversible."""

        if owner_id not in self.owners or not self.eligible(user_id):
            return False
        return self.repository.delete_contact(user_id)

    def clear_history(self, owner_id: int, user_id: int) -> bool:
        if owner_id not in self.owners or not self.eligible(user_id):
            return False
        return self.repository.clear_history(user_id)
