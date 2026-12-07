from collections.abc import AsyncIterator
from collections.abc import Awaitable
from collections.abc import Callable

from pydantic import BaseModel
from starlette.requests import Request

from core.http.basic_authentication import BasicAuthentication
from core.http.jwt import Jwt


class KibaApiRequest[ApiRequestDataType: BaseModel](Request):
    data: ApiRequestDataType
    authJwt: Jwt | None = None
    authBasic: BasicAuthentication | None = None
    originIp: str | None = None


# NOTE(krishan711): handlers are coroutines returning a response or async generators yielding responses, wrapping decorators (auth, rate limits) are coroutines returning either
type KibaApiRouteHandler[ApiRequest: BaseModel, ApiResponse: BaseModel] = Callable[[KibaApiRequest[ApiRequest]], Awaitable[ApiResponse | AsyncIterator[ApiResponse]] | AsyncIterator[ApiResponse]]
