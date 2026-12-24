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

from app.core.config import settings
from app.core.database import get_db
from app.domains.auth.account_parser import PatronAccount
from app.domains.auth.tokens import create_access_token
from app.domains.self_checkout import service
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.item_store import SessionItemStore
from app.domains.self_checkout.models import ConsumedQrNonce, Kiosk, SelfCheckoutSession
from app.domains.self_checkout.schemas import QrPayload
from app.domains.users.models import User
from app.main import app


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
    expires_at: int | None = None,
    nonce: str | None = None,
    version: int = 1,
    urlsafe_sig: bool = True,
) -> QrPayload:
    issued = int(datetime.now(timezone.utc).timestamp()) if issued_at is None else issued_at
    expires = issued + 5 if expires_at is None else expires_at
    fields = {
        "version": version,
        "reader_id": reader_id,
        "items": ["63000", "09034"] if items is None else items,
        "issued_at": issued,
        "expires_at": expires,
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
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class FakeSelfCheckoutDb:
    """AsyncSession stub supporting Kiosk, User, atomic ConsumedQrNonce, and SelfCheckoutSession."""

    def __init__(self, kiosks: dict[str, Kiosk], users: dict[str, User]):
        self.kiosks = kiosks
        self.users = users
        self.consumed_nonces: set[tuple[str, str]] = set()
        self.sessions: dict[str, SelfCheckoutSession] = {}
        self.commits = 0
        self._lock = asyncio.Lock()

    async def execute(self, stmt):
        table = getattr(stmt, "table", None)
        if table is not None and table.name == ConsumedQrNonce.__tablename__:
            params = stmt.compile().params
            key = (params["reader_id"], params["nonce"])
            async with self._lock:
                if key in self.consumed_nonces:
                    return _FakeResult(None)
                self.consumed_nonces.add(key)
                return _FakeResult(len(self.consumed_nonces))

        entity = stmt.column_descriptions[0].get("entity")
        params = stmt.compile().params
        if entity is Kiosk:
            return _FakeResult(self.kiosks.get(next(iter(params.values()))))
        if entity is User:
            return _FakeResult(self.users.get(next(iter(params.values()))))
        return _FakeResult(None)

    def add(self, obj):
        if isinstance(obj, SelfCheckoutSession):
            self.sessions[obj.session_id] = obj

    async def commit(self):
        self.commits += 1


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
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    item_store = SessionItemStore()
    _mock_patron_account(monkeypatch, loan_count=2, loan_limit=6)

    qr = _build_signed_qr(priv, reader_id="kiosk-01", items=["63000", "09034"], issued_at=int(now.timestamp()), urlsafe_sig=urlsafe_sig)
    session_row = await service.create_self_checkout_session(
        qr, "B23CS001", db, now=now, item_store=item_store
    )

    assert session_row.user_id == "B23CS001"
    assert session_row.kiosk_id == "kiosk-01"
    assert session_row.status == "PENDING"
    assert session_row.initial_capacity == 4
    assert session_row.detected_barcodes == ["63000", "09034"]
    assert session_row.expires_at - session_row.created_at == timedelta(minutes=2)
    assert len(session_row.session_id) >= 32
    assert db.commits == 1

    before_expiry = item_store.get_items(session_row.session_id, now=now + timedelta(seconds=119))
    assert [r.barcode for r in before_expiry] == ["63000", "09034"]
    at_expiry = item_store.get_items(session_row.session_id, now=now + timedelta(seconds=120))
    assert at_expiry == []


@pytest.mark.anyio
async def test_invalid_signature_rejected(monkeypatch):
    _, pub_b64 = _generate_kiosk_keys()
    other_priv, _ = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    qr = _build_signed_qr(other_priv, reader_id="kiosk-01", issued_at=int(now.timestamp()))
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore())
    assert exc.value.code == "invalid_qr_signature"
    assert not db.consumed_nonces


@pytest.mark.anyio
async def test_expired_qr_and_replay_rejected(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    now_ts = int(now.timestamp())
    qr_exp = _build_signed_qr(
        priv,
        reader_id="kiosk-01",
        issued_at=now_ts - 5,
        expires_at=now_ts,
    )
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(qr_exp, "B23CS001", db, now=now, item_store=SessionItemStore())
    assert exc.value.code == "qr_expired"

    qr = _build_signed_qr(
        priv,
        reader_id="kiosk-01",
        issued_at=now_ts,
        expires_at=now_ts + 5,
    )
    await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore())
    with pytest.raises(SelfCheckoutError) as exc_replay:
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore())
    assert exc_replay.value.status_code == 409
    assert exc_replay.value.code == "replayed_qr_payload"


@pytest.mark.anyio
async def test_qr_expiry_follows_signed_rotation_window(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    now_ts = int(now.timestamp())
    qr = _build_signed_qr(
        priv,
        reader_id="kiosk-01",
        issued_at=now_ts,
        expires_at=now_ts + 3,
    )
    await service.create_self_checkout_session(
        qr, "B23CS001", db, now=now + timedelta(seconds=2), item_store=SessionItemStore()
    )

    stale_qr = _build_signed_qr(
        priv,
        reader_id="kiosk-01",
        issued_at=now_ts,
        expires_at=now_ts + 3,
    )
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(
            stale_qr,
            "B23CS001",
            db,
            now=now + timedelta(seconds=3),
            item_store=SessionItemStore(),
        )
    assert exc.value.status_code == 400
    assert exc.value.code == "qr_expired"


@pytest.mark.anyio
async def test_invalid_qr_validity_window_rejected(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    now_ts = int(now.timestamp())
    invalid_windows = [
        (now_ts, now_ts),
        (now_ts, now_ts - 1),
        (now_ts, now_ts + settings.SELF_CHECKOUT_QR_MAX_TTL_SECONDS + 1),
    ]
    for issued_at, expires_at in invalid_windows:
        qr = _build_signed_qr(
            priv,
            reader_id="kiosk-01",
            issued_at=issued_at,
            expires_at=expires_at,
        )
        with pytest.raises(SelfCheckoutError) as exc:
            await service.create_self_checkout_session(
                qr, "B23CS001", db, now=now, item_store=SessionItemStore()
            )
        assert exc.value.status_code == 400
        assert exc.value.code == "invalid_qr_payload"

    future_qr = _build_signed_qr(
        priv,
        reader_id="kiosk-01",
        issued_at=now_ts + settings.SELF_CHECKOUT_QR_CLOCK_SKEW_SECONDS + 1,
        expires_at=now_ts + settings.SELF_CHECKOUT_QR_CLOCK_SKEW_SECONDS + 5,
    )
    with pytest.raises(SelfCheckoutError) as exc_future:
        await service.create_self_checkout_session(
            future_qr, "B23CS001", db, now=now, item_store=SessionItemStore()
        )
    assert exc_future.value.code == "invalid_qr_payload"


@pytest.mark.anyio
async def test_concurrent_nonce_consumption_allows_only_one(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch)

    qr = _build_signed_qr(priv, reader_id="kiosk-01", issued_at=int(now.timestamp()))
    results = await asyncio.gather(
        service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore()),
        service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore()),
        return_exceptions=True,
    )

    successes = [r for r in results if isinstance(r, SelfCheckoutSession)]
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
            qr, "B23CS001", FakeSelfCheckoutDb({}, {"B23CS001": user}), now=now, item_store=SessionItemStore()
        )
    assert exc_unknown.value.code == "unregistered_kiosk"

    inactive = SimpleNamespace(id="kiosk-99", name="Offline", public_key=pub_b64, is_active=False)
    with pytest.raises(SelfCheckoutError) as exc_inactive:
        await service.create_self_checkout_session(
            qr, "B23CS001", FakeSelfCheckoutDb({"kiosk-99": inactive}, {"B23CS001": user}), now=now, item_store=SessionItemStore()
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
            "B23CS001", db, now=now, item_store=SessionItemStore(),
        )
    assert exc_ver.value.code == "unsupported_qr_version"

    with pytest.raises(SelfCheckoutError) as exc_dup:
        await service.create_self_checkout_session(
            _build_signed_qr(priv, items=["63000", "63000"], issued_at=int(now.timestamp())),
            "B23CS001", db, now=now, item_store=SessionItemStore(),
        )
    assert exc_dup.value.code == "duplicate_book_identifier"

    with pytest.raises(SelfCheckoutError) as exc_bad:
        await service.create_self_checkout_session(
            _build_signed_qr(priv, items=["!BAD!"], issued_at=int(now.timestamp())),
            "B23CS001", db, now=now, item_store=SessionItemStore(),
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
            qr, "B23CS001", FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": unlinked}), now=now, item_store=SessionItemStore()
        )
    assert exc_unlinked.value.code == "unlinked_koha_account"

    expired_user = _make_user(last_verified_at=now - timedelta(days=settings.USER_VERIFICATION_TTL_DAYS + 1))
    with pytest.raises(SelfCheckoutError) as exc_exp:
        await service.create_self_checkout_session(
            qr, "B23CS001", FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": expired_user}), now=now, item_store=SessionItemStore()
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

    qr = _build_signed_qr(priv, issued_at=int(now.timestamp()))
    with pytest.raises(SelfCheckoutError) as exc:
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore())
    assert exc.value.status_code == 409
    assert exc.value.code == "maximum_checkout_limit_reached"
    assert not db.consumed_nonces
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
        await service.create_self_checkout_session(qr, "B23CS001", db, now=now, item_store=SessionItemStore())
    assert exc.value.status_code == 502
    assert exc.value.code == "koha_unavailable"


def test_http_endpoint_creates_session(monkeypatch):
    priv, pub_b64 = _generate_kiosk_keys()
    now = datetime.now(timezone.utc)
    kiosk = SimpleNamespace(id="kiosk-01", name="Main", public_key=pub_b64, is_active=True)
    user = _make_user(last_verified_at=now)
    db = FakeSelfCheckoutDb({"kiosk-01": kiosk}, {"B23CS001": user})
    _mock_patron_account(monkeypatch, loan_count=1, loan_limit=5)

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
        assert data["user_id"] == "B23CS001"
        assert data["kiosk_id"] == "kiosk-01"
        assert data["status"] == "PENDING"
        assert data["available_capacity"] == 4
        assert data["detected_books"] == [{"barcode": "63000"}]
    finally:
        app.dependency_overrides.clear()
