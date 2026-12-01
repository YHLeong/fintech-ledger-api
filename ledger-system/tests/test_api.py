from app.paynow import build_paynow_payload, crc16_ccitt


def _acct(client, name, allow_negative=False):
    r = client.post("/accounts", json={"name": name, "currency": "SGD", "allow_negative": allow_negative})
    assert r.status_code == 201
    return r.json()["id"]


def _xfer(client, key, frm, to, amount):
    return client.post(
        "/transfers",
        headers={"Idempotency-Key": key},
        json={"from_account_id": frm, "to_account_id": to, "amount": amount, "currency": "SGD"},
    )


def test_transfer_flow_and_idempotent_replay(client):
    clearing, a, b = _acct(client, "clearing", True), _acct(client, "alice"), _acct(client, "bob")
    assert _xfer(client, "fund-key-0001", clearing, a, 5000).status_code == 201

    r1 = _xfer(client, "pay-key-0001", a, b, 1234)
    r2 = _xfer(client, "pay-key-0001", a, b, 1234)
    assert r1.status_code == 201 and r2.status_code == 200
    assert r2.headers["Idempotent-Replayed"] == "true"
    assert r1.json()["id"] == r2.json()["id"]

    assert client.get(f"/accounts/{a}").json()["balance"] == 3766
    assert client.get(f"/accounts/{b}").json()["balance"] == 1234
    assert client.get(f"/transactions/{r1.json()['id']}").json()["entries"][0]["amount"] == 1234
    assert len(client.get(f"/accounts/{a}/entries").json()) == 2
    assert client.get("/reconciliation").json()["ok"] is True


def test_error_responses(client):
    a, b = _acct(client, "a"), _acct(client, "b")
    r = _xfer(client, "poor-key-0001", a, b, 1)
    assert r.status_code == 422 and r.json()["error"] == "insufficient_funds"

    r = client.post("/transfers", json={"from_account_id": a, "to_account_id": b, "amount": 1, "currency": "SGD"})
    assert r.status_code == 422  # missing Idempotency-Key

    r = _xfer(client, "same-key-0001", a, a, 1)
    assert r.status_code == 422  # self-transfer

    r = _xfer(client, "ghost-key-0001", a, "00000000-0000-0000-0000-000000000000", 1)
    assert r.status_code == 404


def test_idempotency_key_conflict_returns_409(client):
    clearing, a = _acct(client, "clearing", True), _acct(client, "a")
    assert _xfer(client, "conflict-0001", clearing, a, 100).status_code == 201
    r = _xfer(client, "conflict-0001", clearing, a, 200)
    assert r.status_code == 409 and r.json()["error"] == "idempotency_key_reused"


# ------------------------------------------------------------------ PayNow
def test_crc16_known_vector():
    assert crc16_ccitt(b"123456789") == "29B1"


def test_paynow_payload_structure_and_checksum():
    p = build_paynow_payload(
        proxy_type="uen", proxy_value="201234567A", merchant_name="ACME PTE LTD",
        amount_cents=1050, reference="INV-001",
    )
    assert p.startswith("000201010212")  # format v01, dynamic QR
    assert "SG.PAYNOW" in p and "540510.50" in p and "5303702" in p
    assert p[-8:-4] == "6304"  # CRC tag + length precede the 4-char checksum
    assert p[-4:] == crc16_ccitt(p[:-4].encode())


def test_paynow_endpoint(client):
    r = client.post("/paynow/qr", json={"proxy_type": "mobile", "proxy_value": "+6591234567",
                                         "merchant_name": "Alice", "amount_cents": 500})
    assert r.status_code == 200 and r.json()["payload"].startswith("0002")
    bad = client.post("/paynow/qr", json={"proxy_type": "mobile", "proxy_value": "12345", "merchant_name": "x"})
    assert bad.status_code == 422
