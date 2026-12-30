"""Resolve scanned item barcodes from Koha and refresh local Book/BookCopy rows."""

import asyncio

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.books.models import Book, BookCopy
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.schemas import SessionBookItem
from app.integrations.koha.client import KohaClient, KohaError, koha_client
from app.integrations.koha.marc import marc_parser
from app.workers.availability_sync.worker import AvailabilityWorker
from app.workers.metadata_sync.worker import MetadataWorker


async def resolve_books_from_koha(
    external_ids: list[str],
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
    availability_worker: AvailabilityWorker | None = None,
    metadata_worker: MetadataWorker | None = None,
) -> list[SessionBookItem]:
    client = client or koha_client
    lookup = availability_worker or AvailabilityWorker(client)
    metadata_sync = metadata_worker or MetadataWorker(client)

    koha_items = await _find_koha_items(external_ids, db, client)

    biblio_ids: list[int] = []
    for ext_id in external_ids:
        item = koha_items.get(ext_id)
        if item is None:
            raise SelfCheckoutError(
                400,
                "unknown_book_identifier",
                f"Book identifier was not found in Koha: {ext_id!r}",
            )

        biblio_id = item.get("biblio_id")
        if (
            item.get("item_id") is None
            or biblio_id is None
            or not item.get("home_library_id")
        ):
            raise SelfCheckoutError(
                502, "koha_unavailable", "Koha returned an incomplete item record"
            )

        biblio_ids.append(biblio_id)

    unique_biblio_ids = sorted(set(biblio_ids))
    try:
        marc_records = await asyncio.gather(
            *(client.get_metadata(biblio_id) for biblio_id in unique_biblio_ids)
        )
    except (KohaError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        raise SelfCheckoutError(
            502, "koha_unavailable", "Could not retrieve book metadata from Koha"
        ) from exc
    marc_by_biblio = dict(zip(unique_biblio_ids, marc_records))

    books: list[SessionBookItem] = []
    for ext_id, biblio_id in zip(external_ids, biblio_ids):
        marc = marc_by_biblio[biblio_id]
        if marc is None:
            raise SelfCheckoutError(
                502, "koha_unavailable", "Could not retrieve book metadata from Koha"
            )

        metadata = marc_parser.parse_marc_to_dict(marc)
        if not metadata.get("title"):
            raise SelfCheckoutError(
                502, "koha_unavailable", "Koha returned no usable book metadata"
            )

        # Reuse the availability worker's upsert for Book/BookCopy; it commits with the session.
        await lookup.process_item(session=db, item=koha_items[ext_id])

        updated = await metadata_sync.update_book_metadata(
            session=db, biblio_id=biblio_id, metadata=metadata
        )
        if not updated:
            raise SelfCheckoutError(
                502, "koha_unavailable", "Could not update book metadata in the database"
            )
        await db.flush()
        # Read back the refreshed DB row so the response reflects what was persisted.
        book = await db.get(Book, biblio_id)
        books.append(
            SessionBookItem(
                external_id=ext_id,
                title=book.title if book else metadata["title"],
                authors=list(book.authors or []) if book else list(metadata.get("authors") or []),
            )
        )

    return books


async def _find_koha_items(
    external_ids: list[str], db: AsyncSession, client: KohaClient
) -> dict[str, dict]:
    wanted = set(external_ids)
    hints = await _known_biblios(db, wanted)

    # Fail fast on unsynced barcodes; the background AvailabilityWorker discovers them.
    unsynced = wanted - {ext_id for ext_id, _ in hints}
    if unsynced:
        raise SelfCheckoutError(
            400,
            "book_not_synced_yet",
            f"Book identifiers are not yet synced from Koha: {', '.join(sorted(unsynced))}",
        )

    # Local copies only hint which biblio to query; Koha remains authoritative for the barcode.
    biblio_ids = sorted({biblio_id for _ext_id, biblio_id in hints})
    try:
        responses = await asyncio.gather(
            *(client.get_availability(biblio_id) for biblio_id in biblio_ids)
        )
    except (KohaError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        raise SelfCheckoutError(
            502, "koha_unavailable", "Could not retrieve item data from Koha"
        ) from exc

    found: dict[str, dict] = {}
    for items in responses:
        if not isinstance(items, list):
            raise SelfCheckoutError(
                502, "koha_unavailable", "Could not retrieve item data from Koha"
            )
        for item in items:
            if not isinstance(item, dict):
                continue
            barcode = item.get("external_id")
            if barcode in wanted:
                found[barcode] = item

    return found


async def _known_biblios(
    db: AsyncSession, external_ids: set[str]
) -> list[tuple[str, int]]:
    result = await db.execute(
        select(BookCopy.external_id, BookCopy.biblio_id).where(
            BookCopy.external_id.in_(external_ids)
        )
    )
    return [
        (ext_id, biblio_id)
        for ext_id, biblio_id in result.all()
        if ext_id and biblio_id is not None
    ]
