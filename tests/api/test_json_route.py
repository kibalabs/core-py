import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.datastructures import UploadFile
from starlette.testclient import TestClient
from pydantic import BaseModel

from core.api.json_route import json_route
from core.api.api_request import KibaApiRequest
from core.api.uploaded_file import UploadedFile
from core.api.middleware.exception_handling_middleware import ExceptionHandlingMiddleware
from core.api.request_context import RequestContext
from core.api.request_context import RequestContextHolder
from core.api.request_context import RequestContextMiddleware
from core.api.request_context import create_request_context


requestContextHolder = RequestContextHolder[RequestContext]()


class ExampleRequest(BaseModel):
    name: str
    age: int
    tags: list[str] | None = None
    path_param: str | None = None


class ExampleResponse(BaseModel):
    message: str
    request_name: str
    request_age: int
    path_echo: str | None = None


class UploadRequest(BaseModel):
    file: UploadedFile
    age: int


class UploadResponse(BaseModel):
    filename: str | None
    content_type: str | None
    content: str
    age: int


@pytest.fixture
def client():
    @json_route(requestType=ExampleRequest, responseType=ExampleResponse)
    async def test_endpoint(request: KibaApiRequest[ExampleRequest]) -> ExampleResponse:
        return ExampleResponse(
            message="Hello, world!",
            request_name=request.data.name,
            request_age=request.data.age,
            path_echo=request.data.path_param,
        )


    @json_route(requestType=ExampleRequest, responseType=ExampleResponse)
    async def test_path_endpoint(request: KibaApiRequest[ExampleRequest]) -> ExampleResponse:
        return ExampleResponse(
            message="Path parameter received",
            request_name=request.data.name,
            request_age=request.data.age,
            path_echo=request.data.path_param,
        )


    @json_route(requestType=UploadRequest, responseType=UploadResponse)
    async def test_upload_endpoint(request: KibaApiRequest[UploadRequest]) -> UploadResponse:
        return UploadResponse(
            filename=request.data.file.filename,
            content_type=request.data.file.contentType,
            content=request.data.file.content.decode(),
            age=request.data.age,
        )


    app = Starlette(routes=[
        Route("/test", test_endpoint, methods=["POST"]),
        Route("/test/{path_param}", test_path_endpoint, methods=["POST"]),
        Route("/upload", test_upload_endpoint, methods=["POST"]),
    ])
    app.add_middleware(ExceptionHandlingMiddleware)
    app.add_middleware(RequestContextMiddleware, requestContextHolder=requestContextHolder, requestContextFactory=create_request_context)
    return TestClient(app, raise_server_exceptions=False)


def test_json_route_with_valid_body(client):
    response = client.post(
        "/test",
        json={"name": "Test User", "age": 30, "tags": ["tag1", "tag2"]}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["message"] == "Hello, world!"
    assert data["request_name"] == "Test User"
    assert data["request_age"] == 30


def test_json_route_with_urlencoded_body(client):
    response = client.post("/test", data={"name": "Form User", "age": "30"})
    assert response.status_code == 200
    assert response.json()["request_name"] == "Form User"
    assert response.json()["request_age"] == 30


def test_json_route_with_path_params(client):
    response = client.post(
        "/test/param-value",
        json={"name": "Test User", "age": 30}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["path_echo"] == "param-value"
    assert data["request_name"] == "Test User"


def test_json_route_with_query_params(client):
    response = client.post(
        "/test?name=QueryUser&age=25",
        json={}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["request_name"] == "QueryUser"
    assert data["request_age"] == 25


def test_json_route_with_invalid_json(client):
    response = client.post(
        "/test",
        content="invalid json",
        headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400
    assert "Invalid JSON body" in response.json().get("message", "")


def test_json_route_with_validation_error_missing_field(client):
    response = client.post(
        "/test",
        json={"name": "Test User"}
    )
    assert response.status_code == 400
    assert "Invalid request" in response.json().get("message", "")


def test_json_route_combining_params(client):
    response = client.post(
        "/test/path-value?age=40",
        json={"name": "Combined User"}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["path_echo"] == "path-value"
    assert data["request_name"] == "Combined User"
    assert data["request_age"] == 40


def test_json_route_path_params_win_over_query_and_body(client):
    response = client.post(
        "/test/path-value?path_param=query-value",
        json={"name": "Test User", "age": 30, "path_param": "body-value"}
    )
    assert response.status_code == 200
    assert response.json()["path_echo"] == "path-value"


def test_json_route_empty_body(client):
    response = client.post(
        "/test?name=EmptyBody&age=50",
    )
    assert response.status_code == 200
    data = response.json()
    assert data["request_name"] == "EmptyBody"
    assert data["request_age"] == 50


@pytest.mark.parametrize("content", ["true", "[1, 2]", "\"text\"", "null", "1"])
def test_json_route_with_non_object_json(client, content):
    response = client.post(
        "/test?name=NonObject&age=1",
        content=content,
        headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400
    assert "expected an object" in response.json().get("message", "")


def test_json_route_with_multipart_body_passes_files_and_fields(client):
    response = client.post(
        "/upload",
        files={"file": ("scan.dcm", b"file-content", "application/dicom")},
        data={"age": "41"},
    )
    assert response.status_code == 200
    assert response.json() == {"filename": "scan.dcm", "content_type": "application/dicom", "content": "file-content", "age": 41}


def test_json_route_with_multipart_body_rejects_repeated_fields(client):
    response = client.post(
        "/upload",
        files=[("file", ("first.dcm", b"first", "application/dicom")), ("file", ("second.dcm", b"second", "application/dicom"))],
        data={"age": "41"},
    )
    assert response.status_code == 400
    assert "file is given more than once" in response.json().get("message", "")


def test_json_route_with_multipart_body_closes_uploaded_files(client, monkeypatch):
    closedFilenames = []
    originalClose = UploadFile.close

    async def close(self):
        closedFilenames.append(self.filename)
        await originalClose(self)

    monkeypatch.setattr(UploadFile, "close", close)
    response = client.post(
        "/upload",
        files={"file": ("scan.dcm", b"file-content", "application/dicom")},
        data={"age": "41"},
    )
    assert response.status_code == 200
    assert closedFilenames == ["scan.dcm"]
