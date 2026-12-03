"""Atomic physical-count transition with immutable protected operational history."""

import hashlib
import json
import uuid
from collections import Counter
from decimal import Decimal

from sqlalchemy import func, select, text

from app.commerce_models import MenuItem, Sale, SaleCancellation, SaleIngredientSnapshot, SaleItem
from app.delivery_models import ReceiptDraft
from app.inventory_review import normalized, rows_digest
from app.models import (
    Allocation,
    AuditLog,
    Category,
    Ingredient,
    Lot,
    Movement,
    Operation,
    Presentation,
    Supplier,
    Unit,
    User,
    utcnow,
)
from app.services.inventory import _claim, _run, consume_fifo
from app.services.numbers import DomainError, cost_value, decimal_value
from app.transition_models import (
    ArchivedInventoryOperation,
    InventoryTransition,
    RetiredCatalogEntry,
)


def manifest_digest(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def protected_history(session, user_id):
    ops = list(session.scalars(select(Operation).where(Operation.user_id == user_id)))
    moves = list(
        session.scalars(select(Movement).where(Movement.operation_id.in_([o.id for o in ops])))
    )
    allocations = list(
        session.scalars(select(Allocation).where(Allocation.movement_id.in_([m.id for m in moves])))
    )
    sales = list(session.scalars(select(Sale).where(Sale.user_id == user_id)))
    lines = list(
        session.scalars(select(SaleItem).where(SaleItem.sale_id.in_([s.id for s in sales])))
    )
    snapshots = list(
        session.scalars(
            select(SaleIngredientSnapshot).where(
                SaleIngredientSnapshot.sale_item_id.in_([i.id for i in lines])
            )
        )
    )
    cancellations = list(
        session.scalars(select(SaleCancellation).where(SaleCancellation.user_id == user_id))
    )
    values = dict(
        operations=ops,
        movements=moves,
        allocations=allocations,
        sales=sales,
        sale_items=lines,
        snapshots=snapshots,
        cancellations=cancellations,
    )
    return dict(
        counts={k: len(v) for k, v in values.items()},
        fingerprints={k: rows_digest(v) for k, v in values.items()},
    )


def apply_transition(data, protected_name):
    digest = manifest_digest(data)
    try:
        transition_id = uuid.UUID(data["key"])
        actor_id = int(data["actor_id"])
        protected_id = int(data["protected_user_id"])
        source = data["source_sha256"]
        if len(source) != 64 or any(c not in "0123456789abcdef" for c in source):
            raise ValueError()
        records = data["records"]
        if not isinstance(records, list) or not 1 <= len(records) <= 2000:
            raise ValueError()
        seen = set()
        for r in records:
            if (
                not isinstance(r, dict)
                or not isinstance(r.get("name"), str)
                or not 1 <= len(r["name"]) <= 150
            ):
                raise ValueError()
            if normalized(r["name"]) in seen:
                raise DomainError("Hay nombres duplicados en el manifiesto.")
            seen.add(normalized(r["name"]))
            decimal_value(r["quantity"])
            if Decimal(r["quantity"]) < 0:
                raise ValueError()
            if r["unit_cost"] is not None:
                cost_value(Decimal(r["unit_cost"]))
            if r["unit"] not in {"kg", "g", "lt", "pz", "ord", "paq", "caja"}:
                raise ValueError()
            if not r["category"] or len(r["category"]) > 100:
                raise ValueError()
    except (KeyError, ValueError, TypeError):
        raise DomainError("El manifiesto de inventario no es válido.") from None

    def execute(session):
        session.execute(text("SELECT pg_advisory_xact_lock(7005001)"))
        previous = session.get(InventoryTransition, transition_id)
        if previous:
            if previous.manifest_sha256 != digest:
                raise DomainError("La referencia corresponde a otro contenido.")
            return previous.result
        if session.scalar(select(InventoryTransition.id).limit(1)):
            raise DomainError(
                "Ya existe una transición de inventario real. No se reemplaza otra vez automáticamente."
            )
        # Claims precede ingredient locks in regular inventory services too.
        session.execute(
            text(
                "LOCK TABLE inventory_operations, menu_items, ingredients, inventory_lots, inventory_movements, inventory_movement_allocations, sales IN EXCLUSIVE MODE"
            )
        )
        actor = session.get(User, actor_id)
        protected = session.get(User, protected_id)
        if not actor or not actor.active or actor.role != "admin" or actor_id == protected_id:
            raise DomainError(
                "Se requiere un administrador distinto del usuario protegido para documentar la carga."
            )
        if not protected or normalized(protected.name) != normalized(protected_name):
            raise DomainError("La identidad protegida no coincide. No se aplicó la carga.")
        before = protected_history(session, protected_id)
        old = list(session.scalars(select(Ingredient).order_by(Ingredient.id)))
        old_ops = list(session.scalars(select(Operation)))
        old_categories = list(session.scalars(select(Category)))
        old_suppliers = list(session.scalars(select(Supplier)))
        old_presentations = list(session.scalars(select(Presentation)))
        old_menu = list(session.scalars(select(MenuItem)))
        lots = list(
            session.scalars(select(Lot).order_by(Lot.ingredient_id, Lot.received_at, Lot.id))
        )
        ledger = InventoryTransition(
            id=transition_id,
            source_sha256=source,
            manifest_sha256=digest,
            actor_id=actor_id,
            protected_user_id=protected_id,
            previous_state=dict(
                protected=before,
                ingredients=[dict(id=i.id, active=i.active) for i in old],
                lots=[dict(id=lot.id, remaining=str(lot.remaining_quantity)) for lot in lots],
                operation_ids=[str(o.id) for o in old_ops],
            ),
            result={},
        )
        session.add(ledger)
        session.flush()

        def retire(kind, items):
            for item in items:
                session.add(
                    RetiredCatalogEntry(kind=kind, object_id=item.id, transition_id=transition_id)
                )

        retire("ingredient", old)
        retire("category", old_categories)
        retire("presentation", old_presentations)
        retire("menu_item", old_menu)
        archive = [o for o in old_ops if o.user_id != protected_id]
        for o in archive:
            session.add(ArchivedInventoryOperation(operation_id=o.id, transition_id=transition_id))
        totals = {}
        for lot in lots:
            totals[lot.ingredient_id] = (
                totals.get(lot.ingredient_id, Decimal("0")) + lot.remaining_quantity
            )
        totals = {k: v for k, v in totals.items() if v > 0}
        if totals:
            clear_id, _ = _claim(
                session,
                uuid.uuid5(transition_id, "retire-balances"),
                "adjustment",
                dict(source=source),
                actor_id,
                "Retiro documentado del inventario anterior por carga de conteo físico",
            )
            consume_fifo(session, clear_id, totals, eligibility="all", lock=False)
            session.add(
                ArchivedInventoryOperation(operation_id=clear_id, transition_id=transition_id)
            )
        for i in old:
            i.active = False
        for item in old_menu:
            item.active = False
        for supplier in old_suppliers:
            supplier.active = False
        for draft in session.scalars(
            select(ReceiptDraft).where(
                ReceiptDraft.status == "draft", ReceiptDraft.user_id != protected_id
            )
        ):
            draft.status = "discarded"
        units = {u.symbol.casefold(): u for u in session.scalars(select(Unit))}
        specs = {
            "kg": ("Kilogramo", "mass", "1000"),
            "g": ("Gramo", "mass", "1"),
            "lt": ("Litro", "volume", "1000"),
            "pz": ("Pieza", "count", "1"),
            "ord": ("Orden", "count", "1"),
            "paq": ("Paquete", "count", "1"),
            "caja": ("Caja", "count", "1"),
        }
        suppliers = {normalized(s.name): s for s in old_suppliers}
        categories = {}
        new = []
        used_suppliers = set()
        for r in records:
            unit = (
                units.get(r["unit"])
                or (units.get("l") if r["unit"] == "lt" else None)
                or (units.get("pza") if r["unit"] == "pz" else None)
            )
            if unit is None:
                name, dimension, factor = specs[r["unit"]]
                unit = Unit(
                    symbol=r["unit"], name=name, dimension=dimension, factor=Decimal(factor)
                )
                session.add(unit)
                session.flush()
                units[r["unit"]] = unit
            if r["category"] not in categories:
                c = Category(name=r["category"])
                session.add(c)
                session.flush()
                categories[r["category"]] = c
            supplier = None
            if r.get("supplier"):
                k = normalized(r["supplier"])
                supplier = suppliers.get(k)
                if supplier is None:
                    supplier = Supplier(name=r["supplier"], active=True)
                    session.add(supplier)
                    session.flush()
                    suppliers[k] = supplier
                supplier.active = True
                used_suppliers.add(supplier.id)
            description = f"Ubicación: {r['area']}; {r['sheet']}, fila {r['row']}. Conteo del documento de octubre aplicado como saldo vigente."
            if r.get("location"):
                description += " Estante: " + r["location"]
            item = Ingredient(
                name=r["name"],
                code=f"REAL-{source[:8]}-{r['area']}-{r['row']}",
                description=description,
                category_id=categories[r["category"]].id,
                unit_id=unit.id,
                supplier_id=supplier.id if supplier else None,
                minimum=Decimal("0"),
                maximum=None,
                reference_cost=None if r["unit_cost"] is None else Decimal(r["unit_cost"]),
                active=True,
                updated_by=actor_id,
            )
            session.add(item)
            new.append((item, r))
        for s in old_suppliers:
            if s.id not in used_suppliers:
                retire("supplier", [s])
        session.flush()
        ops = {}
        allocations = []
        for item, r in new:
            q = Decimal(r["quantity"])
            cost = None if r["unit_cost"] is None else Decimal(r["unit_cost"])
            if q == 0:
                continue
            if r["area"] not in ops:
                op_id, _ = _claim(
                    session,
                    uuid.uuid5(transition_id, "opening-" + r["area"]),
                    "opening",
                    dict(source=source, area=r["area"]),
                    actor_id,
                    "Conteo físico de octubre aplicado como saldo actual, sin reconstruir compras ni caducidades",
                )
                ops[r["area"]] = op_id
            op_id = ops[r["area"]]
            lot = Lot(
                ingredient_id=item.id,
                operation_id=op_id,
                code=f"CONTEO-{r['area']}-{r['row']}",
                source="opening",
                original_quantity=q,
                remaining_quantity=q,
                unit_cost=cost,
                received_at=utcnow(),
                expires_on=None,
            )
            movement = Movement(
                ingredient_id=item.id,
                operation_id=op_id,
                quantity=q,
                cost=None if cost is None else cost_value(q * cost),
            )
            session.add_all([lot, movement])
            session.flush()
            allocations.append(
                Allocation(movement_id=movement.id, lot_id=lot.id, quantity=q, unit_cost=cost)
            )
        session.add_all(allocations)
        session.flush()
        after = protected_history(session, protected_id)
        if before != after:
            raise DomainError(
                "La protección de movimientos no coincide. Se revierte toda la carga."
            )
        # Compare every imported physical count to the persisted lots before commit.
        actual = dict(
            session.execute(
                select(Lot.ingredient_id, func.sum(Lot.remaining_quantity)).group_by(
                    Lot.ingredient_id
                )
            ).all()
        )
        if any(actual.get(item.id, Decimal("0")) != Decimal(r["quantity"]) for item, r in new):
            raise DomainError("No coincide el conteo final. Se revierte la carga.")
        result = dict(
            transition_id=str(transition_id),
            source_sha256=source,
            imported=len(new),
            by_area=dict(Counter(r["area"] for _, r in new)),
            pending=data.get("pending", []),
            archived_operations=len(archive),
            protected=after,
            opening_operations=[str(x) for x in ops.values()],
        )
        ledger.result = result
        session.add(
            AuditLog(
                user_id=actor_id,
                action="inventory.real_transition",
                detail=f"{transition_id}; {len(new)} insumos; autorización de mantenimiento; historial protegido verificado",
            )
        )
        return result

    return _run(execute)
