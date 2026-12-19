from fastapi import APIRouter

from app.api.v1.books import router as books_router
from app.api.v1.auth import router as auth_router
from app.api.v1.users import router as users_router
from app.api.v1.opac_home import router as opac_home_router
from app.api.v1.curriculum import router as curriculum_router
from app.api.v1.catalog import router as catalog_router
from app.api.v1.checkout import router as checkout_router


router = APIRouter(prefix="/api/v1")
router.include_router(books_router)
router.include_router(auth_router)
router.include_router(users_router)
router.include_router(opac_home_router)
router.include_router(curriculum_router)
router.include_router(catalog_router)
router.include_router(checkout_router)
