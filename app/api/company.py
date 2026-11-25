"""Company administrator API; tenant identity is never supplied by clients."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, ConfigDict

from app.services.auth import Principal, principal
from app.services import company

router = APIRouter(prefix="/api/v1/company", tags=["company"], dependencies=[Depends(principal)])


class MemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    role: Literal["dispatcher", "viewer"] = "dispatcher"
    days: int = Field(default=7, ge=1, le=90)


class RoleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["dispatcher", "viewer"]


class KeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(default=7, ge=1, le=90)


@router.get("/members")
def members(actor: Principal = Depends(principal)):
    return company.list_members(actor)


@router.post("/members", status_code=201)
def create_member(body: MemberCreate, actor: Principal = Depends(principal)):
    return company.create_member(actor, body.name, body.role, body.days)


@router.post("/members/{account_id}/role")
def change_role(account_id: str, body: RoleChange, actor: Principal = Depends(principal)):
    company.change_role(actor, account_id, body.role)
    return {"ok": True}


@router.post("/members/{account_id}/disable")
def disable_member(account_id: str, actor: Principal = Depends(principal)):
    company.disable_member(actor, account_id)
    return {"ok": True}


@router.post("/members/{account_id}/keys", status_code=201)
def issue_key(account_id: str, body: KeyCreate, actor: Principal = Depends(principal)):
    return company.issue_member_key(actor, account_id, body.days)


@router.post("/members/{account_id}/keys/{key_id}/revoke")
def revoke_key(account_id: str, key_id: str, actor: Principal = Depends(principal)):
    company.revoke_member_key(actor, account_id, key_id)
    return {"ok": True}


@router.get("/audit")
def audit(actor: Principal = Depends(principal)):
    return company.list_audit(actor)
