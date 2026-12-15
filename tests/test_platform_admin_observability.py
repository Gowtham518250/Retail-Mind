"""Platform observability must require an explicit database grant."""
import pytest
from fastapi import HTTPException

from security import platform_admin_only


class _Query:
    def __init__(self, membership):
        self.membership = membership
        self.filters = None

    def filter(self, *conditions):
        self.filters = conditions
        return self

    def first(self):
        return self.membership


class _DB:
    def __init__(self, membership):
        self.query_model = None
        self.query_result = _Query(membership)

    def query(self, model):
        self.query_model = model
        return self.query_result


def test_owner_without_platform_admin_row_is_denied():
    context = {"user_id": 17, "role": "OWNER", "shop_id": 17}
    with pytest.raises(HTTPException) as error:
        platform_admin_only(current_user=context, db=_DB(None))
    assert error.value.status_code == 403


def test_explicitly_provisioned_owner_can_access_platform_observability():
    context = {"user_id": 17, "role": "OWNER", "shop_id": 17}
    db = _DB(object())
    assert platform_admin_only(current_user=context, db=db) is context
    from models import PlatformAdmin
    assert db.query_model is PlatformAdmin
    assert len(db.query_result.filters) == 2


@pytest.mark.parametrize(
    "role",
    ["CUSTOMER", "WORKER", "UNKNOWN"],
)
def test_non_owner_role_is_denied_even_if_membership_row_exists(role):
    context = {"user_id": 17, "role": role, "shop_id": 17}
    with pytest.raises(HTTPException) as error:
        platform_admin_only(current_user=context, db=_DB(object()))
    assert error.value.status_code == 403


def test_global_observability_routes_use_platform_admin_guard():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "observability_service.py"
    ).read_text(encoding="utf-8")
    for route in (
        'def get_metrics(db: Session = Depends(get_db), current_user: dict = Depends(platform_admin_only)):',
        'def get_performance_summary(db: Session = Depends(get_db), current_user: dict = Depends(platform_admin_only)):',
        'def get_database_performance(db: Session = Depends(get_db), current_user: dict = Depends(platform_admin_only)):',
    ):
        assert route in source
    business = source.split('def get_business_overview(', 1)[1]
    assert "Depends(check_current_user)" in business


def test_platform_admin_table_is_not_created_by_public_registration():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "auth_routes.py"
    ).read_text(encoding="utf-8")
    assert "PlatformAdmin(" not in source
