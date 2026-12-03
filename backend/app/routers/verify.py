from __future__ import annotations
from pydantic import BaseModel, Field
from fastapi import APIRouter
from app.db import db
from app.services.remap import (
    list_verify,
    refresh_verify,
    get_listen_mode,
    set_listen_mode,
)

router = APIRouter()


class WriteIn(BaseModel):
    lba: int = Field(ge=0)
    payload: str = ""


class ReadIn(BaseModel):
    lba: int = Field(ge=0)
    soft: bool = False


class ListenModeIn(BaseModel):
    mode: str


@router.get("/核读")
def verify_list():
    with db() as conn:
        return list_verify(conn)


@router.post("/核读/刷新")
def verify_refresh():
    with db() as conn:
        return refresh_verify(conn)


@router.get("/核读/听法")
def listen_mode_get():
    with db() as conn:
        return {"mode": get_listen_mode(conn)}


@router.post("/核读/听法")
def listen_mode_set(body: ListenModeIn):
    with db() as conn:
        return set_listen_mode(conn, body.mode)
