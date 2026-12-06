"""Cola digital / Reserva de turnos con ticket QR (CU-N3)."""

import json
from datetime import date, datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.api.v1.deps import get_current_socio, get_current_user, get_db
from app.core.bitacora import registrar_accion
from app.models.models import Socio, TurnoAtencion, Usuario

router = APIRouter()
socio_router = APIRouter()

ROLES_ATENCION = {"CAJERO", "OFICIAL_CREDITO", "ADMINISTRADOR", "ASESOR_CREDITO"}


class TurnoCreate(BaseModel):
    area: Literal["CAJA", "OFICIAL_CREDITO"] = "CAJA"
    motivo: str = Field(..., min_length=2, max_length=200)


class LlamarSiguienteIn(BaseModel):
    area: Literal["CAJA", "OFICIAL_CREDITO"] = "CAJA"
    ventanilla: str = Field("Ventanilla 1", min_length=1, max_length=40)


def _posicion_en_cola(db: Session, turno: TurnoAtencion) -> int:
    if turno.estado != "EN_ESPERA":
        return 0
    return int(
        db.execute(
            select(func.count(TurnoAtencion.id)).where(
                TurnoAtencion.cooperativa_id == turno.cooperativa_id,
                TurnoAtencion.area == turno.area,
                TurnoAtencion.fecha_dia == turno.fecha_dia,
                TurnoAtencion.estado == "EN_ESPERA",
                TurnoAtencion.id < turno.id,
            )
        ).scalar_one()
    )


def _serialize_turno(db: Session, turno: TurnoAtencion) -> dict:
    socio_nombre = None
    if turno.socio is not None:
        socio_nombre = f"{turno.socio.nombre} {turno.socio.apellido}".strip()
    qr_payload = json.dumps(
        {
            "tipo": "NEXACOOP_TURNO_QR",
            "turno_id": turno.id,
            "ticket": turno.codigo_ticket,
            "area": turno.area,
            "cooperativa_id": turno.cooperativa_id,
        },
        ensure_ascii=False,
    )
    return {
        "id": turno.id,
        "codigo_ticket": turno.codigo_ticket,
        "area": turno.area,
        "motivo": turno.motivo,
        "estado": turno.estado,
        "ventanilla": turno.ventanilla,
        "socio_id": turno.socio_id,
        "socio_nombre": socio_nombre,
        "posicion_en_cola": _posicion_en_cola(db, turno),
        "qr_payload": qr_payload,
        "fecha_dia": turno.fecha_dia.isoformat() if turno.fecha_dia else None,
        "fecha_emision": turno.fecha_emision.isoformat() if turno.fecha_emision else None,
        "fecha_llamado": turno.fecha_llamado.isoformat() if turno.fecha_llamado else None,
        "fecha_fin": turno.fecha_fin.isoformat() if turno.fecha_fin else None,
    }


def _validar_staff_turnos(usuario: Usuario) -> int:
    if usuario.rol is None or usuario.rol.nombre not in ROLES_ATENCION:
        raise HTTPException(status_code=403, detail="Operación reservada al personal de atención")
    if usuario.cooperativa_id is None:
        raise HTTPException(status_code=403, detail="El usuario no pertenece a una cooperativa")
    return usuario.cooperativa_id


@socio_router.post("/turnos", status_code=status.HTTP_201_CREATED, summary="Reservar turno digital con QR")
def reservar_turno_socio(
    body: TurnoCreate,
    request: Request,
    usuario: Usuario = Depends(get_current_user),
    socio: Socio = Depends(get_current_socio),
    db: Session = Depends(get_db),
):
    today = date.today()
    activo = db.execute(
        select(TurnoAtencion.id).where(
            TurnoAtencion.socio_id == socio.id,
            TurnoAtencion.area == body.area,
            TurnoAtencion.fecha_dia == today,
            TurnoAtencion.estado.in_(("EN_ESPERA", "EN_ATENCION")),
        )
    ).scalar_one_or_none()
    if activo is not None:
        raise HTTPException(status_code=409, detail="Ya tienes un turno activo para esta área hoy")

    count_area = db.execute(
        select(func.count(TurnoAtencion.id)).where(
            TurnoAtencion.cooperativa_id == socio.cooperativa_id,
            TurnoAtencion.area == body.area,
            TurnoAtencion.fecha_dia == today,
        )
    ).scalar_one()
    prefix = "C" if body.area == "CAJA" else "O"
    codigo = f"{prefix}-{int(count_area) + 1:03d}"

    turno = TurnoAtencion(
        cooperativa_id=socio.cooperativa_id,
        socio_id=socio.id,
        usuario_id=usuario.id,
        codigo_ticket=codigo,
        area=body.area,
        motivo=body.motivo.strip(),
        estado="EN_ESPERA",
        fecha_dia=today,
    )
    db.add(turno)
    db.flush()
    registrar_accion(
        db,
        accion="RESERVAR_TURNO",
        modulo="TURNOS",
        usuario_id=usuario.id,
        cooperativa_id=socio.cooperativa_id,
        descripcion=f"Turno {codigo} reservado en {body.area}",
        request=request,
    )
    db.commit()
    db.refresh(turno)
    turno = db.execute(
        select(TurnoAtencion).options(joinedload(TurnoAtencion.socio)).where(TurnoAtencion.id == turno.id)
    ).scalar_one()
    return _serialize_turno(db, turno)


@socio_router.get("/turnos", summary="Listar mis turnos de hoy y recientes")
def listar_turnos_socio(
    socio: Socio = Depends(get_current_socio),
    db: Session = Depends(get_db),
):
    turnos = db.execute(
        select(TurnoAtencion)
        .options(joinedload(TurnoAtencion.socio))
        .where(TurnoAtencion.socio_id == socio.id)
        .order_by(TurnoAtencion.fecha_emision.desc(), TurnoAtencion.id.desc())
        .limit(20)
    ).scalars().all()
    return [_serialize_turno(db, t) for t in turnos]


@socio_router.post("/turnos/{turno_id}/cancelar", summary="Cancelar un turno en espera")
def cancelar_turno_socio(
    turno_id: int,
    request: Request,
    usuario: Usuario = Depends(get_current_user),
    socio: Socio = Depends(get_current_socio),
    db: Session = Depends(get_db),
):
    turno = db.execute(
        select(TurnoAtencion)
        .options(joinedload(TurnoAtencion.socio))
        .where(TurnoAtencion.id == turno_id, TurnoAtencion.socio_id == socio.id)
        .with_for_update()
    ).scalar_one_or_none()
    if turno is None:
        raise HTTPException(status_code=404, detail="Turno no encontrado")
    if turno.estado != "EN_ESPERA":
        raise HTTPException(status_code=409, detail="Solo se pueden cancelar turnos en espera")

    turno.estado = "CANCELADO"
    turno.fecha_fin = datetime.now(timezone.utc)
    registrar_accion(
        db,
        accion="CANCELAR_TURNO",
        modulo="TURNOS",
        usuario_id=usuario.id,
        cooperativa_id=socio.cooperativa_id,
        descripcion=f"Turno {turno.codigo_ticket} cancelado por el socio",
        request=request,
    )
    db.commit()
    return _serialize_turno(db, turno)


@router.get("", summary="Listar cola de turnos del día (Staff)")
def listar_cola_turnos(
    area: str | None = Query(None),
    estado: str | None = Query(None),
    usuario: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    coop_id = _validar_staff_turnos(usuario)
    query = (
        select(TurnoAtencion)
        .options(joinedload(TurnoAtencion.socio))
        .where(
            TurnoAtencion.cooperativa_id == coop_id,
            TurnoAtencion.fecha_dia == date.today(),
        )
    )
    if area:
        query = query.where(TurnoAtencion.area == area)
    if estado:
        query = query.where(TurnoAtencion.estado == estado)
    turnos = db.execute(query.order_by(TurnoAtencion.id.asc())).scalars().all()
    return [_serialize_turno(db, t) for t in turnos]


@router.post("/llamar-siguiente", summary="Llamar al siguiente turno en espera")
def llamar_siguiente_turno(
    body: LlamarSiguienteIn,
    request: Request,
    usuario: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    coop_id = _validar_staff_turnos(usuario)
    siguiente = db.execute(
        select(TurnoAtencion)
        .options(joinedload(TurnoAtencion.socio))
        .where(
            TurnoAtencion.cooperativa_id == coop_id,
            TurnoAtencion.fecha_dia == date.today(),
            TurnoAtencion.area == body.area,
            TurnoAtencion.estado == "EN_ESPERA",
        )
        .order_by(TurnoAtencion.id.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    ).scalar_one_or_none()
    if siguiente is None:
        raise HTTPException(status_code=404, detail="No hay turnos en espera para esta área")

    siguiente.estado = "EN_ATENCION"
    siguiente.ventanilla = body.ventanilla.strip()
    siguiente.atendido_por_id = usuario.id
    siguiente.fecha_llamado = datetime.now(timezone.utc)
    registrar_accion(
        db,
        accion="LLAMAR_TURNO",
        modulo="TURNOS",
        usuario_id=usuario.id,
        cooperativa_id=coop_id,
        descripcion=f"Turno {siguiente.codigo_ticket} llamado en {siguiente.ventanilla}",
        request=request,
    )
    db.commit()
    return _serialize_turno(db, siguiente)


@router.post("/{turno_id}/finalizar", summary="Finalizar atención de un turno")
def finalizar_turno(
    turno_id: int,
    request: Request,
    usuario: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    coop_id = _validar_staff_turnos(usuario)
    turno = db.execute(
        select(TurnoAtencion)
        .options(joinedload(TurnoAtencion.socio))
        .where(TurnoAtencion.id == turno_id, TurnoAtencion.cooperativa_id == coop_id)
        .with_for_update()
    ).scalar_one_or_none()
    if turno is None:
        raise HTTPException(status_code=404, detail="Turno no encontrado")
    if turno.estado not in ("EN_ESPERA", "EN_ATENCION"):
        raise HTTPException(status_code=409, detail="El turno ya fue finalizado o cancelado")

    turno.estado = "ATENDIDO"
    turno.atendido_por_id = turno.atendido_por_id or usuario.id
    turno.fecha_fin = datetime.now(timezone.utc)
    registrar_accion(
        db,
        accion="FINALIZAR_TURNO",
        modulo="TURNOS",
        usuario_id=usuario.id,
        cooperativa_id=coop_id,
        descripcion=f"Turno {turno.codigo_ticket} finalizado",
        request=request,
    )
    db.commit()
    return _serialize_turno(db, turno)
