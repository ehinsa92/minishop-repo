"""Locust load test for MiniShop. Point it at the web service.

    locust -f loadtest/locustfile.py --host http://localhost:5000

Each simulated shopper waits 0.5 to 1.5 s between actions and does:
  70%  GET /                    (product grid, catalog list from cache)
  25%  GET /product/<1..12>     (one product, catalog item from cache)
   5%  log in, add one item to the cart, check out
"""
import random

import requests
from locust import HttpUser, between, events, task

# all simulated users share one customer account
EMAIL = "loadtest@example.com"
PASSWORD = "loadtest123"


@events.test_start.add_listener
def create_account(environment, **kwargs):
    # Register the shared account once before the test starts. If it already
    # exists from an earlier run, the web app just shows an error, which is fine.
    try:
        requests.post(environment.host + "/register",
                      data={"email": EMAIL, "password": PASSWORD}, timeout=10)
    except requests.RequestException as e:
        print("could not register the load test account:", e)


class Shopper(HttpUser):
    wait_time = between(0.5, 1.5)

    @task(70)
    def home(self):
        self.client.get("/")

    @task(25)
    def product(self):
        pid = random.randint(1, 12)
        # name= groups all product pages into one row in the results
        self.client.get(f"/product/{pid}", name="/product/<id>")

    @task(5)
    def buy_one_item(self):
        self.client.post("/login", data={"email": EMAIL, "password": PASSWORD, "next": "/"})

        pid = random.randint(1, 12)
        self.client.post("/cart", data={"product_id": pid, "quantity": 1, "action": "add"},
                         name="/cart (add)")

        # A successful checkout redirects to /orders with a "Thanks! Order #N"
        # message. A sold-out item redirects back to the cart instead; that's
        # the shop working correctly, not a server failure, so it's not counted
        # as an error, but we empty the cart so the next try starts clean.
        with self.client.post("/checkout", catch_response=True) as resp:
            if "Thanks! Order #" in resp.text:
                resp.success()
            elif "not enough stock" in resp.text:
                resp.success()
                self.client.post("/cart", data={"product_id": pid, "action": "remove"},
                                 name="/cart (remove)")
            else:
                resp.failure("checkout did not go through")
