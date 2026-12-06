"""Metas de ahorro programado (CU-N2): creación, aportes con reserva de saldo y liberación."""

from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.api.v1.deps import get_current_socio, get_current_user, get_db
from app.core.bitacora import registrar_accion
from app.models.models import CuentaAhorro, MetaAhorro, MetaAhorroAporte, Socio, Usuario
from app.services.suscripciones import require_feature

router = APIRouter()


class MetaAhorroCreate(BaseModel):
    cuenta_ahorro_id: int = Field(..., ge=1)
    nombre: str = Field(..., min_length=2, max_length=120)
    categoria: Literal["CAPITAL_TRABAJO", "EMERGENCIA", "EDUCACION", "VIVIENDA", "OTRO"] = "OTRO"
    monto_objetivo: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    aporte_periodico: Decimal = Field(Decimal("0.00"), ge=0, max_digits=12, decimal_places=2)
    frecuencia: Literal["SEMANAL", "MENSUAL"] = "MENSUAL"
    fecha_objetivo: date


class MetaAporteIn(BaseModel):
    monto: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    observacion: str | None = Field(None, max_length=255)


def _serialize_meta(meta: MetaAhorro) -> dict:
    objetivo = Decimal(str(meta.monto_objetivo or 0))
    actual = Decimal(str(meta.monto_actual or 0))
    progreso = float(min(Decimal("100"), (actual / objetivo * Decimal("100")))) if objetivo > 0 else 0.0
    faltante = max(Decimal("0.00"), objetivo - actual)
    dias_restantes = (meta.fecha_objetivo - date.today()).days if meta.fecha_objetivo else 0
    return {
        "id": meta.id,
        "cuenta_ahorro_id": meta.cuenta_ahorro_id,
        "cuenta_numero": meta.cuenta_ahorro.numero if meta.cuenta_ahorro else None,
        "moneda_codigo": meta.cuenta_ahorro.moneda.codigo_iso if meta.cuenta_ahorro and meta.cuenta_ahorro.moneda else "BOB",
        "nombre": meta.nombre,
        "categoria": meta.categoria,
        "monto_objetivo": f"{objetivo:.2f}",
        "monto_actual": f"{actual:.2f}",
        "monto_faltante": f"{faltante:.2f}",
        "progreso_pct": round(progreso, 1),
        "aporte_periodico": f"{Decimal(str(meta.aporte_periodico or 0)):.2f}",
        "frecuencia": meta.frecuencia,
        "fecha_objetivo": meta.fecha_objetivo.isoformat(),
        "dias_restantes": dias_restantes,
        "estado": meta.estado,
        "fecha_creacion": meta.fecha_creacion.isoformat() if meta.fecha_creacion else None,
        "aportes": [
            {
                "id": a.id,
                "monto": f"{Decimal(str(a.monto)):.2f}",
                "observacion": a.observacion,
                "fecha_aporte": a.fecha_aporte.isoformat() if a.fecha_aporte else None,
            }
            for a in (meta.aportes or [])
        ],
    }


@router.get("/metas-ahorro", summary="Listar metas de ahorro del socio")
def listar_metas_ahorro(
    socio: Socio = Depends(get_current_socio),
    db: Session = Depends(get_db),
    _feature: Usuario = Depends(require_feature("banca_movil")),
):
    metas = (
        db.execute(
            select(MetaAhorro)
            .options(
                joinedload(MetaAhorro.cuenta_ahorro).joinedload(CuentaAhorro.moneda),
                selectinload(MetaAhorro.aportes),
            )
            .where(MetaAhorro.socio_id == socio.id)
            .order_by(MetaAhorro.fecha_creacion.desc(), MetaAhorro.id.desc())
        )
        .unique()
        .scalars()
        .all()
    )
    return [_serialize_meta(m) for m in metas]


@router.post("/metas-ahorro", status_code=status.HTTP_201_CREATED, summary="Crear meta de ahorro programado")
def crear_meta_ahorro(
    body: MetaAhorroCreate,
    request: Request,
    usuario: Usuario = Depends(get_current_user),
    socio: Socio = Depends(get_current_socio),
    db: Session = Depends(get_db),
    _feature: Usuario = Depends(require_feature("banca_movil")),
):
    if body.fecha_objetivo <= date.today():
        raise HTTPException(status_code=400, detail="La fecha objetivo debe ser posterior a hoy")
    cuenta = db.execute(
        select(CuentaAhorro)
        .options(joinedload(CuentaAhorro.moneda))
        .where(
            CuentaAhorro.id == body.cuenta_ahorro_id,
            CuentaAhorro.socio_id == socio.id,
        )
    ).scalar_one_or_none()
    if cuenta is None or cuenta.estado != "ACTIVA":
        raise HTTPException(status_code=400, detail="La cuenta de ahorro no es válida o no está activa")

    meta = MetaAhorro(
        cooperativa_id=socio.cooperativa_id,
        socio_id=socio.id,
        cuenta_ahorro_id=cuenta.id,
        nombre=body.nombre.strip(),
        categoria=body.categoria,
        monto_objetivo=body.monto_objetivo,
        monto_actual=Decimal("0.00"),
        aporte_periodico=body.aporte_periodico,
        frecuencia=body.frecuencia,
        fecha_objetivo=body.fecha_objetivo,
        estado="ACTIVA",
    )
    db.add(meta)
    db.flush()
    registrar_accion(
        db,
        accion="CREAR_META_AHORRO",
        modulo="AHORROS",
        usuario_id=usuario.id,
        cooperativa_id=socio.cooperativa_id,
        descripcion=f"Meta de ahorro '{meta.nombre}' creada por {meta.monto_objetivo}",
        request=request,
    )
    db.commit()
    db.refresh(meta)
    return _serialize_meta(meta)


@router.post("/metas-ahorro/{meta_id}/aportar", summary="Realizar aporte hacia la meta reservando saldo")
def aportar_meta_ahorro(
    meta_id: int,
    body: MetaAporteIn,
    request: Request,
    usuario: Usuario = Depends(get_current_user),
    socio: Socio = Depends(get_current_socio),
    db: Session = Depends(get_db),
    _feature: Usuario = Depends(require_feature("banca_movil")),
):
    meta = db.execute(
        select(MetaAhorro)
        .where(MetaAhorro.id == meta_id, MetaAhorro.socio_id == socio.id)
        .with_for_update()
    ).scalar_one_or_none()
    if meta is None:
        raise HTTPException(status_code=404, detail="Meta de ahorro no encontrada")
    if meta.estado != "ACTIVA":
        raise HTTPException(status_code=409, detail="Solo se puede aportar a una meta ACTIVA")

    cuenta = db.execute(
        select(CuentaAhorro)
        .options(joinedload(CuentaAhorro.moneda))
        .where(CuentaAhorro.id == meta.cuenta_ahorro_id, CuentaAhorro.socio_id == socio.id)
        .with_for_update()
    ).scalar_one_or_none()
    if cuenta is None or cuenta.estado != "ACTIVA":
        raise HTTPException(status_code=400, detail="La cuenta vinculada no está activa")
    if body.monto > cuenta.saldo_disponible:
        raise HTTPException(status_code=400, detail="Saldo disponible insuficiente en la cuenta")

    cuenta.saldo_disponible = cuenta.saldo_disponible - body.monto
    cuenta.saldo_bloqueado = cuenta.saldo_bloqueado + body.monto
    meta.monto_actual = meta.monto_actual + body.monto
    if meta.monto_actual >= meta.monto_objetivo:
        meta.estado = "COMPLETADA"

    aporte = MetaAhorroAporte(
        meta_id=meta.id,
        cooperativa_id=socio.cooperativa_id,
        socio_id=socio.id,
        cuenta_ahorro_id=cuenta.id,
        monto=body.monto,
        observacion=body.observacion.strip() if body.observacion else "Aporte programado",
    )
    db.add(aporte)
    registrar_accion(
        db,
        accion="APORTAR_META_AHORRO",
        modulo="AHORROS",
        usuario_id=usuario.id,
        cooperativa_id=socio.cooperativa_id,
        descripcion=f"Aporte de {body.monto} a meta '{meta.nombre}' (estado={meta.estado})",
        request=request,
    )
    db.commit()

    meta_out = (
        db.execute(
            select(MetaAhorro)
            .options(
                joinedload(MetaAhorro.cuenta_ahorro).joinedload(CuentaAhorro.moneda),
                selectinload(MetaAhorro.aportes),
            )
            .where(MetaAhorro.id == meta.id)
        )
        .unique()
        .scalar_one()
    )
    return _serialize_meta(meta_out)


@router.post("/metas-ahorro/{meta_id}/liberar", summary="Liberar fondos reservados al cancelar o cerrar meta")
def liberar_meta_ahorro(
    meta_id: int,
    request: Request,
    usuario: Usuario = Depends(get_current_user),
    socio: Socio = Depends(get_current_socio),
    db: Session = Depends(get_db),
    _feature: Usuario = Depends(require_feature("banca_movil")),
):
    meta = db.execute(
        select(MetaAhorro)
        .where(MetaAhorro.id == meta_id, MetaAhorro.socio_id == socio.id)
        .with_for_update()
    ).scalar_one_or_none()
    if meta is None:
        raise HTTPException(status_code=404, detail="Meta de ahorro no encontrada")
    if meta.estado == "CANCELADA":
        raise HTTPException(status_code=409, detail="La meta ya fue cancelada o liberada")

    cuenta = db.execute(
        select(CuentaAhorro)
        .where(CuentaAhorro.id == meta.cuenta_ahorro_id, CuentaAhorro.socio_id == socio.id)
        .with_for_update()
    ).scalar_one_or_none()
    if cuenta is None:
        raise HTTPException(status_code=404, detail="Cuenta vinculada no encontrada")

    monto_a_liberar = min(Decimal(str(meta.monto_actual or 0)), Decimal(str(cuenta.saldo_bloqueado or 0)))
    cuenta.saldo_bloqueado = cuenta.saldo_bloqueado - monto_a_liberar
    cuenta.saldo_disponible = cuenta.saldo_disponible + monto_a_liberar
    meta.monto_actual = Decimal("0.00")
    if meta.estado == "ACTIVA":
        meta.estado = "CANCELADA"

    registrar_accion(
        db,
        accion="LIBERAR_META_AHORRO",
        modulo="AHORROS",
        usuario_id=usuario.id,
        cooperativa_id=socio.cooperativa_id,
        descripcion=f"Liberados {monto_a_liberar} de meta '{meta.nombre}' a saldo disponible",
        request=request,
    )
    db.commit()

    meta_out = (
        db.execute(
            select(MetaAhorro)
            .options(
                joinedload(MetaAhorro.cuenta_ahorro).joinedload(CuentaAhorro.moneda),
                selectinload(MetaAhorro.aportes),
            )
            .where(MetaAhorro.id == meta.id)
        )
        .unique()
        .scalar_one()
    )
    return _serialize_meta(meta_out)
