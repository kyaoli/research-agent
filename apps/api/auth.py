"""Cookie sessions for the workbench and owner checks shared by HTTP routers."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints


COOKIE = "research_session"
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=256)]


def session_token(request: Request) -> str:
    authorization = request.headers.get("authorization")
    if authorization is None:
        return request.cookies.get(COOKIE, "")
    scheme, _, token = authorization.partition(" ")
    return token if scheme.lower() == "bearer" else ""


def current_user(request: Request) -> dict:
    return request.app.state.task_store.session_user(session_token(request))


User = Annotated[dict, Depends(current_user)]


def owned_task(request: Request, task_id: Identifier, user: User) -> dict:
    return request.app.state.task_store.get_task(task_id, owner_id=user["id"])


OwnedTask = Annotated[dict, Depends(owned_task)]


def limit_sign_in(request: Request) -> None:
    peer = request.client.host if request.client else "unknown"
    request.app.state.rate_limiter.check("auth", peer)


def auth_router(store, library) -> APIRouter:
    router = APIRouter(prefix="/api/auth")

    def signed_in(request: Request, response: Response, user: dict, token: str):
        response.set_cookie(
            COOKIE, token, httponly=True, samesite="strict", secure=request.url.scheme == "https", path="/api",
        )
        return {"user": user}

    @router.post("/register", status_code=201, dependencies=[Depends(limit_sign_in)])
    def register(body: Credentials, request: Request, response: Response):
        user = store.register_user(body.username, body.password)
        return signed_in(request, response, user, store.issue_session(user["id"]))

    @router.post("/login", dependencies=[Depends(limit_sign_in)])
    def login(body: Credentials, request: Request, response: Response):
        return signed_in(request, response, *store.login_user(body.username, body.password))

    @router.post("/demo", dependencies=[Depends(limit_sign_in)])
    def demo(request: Request, response: Response):
        library.ensure_demo_knowledge_base()
        return signed_in(request, response, *store.demo_session())

    @router.get("/me")
    def me(user: User):
        return {"user": user}

    @router.post("/logout", status_code=204)
    def logout(request: Request, user: User):
        store.revoke_session(session_token(request))
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path="/api", httponly=True, samesite="strict", secure=request.url.scheme == "https")
        return response

    return router
