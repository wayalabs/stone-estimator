"""FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel

from stone_estimator import __version__
from stone_estimator.api.estimate import router as estimate_router
from stone_estimator.api.quotes import router as quotes_router
from stone_estimator.config import get_settings
from stone_estimator.db.deps import get_db
from stone_estimator.db.session import dispose_engine
from stone_estimator.security import install_security
from stone_estimator.web.routes import mount_web


class HealthResponse(BaseModel):
    status: str
    version: str


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    yield
    dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version=__version__, lifespan=_lifespan)
    # Quote routes accept a shop session cookie or X-API-Key and bind
    # app.tenant_id from that credential. /health and /v1/estimate/check do not.
    app.state.get_db = get_db

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        return HealthResponse(status="ok", version=__version__)

    app.include_router(estimate_router)
    app.include_router(quotes_router)
    mount_web(app)
    install_security(app)
    # TODO: intake route.
    return app


app = create_app()
