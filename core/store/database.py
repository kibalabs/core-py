import asyncio
import contextlib
import contextvars
import datetime
import decimal
import typing
import uuid
import weakref
from collections.abc import AsyncGenerator
from typing import TypeVarTuple

import sqlalchemy
import sqlalchemy.exc
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.sql.dml import UpdateBase
from sqlalchemy.sql.selectable import TypedReturnsRows

from core import logging
from core.exceptions import InternalServerErrorException
from core.util import json_util
from core.util.typing_util import Json
from core.util.typing_util import UntypedValue

DatabaseConnection = AsyncConnection
ResultType = TypeVarTuple('ResultType')
DatabaseTable = sqlalchemy.Table
DatabaseFromClause = sqlalchemy.FromClause
# NOTE(krishan711): what columns read and write: json values (strings, numbers, booleans, None and JSON or ARRAY column contents), decimals, dates, datetimes and uuids
type DatabaseValue = Json | decimal.Decimal | datetime.date | datetime.datetime | uuid.UUID


class Database:
    @staticmethod
    def create_connection_string(engine: str, username: str, password: str, host: str, port: str, name: str) -> str:
        return f'{engine}://{username}:{password}@{host}:{port}/{name}'

    @staticmethod
    def create_psql_connection_string(username: str, password: str, host: str, port: str, name: str) -> str:
        return Database.create_connection_string(engine='postgresql+asyncpg', username=username, password=password, host=host, port=port, name=name)

    @staticmethod
    def create_sqlite_connection_string(filename: str) -> str:
        return f'sqlite+aiosqlite:///{filename}'

    def __init__(self, connectionString: str, shouldRaiseOnUncommittedWrites: bool = False) -> None:
        self.connectionString = connectionString
        self.shouldRaiseOnUncommittedWrites = shouldRaiseOnUncommittedWrites
        self._engine: AsyncEngine | None = None
        self._connectionContext = contextvars.ContextVar[DatabaseConnection | None]('_connectionContext')
        self._connectionsWithWrites = weakref.WeakSet[DatabaseConnection]()
        self._connectionLocks = weakref.WeakKeyDictionary[DatabaseConnection, asyncio.Lock]()

    async def connect(self, poolSize: int = 100) -> None:
        if not self._engine:
            self._engine = create_async_engine(
                self.connectionString,
                # echo_pool=True,
                # hide_parameters=False,
                json_serializer=json_util.dumps,
                json_deserializer=json_util.loads,
                pool_size=poolSize,
                pool_recycle=3600,
                pool_pre_ping=True,
            )

    async def disconnect(self) -> None:
        if self._engine:
            await self._engine.dispose()
            self._engine = None

    def get_dialect_name(self) -> str:
        if not self._engine:
            raise InternalServerErrorException(message='Engine has not been established. Please called collect() first.')
        return self._engine.dialect.name

    def now(self, seconds: float = 0) -> sqlalchemy.ColumnElement[datetime.datetime]:
        dialectName = self.get_dialect_name()
        if dialectName == 'postgresql':
            # NOTE(krishan711): sqlalchemy types arithmetic on a datetime as Any, adding an interval keeps it a datetime
            return typing.cast(sqlalchemy.ColumnElement[datetime.datetime], sqlalchemy.func.now() + datetime.timedelta(seconds=seconds))
        if dialectName == 'sqlite':
            return sqlalchemy.func.strftime('%Y-%m-%d %H:%M:%f', 'now', f'{seconds:+} seconds', type_=sqlalchemy.DateTime(timezone=True))
        raise InternalServerErrorException(message=f'Database.now does not support dialect: {dialectName}')

    @contextlib.asynccontextmanager
    async def create_transaction(self) -> AsyncGenerator[DatabaseConnection]:
        if not self._engine:
            raise InternalServerErrorException(message='Engine has not been established. Please called collect() first.')
        async with self._engine.begin() as connection:
            yield connection

    # NOTE(krishan711): a connection can only run one operation at a time, so execute and commit_context_connection wait
    # for each other. e.g. DatabaseConnectionMiddleware commits when the response starts, which (behind a BaseHTTPMiddleware)
    # can be while the route, in another task, is still running queries for a streaming response
    def _get_connection_lock(self, connection: DatabaseConnection) -> asyncio.Lock:
        lock = self._connectionLocks.get(connection)
        if lock is None:
            lock = asyncio.Lock()
            self._connectionLocks[connection] = lock
        return lock

    def _get_context_connection(self) -> DatabaseConnection | None:
        try:
            connection = self._connectionContext.get()
            if connection and not connection.closed:
                return connection
        except LookupError:
            pass
        return None

    # NOTE(krishan711): this is a little confusing. We creaete a connection for each erquest
    # but if anything inside that request wants to do parallel queries, they should create
    # their own transaction using `self.database.create_transaction()`, because asyncpg (and psql)
    # do not support parallel queries on the same connection. This shows up badly if there is an
    # uncaught exception raised whilst parallel queries are running.
    # We have the forced reconnect at the bottom just to catch for this wierd case.
    @contextlib.asynccontextmanager
    async def create_context_connection(self) -> AsyncGenerator[DatabaseConnection]:
        if not self._engine:
            raise InternalServerErrorException(message='Engine has not been established. Please called collect() first.')
        if self._get_context_connection() is not None:
            raise InternalServerErrorException(message='Connection has already been established in this context.')
        try:
            async with self._engine.connect() as connection:
                self._connectionContext.set(connection)
                try:
                    yield connection
                    await self.commit_context_connection()
                finally:
                    self._connectionContext.set(None)
        except sqlalchemy.exc.InterfaceError as exception:
            if 'cannot perform operation: another operation is in progress' not in str(exception):
                raise
            logging.error(f'Database connection error (likely concurrent operations): {exception}. Forcing reconnect. You MUST ensure that you are not running parallel queries on the same connection.')
            await self.disconnect()
            await self.connect()

    # NOTE(krishan711): commits what the context connection has done so far. Anything run on it afterwards is in a new
    # transaction, which is committed when the context connection ends (or rolled back if it ends with an exception).
    async def commit_context_connection(self) -> None:
        connection = self._get_context_connection()
        if not connection:
            raise InternalServerErrorException(message='No connection found. Please call create_context_connection() for the context.')
        async with self._get_connection_lock(connection=connection):
            await connection.commit()
            self._connectionsWithWrites.discard(connection)

    # NOTE(krishan711): unlike create_context_connection this may be used inside an existing context connection.
    # Everything in the block runs on a new transaction that commits when the block exits, independent of the
    # outer transaction, which becomes the context connection again afterwards. It cannot see the outer
    # transaction's uncommitted writes and will block forever on rows the outer transaction has written, so
    # callers must commit their writes before entering. Violations are logged (with the caller's stack) for now.
    @contextlib.asynccontextmanager
    async def create_isolated_context_connection(self) -> AsyncGenerator[DatabaseConnection]:
        if not self._engine:
            raise InternalServerErrorException(message='Engine has not been established. Please called collect() first.')
        outerConnection = self._get_context_connection()
        if outerConnection is not None and outerConnection in self._connectionsWithWrites:
            errorMessage = 'ISOLATED_CONNECTION_AFTER_UNCOMMITTED_WRITES: an isolated context connection was opened while the outer context connection has uncommitted writes'
            if self.shouldRaiseOnUncommittedWrites:
                raise InternalServerErrorException(message=errorMessage)
            logging.error(errorMessage, stack_info=True)
        async with self._engine.begin() as connection:
            token = self._connectionContext.set(connection)
            try:
                yield connection
            finally:
                self._connectionContext.reset(token)

    @typing.overload
    async def execute(self, query: TypedReturnsRows[*ResultType], connection: DatabaseConnection | None = None) -> Result[*ResultType]: ...
    # NOTE(krishan711): rows of untyped statements are untyped, like sqlalchemy's own execute
    @typing.overload
    async def execute(self, query: sqlalchemy.sql.Executable, connection: DatabaseConnection | None = None) -> Result[*tuple[UntypedValue, ...]]: ...
    async def execute(self, query: sqlalchemy.sql.Executable, connection: DatabaseConnection | None = None) -> Result[*tuple[UntypedValue, ...]]:
        if not self._engine:
            raise InternalServerErrorException(message='Connection has not been established. Please called collect() first.')
        if not connection:
            connection = self._get_context_connection()
        if not connection:
            raise InternalServerErrorException(message='No connection found. Please provide a connection or call create_context_connection() for the context.')
        async with self._get_connection_lock(connection=connection):
            if isinstance(query, UpdateBase):
                self._connectionsWithWrites.add(connection)
            return typing.cast(Result[*tuple[UntypedValue, ...]], await connection.execute(statement=query))
