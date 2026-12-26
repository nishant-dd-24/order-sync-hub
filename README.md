# order-sync-hub

Orders go from Shopify to the ERP, stock comes back from the ERP to Shopify, and when one side is down, no order is lost or written twice.

![The status page during an ERP outage: 37 orders are waiting, none lost](docs/waiting.png)

## Start it

You need Docker. Everything runs on your machine with a mock Shopify and a mock ERP, without any account.

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose run --rm n8n-init
```

`make up` does the same. Then open:

| Address | What it is |
|---|---|
| http://localhost:8000 | The hub: is anything stuck or lost |
| http://localhost:8001 | The shop's orders |
| http://localhost:8002 | The ERP's orders |

Play the outage:

```sh
make load      # 462 old orders, first load into the ERP
make order     # one new order, it appears on both sides
make outage    # stop the ERP
make sale      # 37 orders come in, the hub keeps them
make restore   # start the ERP again
```

Now choose **Review and replay** on the hub's page. After your approval all 500 orders are in the ERP, each written once. `make drift` then compares both systems, and `make tamper` gives it something to find.

## Who owns what

| Data | Owner | Direction |
|---|---|---|
| Orders, order lines, customer email | Shopify | Shopify → ERP |
| Stock available to sell | ERP | ERP → Shopify |
| Price, shipment status | ERP | Not synced |

If both sides change the same record, the owner's value wins and the other value is logged in the table `conflicts`.

![Architecture: webhooks are stored in Postgres first, a worker writes to both sides, a person approves replays in n8n](docs/architecture.png)

## When something fails

| What happens | What the hub does |
|---|---|
| The ERP is down | Stores the orders, tries again, then parks them and raises one alert. Slack gets one message until somebody answers, however many orders follow. A person approves the replay in an n8n form |
| Shopify sends a webhook twice | Stores it once |
| Webhooks arrive in the wrong order | Keeps the newest version and drops older ones |
| A webhook never arrives | Compares order counts with Shopify, reports the lost order and fetches it with the backfill form |
| The worker dies in the middle of an order | Takes the event back after 60 seconds. The ERP gets the same ID and key again, so there is still one order |
| Shopify asks to slow down, or the token expires | Waits as long as asked, or signs in again |
| One order has a SKU the ERP does not know | Parks that order with the reason. All others go on |
| Somebody edits stock in Shopify | Restores the ERP's figure and logs both values |
| Shopify sells more than there is | Sets Shopify back to 0. The ERP keeps the figure below zero, so units that come back fill the gap first |
| Somebody changes or deletes an order in the ERP | The nightly check reports it and repairs it after approval |
| n8n is down | Orders and stock go on. The alert is sent once n8n is back |
| The hub or its database is down | Shopify and the ERP get no 2xx answer and send their webhooks again. Orders they give up on show up in the count |

## Connect Odoo 20

With `SYNC_MODE=live` the hub talks to Odoo's JSON-2 API through [hub/odoo.py](hub/odoo.py). In Odoo:

1. Install Sales, Inventory and Automation Rules. Put each SKU into the product's internal reference and switch on *Track Inventory*.
2. Create a service product with the internal reference `SHOPIFY-EXTRAS`. Shipping, discounts and tax of an order arrive as one line with it.
3. Create a user for the hub in the groups *Sales / User: All Documents*, *Inventory / User* and *Contact / Creation*. Its API key is `ERP_TOKEN`.
4. Add two automation rules on create and edit: one for the model *Quants*, when *Quantity* changes, and one for *Stock Move*, when *Demand* or *Status* changes. The action is *Send Webhook Notification* with the field *Product* and the URL `https://hub:<ERP_WEBHOOK_SECRET>@<your hub>/webhooks/erp`. Use only letters and digits in the secret. Odoo does not sign webhooks and writes this URL into its own log, so use the secret for nothing else.

What to know before you use it:

- An order carries the customer's email, the lines and the total. Names and addresses are not transferred.
- Odoo adds no tax of its own to these orders. Settle with your accountant how `SHOPIFY-EXTRAS` is booked.
- The order date in Odoo is the day the order was confirmed there. Shopify's date is in *Source Document*, after the order's name.
- Available is what is on hand in all warehouses of the user's company, less what confirmed orders have claimed.
- The orders have to be in the currency that Odoo uses for them. Others are parked before they take stock.
- If Odoo does not answer while it creates or changes an order, the hub leaves that order alone for two minutes. Odoo may still finish the request, and a second try too early would create the order twice.
- Odoo sends each webhook once. The nightly check finds what a lost one would have said.

## Connect another ERP

The hub talks to the ERP through one class with five methods. [hub/odoo.py](hub/odoo.py) is an example. Name yours in [hub/connect.py](hub/connect.py).

| Method | Has to |
|---|---|
| `ping` | Fail if the ERP is down |
| `put_order` | Create or replace an order by its external ID. Return the ERP's number and the stock that is left |
| `orders` | List the orders created since a date |
| `stock` | List what is available to sell, each figure with a counter that rises with every change |
| `read_webhook` | Check the signature of a stock webhook and read it |

Report failures with `errors.check`, so that the hub knows whether to try again or to park the event. If your ERP has no webhooks for stock, the nightly check still finds and repairs differences.

## Go live

1. Create an app in Shopify's Dev Dashboard with the scopes `read_orders`, `read_inventory` and `write_inventory`. App and shop have to belong to the same Shopify organisation. Orders older than 60 days need extra access.
2. In `.env`, set `SYNC_MODE=live` and replace every demo value. The hub refuses to start while one is left, or without a `DASHBOARD_PASSWORD`. Use the production values for retries noted there.
3. Connect the ERP as described above.
4. Put TLS in front of the hub and n8n, and a sign-in in front of the backfill form.
5. Run `python -m hub bootstrap` and read the plan. Then run it with `--apply`.
6. Run `python -m hub subscribe --url https://…/webhooks/shopify`, and repeat it every night. Shopify removes subscriptions whose deliveries keep failing.

The Odoo adapter has been tested against a real Odoo 20.0 Community. On 26 December 2026 the hub ran between a Shopify development store and Odoo 20.0 Community, with made-up orders. During an Odoo outage 37 orders waited. After approval both sides held the same 500 orders, and the check found no differences. It has not run for a live shop with real customers yet.

## Commands

`python -m hub` with `migrate`, `api`, `worker`, `bootstrap`, `backfill`, `drift`, `replay`, `status` or `subscribe`. Add `--help` for the options. In the containers: `docker compose exec api python -m hub status`.

## Tests

```sh
python3.13 -m venv .venv
.venv/bin/pip install -U pip     # --group needs pip 25.1 or later
.venv/bin/pip install . --group dev
make test                       # needs the Postgres container
make reset up stack-test        # the whole story against the running containers
```

The acceptance tests cover duplicates, late webhooks, outages, crashes, conflicts, lost webhooks and drift. The storm test mixes all of it at random with six workers and then checks that both sides agree. It runs with the demo's ERP and with Odoo's adapter. `make reset` deletes the demo's data.

## Known limits

- One shop, one Shopify location, one ERP. No bundles, and refunds change units, not money.
- If a sale's webhook takes longer than `SETTLE_SECONDS`, its units can be back on sale for a moment and `conflicts` gets a false entry. The figures still end up right.
- While orders keep streaming in, the number of lost orders can be too low. It is exact as soon as the shop is quiet for a few seconds.
- The name on an approval form is typed, not verified. If you need proof of who approved, put the forms behind your own sign-in.
