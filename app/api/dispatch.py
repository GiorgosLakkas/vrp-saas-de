"""Dispatch release endpoints; company access only, no driver credentials yet."""
from datetime import date

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.services.auth import Principal, principal
from app.services import dispatch

router=APIRouter(prefix="/api/v1/dispatches",tags=["dispatch"],dependencies=[Depends(principal)])


class DispatchSource(BaseModel):
    model_config=ConfigDict(extra="forbid")
    source_run_id:int=Field(ge=1)
    scenario_id:str=Field(min_length=1,max_length=128)
    scenario_revision:int=Field(ge=1)


class DispatchRelease(DispatchSource):
    delivery_date:date
    shift_start:str=Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    break_reviewed:StrictBool=False
    request_key:str=Field(min_length=16,max_length=128,pattern=r"^[A-Za-z0-9_-]+$")


class DispatchCancel(BaseModel):
    model_config=ConfigDict(extra="forbid")
    revision:int=Field(ge=1)


@router.get("")
def list_dispatches(limit:int=Query(default=50,ge=1,le=100),offset:int=Query(default=0,ge=0),
                    actor:Principal=Depends(principal)):
    return dispatch.list_releases(actor,limit,offset)


@router.post("/preview")
def preview_dispatch(body:DispatchSource,actor:Principal=Depends(principal)):
    return dispatch.preview(actor,body)


@router.get("/{dispatch_id}")
def get_dispatch(dispatch_id:str,actor:Principal=Depends(principal)):
    return dispatch.get_release(actor,dispatch_id)


@router.post("",status_code=201)
def release_dispatch(body:DispatchRelease,actor:Principal=Depends(principal)):
    return dispatch.release(actor,body)


@router.post("/{dispatch_id}/cancel")
def cancel_dispatch(dispatch_id:str,body:DispatchCancel,actor:Principal=Depends(principal)):
    return dispatch.cancel(actor,dispatch_id,body.revision)
