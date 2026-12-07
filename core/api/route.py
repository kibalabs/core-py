import functools
import typing
from collections.abc import AsyncIterator
from collections.abc import Mapping

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import StreamingResponse

from core.api.api_request import KibaApiRequest
from core.api.api_request import KibaApiRouteHandler
from core.api.api_response import KibaJSONResponse
from core.api.json_route import json_route
from core.api.rate_limit import RateLimitExemptionResolver
from core.api.rate_limit import rate_limit
from core.api.route_auth import RouteAuthResolver
from core.api.route_metadata import RateLimitConfig
from core.api.route_metadata import RouteMetadata
from core.api.route_metadata import update_route_metadata
from core.api.streaming_json_route import streaming_json_route


def _authorize_route[ApiRequest: BaseModel, ApiResponse: BaseModel](
    authResolver: RouteAuthResolver,
    auth: str,
) -> typing.Callable[[KibaApiRouteHandler[ApiRequest, ApiResponse]], KibaApiRouteHandler[ApiRequest, ApiResponse]]:
    def decorator(func: KibaApiRouteHandler[ApiRequest, ApiResponse]) -> KibaApiRouteHandler[ApiRequest, ApiResponse]:
        @functools.wraps(func)
        async def async_wrapper(request: KibaApiRequest[ApiRequest]) -> ApiResponse | AsyncIterator[ApiResponse]:
            await authResolver.authorize_route(auth=auth, request=request)
            result = func(request)
            if isinstance(result, AsyncIterator):
                return result
            return await result

        return async_wrapper

    return decorator


def route[ApiRequest: BaseModel, ApiResponse: BaseModel](
    requestType: typing.Type[ApiRequest],
    responseType: typing.Type[ApiResponse],
    *,
    authResolver: RouteAuthResolver | None = None,
    isStreaming: bool = False,
    operationId: str | None = None,
    summary: str | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    auth: str | None = None,
    rateLimit: RateLimitConfig | None = None,
    rateLimitExemptionResolver: RateLimitExemptionResolver | None = None,
    extensions: Mapping[str, object] | None = None,
) -> typing.Callable[[KibaApiRouteHandler[ApiRequest, ApiResponse]], typing.Callable[[Request], typing.Awaitable[KibaJSONResponse | StreamingResponse]]]:
    def decorator(func: KibaApiRouteHandler[ApiRequest, ApiResponse]) -> typing.Callable[[Request], typing.Awaitable[KibaJSONResponse | StreamingResponse]]:
        handler: KibaApiRouteHandler[ApiRequest, ApiResponse] = func
        if rateLimit is not None:
            handler = rate_limit(rateLimit, exemptionResolver=rateLimitExemptionResolver)(handler)
        securitySchemeNames: list[str] = []
        if auth is not None:
            if authResolver is None:
                raise ValueError(f'Auth policy {auth} requires an authResolver')
            securitySchemeNames = authResolver.get_route_security_schemes(auth=auth)
            handler = _authorize_route(authResolver, auth)(handler)
        endpointDecorator = streaming_json_route if isStreaming else json_route
        endpoint = endpointDecorator(requestType=requestType, responseType=responseType)(handler)  # type: ignore[arg-type, ty:invalid-argument-type]
        metadata: RouteMetadata = {
            'requestType': requestType,
            'responseType': responseType,
            'streamed': isStreaming,
            'operationId': operationId,
            'summary': summary,
            'description': description,
            'tags': tags or [],
            'extensions': dict(extensions) if extensions else {},
        }
        update_route_metadata(endpoint, metadata)
        if securitySchemeNames:
            update_route_metadata(endpoint, {'security': [{name: []} for name in securitySchemeNames]})
        return endpoint

    return decorator
