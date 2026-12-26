"""Authentication session, identity, token, membership, and principal web routes."""

from __future__ import annotations

from typing import Any, cast

from planner.application_bus.context import AuthBasis
from planner.bootstrap.composition import App
from planner.entrypoints.api._asgi import (
    AsgiRoute,
    JSONResponse,
    Request,
    Response,
    run_in_threadpool,
)
from planner.entrypoints.api.auth import (
    SESSION_COOKIE_NAME,
    authenticate_session_cookie,
)
from planner.entrypoints.api.etag import parse_if_match
from planner.entrypoints.api.request_context import request_meta
from planner.kernel.errors import (
    NotFound,
    Unauthenticated,
)
from planner.modules.access.public import (
    DisablePrincipal,
    ListMemberships,
    ListTokens,
    RevokeMembership,
    RotateToken,
    WhoAmI,
    resolve_local_owner,
)

from ._shared import (
    ask_response,
    compact,
    dispatch_response,
    json_body,
    opt_bool,
    opt_int,
    opt_uuid,
    parse_uuid,
)

__all__ = ["build_auth_access_routes"]


def build_auth_access_routes(app: App) -> tuple[AsgiRoute, ...]:
    async def auth_session(request: Request) -> Response:
        effective_web_auth = getattr(request.app.state, "web_auth", app.web_auth)
        mode = str(effective_web_auth.mode)
        no_store = {"Cache-Control": "no-store"}

        basis = getattr(request.state, "auth_basis", None)
        if isinstance(basis, AuthBasis):
            return JSONResponse(
                compact(
                    {
                        "authenticated": True,
                        "mode": mode,
                        "auth_method": basis.auth_method,
                        "principal_id": str(basis.actor.principal_id),
                        "kind": basis.actor.kind.value,
                        "display_name": basis.actor.display_name,
                        "session_id": None if basis.session_id is None else str(basis.session_id),
                        "expires_at": (
                            None if basis.session_expires_at is None else basis.session_expires_at.isoformat()
                        ),
                    }
                ),
                status_code=200,
                headers=no_store,
            )

        cookie_secret = request.cookies.get(SESSION_COOKIE_NAME)
        if cookie_secret:
            try:
                cookie_actor, session = await run_in_threadpool(
                    authenticate_session_cookie, app, cookie_secret
                )
            except Unauthenticated:
                pass
            else:
                return JSONResponse(
                    {
                        "authenticated": True,
                        "mode": mode,
                        "auth_method": "session",
                        "principal_id": str(cookie_actor.principal_id),
                        "kind": cookie_actor.kind.value,
                        "display_name": cookie_actor.display_name,
                        "session_id": str(session.id),
                        "expires_at": session.expires_at.isoformat(),
                    },
                    status_code=200,
                    headers=no_store,
                )

        if mode == "none":
            meta = request_meta(request)

            def _resolve_none() -> Any:
                with app.uow_factory(meta, readonly=True) as uow:
                    return resolve_local_owner(uow)

            try:
                local_actor = await run_in_threadpool(_resolve_none)
            except (Unauthenticated, NotFound):
                pass
            else:
                return JSONResponse(
                    {
                        "authenticated": True,
                        "mode": "none",
                        "auth_method": "none",
                        "principal_id": str(local_actor.principal_id),
                        "kind": local_actor.kind.value,
                        "display_name": local_actor.display_name,
                    },
                    status_code=200,
                    headers=no_store,
                )

        return JSONResponse({"authenticated": False, "mode": mode}, status_code=200, headers=no_store)

    async def whoami(request: Request) -> Response:
        scope_id = opt_uuid(request.query_params.get("scope_id"), "scope_id")
        return await ask_response(request, WhoAmI(scope_id=scope_id))

    async def list_tokens(request: Request) -> Response:
        q = request.query_params
        dto = ListTokens(
            principal_id=opt_uuid(q.get("principal_id"), "principal_id"),
            kind=cast("Any", q.get("kind")) if q.get("kind") else None,
            include_inactive=opt_bool(q.get("include_inactive"), False),
            after=q.get("after") or None,
            limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await ask_response(request, dto)

    async def rotate_token(request: Request) -> Response:
        body = await json_body(request, allow_empty=True)
        dto = RotateToken.from_json({**body, "token_id": request.path_params["token_id"]})
        return await dispatch_response(request, dto)

    async def list_memberships(request: Request) -> Response:
        q = request.query_params
        dto = ListMemberships(
            scope_id=opt_uuid(q.get("scope_id"), "scope_id"),
            principal_id=opt_uuid(q.get("principal_id"), "principal_id"),
            after=q.get("after") or None,
            limit=opt_int(q.get("limit"), "limit", minimum=1) or 50,
        )
        return await ask_response(request, dto)

    async def revoke_membership(request: Request) -> Response:
        dto = RevokeMembership(
            scope_id=parse_uuid(request.path_params["scope_id"], "scope_id"),
            principal_id=parse_uuid(request.path_params["principal_id"], "principal_id"),
        )
        return await dispatch_response(request, dto)

    async def disable_principal(request: Request) -> Response:
        body = await json_body(request, allow_empty=True)
        version = parse_if_match(request.headers.get("if-match"), required="expected_row_version" not in body)
        dto = DisablePrincipal.from_json(
            {
                **body,
                "principal_id": request.path_params["principal_id"],
                **(
                    {"expected_row_version": version}
                    if version is not None and "expected_row_version" not in body
                    else {}
                ),
            }
        )
        return await dispatch_response(request, dto)

    return (
        AsgiRoute("/api/v1/auth/session", auth_session, methods=("GET",), name="web_auth_session"),
        AsgiRoute("/api/v1/me", whoami, methods=("GET",), name="web_me"),
        AsgiRoute("/api/v1/tokens", list_tokens, methods=("GET",), name="web_list_tokens"),
        AsgiRoute(
            "/api/v1/tokens/{token_id}/rotate",
            rotate_token,
            methods=("POST",),
            name="web_rotate_token",
        ),
        AsgiRoute("/api/v1/memberships", list_memberships, methods=("GET",), name="web_list_memberships"),
        AsgiRoute(
            "/api/v1/memberships/{scope_id}/{principal_id}",
            revoke_membership,
            methods=("DELETE",),
            name="web_revoke_membership",
        ),
        AsgiRoute(
            "/api/v1/principals/{principal_id}/disable",
            disable_principal,
            methods=("POST",),
            name="web_disable_principal",
        ),
    )
