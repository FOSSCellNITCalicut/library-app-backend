import asyncio
import json
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.logging import configure_logging
from app.core.config import settings
from app.core import redis as _cache
from app.integrations.koha.client import KohaClient
from app.workers.availability_sync.worker import AvailabilityWorker
from app.workers.cleanup.stale_metadata import MetadataCleanupWorker
from app.workers.metadata_sync.worker import MetadataWorker
from app.integrations.google_books.client import google_books_client
from app.workers.enrichment.worker import GoogleBooksWorker
from app.domains.patrons.errors import register_patron_error_handlers
from app.domains.self_checkout.errors import register_self_checkout_error_handlers
from app.integrations.koha.errors import register_koha_error_handlers
from app.api.v1.router import router as api_router

__version__ = "0.1.0"

configure_logging()
logger = logging.getLogger(__name__)

clients: list = []
tasks: list = []


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _cache.init(settings.REDIS_URL, enabled=settings.CACHE_ENABLED)

    if settings.SEED_DATA:
        availability_client = KohaClient()
        metadata_client = KohaClient()

        clients.extend([availability_client, metadata_client]) # Keep references to clients to shutdown properly later

        availability_worker = AvailabilityWorker(client=availability_client)
        metadata_worker = MetadataWorker(client=metadata_client)

        # Start both workers tasks concurrently. They will run until the application is shutdown.
        availability_task = asyncio.create_task(
            availability_worker.run(), name="availability-worker"
        )
        
        logger.info("Availability Worker Started")
        
        metadata_task = asyncio.create_task(
            metadata_worker.run(), name="metadata-worker"
        )

        logger.info("Metadata Worker Started")

        tasks.extend([availability_task, metadata_task]) # Keep references to tasks to cancel properly later
    else:
        logger.info("SEED_DATA is False, skipping worker startup")

    # Start the metadata cleanup worker (runs regardless of SEED_DATA since it doesn't depend on Koha API)
    cleanup_worker = MetadataCleanupWorker()
    cleanup_task = asyncio.create_task(
        cleanup_worker.run(), name="metadata-cleanup-worker"
    )
    
    tasks.append(cleanup_task) # Keep reference to cleanup task to cancel properly later
    logger.info("Metadata Cleanup Worker Started")

    # Start the Google Books enrichment worker (runs regardless of SEED_DATA since it only needs the DB)
    clients.append(google_books_client) # Keep reference to close the httpx client on shutdown
    google_books_worker = GoogleBooksWorker()
    google_books_task = asyncio.create_task(
        google_books_worker.run(), name="google-books-worker"
    )

    tasks.append(google_books_task)
    logger.info("Google Books Worker Started")

    try:
        yield
    finally:
        logger.info("Stopping Workers...")

        for task in tasks:
            task.cancel()

        await asyncio.gather(*tasks, return_exceptions=True)

        for client in clients:
            try:
                await client.aclose()
            except (RuntimeError, httpx.HTTPError) as e:
                logger.warning("Error closing Koha client: %s", e)

        logger.info("Workers Stopped")
        await _cache.close()


app = FastAPI(
    title="Library App Backend",
    version=__version__,
    lifespan=lifespan,
)

register_koha_error_handlers(app)
register_patron_error_handlers(app)
register_self_checkout_error_handlers(app)


def _parse_cors_origins(value: str) -> list[str]:
    """Accept either a JSON list or a comma-separated origins setting."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        return [origin.strip() for origin in parsed if isinstance(origin, str) and origin.strip()]
    if isinstance(parsed, str) and parsed.strip():
        return [parsed.strip()]
    return [origin.strip() for origin in value.split(",") if origin.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_parse_cors_origins(settings.CORS_ORIGINS),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router)

@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "version": __version__}
