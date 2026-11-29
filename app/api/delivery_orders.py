"""Persistent delivery booking API, distinct from solver jobs and dispatch events."""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services import delivery_orders
from app.services.auth import Principal, principal

router=APIRouter(prefix="/api/v1/delivery-orders",tags=["delivery-orders"],dependencies=[Depends(principal)])


class OrderFields(BaseModel):
    model_config=ConfigDict(extra="forbid",allow_inf_nan=False,str_strip_whitespace=True)
    delivery_date:date
    demand:float=Field(ge=0,strict=True)
    service_seconds:Optional[float]=Field(default=None,ge=0,le=86400,strict=True)
    earliest_seconds:Optional[float]=Field(default=None,ge=0,le=86400,strict=True)
    latest_seconds:Optional[float]=Field(default=None,ge=0,le=86400,strict=True)
    priority:int=Field(default=0,ge=0,le=100,strict=True)

    @model_validator(mode="after")
    def ordered_window(self):
        if self.earliest_seconds is not None and self.latest_seconds is not None and self.earliest_seconds>self.latest_seconds:
            raise ValueError("Invalid delivery time window")
        return self


class DeliveryOrderCreate(OrderFields):
    customer_id:str=Field(min_length=1,max_length=128)
    reference:str=Field(min_length=1,max_length=80,pattern=r"^[A-Za-z0-9_-]+$")


class DeliveryOrderUpdate(OrderFields):
    revision:int=Field(ge=1,strict=True)


class Revision(BaseModel):
    model_config=ConfigDict(extra="forbid")
    revision:int=Field(ge=1,strict=True)


@router.get("")
def list_orders(delivery_date:date,actor:Principal=Depends(principal)):
    return delivery_orders.list_orders(actor,delivery_date)


@router.post("",status_code=201)
def create_order(body:DeliveryOrderCreate,actor:Principal=Depends(principal)):
    return delivery_orders.create(actor,body)


@router.post("/{order_id}")
def update_order(order_id:str,body:DeliveryOrderUpdate,actor:Principal=Depends(principal)):
    return delivery_orders.update(actor,order_id,body)


@router.post("/{order_id}/cancel")
def cancel_order(order_id:str,body:Revision,actor:Principal=Depends(principal)):
    return delivery_orders.cancel(actor,order_id,body.revision)


@router.delete("/{order_id}",status_code=204)
def delete_order(order_id:str,revision:int=Query(ge=1),actor:Principal=Depends(principal)):
    delivery_orders.delete(actor,order_id,revision)
    return Response(status_code=204)
