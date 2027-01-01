"""Cloud NoSQL backends: DynamoDB, Azure Cosmos DB and Google Cloud Firestore.

Each one holds its SDK's async client, opened at startup and closed at shutdown. ``acquire()``
yields that client (or the Cosmos database), so routes use the SDK's own API. Each SDK is an
optional extra, imported in ``connect()``.
"""
from __future__ import annotations

from typing import Any, Optional

from .base import BaseDatabase, db_logger
from .extras import _maybe_await, _need


class DynamoDBDatabase(BaseDatabase):
    """Amazon DynamoDB through aioboto3 (``pip install 'py-cheema-api[dynamodb]'``).

    ``acquire()`` yields the async DynamoDB client. Credentials come from the usual AWS places
    (environment, profile, instance role) unless you pass them. ``endpoint_url`` points at
    DynamoDB Local for tests. ``resource=True`` yields the higher-level resource instead.
    """

    kind = "dynamodb"

    def __init__(self, region_name: Optional[str] = None, *, endpoint_url: Optional[str] = None, resource: bool = False, name: str = "dynamodb", session_kwargs: Optional[dict[str, Any]] = None, **client_kwargs: Any):
        super().__init__(name=name)
        self.region_name = region_name
        self.endpoint_url = endpoint_url
        self.resource = resource
        self.session_kwargs = dict(session_kwargs or {})
        self.client_kwargs = client_kwargs
        self.client: Any = None
        self._context: Any = None

    async def _open(self) -> None:
        aioboto3 = _need("aioboto3", "dynamodb", "DynamoDBDatabase")
        session = aioboto3.Session(**self.session_kwargs)
        kwargs = dict(self.client_kwargs)
        if self.region_name:
            kwargs["region_name"] = self.region_name
        if self.endpoint_url:
            kwargs["endpoint_url"] = self.endpoint_url
        factory = session.resource if self.resource else session.client
        self._context = factory("dynamodb", **kwargs)
        self.client = await self._context.__aenter__()

    async def _shutdown(self) -> None:
        context, self._context, self.client = self._context, None, None
        if context is not None:
            await context.__aexit__(None, None, None)

    async def _checkout(self) -> Any:
        return self.client

    async def _checkin(self, conn: Any) -> None:
        return None

    async def _ping(self) -> bool:
        if self.resource:
            client = self.client.meta.client
        else:
            client = self.client
        await client.list_tables(Limit=1)
        return True


class CosmosDatabase(BaseDatabase):
    """Azure Cosmos DB (NoSQL API) through azure-cosmos's async client (``pip install 'py-cheema-api[cosmos]'``).

    ``credential`` is an account key or an ``azure.identity.aio`` credential. ``acquire()`` yields the
    database (``client.get_database_client(database)``); ``db.get_container_client("orders")`` then
    reads and writes items. ``client`` is the ``CosmosClient``.
    """

    kind = "cosmos"

    def __init__(self, url: str, credential: Any, database: str, *, name: str = "cosmos", **client_kwargs: Any):
        super().__init__(name=name)
        self.url = url
        self.credential = credential
        self.database_name = database
        self.client_kwargs = client_kwargs
        self.client: Any = None
        self.database: Any = None
        self._set_up = False

    async def _open(self) -> None:
        cosmos_aio = _need("azure.cosmos.aio", "cosmos", "CosmosDatabase")
        self.client = cosmos_aio.CosmosClient(self.url, credential=self.credential, **self.client_kwargs)
        self.database = self.client.get_database_client(self.database_name)
        self._set_up = False

    async def _ready(self) -> None:
        """The SDK's own start, which session consistency needs. Done on first use, as it asks the server."""
        start = getattr(self.client, "__aenter__", None)
        if self._set_up or start is None:
            return
        try:
            await start()
        except Exception:
            # As without it, the request's own call says what is wrong. The next one tries again.
            db_logger.debug("setting up the Cosmos DB client failed on database %s", self.name, exc_info=True)
        else:
            self._set_up = True

    async def _shutdown(self) -> None:
        client, self.client, self.database = self.client, None, None
        if client is not None:
            await _maybe_await(client.close())

    async def _checkout(self) -> Any:
        if not self._set_up:
            await self._ready()
        return self.database

    async def _checkin(self, conn: Any) -> None:
        return None

    async def _ping(self) -> bool:
        await self._ready()
        await self.database.read()
        return True


class FirestoreDatabase(BaseDatabase):
    """Google Cloud Firestore through its async client (``pip install 'py-cheema-api[firestore]'``).

    Uses Application Default Credentials unless you pass ``credentials``. ``database`` picks a
    named database (the default is ``(default)``). ``acquire()`` yields the ``AsyncClient``.
    Set ``FIRESTORE_EMULATOR_HOST`` to use the emulator in tests.
    """

    kind = "firestore"

    def __init__(self, project: Optional[str] = None, *, database: Optional[str] = None, credentials: Any = None, name: str = "firestore", **client_kwargs: Any):
        super().__init__(name=name)
        self.client_kwargs = {k: v for k, v in {"project": project, "database": database, "credentials": credentials}.items() if v is not None}
        self.client_kwargs.update(client_kwargs)
        self.client: Any = None

    async def _open(self) -> None:
        firestore = _need("google.cloud.firestore", "firestore", "FirestoreDatabase")
        self.client = firestore.AsyncClient(**self.client_kwargs)

    async def _shutdown(self) -> None:
        client, self.client = self.client, None
        if client is not None and callable(getattr(client, "close", None)):
            await _maybe_await(client.close())

    async def _checkout(self) -> Any:
        return self.client

    async def _checkin(self, conn: Any) -> None:
        return None

    async def _ping(self) -> bool:
        # Listing one collection is the cheapest read that proves the credentials and project work.
        collections = self.client.collections()
        if hasattr(collections, "__aiter__"):
            async for _ in collections:
                break
        else:
            for _ in await _maybe_await(collections):
                break
        return True
