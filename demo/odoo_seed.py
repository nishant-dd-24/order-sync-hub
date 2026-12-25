# Run inside the Odoo container. The demo file has the full command.
# Reads /seed/products.json
import datetime, json, os

KEY_FILE = "/var/lib/odoo/hub_api_key"   # stays inside the container
with open("/seed/products.json") as file:
    data = json.load(file)
currency = env["res.currency"].with_context(active_test=False).search([("name", "=", data["currency"])], limit=1)
currency.active = True
company = env.company
company.write({"name": "Halden Tool Works (demo)", "currency_id": currency.id})
# Without this, Odoo keeps new orders in the currency of its default price list, and the hub parks every one.
env["product.pricelist"].with_context(active_test=False).search([]).write({"currency_id": currency.id})

Product = env["product.product"]
def upsert(sku, values):
    found = Product.search([("default_code", "=", sku)], limit=1)
    if found:
        found.write(values)
        return found
    return Product.create({"default_code": sku, **values})

upsert("SHOPIFY-EXTRAS", {"name": "Shipping, discounts and tax", "type": "service", "list_price": 0})
for row in data["products"]:
    product = upsert(row["sku"], {"name": row["name"], "type": "consu", "is_storable": True, "list_price": row["price"]})
    if product.qty_available != row["units"]:
        product.qty_available = row["units"]

groups = [env.ref(name).id for name in (
    "base.group_user", "sales_team.group_sale_salesman_all_leads", "stock.group_stock_user", "base.group_partner_manager")]
Users = env["res.users"].with_context(no_reset_password=True)
hub = Users.search([("login", "=", "hub")], limit=1)
if not hub:
    hub = Users.create({"name": "Order sync hub", "login": "hub", "group_ids": [(6, 0, groups)]})

if not os.path.exists(KEY_FILE):
    expires = datetime.datetime.now() + datetime.timedelta(days=90)
    key = env["res.users.apikeys"].with_user(hub).sudo()._generate("rpc", "order-sync-hub", expires)
    with open(os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT, 0o600), "w") as file:
        file.write(key)

url = os.environ["HUB_WEBHOOK_URL"]   # http://hub:<ERP_WEBHOOK_SECRET>@api:8000/webhooks/erp
for name, model, fields in (("Hub: stock on hand", "stock.quant", ["quantity"]),
                            ("Hub: stock claimed", "stock.move", ["product_uom_qty", "state"])):
    if env["base.automation"].search([("name", "=", name)]):
        continue
    model_id = env["ir.model"]._get_id(model)
    field = lambda n: env["ir.model.fields"]._get(model, n).id
    rule = env["base.automation"].create({
        "name": name, "model_id": model_id, "trigger": "on_create_or_write",
        "trigger_field_ids": [(6, 0, [field(n) for n in fields])]})
    env["ir.actions.server"].create({
        "name": name, "model_id": model_id, "state": "webhook", "usage": "base_automation",
        "base_automation_id": rule.id, "webhook_url": url, "webhook_field_ids": [(6, 0, [field("product_id")])]})

env.cr.commit()
print("SEEDED", Product.search_count([("is_storable", "=", True)]), "products,", company.currency_id.name)
