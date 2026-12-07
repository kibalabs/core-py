import dataclasses
import datetime
import logging
import os
import re
import sys
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Mapping
from logging import Formatter
from logging import Logger
from logging import LogRecord
from types import TracebackType
from typing import TYPE_CHECKING
from typing import TextIO
from typing import TypedDict
from typing import Union
from typing import Unpack
from typing import override

from core.exceptions import KibaException
from core.util import json_util
from core.util.value_holder import RequestIdHolder

if TYPE_CHECKING:
    # NOTE(krishan711): this is only processed by mypy
    StreamHandler = logging.StreamHandler[TextIO]
else:
    from logging import StreamHandler


@dataclasses.dataclass
class LogFormat:
    loggerType: str
    loggerName: str
    loggerFormat: str
    jsonFieldFormatters: dict[str, Callable[[str], Union[str, int, float, None]]]


def json_parse_string_value(value: str) -> Union[str, None]:
    if value == '':
        return None
    return str(value)


def json_parse_int_value(value: str) -> Union[int, None]:
    if value == '':
        return None
    return int(value)


def json_parse_float_value(value: str) -> Union[float, None]:
    if value == '':
        return None
    return float(value)


_LOGGING_FORMAT_VERSION = 1
ROOT_FORMAT = LogFormat(loggerType='', loggerName=f'KIBA_{_LOGGING_FORMAT_VERSION}', loggerFormat='%(message)s', jsonFieldFormatters={})
STAT_FORMAT = LogFormat(
    loggerType='stat', loggerName=f'KIBA_STAT_{_LOGGING_FORMAT_VERSION}', loggerFormat='%(statName)s:%(statKey)s:%(statValue)s', jsonFieldFormatters={'statName': json_parse_string_value, 'statKey': json_parse_string_value, 'statValue': json_parse_float_value}
)
API_FORMAT = LogFormat(
    loggerType='api',
    loggerName=f'KIBA_API_{_LOGGING_FORMAT_VERSION}',
    loggerFormat='%(apiAction)s:%(apiPath)s:%(apiQuery)s:%(apiResponse)s:%(apiDuration)s',
    jsonFieldFormatters={'apiAction': json_parse_string_value, 'apiPath': json_parse_string_value, 'apiPathPattern': json_parse_string_value, 'apiQuery': json_parse_string_value, 'apiResponse': json_parse_int_value, 'apiDuration': json_parse_float_value},
)
ALL_LOGGER_FORMATS = [ROOT_FORMAT, STAT_FORMAT, API_FORMAT]

ROOT_LOGGER = logging.getLogger(ROOT_FORMAT.loggerType)
STAT_LOGGER = logging.getLogger(STAT_FORMAT.loggerType)
API_LOGGER = logging.getLogger(API_FORMAT.loggerType)


class KibaLoggingFormatter(Formatter):
    _BASE_FORMAT_STRING = '%(asctime)s - {format} - {name} - {version} - {environment} - %(requestId)s - %(levelname)s - %(name)s - %(pathname)s:%(funcName)s:%(lineno)s - {logMessage}'

    def __init__(self, logFormat: LogFormat, name: str, version: str, environment: str, requestIdHolder: RequestIdHolder | None) -> None:
        formatString = self._BASE_FORMAT_STRING.format(format=logFormat.loggerName, name=name, version=version, environment=environment, logMessage=logFormat.loggerFormat)
        super().__init__(fmt=formatString)
        self.logFormat = logFormat
        self.name = name
        self.version = version
        self.environment = environment
        self.requestIdHolder = requestIdHolder

    @override
    def format(self, record: LogRecord) -> str:
        record.pathname = re.sub(os.getcwd() + '.', '', record.pathname).replace('/', '.')
        record.requestId = self.requestIdHolder.get_value() if self.requestIdHolder is not None else ''
        return super().format(record=record)

    @override
    def formatTime(self, record: LogRecord, datefmt: str | None = None) -> str:
        logDate = datetime.datetime.fromtimestamp(record.created, tz=datetime.UTC)
        return logDate.strftime(datefmt or '%Y-%m-%dT%H:%M:%S.%f')


class KibaJsonLoggingFormatter(KibaLoggingFormatter):
    @override
    def format(self, record: LogRecord) -> str:
        message = self.formatException(record.exc_info) if record.exc_info else str(record.msg)
        recordDict: dict[str, Union[str, int, float, bool, None]] = {
            'date': self.formatTime(record, '%Y-%m-%dT%H:%M:%S.%f'),
            # NOTE(krishan711): for some reason these constantly report this file instead of original
            # 'path': record.pathname,
            # 'function': record.funcName,
            # 'line': record.lineno,
            'message': message or None,
            'level': record.levelname,
            'logger': record.name,
            'format': self.logFormat.loggerName,
            'name': self.name,
            'version': self.version,
            'environment': self.environment,
            'requestId': self.requestIdHolder.get_value() if self.requestIdHolder is not None else None,
        }
        for fieldName, formatter in self.logFormat.jsonFieldFormatters.items():
            recordDict[fieldName] = formatter(record.__dict__[fieldName])
        return json_util.dumps(recordDict)


def init_logger(logger: Logger, loggingLevel: int, handler: StreamHandler) -> None:
    logger.propagate = False
    logger.handlers = [handler]
    logger.setLevel(level=loggingLevel)


# NOTE(krishan711): third-party libraries pulled in by core's extras; their info-level logs drown out the app's own
DEFAULT_EXTERNAL_LOGGER_NAMES = ('httpx2', 'httpcore2', 'sqlalchemy', 'aiosqlite', 'asyncpg', 'botocore', 'aiobotocore', 'azure', 'apscheduler', 'web3')


def init_external_loggers(loggerNames: Collection[str] | None = None, extraLoggerNames: Collection[str] | None = None, loggingLevel: int = logging.WARNING) -> None:
    for loggerName in {*(loggerNames if loggerNames is not None else DEFAULT_EXTERNAL_LOGGER_NAMES), *(extraLoggerNames or [])}:
        logging.getLogger(loggerName).setLevel(loggingLevel)


def init_logging(name: str, version: str, environment: str, showDebug: bool = False, requestIdHolder: RequestIdHolder | None = None, loggerNames: Collection[str] | None = None, extraLoggerNames: Collection[str] | None = None) -> None:
    loggingLevel = logging.DEBUG if showDebug else logging.INFO
    for logFormat in ALL_LOGGER_FORMATS:
        logger = logging.getLogger(name=logFormat.loggerType)
        handler = StreamHandler(stream=sys.stdout)
        handler.setFormatter(fmt=KibaLoggingFormatter(logFormat=logFormat, name=name, version=version, environment=environment, requestIdHolder=requestIdHolder))
        init_logger(logger=logger, loggingLevel=loggingLevel, handler=handler)
    init_external_loggers(loggerNames=loggerNames, extraLoggerNames=extraLoggerNames)


def init_json_logging(name: str, version: str, environment: str, showDebug: bool = False, requestIdHolder: RequestIdHolder | None = None, loggerNames: Collection[str] | None = None, extraLoggerNames: Collection[str] | None = None) -> None:
    loggingLevel = logging.DEBUG if showDebug else logging.INFO
    for logFormat in ALL_LOGGER_FORMATS:
        logger = logging.getLogger(name=logFormat.loggerType)
        handler = StreamHandler(stream=sys.stdout)
        handler.setFormatter(fmt=KibaJsonLoggingFormatter(logFormat=logFormat, name=name, version=version, environment=environment, requestIdHolder=requestIdHolder))
        init_logger(logger=logger, loggingLevel=loggingLevel, handler=handler)
    init_external_loggers(loggerNames=loggerNames, extraLoggerNames=extraLoggerNames)


def init_basic_logging(showDebug: bool = False, loggerNames: Collection[str] | None = None, extraLoggerNames: Collection[str] | None = None) -> None:
    loggingLevel = logging.DEBUG if showDebug else logging.INFO
    for logFormat in ALL_LOGGER_FORMATS:
        logger = logging.getLogger(name=logFormat.loggerType)
        handler = StreamHandler(stream=sys.stdout)
        handler.setFormatter(fmt=Formatter(fmt=logFormat.loggerFormat))
        init_logger(logger=logger, loggingLevel=loggingLevel, handler=handler)
    init_external_loggers(loggerNames=loggerNames, extraLoggerNames=extraLoggerNames)


def _serialize_numeric_value(value: Union[float, None]) -> str:
    if value is None:
        return ''
    roundedNumber = round(value, 6)
    return f'{roundedNumber:f}'.rstrip('0').rstrip('.')


def _serialize_string_value(value: str) -> str:
    return value.replace(':', '__')


def stat(name: str, key: str, value: float = 1) -> None:
    if STAT_LOGGER.isEnabledFor(level=logging.INFO):
        nameValue = _serialize_string_value(value=str(name))
        keyValue = _serialize_string_value(value=str(key))
        statValue = _serialize_numeric_value(value=value)
        # NOTE(krishan711): stacklevel=2 skips this function so records point at the caller
        STAT_LOGGER.log(level=logging.INFO, msg='', extra={'statName': nameValue, 'statKey': keyValue, 'statValue': statValue}, stacklevel=2)


# TODO(krishan711): make pathPattern mandatory in next major release
def api(action: str, path: str, query: str, pathPattern: str | None = None, response: int | None = None, duration: float | None = None) -> None:
    if API_LOGGER.isEnabledFor(level=logging.INFO):
        actionString = _serialize_string_value(value=action)
        pathString = _serialize_string_value(value=path)
        pathPatternString = _serialize_string_value(value=pathPattern if pathPattern is not None else path)
        queryString = _serialize_string_value(value=query)
        responseString = _serialize_numeric_value(value=response)
        durationString = _serialize_numeric_value(value=duration)
        API_LOGGER.log(
            level=logging.INFO,
            msg='',
            extra={'apiAction': actionString, 'apiPath': pathString, 'apiPathPattern': pathPatternString, 'apiQuery': queryString, 'apiResponse': responseString or '', 'apiDuration': durationString or ''},
            stacklevel=2,
        )


# Wrappers around common python logging functions which go straight to the root logger

CRITICAL = logging.CRITICAL
ERROR = logging.ERROR
ERROR = logging.ERROR
WARNING = logging.WARNING
INFO = logging.INFO
DEBUG = logging.DEBUG


ExcInfo = bool | BaseException | tuple[type[BaseException], BaseException, TracebackType | None] | tuple[None, None, None] | None


class _LogRecordKwargs(TypedDict, total=False):
    exc_info: ExcInfo
    extra: Mapping[str, object] | None
    stack_info: bool


class LogKwargs(TypedDict, total=False):
    extra: Mapping[str, object] | None
    stack_info: bool
    stacklevel: int


class LogWithExcInfoKwargs(LogKwargs, total=False):
    exc_info: ExcInfo


def _log(level: int, msg: str, *args: object, stacklevel: int = 1, **kwargs: Unpack[_LogRecordKwargs]) -> None:
    if ROOT_LOGGER.isEnabledFor(level=level):
        # NOTE(krishan711): +2 skips this function and the public wrapper (info, error, ...) so records point at the caller
        ROOT_LOGGER._log(level=level, msg=msg, args=args, stacklevel=stacklevel + 2, **kwargs)  # noqa: SLF001


def critical(msg: str, *args: object, **kwargs: Unpack[LogWithExcInfoKwargs]) -> None:
    _log(CRITICAL, msg, *args, **kwargs)


def error(msg: str, *args: object, **kwargs: Unpack[LogWithExcInfoKwargs]) -> None:
    _log(ERROR, msg, *args, **kwargs)


def exception(msg: Union[str, Exception], *args: object, exc_info: bool = True, **kwargs: Unpack[LogKwargs]) -> None:
    if isinstance(msg, KibaException):
        resolvedMessage = msg.message or str(msg)
    elif isinstance(msg, Exception):
        resolvedMessage = str(msg)
    else:
        resolvedMessage = msg
    _log(ERROR, resolvedMessage, *args, exc_info=exc_info, **kwargs)


def warning(msg: str, *args: object, **kwargs: Unpack[LogWithExcInfoKwargs]) -> None:
    _log(WARNING, msg, *args, **kwargs)


def info(msg: str, *args: object, **kwargs: Unpack[LogWithExcInfoKwargs]) -> None:
    _log(INFO, msg, *args, **kwargs)


def debug(msg: str, *args: object, **kwargs: Unpack[LogWithExcInfoKwargs]) -> None:
    _log(DEBUG, msg, *args, **kwargs)


basicConfig = logging.basicConfig


def getLogger(name: str | None = None) -> Logger:  # noqa: N802
    return logging.getLogger(name=name)
