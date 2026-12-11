"""The order of the documents on the home page, chosen by the user."""

from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_documents_api import auth_client  # noqa: F401


def upload(client, tag):
    pdf = to_bytes(build([PageSpec().heading("1. Title", 16).paragraph(2, tag=tag)]))
    return client.post("/api/documents", files={"file": (f"{tag}.pdf", pdf, "application/pdf")}).json()["id"]


def order(client):
    return [d["id"] for d in client.get("/api/documents").json()]


def test_documents_are_reordered_and_a_new_one_comes_first(auth_client):  # noqa: F811
    a, b, c = (upload(auth_client, t) for t in ("A", "B", "C"))
    assert order(auth_client) == [c, b, a]  # the most recent first, as before
    assert auth_client.put("/api/documents/order", json={"ids": [a, c, b]}).status_code == 204
    assert order(auth_client) == [a, c, b]
    d = upload(auth_client, "D")
    assert order(auth_client) == [d, a, c, b]
    auth_client.delete(f"/api/documents/{c}")
    assert order(auth_client) == [d, a, b]


def test_a_wrong_order_is_refused(auth_client):  # noqa: F811
    a = upload(auth_client, "A")
    assert auth_client.put("/api/documents/order", json={"ids": [a, a]}).status_code == 422
    assert auth_client.put("/api/documents/order", json={"ids": [a, 999]}).status_code == 409
