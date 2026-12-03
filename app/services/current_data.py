"""Filter daily views without deleting historical dependencies or audit records."""

from sqlalchemy import select

from app.transition_models import ArchivedInventoryOperation, RetiredCatalogEntry


def current_operation(column):
    return column.not_in(select(ArchivedInventoryOperation.operation_id))


def current_catalog(model, kind):
    return model.id.not_in(
        select(RetiredCatalogEntry.object_id).where(RetiredCatalogEntry.kind == kind)
    )


def assert_current_history(session, operation_id):
    from app.models import Movement
    from app.services.numbers import DomainError

    archived = session.get(ArchivedInventoryOperation, operation_id)
    retired = session.scalar(
        select(Movement.id)
        .where(
            Movement.operation_id == operation_id,
            Movement.ingredient_id.in_(
                select(RetiredCatalogEntry.object_id).where(
                    RetiredCatalogEntry.kind == "ingredient"
                )
            ),
        )
        .limit(1)
    )
    if archived or retired:
        raise DomainError(
            "Este registro pertenece al inventario anterior y se conserva como historial. Registra cualquier corrección en el inventario vigente."
        )
