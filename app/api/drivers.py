"""Company management and separate bearer-only driver route API."""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services import drivers, auth, execution, exception_review, location_share, notification_drafts
from app.services.auth import Principal, principal

management_router=APIRouter(prefix="/api/v1",tags=["driver management"],dependencies=[Depends(principal)])
driver_router=APIRouter(prefix="/api/v1/driver",tags=["driver access"])


class DriverCreate(BaseModel):
    model_config=ConfigDict(extra="forbid")
    name:str=Field(min_length=1,max_length=120)


class CredentialIssue(BaseModel):
    model_config=ConfigDict(extra="forbid")
    days:int=Field(default=7,ge=1,le=30,strict=True)


class AssignmentCreate(BaseModel):
    model_config=ConfigDict(extra="forbid")
    driver_id:str=Field(min_length=1,max_length=128)
    vehicle_id:str=Field(min_length=1,max_length=120)
    revision:int=Field(ge=1,strict=True)


@management_router.get("/drivers")
def list_drivers(actor:Principal=Depends(principal)):
    return drivers.list_drivers(actor)


@management_router.post("/drivers",status_code=201)
def create_driver(body:DriverCreate,actor:Principal=Depends(principal)):
    return drivers.create_driver(actor,body.name)


@management_router.post("/drivers/{driver_id}/credential")
def issue_credential(driver_id:str,body:CredentialIssue,actor:Principal=Depends(principal)):
    return drivers.issue_credential(actor,driver_id,body.days)


@management_router.delete("/drivers/{driver_id}/credential")
def revoke_credential(driver_id:str,actor:Principal=Depends(principal)):
    return drivers.revoke_credential(actor,driver_id)


@management_router.post("/drivers/{driver_id}/disable")
def disable_driver(driver_id:str,actor:Principal=Depends(principal)):
    return drivers.revoke_credential(actor,driver_id,disable=True)


@management_router.get("/dispatches/{dispatch_id}/assignments")
def list_assignments(dispatch_id:str,actor:Principal=Depends(principal)):
    return drivers.list_assignments(actor,dispatch_id)


@management_router.post("/dispatches/{dispatch_id}/assignments",status_code=201)
def assign_route(dispatch_id:str,body:AssignmentCreate,actor:Principal=Depends(principal)):
    return drivers.assign(actor,dispatch_id,body.vehicle_id,body.driver_id,body.revision)


@management_router.post("/dispatches/{dispatch_id}/assignments/{assignment_id}/revoke")
def revoke_assignment(dispatch_id:str,assignment_id:str,actor:Principal=Depends(principal)):
    return drivers.unassign(actor,dispatch_id,assignment_id)


class DriverLogin(BaseModel):
    model_config=ConfigDict(extra="forbid")
    token:str=Field(min_length=1,max_length=128)


@driver_router.post("/session/login")
def driver_login(body:DriverLogin,request:Request):
    if not auth.enabled():
        raise HTTPException(404,"Driver sign-in disabled")
    auth.require_origin(request)
    old=request.cookies.get(drivers.SESSION_COOKIE,"")
    token,max_age=drivers.create_session(body.token,old)
    # If a different driver was previously signed in, invalidate that session.
    drivers.end_session(old)
    response=JSONResponse({"ok":True})
    response.set_cookie(drivers.SESSION_COOKIE,token,max_age=max_age,httponly=True,
                        secure=auth.browser_origin().startswith("https://"),samesite="strict",path=drivers.SESSION_PATH)
    return response


@driver_router.post("/session/logout")
def driver_logout(request:Request):
    auth.require_origin(request)
    drivers.end_session(request.cookies.get(drivers.SESSION_COOKIE,""))
    response=JSONResponse({"ok":True})
    response.delete_cookie(drivers.SESSION_COOKIE,httponly=True,
                           secure=auth.browser_origin().startswith("https://"),samesite="strict",path=drivers.SESSION_PATH)
    return response


@driver_router.get("/routes")
def my_routes(limit:int=Query(default=50,ge=1,le=100),offset:int=Query(default=0,ge=0),
              delivery_date:date|None=None,digest=Depends(drivers.driver_token)):
    return drivers.driver_routes(digest,limit,offset,delivery_date)


@driver_router.get("/routes/{assignment_id}")
def my_route(assignment_id:str,digest=Depends(drivers.driver_token)):
    return drivers.driver_route(digest,assignment_id)


class DeliveryEvent(BaseModel):
    model_config=ConfigDict(extra="forbid")
    stop_sequence:int=Field(ge=1,le=250,strict=True)
    expected_version:int=Field(ge=0,le=2,strict=True)
    status:Literal["arrived","delivered","failed","skipped"]
    reason:Literal["customer_closed","customer_unavailable","refused","incorrect_address",
                   "damaged_goods","access_problem","other"]|None=None
    request_key:str=Field(min_length=16,max_length=128,pattern=r"^[A-Za-z0-9_-]+$")
    handoff_method:Literal["recipient_handoff","reception_desk","authorized_dropoff"]|None=None

    @model_validator(mode="after")
    def reason_matches_status(self):
        if (self.status in ("failed","skipped")) != (self.reason is not None):
            raise ValueError("Reason required only for failed or skipped deliveries")
        if self.handoff_method is not None and self.status!="delivered":
            raise ValueError("Handoff attestation is only allowed for delivered stops")
        return self


@driver_router.get("/routes/{assignment_id}/progress")
def my_progress(assignment_id:str,include_attestations:bool=False,digest=Depends(drivers.driver_token)):
    return execution.driver_progress(digest,assignment_id,include_attestations=include_attestations)


@driver_router.post("/routes/{assignment_id}/events",status_code=201)
def report_delivery(assignment_id:str,body:DeliveryEvent,digest=Depends(drivers.driver_token)):
    return execution.report(digest,assignment_id,body)


@management_router.get("/dispatches/{dispatch_id}/progress")
def dispatch_progress(dispatch_id:str,include_timing:bool=False,include_decisions:bool=False,include_locations:bool=False,include_attestations:bool=False,include_notifications:bool=False,
                      actor:Principal=Depends(principal)):
    return execution.company_progress(actor,dispatch_id,include_timing=include_timing,
                                      include_decisions=include_decisions,include_locations=include_locations,
                                      include_attestations=include_attestations,include_notifications=include_notifications)


class ExceptionDecision(BaseModel):
    model_config=ConfigDict(extra="forbid")
    action:Literal["retry_planned","customer_contact_required","closed_no_retry"]


@management_router.post("/dispatches/{dispatch_id}/exceptions/{event_id}/decision",status_code=201)
def decide_exception(dispatch_id:str,event_id:str,body:ExceptionDecision,actor:Principal=Depends(principal)):
    return exception_review.record(actor,dispatch_id,event_id,body.action)


class LocationCheckin(BaseModel):
    model_config=ConfigDict(extra="forbid",allow_inf_nan=False)
    latitude:float=Field(ge=-90,le=90,strict=True)
    longitude:float=Field(ge=-180,le=180,strict=True)
    accuracy_m:float=Field(ge=0,le=1000,strict=True)


@driver_router.post("/routes/{assignment_id}/location")
def share_location(assignment_id:str,body:LocationCheckin,digest=Depends(drivers.driver_token)):
    return location_share.share(digest,assignment_id,body)


@driver_router.delete("/routes/{assignment_id}/location")
def withdraw_location(assignment_id:str,digest=Depends(drivers.driver_token)):
    return location_share.withdraw(digest,assignment_id)


class NotificationApproval(BaseModel):
    model_config=ConfigDict(extra="forbid")
    language:Literal["de","en"]
    template_version:int=Field(ge=1,strict=True)
    message:str=Field(min_length=1,max_length=1000)


@management_router.get("/dispatches/{dispatch_id}/events/{event_id}/notification-preview")
def notification_preview(dispatch_id:str,event_id:str,language:Literal["de","en"],
                         actor:Principal=Depends(principal)):
    return notification_drafts.preview(actor,dispatch_id,event_id,language)


@management_router.post("/dispatches/{dispatch_id}/events/{event_id}/notification-draft",status_code=201)
def approve_notification(dispatch_id:str,event_id:str,body:NotificationApproval,
                         actor:Principal=Depends(principal)):
    return notification_drafts.approve(actor,dispatch_id,event_id,body)
