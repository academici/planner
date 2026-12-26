"""Workspace, project, host, worker, repository, and file web routes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial
from typing import Any, cast
from urllib.parse import quote

from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    AsgiRoute,
    Request,
    Response,
    StreamingResponse,
    run_in_threadpool,
)
from planner.entrypoints.api.etag import encode_etag, parse_if_match, parse_if_none_match
from planner.kernel.ids import FileVersionId
from planner.modules.artifacts.generated.commands import (
    AddFile,
    AddFileVersion,
    RestoreFile,
    TrashFile,
)
from planner.modules.artifacts.generated.queries import (
    GetFile,
    GetFileVersion,
    ListFiles,
    ListFileVersions,
)
from planner.modules.workspace.generated.commands import CreateProject, RegisterWorker, SetWorkerState
from planner.modules.workspace.generated.queries import (
    GetHost,
    GetProject,
    ListHosts,
    ListProjectRepositories,
    ListProjects,
    ListRepositories,
    ListWorkers,
)

from ._shared import (
    ask_response,
    bound_client,
    cursor_headers_int,
    dispatch_response,
    json_body,
    opt_int,
    opt_uuid,
    parse_uuid,
)

__all__ = ["build_workspace_file_routes"]


async def _list_workspace_projects(request: Request) -> Response:
    q = request.query_params
    dto = ListProjects(
        workspace_id=parse_uuid(request.path_params["workspace_id"], "workspace_id"),
        state=cast("Any", q.get("state")) if q.get("state") else None,
        after=q.get("after") or None,
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _create_workspace_project(request: Request) -> Response:
    body = await json_body(request)
    dto = CreateProject.from_json({**body, "workspace_id": request.path_params["workspace_id"]})
    return await dispatch_response(request, dto, status_code=201, etag_from="row_version")


async def _list_hosts(request: Request) -> Response:
    q = request.query_params
    dto = ListHosts(
        workspace_id=opt_uuid(q.get("workspace_id"), "workspace_id"),
        state=cast("Any", q.get("state")) if q.get("state") else None,
        name=q.get("name") or None,
        after=q.get("after") or None,
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _get_host(request: Request) -> Response:
    return await ask_response(request, GetHost(host_id=parse_uuid(request.path_params["host_id"], "host_id")))


async def _list_workers(request: Request) -> Response:
    q = request.query_params
    dto = ListWorkers(
        workspace_id=parse_uuid(request.path_params["workspace_id"], "workspace_id"),
        state=cast("Any", q.get("state")) if q.get("state") else None,
        after=q.get("after") or None,
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _register_worker(request: Request) -> Response:
    body = await json_body(request)
    dto = RegisterWorker.from_json({**body, "workspace_id": request.path_params["workspace_id"]})
    return await dispatch_response(request, dto, status_code=201, etag_from="row_version")


async def _set_worker_state(request: Request) -> Response:
    body = await json_body(request)
    version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
    dto = SetWorkerState.from_json(
        {
            **body,
            "worker_id": request.path_params["worker_id"],
            **(
                {"expected_row_version": version}
                if version is not None and "expected_row_version" not in body
                else {}
            ),
        }
    )
    return await dispatch_response(request, dto, etag_from="row_version")


async def _list_workspace_repos(request: Request) -> Response:
    q = request.query_params
    dto = ListRepositories(
        workspace_id=parse_uuid(request.path_params["workspace_id"], "workspace_id"),
        id_prefix=q.get("id_prefix") or None,
        after=q.get("after") or None,
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _list_project_repos(request: Request) -> Response:
    q = request.query_params
    dto = ListProjectRepositories(
        project_id=parse_uuid(request.path_params["project_id"], "project_id"),
        host_id=opt_uuid(q.get("host_id"), "host_id"),
    )
    return await ask_response(request, dto)


async def _list_files(request: Request) -> Response:
    q = request.query_params
    dto = ListFiles(
        workspace_id=parse_uuid(q.get("workspace_id"), "workspace_id"),
        project_id=opt_uuid(q.get("project_id"), "project_id"),
        state=cast("Any", q.get("state")) if q.get("state") else None,
        origin=cast("Any", q.get("origin")) if q.get("origin") else None,
        after=q.get("after") or None,
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _add_project_file(request: Request) -> Response:
    body = await json_body(request)
    project_id = parse_uuid(request.path_params["project_id"], "project_id")
    if "workspace_id" not in body or not body["workspace_id"]:
        client, _basis, _meta = bound_client(request)
        proj = cast("Any", await run_in_threadpool(client.ask, GetProject(project_id=project_id)))
        body["workspace_id"] = str(proj.workspace_id)
    body["project_id"] = str(project_id)
    dto = AddFile.from_json(body)
    return await dispatch_response(request, dto, status_code=201, etag_from="row_version")


async def _add_workspace_file(request: Request) -> Response:
    body = await json_body(request)
    body["workspace_id"] = request.path_params["workspace_id"]
    dto = AddFile.from_json(body)
    return await dispatch_response(request, dto, status_code=201, etag_from="row_version")


async def _get_file(request: Request) -> Response:
    dto = GetFile(file_id=parse_uuid(request.path_params["file_id"], "file_id"))
    return await ask_response(request, dto, etag_from="row_version")


async def _list_file_versions(request: Request) -> Response:
    q = request.query_params
    dto = ListFileVersions(
        file_id=parse_uuid(request.path_params["file_id"], "file_id"),
        after=q.get("after") or None,
        limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
    )
    return await ask_response(request, dto)


async def _add_file_version(request: Request) -> Response:
    body = await json_body(request)
    version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
    dto = AddFileVersion.from_json(
        {
            **body,
            "file_id": request.path_params["file_id"],
            **(
                {"expected_row_version": version}
                if version is not None and "expected_row_version" not in body
                else {}
            ),
        }
    )
    return await dispatch_response(request, dto, status_code=201)


async def _get_file_version(request: Request) -> Response:
    dto = GetFileVersion(
        file_version_id=parse_uuid(request.path_params["file_version_id"], "file_version_id")
    )
    return await ask_response(request, dto)


async def _get_file_version_content(request: Request) -> Response:
    fv_id = parse_uuid(request.path_params["file_version_id"], "file_version_id")
    client, _basis, _meta = bound_client(request)

    def _open() -> tuple[Any, str, str, str, int | None]:
        fv_view, qmeta = client.ask_with_meta(GetFileVersion(file_version_id=fv_id))
        meta_view = cast("Any", fv_view)
        stream = client.open_file_version_content(FileVersionId(fv_id))
        media = str(
            meta_view.detected_media_type or meta_view.declared_media_type or "application/octet-stream"
        )
        return (
            stream,
            str(meta_view.digest),
            media,
            str(meta_view.original_filename),
            qmeta.events_cursor,
        )

    stream, digest, media_type, filename, cursor = await run_in_threadpool(_open)
    etag = encode_etag(digest)
    clean_name = "".join(ch for ch in filename if ch >= " " and ch != "\x7f" and ch != '"')
    ascii_fallback = clean_name.encode("ascii", "replace").decode("ascii").replace("\\", "_") or "download"
    encoded_utf8 = quote(clean_name or "download", safe="")
    disposition = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_utf8}"
    headers = cursor_headers_int(
        cursor,
        {
            "ETag": etag,
            "Content-Disposition": disposition,
            "X-Content-Type-Options": "nosniff",
        },
    )
    inm = parse_if_none_match(request.headers.get("if-none-match"))
    if inm is not None and (inm == "*" or inm == etag):
        await run_in_threadpool(stream.close)
        return Response(status_code=304, headers=headers)

    async def _chunks() -> AsyncIterator[bytes]:
        try:
            while True:
                chunk = await run_in_threadpool(stream.read, 65536)
                if not chunk:
                    break
                yield chunk
        finally:
            await run_in_threadpool(stream.close)

    return StreamingResponse(_chunks(), status_code=200, headers=headers, media_type=media_type)


async def _trash_or_restore_file(request: Request, *, trash: bool) -> Response:
    body = await json_body(request, allow_empty=True)
    version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
    file_id = request.path_params["file_id"]
    payload = {
        **body,
        "file_id": file_id,
        **(
            {"expected_row_version": version}
            if version is not None and "expected_row_version" not in body
            else {}
        ),
    }
    dto = TrashFile.from_json(payload) if trash else RestoreFile.from_json(payload)
    return await dispatch_response(request, dto, etag_from="row_version")


def build_workspace_file_routes(_app: App) -> tuple[AsgiRoute, ...]:
    """Construct workspace, project, host, worker, repository, and file routes."""
    return (
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/projects",
            _list_workspace_projects,
            methods=("GET",),
            name="web_list_workspace_projects",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/projects",
            _create_workspace_project,
            methods=("POST",),
            name="web_create_workspace_project",
        ),
        AsgiRoute("/api/v1/hosts", _list_hosts, methods=("GET",), name="web_list_hosts"),
        AsgiRoute("/api/v1/hosts/{host_id}", _get_host, methods=("GET",), name="web_get_host"),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/workers",
            _list_workers,
            methods=("GET",),
            name="web_list_workers",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/workers",
            _register_worker,
            methods=("POST",),
            name="web_register_worker",
        ),
        AsgiRoute(
            "/api/v1/workers/{worker_id}/state",
            _set_worker_state,
            methods=("POST",),
            name="web_set_worker_state",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/repositories",
            _list_workspace_repos,
            methods=("GET",),
            name="web_list_workspace_repos",
        ),
        AsgiRoute(
            "/api/v1/projects/{project_id}/repositories",
            _list_project_repos,
            methods=("GET",),
            name="web_list_project_repos",
        ),
        AsgiRoute("/api/v1/files", _list_files, methods=("GET",), name="web_list_files"),
        AsgiRoute(
            "/api/v1/projects/{project_id}/files",
            _add_project_file,
            methods=("POST",),
            name="web_add_project_file",
        ),
        AsgiRoute(
            "/api/v1/workspaces/{workspace_id}/files",
            _add_workspace_file,
            methods=("POST",),
            name="web_add_workspace_file",
        ),
        AsgiRoute("/api/v1/files/{file_id}", _get_file, methods=("GET",), name="web_get_file"),
        AsgiRoute(
            "/api/v1/files/{file_id}/versions",
            _list_file_versions,
            methods=("GET",),
            name="web_list_file_versions",
        ),
        AsgiRoute(
            "/api/v1/files/{file_id}/versions",
            _add_file_version,
            methods=("POST",),
            name="web_add_file_version",
        ),
        AsgiRoute(
            "/api/v1/file-versions/{file_version_id}",
            _get_file_version,
            methods=("GET",),
            name="web_get_file_version",
        ),
        AsgiRoute(
            "/api/v1/file-versions/{file_version_id}/content",
            _get_file_version_content,
            methods=("GET",),
            name="web_get_file_version_content",
        ),
        AsgiRoute(
            "/api/v1/files/{file_id}/trash",
            partial(_trash_or_restore_file, trash=True),
            methods=("POST",),
            name="web_trash_file",
        ),
        AsgiRoute(
            "/api/v1/files/{file_id}/restore",
            partial(_trash_or_restore_file, trash=False),
            methods=("POST",),
            name="web_restore_file",
        ),
    )
