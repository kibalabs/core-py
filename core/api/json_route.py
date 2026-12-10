import functools
import typing

from pydantic import BaseModel
from pydantic import ValidationError
from starlette.requests import Request

from core.api.api_request import KibaApiRequest
from core.api.api_response import KibaJSONResponse
from core.api.request_body import read_request_body
from core.exceptions import BadRequestException
from core.exceptions import InternalServerErrorException


def json_route[ApiRequest: BaseModel, ApiResponse: BaseModel](
    requestType: type[ApiRequest],
    responseType: type[ApiResponse],
) -> typing.Callable[[typing.Callable[[KibaApiRequest[ApiRequest]], typing.Awaitable[ApiResponse]]], typing.Callable[[Request], typing.Awaitable[KibaJSONResponse]]]:
    def decorator(func: typing.Callable[[KibaApiRequest[ApiRequest]], typing.Awaitable[ApiResponse]]) -> typing.Callable[[Request], typing.Awaitable[KibaJSONResponse]]:
        @functools.wraps(func)
        async def async_wrapper(receivedRequest: Request) -> KibaJSONResponse:
            pathParams = receivedRequest.path_params
            queryParams = receivedRequest.query_params
            body = await read_request_body(request=receivedRequest)
            allParams = {**pathParams, **body, **queryParams}
            try:
                requestParams = requestType(**allParams)
            except ValidationError as exception:
                validationErrorMessage = ', '.join([f'{".".join([str(value) for value in error["loc"]])}: {error["msg"]}' for error in exception.errors()])
                raise BadRequestException(f'Invalid request: {validationErrorMessage}') from exception
            kibaRequest: KibaApiRequest[ApiRequest] = KibaApiRequest(scope=receivedRequest.scope, receive=receivedRequest._receive, send=receivedRequest._send)  # noqa: SLF001
            kibaRequest.originIp = typing.cast('str | None', receivedRequest.scope.get('originIp'))
            kibaRequest.data = requestParams
            receivedResponse = await func(kibaRequest)
            if not isinstance(receivedResponse, responseType):
                raise InternalServerErrorException(f'Expected response to be of type {responseType}, got {type(receivedResponse)}')
            return KibaJSONResponse(content=receivedResponse.model_dump())

        return async_wrapper

    return decorator
