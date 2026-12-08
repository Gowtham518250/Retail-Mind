import os
import re

os.environ.setdefault("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/retail_mind_test")
os.environ["SECRET_KEY"] = "customer-otp-reset-test-secret-key-1234567890"
os.environ["ALLOWED_HOSTS"] = "testserver,localhost,127.0.0.1"
os.environ["SENDER_EMAIL"] = "test@example.com"
os.environ["SENDER_PASSWORD"] = "test-password"

from fastapi.testclient import TestClient

from app import api
from db import Base, engine, sessionLocal
from email_notifications import EmailNotificationService
from models import OnlineCustomerAuth
from security import hash_password, verify_password

Base.metadata.create_all(bind=engine)
client = TestClient(api)



def test_unregistered_customer_email_does_not_receive_reset_otp_and_response_is_generic(monkeypatch):
    import uuid

    from db import sessionLocal
    from models import CustomerPasswordResetOtp, OnlineCustomerAuth
    from security import hash_password

    registered_email = f"registered-customer-{uuid.uuid4().hex}@example.com"
    unknown_email = f"unknown-customer-{uuid.uuid4().hex}@example.com"

    db = sessionLocal()
    customer = OnlineCustomerAuth(
        user_name="Registered Customer Reset Test",
        email=registered_email,
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        password=hash_password("OldPassword123!"),
        is_active=True,
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)
    customer_id = customer.id
    db.close()

    sent_messages = []

    def fake_send_email(**kwargs):
        sent_messages.append(kwargs)
        return True

    monkeypatch.setattr(EmailNotificationService, "send_email", fake_send_email)

    try:
        registered = client.post(
            "/store/customer/request-password-reset-otp",
            json={"email": registered_email.upper()},
        )
        unknown = client.post(
            "/store/customer/request-password-reset-otp",
            json={"email": unknown_email},
        )

        assert registered.status_code == unknown.status_code == 200
        assert registered.json() == unknown.json()
        assert "otp" in registered.json()["message"].lower()
        assert len(sent_messages) == 1
        assert sent_messages[0]["recipient_email"] == registered_email
    finally:
        cleanup = sessionLocal()
        cleanup.query(CustomerPasswordResetOtp).filter(
            CustomerPasswordResetOtp.customer_id == customer_id
        ).delete(synchronize_session=False)
        cleanup.query(OnlineCustomerAuth).filter(
            OnlineCustomerAuth.id == customer_id
        ).delete(synchronize_session=False)
        cleanup.commit()
        cleanup.close()

def test_customer_otp_reset_end_to_end(monkeypatch):
    db = sessionLocal()
    db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.email == "customer-otp-reset@example.com"
    ).delete()
    db.commit()

    customer = OnlineCustomerAuth(
        user_name="OTP Reset Test",
        email="customer-otp-reset@example.com",
        phone="9876543211",
        password=hash_password("OldPassword123!"),
        is_active=True,
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)
    customer_id = customer.id
    db.close()

    # Capture a real pre-reset CUSTOMER JWT. It must be rejected after the
    # password is changed, even though this role has no SessionToken row.
    old_login = client.post(
        "/store/customer/login",
        json={
            "email": "customer-otp-reset@example.com",
            "password": "OldPassword123!",
        },
    )
    assert old_login.status_code == 200
    old_access_token = old_login.json()["access_token"]
    old_me = client.get(
        "/store/customer/me",
        headers={"Authorization": f"Bearer {old_access_token}"},
    )
    assert old_me.status_code == 200

    sent = {}

    def fake_send_email(**kwargs):
        sent.update(kwargs)
        return True

    monkeypatch.setattr(EmailNotificationService, "send_email", fake_send_email)

    request_response = client.post(
        "/store/customer/request-password-reset-otp",
        json={"email": "customer-otp-reset@example.com"},
    )
    assert request_response.status_code == 200
    assert "otp" in request_response.json()["message"].lower()

    body = sent["body"]
    otp_match = re.search(r"(?<!\d)\d{6}(?!\d)", body)
    assert otp_match is not None
    otp = otp_match.group(0)

    verify_response = client.post(
        "/store/customer/verify-password-reset-otp",
        json={
            "email": "customer-otp-reset@example.com",
            "otp": otp,
        },
    )
    assert verify_response.status_code == 200
    reset_token = verify_response.json()["reset_token"]

    reset_response = client.post(
        "/store/customer/reset-password",
        json={
            "reset_token": reset_token,
            "new_password": "NewPassword123!",
        },
    )
    assert reset_response.status_code == 200

    db = sessionLocal()
    customer = db.query(OnlineCustomerAuth).filter(
        OnlineCustomerAuth.email == "customer-otp-reset@example.com"
    ).first()
    assert customer is not None
    assert verify_password("NewPassword123!", customer.password)
    assert not verify_password("OldPassword123!", customer.password)
    assert customer.auth_version >= 2
    db.close()

    # The pre-reset bearer token is revoked server-side, not merely invalidated
    # in the client. A fresh login gets a valid token at the new auth version.
    revoked_me = client.get(
        "/store/customer/me",
        headers={"Authorization": f"Bearer {old_access_token}"},
    )
    assert revoked_me.status_code == 401

    new_login = client.post(
        "/store/customer/login",
        json={
            "email": "customer-otp-reset@example.com",
            "password": "NewPassword123!",
        },
    )
    assert new_login.status_code == 200
    fresh_me = client.get(
        "/store/customer/me",
        headers={"Authorization": f"Bearer {new_login.json()['access_token']}"},
    )
    assert fresh_me.status_code == 200

    # The separate phone-login endpoint must issue the same current auth_version
    # claim as email login. Otherwise a customer who reset their password is
    # locked out of protected customer APIs when signing in with their phone.
    phone_login = client.post(
        "/store/customer/login/phone",
        json={
            "phone": "9876543211",
            "password": "NewPassword123!",
        },
    )
    assert phone_login.status_code == 200
    phone_me = client.get(
        "/store/customer/me",
        headers={"Authorization": f"Bearer {phone_login.json()['access_token']}"},
    )
    assert phone_me.status_code == 200

    reuse_response = client.post(
        "/store/customer/reset-password",
        json={
            "reset_token": reset_token,
            "new_password": "AnotherPassword123!",
        },
    )
    assert reuse_response.status_code == 400



def test_guest_claim_phone_match_does_not_accept_non_indian_suffix_collision():
    from online_store import _guest_phone_matches_verified

    assert _guest_phone_matches_verified("9876543210", "+919876543210")
    assert _guest_phone_matches_verified("+14155552671", "+14155552671")
    assert not _guest_phone_matches_verified("4155552671", "+14155552671")
