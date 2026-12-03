import uuid
from copy import deepcopy
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.extensions import db
from app.models import Ingredient, Lot, Movement, Operation, User
from app.services.inventory import issue, receive
from app.services.inventory_transition import apply_transition, protected_history
from app.services.numbers import DomainError
from app.services.queries import inventory_query
from app.transition_models import ArchivedInventoryOperation, InventoryTransition


@pytest.fixture
def scenario(app, seeded):
    with app.app_context():
        u = User(
            name="Responsable protegido", email="protected@example.com", role="admin", active=True
        )
        u.set_password("a-test-password-long")
        db.session.add(u)
        db.session.commit()
        protected = u.id
        receive(
            key=uuid.uuid4(),
            user_id=seeded["user"],
            lines=[dict(ingredient_id=seeded["ingredient"], quantity="10", unit_cost="2")],
        )
        op = issue(
            key=uuid.uuid4(),
            user_id=protected,
            lines=[dict(ingredient_id=seeded["ingredient"], quantity="1")],
            reason="Consumo protegido",
        )
    data = dict(
        key=str(uuid.uuid4()),
        source_sha256="b" * 64,
        actor_id=seeded["user"],
        protected_user_id=protected,
        records=[
            dict(
                sheet="Inventario",
                row=4,
                area="central",
                name="Insumo real · Central",
                original_name="Insumo real",
                unit="kg",
                quantity="3.250000",
                unit_cost="12.000000",
                category="Central · Abarrotes",
                supplier=None,
                location="A-1",
            ),
            dict(
                sheet="Cocina",
                row=2,
                area="kitchen",
                name="Insumo real · Cocina",
                original_name="Insumo real",
                unit="kg",
                quantity="0.500000",
                unit_cost=None,
                category="Cocina · Insumos",
                supplier=None,
                location="",
            ),
        ],
        pending=[dict(row=10, error="Sin conteo")],
    )
    return data, op


def test_transition_preserves_history_and_separates_counts(app, seeded, scenario):
    data, op = scenario
    with app.app_context():
        before = protected_history(db.session, data["protected_user_id"])
        result = apply_transition(data, "Responsable protegido")
        assert result["imported"] == 2 and result["by_area"] == {"central": 1, "kitchen": 1}
        db.session.expire_all()
        assert protected_history(db.session, data["protected_user_id"]) == before
        assert db.session.get(Operation, op) is not None
        assert db.session.get(ArchivedInventoryOperation, op) is None
        assert not db.session.get(Ingredient, seeded["ingredient"]).active
        assert (
            db.session.scalar(
                select(func.sum(Lot.remaining_quantity)).where(
                    Lot.ingredient_id == seeded["ingredient"]
                )
            )
            == 0
        )
        rows = db.session.execute(inventory_query()).all()
        assert len(rows) == 2
        assert {r.Ingredient.name: r.physical for r in rows} == {
            "Insumo real · Central": Decimal("3.25"),
            "Insumo real · Cocina": Decimal(".5"),
        }
        assert apply_transition(data, "Responsable protegido") == result
        changed = deepcopy(data)
        changed["records"][0]["quantity"] = "9"
        with pytest.raises(DomainError):
            apply_transition(changed, "Responsable protegido")
        assert db.session.scalar(select(func.count()).select_from(InventoryTransition)) == 1


def test_transition_rolls_back_everything_on_late_failure(app, seeded, scenario, monkeypatch):
    from app.services import inventory_transition as service

    data, op = scenario
    with app.app_context():
        count = db.session.scalar(select(func.count()).select_from(Movement))
        fingerprint = protected_history(db.session, data["protected_user_id"])
        original = service.protected_history
        calls = [0]

        def altered(session, user_id):
            value = original(session, user_id)
            calls[0] += 1
            if calls[0] > 1:
                value["counts"]["movements"] += 1
            return value

        monkeypatch.setattr(service, "protected_history", altered)
        with pytest.raises(DomainError):
            apply_transition(data, "Responsable protegido")
        db.session.expire_all()
        assert db.session.scalar(select(func.count()).select_from(InventoryTransition)) == 0
        assert db.session.scalar(select(func.count()).select_from(Movement)) == count
        assert db.session.get(Ingredient, seeded["ingredient"]).active
        assert original(db.session, data["protected_user_id"]) == fingerprint


def test_identity_mismatch_cannot_apply(app, scenario):
    data, _ = scenario
    with app.app_context(), pytest.raises(DomainError):
        apply_transition(data, "Otra persona")


def test_mobile_snapshot_keeps_protected_operation_and_hides_retired_data(
    app, client, seeded, scenario
):
    data, op = scenario
    with app.app_context():
        apply_transition(data, "Responsable protegido")
    login = client.post(
        "/api/mobile/v1/auth/login",
        json={"email": "protected@example.com", "password": "a-test-password-long"},
    )
    assert login.status_code == 200
    snapshot = client.get(
        "/api/mobile/v1/snapshot", headers={"Authorization": "Bearer " + login.json["token"]}
    )
    assert snapshot.status_code == 200
    assert len(snapshot.json["ingredients"]) == 2
    assert str(op) in [r["id"] for r in snapshot.json["operations"]]
    assert all(
        r["id"] not in [seeded["ingredient"], seeded["ingredient2"]]
        for r in snapshot.json["ingredients"]
    )
    assert {r["name"] for r in snapshot.json["categories"]} == {
        "Central · Abarrotes",
        "Cocina · Insumos",
    }


def test_previous_history_is_readonly_after_transition(app, scenario, seeded):
    from app.services.inventory import reverse_issue

    data, op = scenario
    with app.app_context():
        apply_transition(data, "Responsable protegido")
        before = protected_history(db.session, data["protected_user_id"])
        with pytest.raises(DomainError, match="inventario anterior"):
            reverse_issue(
                key=uuid.uuid4(), user_id=seeded["user"], operation_id=op, reason="Corrección"
            )
        assert protected_history(db.session, data["protected_user_id"]) == before


def test_optional_private_workbook_rehearsal(app, scenario):
    import json
    import os
    from pathlib import Path

    source_path = os.environ.get("C7_IMPORT_REHEARSAL")
    if not source_path:
        pytest.skip("Private inventory rehearsal is opt-in; no customer workbook is committed.")
    private = json.loads(Path(source_path).read_text())
    data, _ = scenario
    data["records"] = private["records"]
    data["pending"] = private["pending"]
    data["source_sha256"] = private["source_sha256"]
    with app.app_context():
        before = protected_history(db.session, data["protected_user_id"])
        result = apply_transition(data, "Responsable protegido")
        assert result["imported"] == len(private["records"])
        assert protected_history(db.session, data["protected_user_id"]) == before
        assert db.session.scalar(
            select(func.count()).select_from(Ingredient).where(Ingredient.active.is_(True))
        ) == len(private["records"])
        check = app.test_cli_runner().invoke(args=["reconcile-inventory"])
        assert check.exit_code == 0, check.output


def test_http_apply_requires_exact_expiring_manifest(app, client, scenario, monkeypatch):
    import hashlib
    import json
    from datetime import timedelta

    from app.models import utcnow
    from app.services.inventory_transition import manifest_digest

    data, _ = scenario
    token = "inventory-review-test-" + ("z" * 40)
    configuration = dict(
        token_sha256=hashlib.sha256(token.encode()).hexdigest(),
        expires_at=(utcnow() + timedelta(minutes=5)).isoformat(),
        protected_name="Responsable protegido",
        source_sha256=data["source_sha256"],
    )
    monkeypatch.setenv("CORTIJO7_INVENTORY_REVIEW", json.dumps(configuration))
    headers = {"Authorization": "Bearer " + token}
    path = "/api/maintenance/inventory-review/apply"
    assert client.post(path, json=data, headers=headers).status_code == 403
    configuration["apply_manifest_sha256"] = manifest_digest(data)
    monkeypatch.setenv("CORTIJO7_INVENTORY_REVIEW", json.dumps(configuration))
    assert client.post(path, json=data).status_code == 401
    result = client.post(path, json=data, headers=headers)
    assert result.status_code == 200 and result.json["imported"] == 2
    assert client.post(path, json=data, headers=headers).json == result.json
    changed = deepcopy(data)
    changed["records"][0]["quantity"] = "100"
    assert client.post(path, json=changed, headers=headers).status_code == 403
