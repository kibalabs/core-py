import enum
import typing
from collections.abc import Mapping
from collections.abc import Sequence

from pydantic import GetCoreSchemaHandler
from pydantic_core import core_schema

JsonBaseType = str | int | float | bool | None
type Json = dict[str, 'Json'] | Mapping[str, 'Json'] | list['Json'] | Sequence['Json'] | JsonBaseType
type JsonObject = dict[str, 'Json']
type JsonList = list['Json']
# NOTE(krishan711): for results whose type depends on data the type system can't see (decoded ABI values, JSON-RPC results, database values typed by their column). Like typeshed's json.loads these are Any rather than object so callers aren't forced to narrow them (https://typing.python.org/en/latest/guides/writing_stubs.html#using-any-and-object)
UntypedValue = typing.Any  # noqa: TID251


class Undefined(enum.Enum):
    UNDEFINED = 'UNDEFINED'

    @typing.override
    def __repr__(self) -> str:
        return 'UNDEFINED'

    @classmethod
    def __get_pydantic_core_schema__(cls, sourceType: object, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        # NOTE(krishan711): only the default can be UNDEFINED, input values (e.g. "UNDEFINED" in json) must never validate to it
        return core_schema.is_instance_schema(cls)


UNDEFINED: typing.Final = Undefined.UNDEFINED
type UpdateValue[T] = T | Undefined
