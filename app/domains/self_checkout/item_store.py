"""In-memory store for individual self-checkout session item records."""

from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class SessionItemRecord:
    """Individual detected book item belonging to a self-checkout session."""

    session_id: str
    barcode: str
    created_at: datetime
    expires_at: datetime


class SessionItemStore:
    """In-memory store holding individual session-item records keyed by session_id."""

    def __init__(self) -> None:
        self._items: dict[str, list[SessionItemRecord]] = {}

    def store_items(
        self,
        session_id: str,
        barcodes: list[str],
        created_at: datetime,
        expires_at: datetime,
    ) -> list[SessionItemRecord]:
        records = [
            SessionItemRecord(
                session_id=session_id,
                barcode=barcode,
                created_at=created_at,
                expires_at=expires_at,
            )
            for barcode in barcodes
        ]
        self._items[session_id] = records
        return records

    def get_items(self, session_id: str, *, now: datetime | None = None) -> list[SessionItemRecord]:
        records = self._items.get(session_id, [])
        if not records:
            return []
        current_time = now or datetime.now(timezone.utc)
        if records[0].expires_at <= current_time:
            self._items.pop(session_id, None)
            return []
        return list(records)

    def delete_session(self, session_id: str) -> None:
        self._items.pop(session_id, None)

    def clear(self) -> None:
        self._items.clear()


session_item_store = SessionItemStore()

