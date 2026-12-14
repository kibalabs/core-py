import typing

import pydantic_core

from core.exceptions import KibaException
from core.util.typing_util import Json


class JsonDecodeException(KibaException):
    pass


class JsonEncodeException(KibaException):
    pass


def dumpb(obj: object) -> bytes:
    try:
        return pydantic_core.to_json(obj, inf_nan_mode='null')
    except pydantic_core.PydanticSerializationError as exception:
        raise JsonEncodeException(message=str(exception)) from exception


def dumps(obj: object) -> str:
    return dumpb(obj=obj).decode('utf-8')


def loads(json: str | bytes | bytearray) -> Json:
    try:
        return typing.cast(Json, pydantic_core.from_json(json, allow_inf_nan=False))
    except ValueError as exception:
        raise JsonDecodeException(message=str(exception)) from exception
