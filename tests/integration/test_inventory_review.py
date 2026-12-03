import hashlib
import json
from datetime import timedelta

from app.models import utcnow

PATH = "/api/maintenance/inventory-review"
TOKEN = "test-review-capability-" + "x" * 40


def config(monkeypatch, **changes):
    value = dict(
        token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(),
        expires_at=(utcnow() + timedelta(hours=1)).isoformat(),
        protected_name="Responsable de prueba",
        source_sha256="a" * 64,
    )
    value.update(changes)
    monkeypatch.setenv("CORTIJO7_INVENTORY_REVIEW", json.dumps(value))


def test_disabled_without_explicit_capability(client, seeded, monkeypatch):
    monkeypatch.delenv("CORTIJO7_INVENTORY_REVIEW", raising=False)
    assert client.get(PATH).status_code == 404


def test_requires_unexpired_capability_not_url_token(client, seeded, monkeypatch):
    config(monkeypatch)
    assert client.get(PATH).status_code == 401
    assert client.get(PATH + "?token=" + TOKEN).status_code == 401
    assert client.get(PATH, headers={"Authorization": "Bearer invalid"}).status_code == 401
    config(monkeypatch, expires_at=(utcnow() - timedelta(seconds=1)).isoformat())
    assert client.get(PATH, headers={"Authorization": "Bearer " + TOKEN}).status_code == 404


def test_readonly_plan_protects_identity_without_credentials(client, seeded, monkeypatch):
    config(monkeypatch)
    result = client.get(PATH, headers={"Authorization": "Bearer " + TOKEN})
    assert result.status_code == 200
    assert result.json["protected"]["user_ids"] == [seeded["user"]]
    assert result.json["source_sha256"] == "a" * 64
    assert len(result.json["ingredients"]) == 2
    for secret in [
        "password_hash",
        "auth_version",
        "token_sha256",
        TOKEN,
        "SQLALCHEMY_DATABASE_URI",
    ]:
        assert secret not in result.text
    assert result.headers["Cache-Control"] == "no-store"
    assert (
        client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json={}).status_code == 405
    )
