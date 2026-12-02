"""Portal admin routes (thin: delegate to :class:`AdminService`)."""

from fastapi import APIRouter, Depends, Request

from climate_platform.common.pipes import request_ctx
from climate_platform.modules.auth.dto import UserInput
from climate_platform.modules.authorization.dto import GrantInput
from climate_platform.modules.authorization.guards.require_role import require_role
from climate_platform.modules.portal.dto import CreateUserInput, PasswordInput


def admin_controller(service):
    # Centralized guard: no admin route can forget the role check.
    router = APIRouter(dependencies=[Depends(require_role("Admin"))])

    def uid(request):
        return request.state.portal_user["user_id"]

    @router.get("/admin/users")
    def users(request: Request):
        return service.list_users(uid(request), request_ctx(request))

    @router.post("/admin/users", status_code=201)
    def create_user(request: Request, body: CreateUserInput):
        return service.create_user(uid(request), request_ctx(request), body)

    @router.put("/admin/users/{target}/password", status_code=204)
    def set_password(request: Request, target: str, body: PasswordInput):
        service.set_password(uid(request), request_ctx(request), target, body)

    @router.get("/admin/datasets")
    def admin_datasets(request: Request):
        return service.datasets(uid(request), request_ctx(request))

    @router.patch("/admin/users/{target}")
    def update_user(request: Request, target: str, body: UserInput):
        return service.update_user(uid(request), request_ctx(request), target, body)

    @router.get("/admin/users/{target}/grants")
    def grants(request: Request, target: str):
        return service.list_grants(uid(request), request_ctx(request), target)

    @router.put("/admin/users/{target}/grants/{did}/{layer}")
    def set_grant(request: Request, target: str, did: str, layer: str, body: GrantInput):
        return service.set_grant(uid(request), request_ctx(request), target, did, layer, body)

    @router.delete("/admin/users/{target}/grants/{did}/{layer}", status_code=204)
    def delete_grant(request: Request, target: str, did: str, layer: str):
        service.delete_grant(uid(request), request_ctx(request), target, did, layer)

    @router.get("/admin/audit")
    def audit(request: Request):
        return service.list_audit(uid(request), request_ctx(request))

    return router
