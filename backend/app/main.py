import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.auth.middleware import AuthMiddleware
from app.auth.routes import router as auth_router
from app.core.config import ALLOWED_ORIGINS, AUTH_ENABLED
from app.core import config
from app.core.lifespan import lifespan
from app.cutter.routes import router as cutter_router
from app.directories.routes import router as directories_router
from app.downloader.routes import router as downloader_router
from app.encoder.routes import (
    register_error_handlers as register_encoder_error_handlers,
)
from app.encoder.routes import router as encoder_router
from app.lyrics.routes import router as lyrics_router
from app.rename.routes import router as rename_router
from app.system.routes import router as system_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(lifespan=lifespan)

# Conditional registration is the gate: with the feature off the downloader
# routes do not exist at all, which is stronger than a per-route feature check.
if "download" in config.ENABLED_FEATURES_SET:
    app.include_router(downloader_router)

if "encoder" in config.ENABLED_FEATURES_SET:
    app.include_router(encoder_router)
    register_encoder_error_handlers(app)

app.include_router(system_router)
app.include_router(auth_router)

# Auth added FIRST (inner), CORS added SECOND (outer) - LIFO means CORS runs first
app.add_middleware(AuthMiddleware)
_cors_credentials = AUTH_ENABLED and "*" not in ALLOWED_ORIGINS
if not _cors_credentials and AUTH_ENABLED:
    logger.warning(
        "ALLOWED_ORIGINS contains '*' but AUTH is enabled - credentials cannot be sent. "
        "Set explicit origins in ALLOWED_ORIGINS for auth to work correctly."
    )
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=_cors_credentials,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-File-Name"],
)


app.include_router(directories_router)
app.include_router(rename_router)
app.include_router(lyrics_router)
app.include_router(cutter_router)
