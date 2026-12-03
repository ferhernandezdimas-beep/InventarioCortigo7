"""Time-limited, read-only inventory review for an owner-authorized data transition.

Disabled unless an expiring capability is explicitly configured on the server.
No passwords, tokens, database connection strings or workbook contents are returned.
"""

import hashlib
import hmac
import json
import os
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal

from flask import Blueprint, jsonify, request
from sqlalchemy import func, select

from app.commerce_models import Sale
from app.extensions import csrf, db
from app.models import Allocation, Ingredient, Lot, Movement, Operation, User

bp = Blueprint("inventory_review", __name__, url_prefix="/api/maintenance/inventory-review")


def normalized(value):
    return " ".join(
        "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c))
        .casefold()
        .split()
    )


def capability():
    try:
        config = json.loads(os.environ.get("CORTIJO7_INVENTORY_REVIEW", "{}"))
        expiry = datetime.fromisoformat(config["expires_at"])
        if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
            return None
        expected = config["token_sha256"]
        if not isinstance(expected, str) or len(expected) != 64:
            return None
        return config
    except (KeyError, ValueError, TypeError):
        return None


def rows_digest(rows):
    records = [
        {column.name: str(getattr(row, column.name)) for column in row.__table__.columns}
        for row in rows
    ]
    records.sort(key=lambda record: json.dumps(record, sort_keys=True))
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


@bp.after_request
def private(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("")
def review():
    config = capability()
    if not config:
        return jsonify(error="not_found"), 404
    authorization = request.headers.get("Authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if (
        not token
        or len(token) > 256
        or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), config["token_sha256"]
        )
    ):
        return jsonify(error="unauthorized"), 401
    # All diagnostic queries see the same committed state; this transaction cannot write.
    db.session.execute(db.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    users = list(db.session.scalars(select(User).order_by(User.id)))
    selected = [u for u in users if normalized(u.name) == normalized(config["protected_name"])]
    protected_ids = {u.id for u in selected}
    operations = list(db.session.scalars(select(Operation).order_by(Operation.id)))
    protected = [op for op in operations if op.user_id in protected_ids]
    protected_op_ids = [op.id for op in protected]
    movements = list(
        db.session.scalars(select(Movement).where(Movement.operation_id.in_(protected_op_ids)))
    )
    allocations = list(
        db.session.scalars(
            select(Allocation).where(Allocation.movement_id.in_([m.id for m in movements]))
        )
    )
    physical = dict(
        db.session.execute(
            select(Lot.ingredient_id, func.sum(Lot.remaining_quantity)).group_by(Lot.ingredient_id)
        ).all()
    )
    sales = list(db.session.scalars(select(Sale)))
    return jsonify(
        source_sha256=config.get("source_sha256"),
        users=[
            dict(
                id=u.id,
                name=u.name,
                role=u.role,
                active=u.active,
                operations=sum(op.user_id == u.id for op in operations),
                sales=sum(s.user_id == u.id for s in sales),
            )
            for u in users
        ],
        protected=dict(
            user_ids=sorted(protected_ids),
            operations=len(protected),
            movements=len(movements),
            allocations=len(allocations),
            fingerprints=dict(
                operations=rows_digest(protected),
                movements=rows_digest(movements),
                allocations=rows_digest(allocations),
            ),
            ingredient_ids=sorted({m.ingredient_id for m in movements}),
        ),
        ingredients=[
            dict(
                id=i.id,
                name=i.name,
                unit=i.unit.symbol,
                unit_id=i.unit_id,
                category=i.category.name,
                active=i.active,
                code=i.code,
                physical=str(physical.get(i.id, Decimal("0"))),
            )
            for i in db.session.scalars(select(Ingredient).order_by(Ingredient.id))
        ],
        operations=[
            dict(
                id=str(op.id),
                key=str(op.idempotency_key),
                kind=op.kind,
                user_id=op.user_id,
                created_at=op.created_at.isoformat(),
                reason=op.reason,
                reference=op.reference,
                reverses_id=str(op.reverses_id) if op.reverses_id else None,
            )
            for op in operations
        ],
    )


@bp.post("/apply")
@csrf.exempt
def apply_counts():
    config = capability()
    if not config:
        return jsonify(error="not_found"), 404
    authorization = request.headers.get("Authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if (
        not token
        or len(token) > 256
        or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), config["token_sha256"]
        )
    ):
        return jsonify(error="unauthorized"), 401
    data = request.get_json(silent=True)
    from app.services.inventory_transition import apply_transition, manifest_digest
    from app.services.numbers import DomainError

    if (
        not isinstance(data, dict)
        or not config.get("apply_manifest_sha256")
        or not hmac.compare_digest(manifest_digest(data), config["apply_manifest_sha256"])
        or data.get("source_sha256") != config.get("source_sha256")
    ):
        return jsonify(error="La capacidad no autoriza este manifiesto."), 403
    try:
        result = apply_transition(data, config["protected_name"])
        return jsonify(result)
    except DomainError as error:
        return jsonify(error=str(error)), 422
