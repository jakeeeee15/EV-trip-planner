import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from ev_data import EvList
from planner import USER_AGENT, plan_ev_trip, search_locations

app = FastAPI(title="EV Route & Pitstop Planner")
templates = Jinja2Templates(directory="templates")
ev_db = EvList()


class ConfirmedLocation(BaseModel):
    label: str
    lat: float
    lon: float


class TripRequest(BaseModel):
    car_model: str
    source: str
    destination: str
    source_coords: ConfirmedLocation | None = None
    destination_coords: ConfirmedLocation | None = None
    start_soc_pct: int = Field(default=80, ge=10, le=100)
    target_soc_pct: int = Field(default=85, ge=50, le=100)
    prefer_food: bool = True


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"models": ev_db.get_all_models()},
    )


@app.get("/api/ev-details")
async def get_ev_details(car: str):
    ev_range = ev_db.get_range(car)
    ev_connector = ev_db.get_connector(car)
    if ev_range is None or ev_connector is None:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    return {
        "model": car,
        "range_km": ev_range,
        "connector": ev_connector,
    }


@app.get("/api/locations")
async def autocomplete_locations(q: str = Query(..., min_length=2)):
    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": USER_AGENT}) as client:
        try:
            matches = await search_locations(client, q.strip(), limit=6)
            return {"results": matches}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Location lookup failed: {exc}")


@app.post("/api/plan-trip")
async def api_plan_trip(payload: TripRequest):
    ev_range = ev_db.get_range(payload.car_model)
    if ev_range is None:
        raise HTTPException(status_code=400, detail="Select a valid EV model")

    try:
        result = await plan_ev_trip(
            source=payload.source,
            destination=payload.destination,
            car_model=payload.car_model,
            nominal_range_km=ev_range,
            supports_dc=ev_db.supports_dc(payload.car_model),
            start_soc_pct=payload.start_soc_pct,
            target_soc_pct=payload.target_soc_pct,
            prefer_food=payload.prefer_food,
            source_coords=payload.source_coords.model_dump() if payload.source_coords else None,
            destination_coords=payload.destination_coords.model_dump() if payload.destination_coords else None,
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Routing service error: {exc}")
