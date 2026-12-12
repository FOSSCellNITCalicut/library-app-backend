# Backend directory structure

The application separates API routes, domain logic, external integrations,
background workers, and shared infrastructure. `app/main.py` owns FastAPI
startup and shutdown; it includes the versioned API router and starts workers.

```text
app/
├── main.py
├── core/
│   ├── config.py
│   ├── database.py
│   ├── logging.py
│   └── redis.py
├── api/
│   ├── middleware/
│   │   └── rate_limit.py
│   └── v1/
│       ├── router.py          # Includes the route modules below
│       ├── auth.py
│       ├── books.py
│       ├── catalog.py
│       ├── curriculum.py
│       ├── opac_home.py
│       └── users.py
├── domains/
│   ├── auth/                  # Authentication services, schemas, parsing, OAuth
│   ├── books/                 # Book models, repository, service, schemas
│   ├── catalog/               # Catalog models and services
│   ├── curriculum/            # Curriculum service and schemas
│   ├── events/                # Reserved for event domain implementation
│   ├── opac_home/             # OPAC homepage service and schemas
│   ├── sync/                  # Sync state, metadata queue models and queue service
│   └── users/                 # User model, account services and schemas
├── integrations/
│   ├── google_books/          # Google Books client
│   └── koha/                  # Koha client and MARC parser
├── workers/
│   ├── availability_sync/
│   ├── cleanup/
│   ├── enrichment/
│   └── metadata_sync/
├── cache/                     # Reserved for feature-specific cache modules
├── data/                      # Static application data
├── db/
│   ├── migrations/            # Alembic environment and versions
│   ├── seeds/
│   └── triggers/
├── shared/
└── tests/
    ├── api/
    ├── domains/
    ├── integrations/
    └── workers/

scripts/                       # Operational scripts
documentation/                 # Project and architecture documentation
Dockerfile                     # Container image build
docker-compose.yml             # Local service wiring
alembic.ini                    # Alembic configuration
entrypoint.sh                  # Applies migrations before starting the service
```

Route modules live in `app/api/v1/` and import the relevant domain services.
`app/api/v1/router.py` assembles them under `/api/v1`. Worker implementation
files are grouped by job type; `app/main.py` wires their lifecycle. Alembic is
configured from the repository root and stores its environment and revisions
under `app/db/migrations/`.
