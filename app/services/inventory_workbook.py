"""Extract physical counts; workbook text is data and is never executed."""

import hashlib
import io
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from openpyxl import load_workbook

from app.services.numbers import DomainError

ALIASES = {
    "lt": "lt",
    "l": "lt",
    "kg": "kg",
    "gr": "g",
    "g": "g",
    "pz": "pz",
    "pza": "pz",
    "pzas": "pz",
    "ord": "ord",
    "ordenes": "ord",
    "paq": "paq",
    "paquetes": "paq",
    "cajas": "caja",
}
AREAS = {
    "central": "Central",
    "kitchen": "Cocina",
    "prepared": "Subrecetas cocina",
    "bar_store": "Almacén bar",
    "bar_counter": "Barra",
}


def quantity(value, optional=False):
    if value is None or str(value).strip() == "":
        if optional:
            return None
        raise DomainError("Conteo físico vacío")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise ValueError()
        return number.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise DomainError("Valor negativo o no numérico") from None


def prepare_counts(content):
    if len(content) > 2 * 1024 * 1024:
        raise DomainError("El libro excede 2 MB.")
    book = load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
    records = []
    pending = []

    def add(sheet, row, area, name, unit, count, cost, category, supplier=None, location=None):
        name = " ".join(str(name or "").split())
        if not name:
            return
        try:
            canonical = ALIASES.get(str(unit or "").strip().casefold().rstrip("."))
            if not canonical:
                raise DomainError("Unidad ausente o no reconocida")
            count = quantity(count)
            cost = quantity(cost, optional=True)
            label = name + " · " + AREAS[area]
            if len(label) > 150:
                raise DomainError("Nombre demasiado largo")
            records.append(
                dict(
                    sheet=sheet,
                    row=row,
                    area=area,
                    name=label,
                    original_name=name,
                    unit=canonical,
                    quantity=str(count),
                    unit_cost=str(cost) if cost is not None else None,
                    category=AREAS[area] + " · " + str(category or "Insumos").strip(),
                    supplier=str(supplier).strip() if supplier else None,
                    location=str(location or "").strip(),
                )
            )
        except DomainError as error:
            pending.append(
                dict(
                    sheet=sheet,
                    row=row,
                    area=area,
                    name=name,
                    error=str(error),
                    unit=str(unit or ""),
                    quantity=str(count) if count is not None else None,
                )
            )

    try:
        for name in [
            "Inventario",
            "Inventario Cocina 31 Oct",
            "Inv. Almacén Bar",
            "Costeo Inv Bar 1 OCT",
        ]:
            if name not in book.sheetnames:
                raise DomainError("Falta una hoja requerida.")
        ws = book["Inventario"]
        for row, c in enumerate(ws.iter_rows(min_row=4, max_col=13, values_only=True), 4):
            if c[0]:
                add(ws.title, row, "central", c[0], c[6], c[11], c[4], c[2], c[3], c[1])
        ws = book["Inventario Cocina 31 Oct"]
        area = "kitchen"
        for row, c in enumerate(ws.iter_rows(min_row=2, max_col=5, values_only=True), 2):
            if str(c[0] or "").strip().upper() == "SUBRECETAS":
                area = "prepared"
                continue
            if c[0]:
                add(
                    ws.title,
                    row,
                    area,
                    c[0],
                    c[2],
                    c[3],
                    c[1],
                    "Preparaciones" if area == "prepared" else "Insumos",
                )
        ws = book["Inv. Almacén Bar"]
        for row, c in enumerate(ws.iter_rows(min_row=4, max_col=14, values_only=True), 4):
            if c[0]:
                add(ws.title, row, "bar_store", c[0], c[7], c[12], c[5], c[3], c[4], c[2])
        ws = book["Costeo Inv Bar 1 OCT"]
        for row, c in enumerate(
            ws.iter_rows(min_row=4, max_row=118, max_col=8, values_only=True), 4
        ):
            if c[1] and any(v is not None for v in c[2:7]):
                # Cached cost = quantity in litres * price per litre (column G).
                add(ws.title, row, "bar_counter", c[1], "lt", c[4], c[6], "Bebidas por volumen")
        for row, c in enumerate(ws.iter_rows(min_row=124, max_col=6, values_only=True), 124):
            if c[1] and (c[2] is not None or c[4] is not None):
                add(ws.title, row, "bar_counter", c[1], "pz", c[2], c[4], "Bebidas por pieza")
        # Two rows must never silently overwrite one another.
        seen = set()
        clean = []
        for r in records:
            k = r["name"].casefold()
            if k in seen:
                pending.append(
                    dict(
                        sheet=r["sheet"],
                        row=r["row"],
                        area=r["area"],
                        name=r["original_name"],
                        error="Nombre duplicado en la misma ubicación",
                    )
                )
            else:
                seen.add(k)
                clean.append(r)
        return dict(
            source_sha256=hashlib.sha256(content).hexdigest(), records=clean, pending=pending
        )
    finally:
        book.close()
