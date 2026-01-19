"""FastAPI application setup."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from eventscout.config import settings
from eventscout.database import Database


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler."""
    # Startup
    app.state.db = Database()
    yield
    # Shutdown (nothing to clean up for SQLite)


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="EventScout",
        description="Bay Area Event Discovery",
        version="0.1.0",
        lifespan=lifespan,
    )

    # Mount static files
    static_dir = settings.static_dir
    static_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    # Set up templates
    templates_dir = settings.templates_dir
    templates_dir.mkdir(parents=True, exist_ok=True)
    app.state.templates = Jinja2Templates(directory=templates_dir)

    # Register routes
    from eventscout.web.routes import router
    app.include_router(router)

    return app


# Application instance for uvicorn
app = create_app()
