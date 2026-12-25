"""Fills a Shopify DEVELOPMENT store with products and made-up orders.

It signs in as its own app, so that the hub's app never needs the right to create orders.
Reads SEED_SHOP, SEED_CLIENT_ID and SEED_CLIENT_SECRET from the environment.

  python demo/seed_shopify.py where                  the store, its currency and its location IDs
  python demo/seed_shopify.py products --location 1  the products of demo/seed/products.json
  python demo/seed_shopify.py orders --count 463     made-up orders, at the pace Shopify allows
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SEED = Path(__file__).parent / "seed" / "products.json"
SHOP = os.environ["SEED_SHOP"]
BASE = os.environ.get("SEED_BASE", f"https://{SHOP}")
PAUSE = 12.5  # seconds. A development store takes at most 5 new orders a minute.

PRODUCT_SET = """mutation Put($input: ProductSetInput!) {
  productSet(synchronous: true, input: $input) { product { id } userErrors { field message } } }"""
ORDER_CREATE = """mutation Order($order: OrderCreateOrderInput!, $options: OrderCreateOptionsInput) {
  orderCreate(order: $order, options: $options) { order { name } userErrors { field message } } }"""


def post(path: str, body: bytes, headers: dict) -> tuple[int, dict]:
    request = urllib.request.Request(BASE + path, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as error:
        return error.code, {"errors": [{"message": error.read(300).decode(errors="replace")}]}


def token() -> str:
    status, body = post("/admin/oauth/access_token", urllib.parse.urlencode({
        "grant_type": "client_credentials", "client_id": os.environ["SEED_CLIENT_ID"],
        "client_secret": os.environ["SEED_CLIENT_SECRET"]}).encode(),
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    if status != 200:
        sys.exit(f"Shopify refused the sign-in: HTTP {status} {body['errors'][0]['message'][:200]}")
    return body["access_token"]


def ask(query: str, **variables) -> dict:
    """Send one request. Wait and try again only when Shopify asks to slow down."""
    for _ in range(20):
        status, body = post("/admin/api/2026-10/graphql.json", json.dumps({"query": query, "variables": variables}).encode(),
                            {"Content-Type": "application/json", "X-Shopify-Access-Token": TOKEN})
        codes = [error.get("extensions", {}).get("code") for error in body.get("errors", [])]
        if status == 429 or "THROTTLED" in codes:
            time.sleep(15)
        elif status != 200 or body.get("errors"):
            sys.exit(f"Shopify said no: HTTP {status} {json.dumps(body.get('errors'))[:500]}")
        else:
            return body["data"]
    sys.exit("Shopify kept asking to slow down. Wait a few minutes and run the same command again.")


def where(options) -> None:
    data = ask("{ shop { name currencyCode } locations(first: 10) { nodes { legacyResourceId name } } }")
    print(json.dumps(data, indent=2))


def products(options) -> None:
    there = {node["sku"] for node in variants()}
    for row in json.loads(SEED.read_text())["products"]:
        if row["sku"] in there:
            print("Already there", row["sku"])
            continue
        result = ask(PRODUCT_SET, input={
            "title": row["name"], "status": "ACTIVE",
            "productOptions": [{"name": "Title", "values": [{"name": "Default Title"}]}],
            "variants": [{"optionValues": [{"optionName": "Title", "name": "Default Title"}], "sku": row["sku"],
                          "price": str(row["price"]), "inventoryPolicy": "DENY", "inventoryItem": {"tracked": True},
                          "inventoryQuantities": [{"locationId": f"gid://shopify/Location/{options.location}",
                                                   "name": "available", "quantity": row["units"]}]}]})["productSet"]
        if result["userErrors"]:
            sys.exit(f"{row['sku']}: {result['userErrors']}")
        print("Created", row["sku"])


def variants() -> list[dict]:
    nodes = ask("{ productVariants(first: 100) { nodes { id sku price } } }")["productVariants"]["nodes"]
    known = {row["sku"] for row in json.loads(SEED.read_text())["products"]}
    return [node for node in nodes if node["sku"] in known]


def orders(options) -> None:
    choice, dice = variants(), random.Random(options.seed)
    if not choice:
        sys.exit("The store has none of the demo products. Run the command products first.")
    currency = ask("{ shop { currencyCode } }")["shop"]["currencyCode"]
    done = 0
    while done < options.count:
        started = time.monotonic()
        lines = [{"variantId": row["id"], "quantity": dice.randint(1, 3)} for row in dice.sample(choice, dice.randint(1, 2))]
        result = ask(ORDER_CREATE, options={"inventoryBehaviour": "DECREMENT_IGNORING_POLICY", "sendReceipt": False},
                     order={"email": f"buyer{dice.randint(1, 200):03d}@example.com", "currency": currency,
                            "financialStatus": "PAID", "tags": ["made-up"], "lineItems": lines})["orderCreate"]
        if result["userErrors"]:
            # The limit for development stores can also arrive here. Anything else repeats, so stop after that.
            text = json.dumps(result["userErrors"])
            if any(word in text.lower() for word in ("limit", "minute", "too many")):
                time.sleep(20)
                continue
            sys.exit(f"Order refused: {text}")
        done += 1
        print(f"{done}/{options.count} {result['order']['name']}", flush=True)
        if done < options.count:
            time.sleep(max(0.0, PAUSE - (time.monotonic() - started)))


parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
commands = parser.add_subparsers(dest="command", required=True)
commands.add_parser("where")
commands.add_parser("products").add_argument("--location", type=int, required=True)
command = commands.add_parser("orders")
command.add_argument("--count", type=int, required=True)
command.add_argument("--seed", type=int, default=None)

if __name__ == "__main__":
    chosen = parser.parse_args()
    TOKEN = token()
    {"where": where, "products": products, "orders": orders}[chosen.command](chosen)
