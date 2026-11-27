"""Planning draft API; draft validation is distinct from solver feasibility."""
from datetime import date
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.routes import Depot, Vehicle, Order, SolverConfigIn, MAX_ORDERS, MAX_VEHICLES, UNASSIGNED
from app.services.auth import Principal, principal
from app.services import planning

router = APIRouter(prefix="/api/v1/scenarios", tags=["planning"], dependencies=[Depends(principal)])


class PlanningDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    depot: Depot
    vehicles: list[Vehicle] = Field(max_length=MAX_VEHICLES)
    orders: list[Order] = Field(max_length=MAX_ORDERS)
    solver_config: SolverConfigIn = Field(default_factory=SolverConfigIn)
    scenario_name: Optional[str] = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def validate_ids(self):
        for items in (self.vehicles, self.orders):
            ids = [x.id for x in items]
            if len(set(ids)) != len(ids) or any(not x.strip() or len(x)>120 for x in ids):
                raise ValueError("IDs must be nonblank, unique and at most 120 characters")
        if any(v.id == UNASSIGNED for v in self.vehicles):
            raise ValueError("UNASSIGNED is reserved")
        if self.depot.address and len(self.depot.address)>1000:
            raise ValueError("Depot address too long")
        return self


class ScenarioCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    scenario: PlanningDraft

    @model_validator(mode="after")
    def normalize(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Scenario name required")
        self.scenario.scenario_name = self.name
        return self


class ScenarioUpdate(ScenarioCreate):
    revision: int = Field(ge=1)


@router.get("")
def list_scenarios(actor: Principal = Depends(principal)):
    return planning.list_scenarios(actor.organization_id)


@router.get("/{scenario_id}")
def get_scenario(scenario_id: str, actor: Principal = Depends(principal)):
    return planning.get_scenario(actor.organization_id, scenario_id)


@router.post("", status_code=201)
def create_scenario(body: ScenarioCreate, actor: Principal = Depends(principal)):
    return planning.create_scenario(actor.organization_id, body.name, body.scenario.model_dump(mode="json"))


@router.post("/{scenario_id}")
def update_scenario(scenario_id: str, body: ScenarioUpdate, actor: Principal = Depends(principal)):
    return planning.update_scenario(actor.organization_id, scenario_id, body.revision, body.name, body.scenario.model_dump(mode="json"))


@router.delete("/{scenario_id}", status_code=204)
def delete_scenario(scenario_id: str, revision: int = Query(ge=1), actor: Principal = Depends(principal)):
    planning.delete_scenario(actor.organization_id, scenario_id, revision)
    return Response(status_code=204)


class WeeklyScheduleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    schedule: dict[str, list[Annotated[int, Field(strict=True, ge=0, le=6)]]] = Field(max_length=MAX_ORDERS)


@router.post("/{scenario_id}/weekly-schedule")
def set_weekly_schedule(scenario_id: str, body: WeeklyScheduleUpdate,
                        actor: Principal = Depends(principal)):
    return planning.set_weekly_schedule(actor.organization_id, scenario_id, body.revision, body.schedule)


@router.get("/{scenario_id}/delivery-preview")
def delivery_preview(scenario_id: str, delivery_date: date, revision: int = Query(ge=1),
                     actor: Principal = Depends(principal)):
    return planning.preview_delivery_date(actor.organization_id, scenario_id, revision, delivery_date)
