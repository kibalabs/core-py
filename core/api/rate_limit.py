import functools
import time
import typing
from collections.abc import AsyncIterator

from pydantic import BaseModel

from core.api.api_request import KibaApiRequest
from core.api.api_request import KibaApiRouteHandler
from core.api.route_metadata import RateLimitConfig
from core.api.route_metadata import update_route_metadata
from core.exceptions import InternalServerErrorException
from core.exceptions import TooManyRequestsException

_SWEEP_INTERVAL = 1000
_MAX_ENTRY_AGE_SECONDS = 25 * 60 * 60


class _WindowConfig(typing.NamedTuple):
    label: str
    limit: int
    windowSeconds: int


class RateLimitExemptionResolver(typing.Protocol):
    async def is_rate_limit_exempt[ApiRequest: BaseModel](self, *, exemption: str, request: KibaApiRequest[ApiRequest]) -> bool: ...


class _WindowState:
    __slots__ = ('count', 'windowStart')

    def __init__(self, windowStart: float) -> None:
        self.count = 0
        self.windowStart = windowStart


_store: dict[str, dict[str, _WindowState]] = {}
_checkCount = 0


def _resolve_user_identity[ApiRequest: BaseModel](request: KibaApiRequest[ApiRequest]) -> str:
    if request.authBasic is not None:
        return request.authBasic.username
    if request.authJwt is not None:
        subject = request.authJwt.payloadDict.get('sub')
        if subject:
            return str(subject)
    raise InternalServerErrorException(message='rate_limit(keyBy="user") requires an auth decorator to run first')


def _resolve_ip_identity[ApiRequest: BaseModel](request: KibaApiRequest[ApiRequest]) -> str:
    if request.originIp is None:
        raise InternalServerErrorException(message='rate_limit(keyBy="ip") requires OriginIpMiddleware to be installed')
    return request.originIp


def _sweep_expired_entries(now: float) -> None:
    staleKeys = [storeKey for storeKey, windowStates in _store.items() if all((now - windowState.windowStart) >= _MAX_ENTRY_AGE_SECONDS for windowState in windowStates.values())]
    for storeKey in staleKeys:
        del _store[storeKey]


def check_rate_limit[ApiRequest: BaseModel](*, request: KibaApiRequest[ApiRequest], routeKey: str, rateLimit: RateLimitConfig) -> None:
    windows: list[_WindowConfig] = []
    if 'perMinute' in rateLimit:
        windows.append(_WindowConfig(label='perMinute', limit=rateLimit['perMinute'], windowSeconds=60))
    if 'perFiveMinutes' in rateLimit:
        windows.append(_WindowConfig(label='perFiveMinutes', limit=rateLimit['perFiveMinutes'], windowSeconds=5 * 60))
    if 'perHour' in rateLimit:
        windows.append(_WindowConfig(label='perHour', limit=rateLimit['perHour'], windowSeconds=60 * 60))
    if 'perDay' in rateLimit:
        windows.append(_WindowConfig(label='perDay', limit=rateLimit['perDay'], windowSeconds=24 * 60 * 60))
    if not windows:
        raise ValueError('rate limit requires at least one of perMinute, perFiveMinutes, perHour, perDay')
    global _checkCount  # noqa: PLW0603
    keyBy = rateLimit.get('keyBy', 'user')
    identity = _resolve_user_identity(request) if keyBy == 'user' else _resolve_ip_identity(request)
    storeKey = f'{routeKey}:{identity}'
    now = time.monotonic()
    _checkCount += 1
    if _checkCount % _SWEEP_INTERVAL == 0:
        _sweep_expired_entries(now=now)
    windowStates = _store.setdefault(storeKey, {})
    retryAfterSeconds = 0
    for window in windows:
        windowState = windowStates.get(window.label)
        if windowState is None or (now - windowState.windowStart) >= window.windowSeconds:
            windowState = _WindowState(windowStart=now)
            windowStates[window.label] = windowState
        if windowState.count >= window.limit:
            remainingSeconds = window.windowSeconds - (now - windowState.windowStart)
            retryAfterSeconds = max(retryAfterSeconds, int(remainingSeconds) + 1)
    if retryAfterSeconds > 0:
        raise TooManyRequestsException(message='RATE_LIMITED', retryAfterSeconds=retryAfterSeconds)
    for window in windows:
        windowStates[window.label].count += 1


def rate_limit[ApiRequest: BaseModel, ApiResponse: BaseModel](
    rateLimit: RateLimitConfig,
    exemptionResolver: RateLimitExemptionResolver | None = None,
) -> typing.Callable[[KibaApiRouteHandler[ApiRequest, ApiResponse]], KibaApiRouteHandler[ApiRequest, ApiResponse]]:
    exemption = rateLimit.get('exemption')
    if exemption is not None and exemptionResolver is None:
        raise ValueError(f'Rate limit exemption {exemption} requires an exemptionResolver')

    async def is_exempt(request: KibaApiRequest[ApiRequest]) -> bool:
        if exemption is None or exemptionResolver is None:
            return False
        return await exemptionResolver.is_rate_limit_exempt(exemption=exemption, request=request)

    def decorator(func: KibaApiRouteHandler[ApiRequest, ApiResponse]) -> KibaApiRouteHandler[ApiRequest, ApiResponse]:
        update_route_metadata(func, {'rateLimit': rateLimit})
        routeKey = getattr(func, '__qualname__', type(func).__name__)

        @functools.wraps(func)
        async def async_wrapper(request: KibaApiRequest[ApiRequest]) -> ApiResponse | AsyncIterator[ApiResponse]:
            if not await is_exempt(request=request):
                check_rate_limit(request=request, routeKey=routeKey, rateLimit=rateLimit)
            result = func(request)
            if isinstance(result, AsyncIterator):
                return result
            return await result

        return async_wrapper

    return decorator
