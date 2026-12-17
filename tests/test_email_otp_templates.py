from email_notifications import EmailNotificationService


def test_owner_password_reset_email_uses_password_reset_copy():
    subject, body, html = EmailNotificationService.send_otp_template(
        "123456",
        "Password Reset",
        name="Ravi",
        email="ravi@example.com",
        expiry_minutes=5,
    )

    assert subject == "Retail Mind - Password Reset"
    assert "Hello Ravi," in body
    assert "We received a request to reset the password for your Retail Mind account." in body
    assert "Your Password Reset Verification Code is:" in body
    assert "# 123456" in body
    assert "Purpose: Password Reset" in body
    assert "OTP validity: 5 minutes" in body
    assert "Registered Email: ravi@example.com" in body
    assert "verify your request and create a new password" in body
    assert "Your existing password will remain unchanged." in body
    assert "Retail Mind Security Team" in body

    assert "Password Reset Verification Code" in html
    assert "Registered Email" in html
    assert "ravi@example.com" in html
    assert "Your existing password will remain unchanged." in html


def test_shop_owner_identity_email_uses_identity_verification_copy():
    subject, body, html = EmailNotificationService.send_otp_template(
        "654321",
        "Owner Identity Verification",
        name="Shop Owner",
        email="owner@example.com",
        expiry_minutes=5,
    )

    assert subject == "Retail Mind - Shop Owner Identity Verification"
    assert "Hello Shop Owner," in body
    assert "Welcome to Retail Mind!" in body
    assert (
        "To protect your shop and account, we need to verify your identity "
        "as the registered shop owner."
    ) in body
    assert "Your Owner Identity Verification OTP is:" in body
    assert "# 654321" in body
    assert "Purpose: Shop Owner Identity Verification" in body
    assert "OTP validity: 5 minutes" in body
    assert "Account: owner@example.com" in body
    assert "complete your identity verification" in body
    assert "If you did not initiate this verification, please ignore this email." in body
    assert "Retail Mind Security Team" in body

    assert "Owner Identity Verification OTP" in html
    assert "Account" in html
    assert "owner@example.com" in html


def test_otp_email_template_escapes_recipient_supplied_html():
    _, _, html = EmailNotificationService.send_otp_template(
        "123456",
        "Password Reset",
        name="<Owner>",
        email="owner&test@example.com",
        expiry_minutes=5,
    )

    assert "Hello &lt;Owner&gt;," in html
    assert "owner&amp;test@example.com" in html
    assert "Hello <Owner>," not in html
