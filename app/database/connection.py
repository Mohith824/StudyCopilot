"""Optional asynchronous MongoDB connection lifecycle."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from app.config import settings


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create one pooled client for the app lifetime and close it at shutdown."""
    app.state.mongo_client = None
    app.state.database = None
    if settings.mongodb_uri:
        client = AsyncMongoClient(
            settings.mongodb_uri,
            serverSelectionTimeoutMS=3000,
            connectTimeoutMS=3000,
        )
        app.state.mongo_client = client
        app.state.database = client[settings.mongodb_db_name]
        try:
            await client.admin.command("ping")
            app.state.database_available = True
        except PyMongoError:
            app.state.database_available = False
    else:
        app.state.database_available = False
    try:
        yield
    finally:
        if app.state.mongo_client is not None:
            await app.state.mongo_client.close()
