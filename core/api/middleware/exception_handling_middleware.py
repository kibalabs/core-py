import typing

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import ClientDisconnect
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from core import logging
from core.api.api_response import KibaJSONResponse
from core.exceptions import ClientException
from core.exceptions import KibaException
from core.exceptions import RedirectException


class ExceptionHandlingMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, shouldSquashClientExceptions: bool = True, shouldHideInternalErrors: bool = True) -> None:
        super().__init__(app=app)
        self.shouldSquashClientExceptions = shouldSquashClientExceptions
        self.shouldHideInternalErrors = shouldHideInternalErrors

    @staticmethod
    def _convert_exception(exception: KibaException) -> Response:
        response = KibaJSONResponse(status_code=exception.statusCode, content=exception.to_dict())
        response.headers.update(exception.outgoing_headers())
        return response

    @typing.override
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        try:
            response = await call_next(request)
        except RedirectException as exception:
            response = Response(status_code=exception.statusCode)
            response.headers.update(exception.outgoing_headers())
        except ClientDisconnect:
            response = Response(status_code=499)
        except ClientException as exception:
            if self.shouldSquashClientExceptions:
                logging.error(f'{exception.exceptionType} occurred: {exception.message}')
            else:
                logging.exception(exception)
            response = self._convert_exception(exception=exception)
        except KibaException as exception:
            logging.exception(exception)
            if self.shouldHideInternalErrors:
                exception = KibaException(message='Internal Server Error', statusCode=exception.statusCode, exceptionType=exception.exceptionType)
            response = self._convert_exception(exception=exception)
        except Exception as exception:  # noqa: BLE001
            logging.exception(exception)
            kibaException = KibaException.from_exception(exception=exception)
            if self.shouldHideInternalErrors:
                kibaException = KibaException(message='Internal Server Error', statusCode=kibaException.statusCode)
            response = self._convert_exception(exception=kibaException)
        return response
