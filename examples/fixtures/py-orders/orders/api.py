from functools import cache
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Path as PathParam
from pydantic import BaseModel, Field, field_validator

from .domain import Line, State, TransitionError
from .pricing import PriceCache
from .store import OrderNotFound, OrderStore

OrderId = Annotated[int, PathParam(ge=1, le=2**63 - 1)]


class LineRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    qty: int = Field(gt=0, le=1_000_000)


class OrderRequest(BaseModel):
    lines: list[LineRequest] = Field(max_length=100, json_schema_extra={"minItems": 1})

    @field_validator("lines")
    @classmethod
    def require_lines(cls, lines: list[LineRequest]) -> list[LineRequest]:
        if not lines:
            raise ValueError("An order needs at least one line")
        return lines


class TransitionRequest(BaseModel):
    state: State


class PriceRequest(BaseModel):
    unit_price_cents: int = Field(ge=0, le=1_000_000_000)


class LineResponse(BaseModel):
    sku: str
    qty: int
    unit_price_cents: int


class OrderResponse(BaseModel):
    id: int
    state: State
    lines: list[LineResponse]
    total_cents: int


def create_app(database: str | Path = "orders.sqlite3") -> FastAPI:
    app = FastAPI(title="Orders", version="1.0.0")
    prices = PriceCache()

    @cache
    def store() -> OrderStore:
        return OrderStore(database)

    @app.post("/orders", status_code=201, responses={404: {"description": "Unknown SKU"}})
    def create_order(request: OrderRequest) -> OrderResponse:
        try:
            lines = tuple(Line(line.sku, line.qty, prices.get(line.sku)) for line in request.lines)
        except KeyError as error:
            raise HTTPException(404, f"Unknown SKU: {error.args[0]}") from error
        return OrderResponse.model_validate(store().place_order(lines), from_attributes=True)

    @app.get("/orders/{id}", responses={404: {"description": "Order not found"}})
    def get_order(id: OrderId) -> OrderResponse:
        try:
            order = store().get(id)
        except OrderNotFound as error:
            raise HTTPException(404, str(error)) from error
        return OrderResponse.model_validate(order, from_attributes=True)

    @app.post(
        "/orders/{id}/transition",
        responses={
            404: {"description": "Order not found"},
            409: {"description": "Invalid transition"},
        },
    )
    def transition_order(id: OrderId, request: TransitionRequest) -> OrderResponse:
        try:
            order = store().transition(id, request.state)
        except OrderNotFound as error:
            raise HTTPException(404, str(error)) from error
        except TransitionError as error:
            raise HTTPException(409, str(error)) from error
        return OrderResponse.model_validate(order, from_attributes=True)

    @app.put("/prices/{sku}", status_code=204)
    def update_price(
        sku: Annotated[str, PathParam(min_length=1, max_length=64)], request: PriceRequest
    ) -> None:
        prices.update(sku, request.unit_price_cents)

    return app


app = create_app()
