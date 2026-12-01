"""Dispatch release endpoints; company access only, no driver credentials yet."""
import asyncio
from datetime import date

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.services.auth import Principal, principal
from app.services import dispatch, entitlements, reoptimization
from app.api.routes import _optimize, get_osrm_base_url, get_matrix_provider

router=APIRouter(prefix="/api/v1/dispatches",tags=["dispatch"],dependencies=[Depends(principal)])


class DispatchSource(BaseModel):
    model_config=ConfigDict(extra="forbid")
    source_run_id:int=Field(ge=1)
    scenario_id:str=Field(min_length=1,max_length=128)
    scenario_revision:int=Field(ge=1)


class BookingAllocation(BaseModel):
    model_config=ConfigDict(extra="forbid")
    order_id:str=Field(min_length=1,max_length=128)
    booking_revision:int=Field(ge=1,strict=True)


class BookingPreview(DispatchSource):
    delivery_date:date


class DispatchRelease(DispatchSource):
    delivery_date:date
    shift_start:str=Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    break_reviewed:StrictBool=False
    booking_allocations:list[BookingAllocation]=Field(default_factory=list,max_length=250)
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


@router.post("/booking-preview")
def preview_booking_allocations(body:BookingPreview,actor:Principal=Depends(principal)):
    return dispatch.preview_bookings(actor,body)


@router.get("/{dispatch_id}")
def get_dispatch(dispatch_id:str,actor:Principal=Depends(principal)):
    return dispatch.get_release(actor,dispatch_id)


@router.post("",status_code=201)
def release_dispatch(body:DispatchRelease,actor:Principal=Depends(principal)):
    return dispatch.release(actor,body)


@router.post("/{dispatch_id}/cancel")
def cancel_dispatch(dispatch_id:str,body:DispatchCancel,actor:Principal=Depends(principal)):
    return dispatch.cancel(actor,dispatch_id,body.revision)


class ReoptimizationPreview(BaseModel):
    model_config=ConfigDict(extra="forbid")
    vehicle_id:str=Field(min_length=1,max_length=120)
    restart_delay_minutes:int=Field(ge=2,le=120,strict=True)
    remaining_shift_minutes:int=Field(ge=1,le=720,strict=True)
    confirm_depot_restart:StrictBool


@router.post("/{dispatch_id}/reoptimization-preview")
async def reoptimization_preview(dispatch_id:str,body:ReoptimizationPreview,
                                 osrm_base_url=Depends(get_osrm_base_url),
                                 matrix_provider=Depends(get_matrix_provider),
                                 actor:Principal=Depends(principal)):
    request,restart,token=await asyncio.to_thread(reoptimization.prepare,actor,dispatch_id,body)
    await asyncio.to_thread(entitlements.reserve,actor.organization_id,len(request.orders),1,"optimization")
    result=await _optimize(request,osrm_base_url,matrix_provider,persist=False,
                           organization_id=actor.organization_id)
    await asyncio.to_thread(reoptimization.verify_current,actor,dispatch_id,body.vehicle_id,token,restart)
    return reoptimization.summarize(request,result,restart,dispatch_id,token)
