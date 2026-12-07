from starlette.responses import JSONResponse

from core.util import json_util


class KibaJSONResponse(JSONResponse):
    def render(self, content: object) -> bytes:
        return json_util.dumpb(content)
