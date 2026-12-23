SHOP = http://localhost:8001
ERP = http://localhost:8002
HUB = http://localhost:8000
CURL = curl -fsS -o /dev/null

# Wait until every webhook has arrived and nothing is on its way any more.
SETTLE = timeout 180 sh -c 'until curl -fsS $(SHOP)/_mock/state | grep -q "\"outbox\":0" \
	&& curl -fsS $(HUB)/api/status | grep -q "\"pending\":0"; do sleep 0.3; done'

.PHONY: up load order sale outage restore drift tamper test stack-test reset

-include .env

up:
	test -f .env || cp .env.example .env
	docker compose up -d --build --wait
	docker compose run --rm n8n-init

load:
	$(CURL) $(SHOP)/_mock/orders -d '{"count": 462, "silent": true}'
	docker compose exec -T api python -m hub bootstrap --apply
	@$(SETTLE)

order:
	$(CURL) $(SHOP)/_mock/orders -d '{"count": 1}'
	@$(SETTLE)

sale:
	$(CURL) $(SHOP)/_mock/orders -d '{"count": 37}'
	@$(SETTLE)

outage:
	docker compose stop mock-erp

restore:
	docker compose start mock-erp
	@timeout 60 sh -c 'until $(CURL) $(ERP)/healthz; do sleep 0.3; done' 2>/dev/null

# The nightly check, started by hand. n8n raises an alert if it finds a difference.
drift:
	@$(CURL) -X POST -H "Authorization: Bearer $(HUB_TOKEN)" http://localhost:5678/webhook/drift-check
	@echo "The check is running."

# Five changes behind the hub's back
tamper:
	$(CURL) -X DELETE $(ERP)/_mock/orders/shopify:1010
	$(CURL) -X DELETE $(ERP)/_mock/orders/shopify:1020
	$(CURL) -X DELETE $(ERP)/_mock/orders/shopify:1030
	$(CURL) -X PATCH $(ERP)/_mock/orders/shopify:1040 -d '{"total": "1"}'
	$(CURL) $(SHOP)/_mock/stock -d '{"sku": "SKU-005", "available": 3, "silent": true}'

test:
	.venv/bin/pytest

# Needs a fresh stack: make reset up stack-test
stack-test:
	.venv/bin/pytest -m stack tests/smoke

reset:
	docker compose down -v
