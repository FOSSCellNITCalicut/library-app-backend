"""Tests for resolving self-checkout book metadata from Koha and updating the DB."""

import asyncio
import base64
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-self-checkout-tests-0123456789")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:nitc@localhost:5432/library_app")
os.environ.setdefault("GOOGLE_BOOKS_API_KEYS", "test-google-books-key")

from app.core.config import settings
from app.domains.patrons.models import PatronAccount
from app.domains.books.models import Book, BookCopy
from app.domains.self_checkout import koha_books, service
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.item_store import SessionItemStore
from app.domains.self_checkout.models import Kiosk
from app.domains.self_checkout.nonce_store import NonceStore
from app.domains.self_checkout.schemas import QrPayload, SessionBookItem
from app.domains.users.models import User
from app.integrations.koha.client import KohaClient


def _marc(title: str, author: str | None = None) -> dict:
    fields = [{"245": {"subfields": [{"a": title}]}}]
    if author:
        fields.append({"100": {"subfields": [{"a": author}]}})
    return {"fields": fields}


def _koha_item(
    *,
    item_id: int = 12709,
    biblio_id: int = 897,
    external_id: str = "63000",
    branch: str = "LIB",
    checked_out_date=None,
) -> dict:
    return {
        "item_id": item_id,
        "biblio_id": biblio_id,
        "external_id": external_id,
        "home_library_id": branch,
        "callnumber": "510:620 NAT.1-2",
        "acquisition_date": "2016-07-08",
        "checked_out_date": checked_out_date,
        "lost_status": 0,
        "damaged_status": 0,
        "not_for_loan_status": 0,
        "withdrawn": 0,
    }


class FakeKohaClient(KohaClient):
    def __init__(self, *, items_by_biblio=None, marc_by_biblio=None, error=None):
        self.items_by_biblio = dict(items_by_biblio or {})
        self.marc_by_biblio = dict(marc_by_biblio or {})
        self.error = error
        self.availability_calls: list[int] = []
        self.metadata_calls: list[int] = []

    async def get_availability(self, biblio_id: int):
        self.availability_calls.append(biblio_id)
        if self.error:
            raise self.error
        return self.items_by_biblio.get(biblio_id, [])

    async def get_metadata(self, biblio_id: int):
        self.metadata_calls.append(biblio_id)
        if self.error:
            raise self.error
        return self.marc_by_biblio.get(biblio_id)


class _FakeResult:
    def __init__(self, value=None, rows=None):
        self._value = value
        self._rows = rows or []

    def scalar_one_or_none(self):
        return self._value

    def all(self):
        return self._rows


class FakeKohaDb:
    def __init__(self, kiosks=None, users=None, books=None, copies=None):
        self.kiosks = dict(kiosks or {})
        self.users = dict(users or {})
        self.books = dict(books or {})
        self.copies = dict(copies or {})
        self.metadata_jobs: set[int] = set()
        self.commits = 0

    async def execute(self, stmt):
        if getattr(stmt, "is_insert", False):
            params = stmt.compile().params
            table = stmt.table.name
            if table == "books":
                biblio_id = params["biblio_id"]
                if biblio_id in self.books:
                    return _FakeResult(value=None)
                self.books[biblio_id] = Book(
                    biblio_id=biblio_id, title=params.get("title", "Unknown Title")
                )
                return _FakeResult(value=biblio_id)
            if table == "book_copies":
                item_id = params["item_id"]
                copy = self.copies.get(item_id)
                if copy is None:
                    copy = BookCopy(item_id=item_id)
                    self.copies[item_id] = copy
                for key in (
                    "biblio_id",
                    "branch",
                    "callnumber",
                    "acquisition_date",
                    "status",
                    "external_id",
                    "last_seen_at",
                ):
                    if key in params:
                        setattr(copy, key, params[key])
                return _FakeResult()
            if table == "metadata_queue":
                self.metadata_jobs.add(params["biblio_id"])
                return _FakeResult()
            raise AssertionError(f"Unexpected insert into {table}")

        entity = (
            stmt.column_descriptions[0].get("entity")
            if stmt.column_descriptions
            else None
        )
        params = stmt.compile().params
        if entity is Kiosk:
            return _FakeResult(value=self.kiosks.get(next(iter(params.values()))))
        if entity is User:
            return _FakeResult(value=self.users.get(next(iter(params.values()))))
        if entity is BookCopy:
            wanted = set(next(iter(params.values())))
            return _FakeResult(
                rows=[
                    (c.external_id, c.biblio_id)
                    for c in self.copies.values()
                    if c.external_id in wanted
                ]
            )
        raise AssertionError(f"Unexpected select: {entity}")

    async def get(self, model, ident):
        if model is Book:
            return self.books.get(ident)
        raise AssertionError(f"Unexpected get: {model}")

    async def flush(self):
        return None

    def add(self, obj):
        return None

    async def commit(self):
        self.commits += 1


@pytest.mark.anyio
async def test_resolves_from_koha_and_updates_stale_db_rows():
    client = FakeKohaClient(
        items_by_biblio={897: [_koha_item()]},
        marc_by_biblio={897: _marc("Clean Code", "Martin, Robert C.")},
    )
    db = FakeKohaDb(
        books={897: Book(biblio_id=897, title="Stale Title", authors=["Old Author"])},
        copies={
            12709: BookCopy(
                item_id=12709,
                biblio_id=897,
                branch="OLD",
                status="Not Available",
                external_id="63000",
            )
        },
    )

    books = await koha_books.resolve_books_from_koha(["63000"], db, client=client)

    assert books == [
        SessionBookItem(
            external_id="63000", title="Clean Code", authors=["Robert C. Martin"]
        )
    ]
    assert client.availability_calls == [897]
    assert client.metadata_calls == [897]
    assert db.books[897].title == "Clean Code"
    assert db.books[897].authors == ["Robert C. Martin"]
    assert db.books[897].metadata_synced_at is not None
    assert db.copies[12709].status == "Available"
    assert db.copies[12709].branch == "LIB"
    assert db.copies[12709].external_id == "63000"


@pytest.mark.anyio
async def test_unsynced_barcode_fails_fast_without_koha_calls():
    client = FakeKohaClient()
    db = FakeKohaDb()

    with pytest.raises(SelfCheckoutError) as exc:
        await koha_books.resolve_books_from_koha(["09034"], db, client=client)
    assert exc.value.status_code == 400
    assert exc.value.code == "book_not_synced_yet"
    assert client.availability_calls == []
    assert client.metadata_calls == []
    assert not db.books
    assert not db.copies


@pytest.mark.anyio
async def test_unknown_barcode_rejected():
    client = FakeKohaClient(
        items_by_biblio={897: [_koha_item(external_id="99999")]},
        marc_by_biblio={897: _marc("Clean Code")},
    )
    db = FakeKohaDb(
        copies={
            12709: BookCopy(
                item_id=12709,
                biblio_id=897,
                branch="LIB",
                status="Available",
                external_id="63000",
            )
        }
    )

    with pytest.raises(SelfCheckoutError) as exc:
        await koha_books.resolve_books_from_koha(["63000"], db, client=client)
    assert exc.value.status_code == 400
    assert exc.value.code == "unknown_book_identifier"


@pytest.mark.anyio
@pytest.mark.parametrize("failing_method", ["items", "metadata"])
async def test_koha_failures_are_reported_as_502(failing_method):
    if failing_method == "items":
        client = FakeKohaClient(error=httpx.ConnectError("Koha unreachable"))
    else:
        client = FakeKohaClient(
            items_by_biblio={897: [_koha_item()]},
            marc_by_biblio={},
        )
    db = FakeKohaDb(
        copies={
            12709: BookCopy(
                item_id=12709,
                biblio_id=897,
                branch="LIB",
                status="Available",
                external_id="63000",
            )
        }
    )

    with pytest.raises(SelfCheckoutError) as exc:
        await koha_books.resolve_books_from_koha(["63000"], db, client=client)
    assert exc.value.status_code == 502
    assert exc.value.code == "koha_unavailable"


@pytest.mark.anyio
async def test_koha_http_reads_are_parallel_and_deduplicated():
    class ConcurrentKohaClient(FakeKohaClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.in_flight = 0
            self.max_in_flight = 0

        async def _track(self):
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            await asyncio.sleep(0)
            self.in_flight -= 1

        async def get_availability(self, biblio_id: int):
            await self._track()
            return await super().get_availability(biblio_id)

        async def get_metadata(self, biblio_id: int):
            await self._track()
            return await super().get_metadata(biblio_id)

    client = ConcurrentKohaClient(
        items_by_biblio={
            897: [
                _koha_item(item_id=12709, biblio_id=897, external_id="63000"),
                _koha_item(item_id=12710, biblio_id=897, external_id="63001"),
            ],
            898: [_koha_item(item_id=12711, biblio_id=898, external_id="09034")],
            899: [_koha_item(item_id=12712, biblio_id=899, external_id="12345")],
        },
        marc_by_biblio={
            897: _marc("Clean Code"),
            898: _marc("Design Patterns"),
            899: _marc("Refactoring"),
        },
    )
    db = FakeKohaDb(
        books={
            897: Book(biblio_id=897, title="Stale 897"),
            898: Book(biblio_id=898, title="Stale 898"),
            899: Book(biblio_id=899, title="Stale 899"),
        },
        copies={
            12709: BookCopy(item_id=12709, biblio_id=897, branch="LIB", status="Available", external_id="63000"),
            12710: BookCopy(item_id=12710, biblio_id=897, branch="LIB", status="Available", external_id="63001"),
            12711: BookCopy(item_id=12711, biblio_id=898, branch="LIB", status="Available", external_id="09034"),
            12712: BookCopy(item_id=12712, biblio_id=899, branch="LIB", status="Available", external_id="12345"),
        },
    )

    books = await koha_books.resolve_books_from_koha(
        ["63000", "63001", "09034", "12345"], db, client=client
    )

    assert [b.title for b in books] == ["Clean Code", "Clean Code", "Design Patterns", "Refactoring"]
    assert client.availability_calls == [897, 898, 899]
    assert client.metadata_calls == [897, 898, 899]
    assert client.max_in_flight == 3


@pytest.mark.anyio
async def test_session_creation_refreshes_koha_metadata_in_db(monkeypatch):
    monkeypatch.setattr(settings, "CACHE_ENABLED", False)
    private_key = Ed25519PrivateKey.generate()
    raw_pub = private_key.public_key().public_bytes(
        encoding=Encoding.Raw, format=PublicFormat.Raw
    )
    pub_b64 = base64.b64encode(raw_pub).decode("ascii")
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)

    kiosk = SimpleNamespace(
        id="kiosk-01", name="Main", public_key=pub_b64, is_active=True
    )
    user = SimpleNamespace(
        roll_no="B23CS001",
        google_sub="google-sub-1",
        last_login_at=now - timedelta(days=1),
        koha_patron_id=101,
    )
    client = FakeKohaClient(
        items_by_biblio={897: [_koha_item()]},
        marc_by_biblio={897: _marc("Live Koha Title", "Martin, Robert C.")},
    )
    db = FakeKohaDb(
        kiosks={"kiosk-01": kiosk},
        users={"B23CS001": user},
        books={897: Book(biblio_id=897, title="Stale DB Title")},
        copies={
            12709: BookCopy(
                item_id=12709,
                biblio_id=897,
                branch="OLD",
                status="Not Available",
                external_id="63000",
            )
        },
    )

    async def _fake_get_patron(roll_no: str, db) -> PatronAccount:
        return PatronAccount(
            name="Test Student",
            email="test_b23cs001@nitc.ac.in",
            koha_patron_id=101,
            loan_count=2,
            loan_limit=6,
            outstanding_fine=0.0,
        )

    monkeypatch.setattr(service.patron_service, "get_patron_account", _fake_get_patron)
    monkeypatch.setattr(koha_books, "koha_client", client)

    fields = {
        "version": 1,
        "reader_id": "kiosk-01",
        "items": ["63000"],
        "issued_at": int(now.timestamp()),
        "nonce": secrets.token_urlsafe(16),
    }
    canonical = json.dumps(
        fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    signature = base64.urlsafe_b64encode(private_key.sign(canonical)).rstrip(b"=").decode("ascii")
    qr = QrPayload(**fields, signature=signature)

    created = await service.create_self_checkout_session(
        qr,
        "B23CS001",
        db,
        now=now,
        item_store=SessionItemStore(),
        nonces=NonceStore(),
    )

    assert created.books == [
        SessionBookItem(
            external_id="63000", title="Live Koha Title", authors=["Robert C. Martin"]
        )
    ]
    assert db.books[897].title == "Live Koha Title"
    assert db.books[897].authors == ["Robert C. Martin"]
    assert db.copies[12709].status == "Available"
    assert db.commits == 1
