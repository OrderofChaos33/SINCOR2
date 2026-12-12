"""End-to-end checkout proof with a mocked PayPal transport.

Walks the real routes: GET /checkout/<rid> -> POST /checkout/<rid> (billing
profile, no exemption) -> /paypal/buy/<rid> -> PayPal approve redirect ->
/payment/paypal/return?token=... (capture) -> status API -> tax ledger row.

Run: PYTHONPATH=src /home/ubuntu/venv/bin/python /home/ubuntu/sincor_report/e2e_checkout_proof.py
"""
import json
import os
import sys
import tempfile

os.environ["PAYPAL_REST_API_ID"] = "e2e-client-id"
os.environ["PAYPAL_REST_API_SECRET"] = "e2e-secret"
os.environ["PAYPAL_SANDBOX"] = "true"
os.environ["SINCOR_TAX_ENABLED"] = "true"
os.environ["SINCOR_IA_LOCAL_RATE"] = "0.01"
os.environ["SINCOR_TAX_ID_KEY"] = "e2e-fernet-key-not-for-production"
db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
db.close()
os.environ["SINCOR_BILLING_DB"] = db.name

import httpx  # noqa: E402
from sincor2 import billing_tax, paypal_checkout as pp  # noqa: E402
from sincor2.mvp_app import app  # noqa: E402

state = {"amount": "0.00", "order": f"ORDER-E2E-{os.getpid()}"}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/v1/oauth2/token":
        return httpx.Response(200, json={"access_token": "e2e-token", "expires_in": 3600})
    if path == "/v2/checkout/orders" and request.method == "POST":
        body = json.loads(request.content)
        unit = body["purchase_units"][0]
        state["amount"] = unit["amount"]["value"]
        return httpx.Response(
            201,
            json={
                "id": state["order"],
                "status": "CREATED",
                "links": [
                    {
                        "rel": "approve",
                        "href": f"https://www.sandbox.paypal.com/checkoutnow?token={state['order']}",
                    }
                ],
            },
        )
    if path == f"/v2/checkout/orders/{state['order']}/capture":
        return httpx.Response(
            200,
            json={
                "id": state["order"],
                "status": "COMPLETED",
                "payer": {"email_address": "buyer@example.com"},
                "purchase_units": [
                    {
                        "payments": {
                            "captures": [
                                {
                                    "id": "CAP-E2E-1",
                                    "status": "COMPLETED",
                                    "amount": {"currency_code": "USD", "value": state["amount"]},
                                }
                            ]
                        }
                    }
                ],
            },
        )
    if path == f"/v2/checkout/orders/{state['order']}":
        return httpx.Response(200, json={"id": state["order"], "status": "COMPLETED"})
    return httpx.Response(404, json={"name": "NOT_FOUND", "path": path})


real_client = httpx.Client


class MockedClient(real_client):
    def __init__(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        super().__init__(*args, **kwargs)


pp.httpx.Client = MockedClient

failures = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        failures.append(name)


client = app.test_client()
rid = "rail-pack-credentialing_launch"
resource = pp.resolve_resource(rid)
subtotal = resource["amount_cents"]
print(f"Resource {rid}: {resource['name']} subtotal=${subtotal/100:.2f}")

r = client.get(f"/checkout/{rid}")
check("GET /checkout/<rid> renders", r.status_code == 200, f"HTTP {r.status_code}")
check("checkout page shows subtotal", f"{subtotal/100:.2f}" in r.get_data(as_text=True))

form = {
    "email": "owner@e2e-buyer.com",
    "legal_business_name": "E2E Buyer LLC",
    "street_address": "100 Main St",
    "city": "Clinton",
    "state": "IA",
    "postal_code": "52732",
    "country": "US",
}
r = client.post(f"/checkout/{rid}", data=form, follow_redirects=False)
check("POST /checkout/<rid> redirects to PayPal", r.status_code == 303 and r.headers["Location"] == f"/paypal/buy/{rid}", f"HTTP {r.status_code} -> {r.headers.get('Location')}")

r = client.get(f"/paypal/buy/{rid}", follow_redirects=False)
loc = r.headers.get("Location", "")
check("GET /paypal/buy/<rid> creates order and redirects to approve", r.status_code in (302, 303) and f"checkoutnow?token={state['order']}" in loc, f"HTTP {r.status_code} -> {loc}")

expected_tax = round(subtotal * 0.07)  # Iowa state 6% + Clinton local 1%
expected_total = subtotal + expected_tax
created_amount = float(state["amount"])
check("PayPal order amount includes 7% Iowa tax", abs(created_amount - expected_total / 100) < 0.011, f"PayPal got ${created_amount:.2f}, expected ${expected_total/100:.2f} (subtotal ${subtotal/100:.2f} + tax ${expected_tax/100:.2f})")

r = client.get(f"/payment/paypal/return?token={state['order']}", follow_redirects=False)
check("return URL captures and redirects to success", r.status_code in (302, 303) and "/payment/success" in r.headers.get("Location", ""), f"HTTP {r.status_code} -> {r.headers.get('Location')}")

r = client.get(f"/api/payment/paypal/status/{state['order']}")
payload = r.get_json() or {}
check("status API reports captured order", r.status_code == 200 and payload.get("status") in ("COMPLETED", "captured"), json.dumps(payload)[:200])

row = billing_tax.ledger_entry(state["order"])
if row:
    check("tax ledger row written", True, f"order={row['order_id']} subtotal={row.get('subtotal_cents')} tax={row.get('tax_cents')} total={row.get('total_cents')}")
    check("ledger tax matches 7% rate", row.get("tax_cents") == expected_tax, f"ledger tax={row.get('tax_cents')} expected={expected_tax}")
else:
    check("tax ledger row written", False, "no row for order")

print()
print("RESULT:", "ALL CHECKS PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
sys.exit(0 if not failures else 1)
