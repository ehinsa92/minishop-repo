"""Websocket check for the notifier, run by smoke_test.sh.

1. a customer token should be rejected
2. an admin token should connect
3. after placing an order, the admin should get an order_created event

Settings come from env vars: NOTIFIER_URL, ORDERS_URL, ADMIN_TOKEN,
CUSTOMER_TOKEN, PRODUCT_ID.

Needs: pip install "python-socketio[client]"
"""
import os
import sys
import threading
import time

try:
    import requests
    import socketio
except ImportError:
    print('FAIL  websocket check skipped, run: pip install "python-socketio[client]"')
    sys.exit(1)

NOTIFIER_URL = os.environ.get("NOTIFIER_URL", "http://localhost:5004")
ORDERS_URL = os.environ.get("ORDERS_URL", "http://localhost:5003")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
CUSTOMER_TOKEN = os.environ.get("CUSTOMER_TOKEN", "")
PRODUCT_ID = int(os.environ.get("PRODUCT_ID", "1"))

ok = True


def report(passed, text):
    global ok
    print(("PASS  " if passed else "FAIL  ") + text)
    ok = ok and passed


# 1. customer should be turned away
customer = socketio.Client()
try:
    customer.connect(NOTIFIER_URL, auth={"token": CUSTOMER_TOKEN},
                     transports=["websocket"], wait_timeout=5)
    report(False, "websocket with a customer token should be rejected")
    customer.disconnect()
except socketio.exceptions.ConnectionError:
    report(True, "websocket with a customer token is rejected")

# 2. admin should get in
events = []
got_event = threading.Event()
admin = socketio.Client()


@admin.on("order_created")
def on_order(data):
    events.append(data)
    got_event.set()


try:
    admin.connect(NOTIFIER_URL, auth={"token": ADMIN_TOKEN},
                  transports=["websocket"], wait_timeout=5)
    report(True, "websocket with an admin token connects")
except socketio.exceptions.ConnectionError as e:
    report(False, f"websocket with an admin token connects ({e})")
    sys.exit(1)

# 3. place an order and wait for the push
resp = requests.post(
    f"{ORDERS_URL}/orders",
    json={"items": [{"product_id": PRODUCT_ID, "quantity": 1}]},
    headers={"Authorization": f"Bearer {CUSTOMER_TOKEN}"},
    timeout=5,
)
order_id = resp.json().get("order_id") if resp.status_code == 201 else None

# Wait up to 10 seconds for our order. Other orders could show up too,
# so keep waiting until ours is in the list.
deadline = time.time() + 10
while order_id is not None and time.time() < deadline:
    if order_id in [e.get("order_id") for e in events]:
        break
    got_event.wait(timeout=0.5)
    got_event.clear()
admin.disconnect()

ids = [e.get("order_id") for e in events]
report(order_id is not None and order_id in ids,
       f"admin websocket received order_created for order {order_id}")

sys.exit(0 if ok else 1)
