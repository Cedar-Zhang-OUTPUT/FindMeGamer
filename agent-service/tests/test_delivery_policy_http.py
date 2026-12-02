"""Mail-client multipart one-click requests use the same durable opt-out."""

from test_email_sending import sending, headers
from test_delivery_policy import ready, draft


def test_multipart_oneclick_is_supported_without_authentication(sending):
    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    url = frozen["message"]["unsubscribe"]["url"]
    response = client.post(url, files={"List-Unsubscribe": (None, "One-Click")})
    assert response.status_code == 200
    data = client.get(
        "/v1/email/delivery-policy",
        headers=headers(owner),
        params={"recipient": frozen["message"]["to"]},
    ).json()["data"]
    assert data["recipient"]["suppressed"] is True
    assert data["recipient"]["reason"] == "unsubscribe"
    assert data["used"] == 0


def test_multipart_attachments_are_not_unsubscribe_instructions(sending):
    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    url = frozen["message"]["unsubscribe"]["url"]
    response = client.post(
        url, files={"List-Unsubscribe": ("payload.txt", "One-Click")}
    )
    assert response.status_code == 400
    data = client.get(
        "/v1/email/delivery-policy",
        headers=headers(owner),
        params={"recipient": frozen["message"]["to"]},
    ).json()["data"]
    assert data["recipient"]["suppressed"] is False
