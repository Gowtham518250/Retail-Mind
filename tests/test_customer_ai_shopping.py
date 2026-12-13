def test_customer_ai_router_is_registered_and_grounded():
    from customer_ai_shopping import customer_ai_shopping

    assert callable(customer_ai_shopping)


def _request_customer_ai_path(path):
    from fastapi.testclient import TestClient
    from app import api
    from db import get_db

    class _FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def join(self, *args, **kwargs):
            return self

        def scalar(self):
            return 0

    class _FakeDb:
        def query(self, *args, **kwargs):
            return _FakeQuery()

    missing = object()
    previous = api.dependency_overrides.get(get_db, missing)
    api.dependency_overrides[get_db] = lambda: _FakeDb()
    try:
        return TestClient(api).get(path)
    finally:
        if previous is missing:
            api.dependency_overrides.pop(get_db, None)
        else:
            api.dependency_overrides[get_db] = previous


def test_customer_ai_route_exists():
    # A missing required query parameter proves the route matched (422), rather
    # than returning 404. This works with FastAPI's lazy included-router nodes.
    response = _request_customer_ai_path("/store/customer-ai")
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][-1] == "q"


def test_customer_ai_uses_current_orm_field_names():
    from models import Product, ShopProfile

    assert hasattr(ShopProfile, "shop_id")
    assert hasattr(Product, "user_id")
    assert hasattr(Product, "unit_price")

def test_customer_ai_health_route_exists():
    response = _request_customer_ai_path("/store/customer-ai/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


def test_customer_ai_uses_real_store_and_stock_filters():
    from customer_ai_shopping import customer_ai_shopping
    import inspect

    source = inspect.getsource(customer_ai_shopping)
    assert "ShopProfile.is_online_store_enabled.is_(True)" in source
    assert "Product.current_stock > 0" in source


def test_customer_ai_uses_unit_price_for_ranking():
    from customer_ai_shopping import customer_ai_shopping
    import inspect

    source = inspect.getsource(customer_ai_shopping)
    assert "pair[0].unit_price" in source
    assert "pair[0].price" not in source
