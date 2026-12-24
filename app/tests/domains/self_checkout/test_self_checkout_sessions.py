"""Tests for self-checkout session creation on taiga-36."""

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
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-self-checkout-tests-0123456789")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:nitc@localhost:5432/library_app")
os.environ.setdefault("GOOGLE_BOOKS_API_KEYS", "test-google-books-key")

from app.core import redis as _cache
from app.core.config import settings
from app.core.database import get_db
from app.domains.auth.account_parser import PatronAccount
from app.domains.auth.tokens import create_access_token
from app.domains.self_checkout import service
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.item_store import SessionItemStore
from app.domains.self_checkout.models import Kiosk, SelfCheckoutSession
from app.domains.self_checkout.nonce_store import NonceStore
from app.domains.self_checkout.schemas import QrPayload, SessionBookItem
from app.domains.users.models import User
from app.main import app


@pytest.fixture(autouse=True)
def _stub_koha_book_resolution(monkeypatch):
    async def _fake_resolve(external_ids, db, **kwargs):
        return [
            SessionBookItem(
                external_id=ext_id,
                title=db.books_by_ext_id.get(ext_id, (None, []))[0],
                authors=db.books_by_ext_id.get(ext_id, (None, []))[1],
            )
            for ext_id in external_ids
        ]

    monkeypatch.setattr(service, "resolve_books_from_koha", _fake_resolve)


def _generate_kiosk_keys() -> tuple[Ed25519PrivateKey, str]:
    private_key = Ed25519PrivateKey.generate()
    raw_pub = private_key.public_key().public_bytes(
        encoding=Encoding.Raw,
        format=PublicFormat.Raw,
    )
    pub_b64 = base64.b64encode(raw_pub).decode("ascii")
    return private_key, pub_b64


def _build_signed_qr(
    private_key: Ed25519PrivateKey,
    *,
    reader_id: str = "kiosk-01",
    items: list[str] | None = None,
    issued_at: int | None = None,
    nonce: str | None = None,
    version: int = 1,
    urlsafe_sig: bool = True,
) -> QrPayload:
    fields = {
        "version": version,
        "reader_id": reader_id,
        "items": ["63000", "09034"] if items is None else items,
        "issued_at": int(datetime.now(timezone.utc).timestamp()) if issued_at is None else issued_at,
        "nonce": secrets.token_urlsafe(16) if nonce is None else nonce,
    }
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sig_bytes = private_key.sign(canonical)
    if urlsafe_sig:
        sig = base64.urlsafe_b64encode(sig_bytes).rstrip(b"=").decode("ascii")
    else:
        sig = base64.b64encode(sig_bytes).decode("ascii")
    return QrPayload(**fields, signature=sig)


class _FakeResult:
    def __init__(self, value=None, rows=None):
        self._value = value
        self._rows = rows or []

    def scalar_one_or_none(self):
        return self._value

    def all(self):
        return self._rows


class FakeSelfCheckoutDb:
    """AsyncSession stub supporting Kiosk, User, book metadata lookup, and SelfCheckoutSession."""

    def __init__(
        self,
        kiosks: dict[str, Kiosk],
        users: dict[str, User],
        books_by_ext_id: dict[str, tuple[str, list[str]]] | None = None,
    ):
        self.kiosks = kiosks
        self.users = users
        self.books_by_ext_id = books_by_ext_id or {}
        self.sessions: dict[str, SelfCheckoutSession] = {}
        self.commits = 0

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0].get("entity")
        params = stmt.compile().params
        if entity is Kiosk:
            return _FakeResult(self.kiosks.get(next(iter(params.values()))))
        if entity is User:
            return _FakeResult(self.users.get(next(iter(params.values()))))

        # BookCopy + Book metadata join query
        rows = [
            (ext_id, title, authors)
            for ext_id, (title, authors) in self.books_by_ext_id.items()
        ]
        return _FakeResult(rows=rows)

    def add(self, obj):
        if isinstance(obj, SelfCheckoutSession):
            self.sessions[obj.session_id] = obj

    async def commit(self):
        self.commits += 1


class FakeRedisClient:
    """Minimal async Redis stub supporting atomic SET ... EX ... NX."""

    def __init__(self):
        self.keys: dict[str, tuple[str, int]] = {}
        self._lock = asyncio.Lock()

    async def set(self, key: str, value: str, *, ex: int, nx: bool = False):
        async with self._lock:
            if nx and key in self.keys:
                return None
            self.keys[key] = (value, ex)
            return True


def _make_user(
    *,
    roll_no: str = "B23CS001",
    cgisessid: str = "valid-cgi-session",
    last_verified_at: datetime | None = None,
) -> User:
    return SimpleNamespace(
        roll_no=roll_no,
        emp_id=None,
        cgisessid=cgisessid,
        name="Test Student",
        email="test_b23cs001@nitc.ac.in",
        google_sub="google-sub-1",
        is_google_verified=True,
        user_type="student",
        last_verified_at=last_verified_at,
        creds_enc=None,
        refresh_token_hash="hash",
        prev_refresh_token_hash=None,
    )


def _mock_patron_account(monkeypatch, *, loan_count: int = 2, loan_limit: int = 6):
    async def _fake_get_patron(cgisessid: str, roll_no: str) -> PatronAccount:
        return PatronAccount(
            name="Test Student",
            email="test_b23cs001@nitc.ac.in",
            koha_patron_id="101",
            loan_count=loan_count,
            loan_limit=loan_limit,
            outstanding_fine=0.0,
        )

    monkeypatch.setattr(service, "get_patron_account", _fake_get_patron)


@pytest.mark.anyio
@pytest.mark.parametrize("urlsafe_sig", [True, False])
async def test_successful_session_creation_and_2_min_expiry(monkeypatch, urlsafe_sig):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main Kiosk", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now - timedelta(days=1))
    db = FakeSelfCheckoutDb(
        {"kiosk-01": kiosk},
        {"B23CS001": user},
        books_by_ext_id={"63000": ("Clean Code", ["Robert C. Martin"])},
    )
    item_store = SessionItemStore()
    nonces = NonceStore()
    _mock_patron_account(monkeypatch, loan_count=2, loan_limit=6)

    qr = _build_signed_qr(priv, reader_id="kiosk-01", items=["63000", "09034"], issued_at=int(now.timestamp()), urlsafe_sig=urlsafe_sig)
    created = await service.create_self_checkout_session(
        qr, "B23CS001", db, now=now, item_store=item_store, nonces=nonces
    )

    assert created.session.user_id == "B23CS001"
    assert created.session.kiosk_id == "kiosk-01"
    assert created.session.status == "PENDING"
    assert created.maximum_loans == 6
    assert created.current_loans == 2
    assert created.available_capacity == 4
    assert [b.model_dump() for b in created.books] == [
        {"external_id": "63000", "title": "Clean Code", "authors": ["Robert C. Martin"]},
        {"external_id": "09034", "title": None, "authors": []},
    ]
    assert created.session.expires_at - created.session.created_at == timedelta(minutes=2)
    assert len(created.session.session_id) >= 32
    assert db.commits == 1

    before_expiry = item_store.get_items(created.session.session_id, now=now + timedelta(seconds=119))
    assert [r.barcode for r in before_expiry] == ["63000", "09034"]
    at_expiry = item_store.get_items(created.session.session_id, now=now + timedelta(seconds=120))
    assert at_expiry == []


@pytest.mark.anyio
async def test_invalid_signature_rejected(monkeypatch):
    _, pub_b64 = _generate_kiosk_keys()
    other_priv, _ = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    nonces = NonceStore()
    _mock_patron_account(monkeypatch)

    qr = _build_signed_qr(other_priv, reader_id="kiosk-01", issued_at=int(now.timestamp()))
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=nonces)
    assert exc.value.code == "invalid_qr_signature"
    assert not nonces._memory


@pytest.mark.anyio
async def test_expired_qr_and_redis_replay_rejected(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    fake_redis = FakeRedisClient()
    monkeypatch.setattr(_cache, "get_client", lambda: fake_redis)
    nonces = NonceStore()

    expired_ts = int(now.timestamp()) - (settings.SELF_CHECKOUT_QR_TTL_SECONDS + 1)
    qr_exp = _build_signed_qr(priv, reader_id="kiosk-01", issued_at=expired_ts)
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(qr_exp, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=nonces)
    assert exc.value.code == "qr_expired"

    qr = _build_signed_qr(priv, reader_id="kiosk-01", issued_at=int(now.timestamp()))
    await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=nonces)
    assert f"self_checkout:nonce:kiosk-01:{qr.nonce}" in fake_redis.keys

    with pytest.raises(SelfCheckoutError) as exc_replay:
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=nonces)
    assert exc_replay.value.status_code == 409
    assert exc_replay.value.code == "replayed_qr_payload"


@pytest.mark.anyio
async def test_concurrent_nonce_consumption_allows_only_one(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    fake_redis = FakeRedisClient()
    monkeypatch.setattr(_cache, "get_client", lambda: fake_redis)
    nonces = NonceStore()

    qr = _build_signed_qr(priv, reader_id="kiosk-01", issued_at=int(now.timestamp()))
    results = await asyncio.gather(
        service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=nonces),
        service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=nonces),
        return_exceptions=True,
    )

    successes = [r for r in results if isinstance(r, service.CreatedSelfCheckoutSession)]
    replays = [r for r in results if isinstance(r, SelfCheckoutError) and r.code == "replayed_qr_payload"]
    assert len(successes) == 1
    assert len(replays) == 1


@pytest.mark.anyio
async def test_unregistered_and_inactive_kiosk_rejected(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    user = _make_user(last_verified_at=now)
    _mock_patron_account(monkeypatch)

    qr = _build_signed_qr(priv, reader_id="kiosk-99", issued_at=int(now.timestamp()))
    with pytest.raises(SelfCheckoutError) as exc_unknown:
        await service.create_self_checkout_session(
            qr, "B23CS001", FakeSelfCheckoutDb({}, {"B23CS001": user}), now=now, item_store=SessionItemStore(), nonces=NonceStore()
        )
    assert exc_unknown.value.code == "unregistered_kiosk"

    inactive = SimpleNamespace(id="kiosk-99", name="Offline", public_key=pub_b64, is_active=False)
    with pytest.raises(SelfCheckoutError) as exc_inactive:
        await service.create_self_checkout_session(
            qr, "B23CS001", FakeSelfCheckoutDb({"kiosk-99": inactive}, {"B23CS001": user}), now=now, item_store=SessionItemStore(), nonces=NonceStore()
        )
    assert exc_inactive.value.status_code == 403
    assert exc_inactive.value.code == "inactive_kiosk"


@pytest.mark.anyio
async def test_invalid_payloads_and_book_identifiers(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    with pytest.raises(SelfCheckoutError) as exc_ver:
        await service.create_self_checkout_session(
            _build_signed_qr(priv, version=2, issued_at=int(now.timestamp())),
            "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=NonceStore(),
        )
    assert exc_ver.value.code == "unsupported_qr_version"

    with pytest.raises(SelfCheckoutError) as exc_dup:
        await service.create_self_checkout_session(
            _build_signed_qr(priv, items=["63000", "63000"], issued_at=int(now.timestamp())),
            "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=NonceStore(),
        )
    assert exc_dup.value.code == "duplicate_book_identifier"

    with pytest.raises(SelfCheckoutError) as exc_bad:
        await service.create_self_checkout_session(
            _build_signed_qr(priv, items=["!BAD!"], issued_at=int(now.timestamp())),
            "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=NonceStore(),
        )
    assert exc_bad.value.code == "invalid_book_identifier"


@pytest.mark.anyio
async def test_user_verification_and_koha_linkage(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    _mock_patron_account(monkeypatch)
    qr = _build_signed_qr(priv, issued_at=int(now.timestamp()))

    unlinked = _make_user(cgisessid="", last_verified_at=now)
    with pytest.raises(SelfCheckoutError) as exc_unlinked:
        await service.create_self_checkout_session(
            qr, "B23CS001", FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": unlinked}), now=now, item_store=SessionItemStore(), nonces=NonceStore()
        )
    assert exc_unlinked.value.code == "unlinked_koha_account"

    expired_user = _make_user(last_verified_at=now - timedelta(days=settings.USER_VERIFICATION_TTL_DAYS + 1))
    with pytest.raises(SelfCheckoutError) as exc_exp:
        await service.create_self_checkout_session(
            qr, "B23CS001", FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": expired_user}), now=now, item_store=SessionItemStore(), nonces=NonceStore()
        )
    assert exc_exp.value.status_code == 401
    assert exc_exp.value.code == "verification_expired"


@pytest.mark.anyio
@pytest.mark.parametrize("loan_count,loan_limit", [(6, 6), (7, 6)])
async def test_zero_and_negative_capacity_rejected(monkeypatch, loan_count, loan_limit):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch, loan_count=loan_count, loan_limit=loan_limit)

    nonces = NonceStore()
    qr = _build_signed_qr(priv, issued_at=int(now.timestamp()))
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=nonces)
    assert exc.value.status_code == 409
    assert exc.value.code == "maximum_checkout_limit_reached"
    assert not nonces._memory
    assert not db.sessions


@pytest.mark.anyio
async def test_koha_communication_failure(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})

    async def _failing_fetch(cgisessid: str, roll_no: str):
        raise httpx.ConnectError("Koha unreachable")

    monkeypatch.setattr(service, "get_patron_account", _failing_fetch)
    qr = _build_signed_qr(priv, issued_at=int(now.timestamp()))
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore(), nonces=NonceStore())
    assert exc.value.status_code == 502
    assert exc.value.code == "koha_unavailable"


def test_http_endpoint_creates_session(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime.now(timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb(
        {"kiosk-01": kiosk},
        {"B23CS001": user},
        books_by_ext_id={"63000": ("Clean Code", ["Robert C. Martin"])},
    )
    _mock_patron_account(monkeypatch, loan_count=1, loan_limit=5)
    service.nonce_store.clear()

    async def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    try:
        token = create_access_token("B23CS001", "Test Student", "student")
        qr = _build_signed_qr(priv, reader_id="kiosk-01", items=["63000"], issued_at=int(now.timestamp()))
        client = TestClient(app)
        resp = client.post(
            "/api/v1/app/self-checkout/sessions",
            json={"qr_payload": qr.model_dump()},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert "user_id" not in data
        assert "kiosk_id" not in data
        assert data["status"] == "PENDING"
        assert data["books"] == [
            {"external_id": "63000", "title": "Clean Code", "authors": ["Robert C. Martin"]}
        ]
        assert data["loan_information"] == {
            "maximum_loans": 5,
            "current_loans": 1,
            "available_capacity": 4,
        }
    finally:
        app.dependency_overrides.clear()
