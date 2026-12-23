SHOP = http://localhost:8001
ERP = http://localhost:8002
HUB = http://localhost:8000
CURL = curl -fsS -o /dev/null

# Wait until every webhook has arrived and nothing is on its way any more.
SETTLE = timeout 180 sh -c 'until curl -fsS $(SHOP)/_mock/state | grep -q "\"outbox\":0" \
	&& curl -fsS $(HUB)/api/status | grep -q "\"pending\":0"; do sleep 0.3; done'

.PHONY: up load order sale outage restore test reset

up:
	test -f .env || cp .env.example .env
	docker compose up -d --build --wait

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

test:
	.venv/bin/pytest

reset:
	docker compose down -v
