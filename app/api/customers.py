"""Customer directory API. No personal contact fields or automatic geocoding."""
from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services import customers
from app.services.auth import Principal, principal

router=APIRouter(prefix="/api/v1/customers",tags=["customers"],dependencies=[Depends(principal)])


class CustomerCreate(BaseModel):
    model_config=ConfigDict(extra="forbid",allow_inf_nan=False,str_strip_whitespace=True)
    code:str=Field(min_length=1,max_length=40,pattern=r"^[A-Za-z0-9_-]+$")
    name:str=Field(min_length=1,max_length=120)
    address:str=Field(min_length=1,max_length=300)
    lat:float=Field(ge=-90,le=90,strict=True)
    lon:float=Field(ge=-180,le=180,strict=True)
    service_seconds:float=Field(default=0,ge=0,le=86400,strict=True)

    @model_validator(mode="after")
    def clean_text(self):
        if any(ord(c)<32 or ord(c)==127 for field in (self.name,self.address) for c in field):
            raise ValueError("Control characters are not allowed")
        return self


class CustomerUpdate(CustomerCreate):
    revision:int=Field(ge=1,strict=True)


@router.get("")
def list_customers(actor:Principal=Depends(principal)):
    return customers.list_customers(actor)


@router.post("",status_code=201)
def create_customer(body:CustomerCreate,actor:Principal=Depends(principal)):
    return customers.create(actor,body)


@router.post("/{customer_id}")
def update_customer(customer_id:str,body:CustomerUpdate,actor:Principal=Depends(principal)):
    return customers.update(actor,customer_id,body)


@router.delete("/{customer_id}",status_code=204)
def delete_customer(customer_id:str,revision:int=Query(ge=1),actor:Principal=Depends(principal)):
    customers.delete(actor,customer_id,revision)
    return Response(status_code=204)
