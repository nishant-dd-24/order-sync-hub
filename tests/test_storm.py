"""Random traffic with six workers. STORM_SEEDS=1-40 runs other seeds than the usual six."""

import os
from random import Random

import pytest

from hub import queue
from mocks.common import SKUS
from support import World, fresh_schema

WORKERS = 6
STEPS = 220


def seeds():
    first, _, last = os.environ.get("STORM_SEEDS", "1-6").partition("-")
    return range(int(first), int(last or first) + 1)


@pytest.mark.parametrize("stock, most", [(500, 600), (3, 6)], ids=["enough stock", "too little stock"])
@pytest.mark.parametrize("seed", seeds())
def test_storm(seed, stock, most):
    with fresh_schema() as url:
        # The conflict log is exact only while webhooks arrive faster than the settle time.
        world = World(url, settle_seconds=6)
        try:
            for sku in SKUS[:30]:
                world.erp.set_stock(sku, stock)
                world.shopify.set_stock(sku, stock)
            world.settle()
            world.pair()
            storm(world, Random(seed), most)
        finally:
            world.close()


def storm(world, chance, most=600):
    orders, edited, sent, steps = [], set(), [], iter(range(STEPS))

    def deliver(webhooks):
        world.send(webhooks)
        sent.extend(webhooks)

    def step():
        dice = chance.random()
        if dice < 0.55 or not orders:
            orders.append(world.shopify.place_order(
                {sku: chance.randint(1, 3) for sku in chance.sample(SKUS[:30], chance.randint(1, 3))}))
            if chance.random() < 1 / 3:
                deliver(world.webhooks("inventory_levels/"))
        elif dice < 0.65:
            deliver([chance.choice(sent)])
        elif dice < 0.75:
            order = chance.choice(orders)
            sku = next(iter(world.shopify.units(order)))
            for _ in range(2):
                world.shopify.edit_order(order, {sku: chance.randint(0, 5)})
            deliver(reversed(world.webhooks("orders/")))
        elif dice < 0.87:
            world.erp.set_stock(chance.choice(SKUS[:30]), chance.randint(0, most))
        elif dice < 0.93:
            sku = chance.choice(SKUS[:30])
            edited.add(sku)
            world.shopify.set_stock(sku, chance.randint(0, most))
        else:
            world.erp_down = not world.erp_down
        deliver(world.shopify.waiting())
        world.erp.deliver(world.http)

    def calm():
        """One step at a time. Then the ERP is up and replays run until nothing is open."""
        if next(steps, None) is not None:
            step()
            return False
        world.erp_down = False
        world.deliver()
        queue.replay(world.conn, "storm")
        if world.shopify.waiting() or world.erp.waiting():
            return False
        world.skip_waits()
        return world.open_events() == 0 and not world.shopify.waiting() and not world.erp.waiting()

    world.run_workers(WORKERS, until=calm)

    assert len(orders) > 80
    assert sorted(world.erp_orders()) == orders
    assert world.erp.db.execute("select count(*) from orders").fetchone()[0] == len(orders)
    assert world.drift()["differences"] == 0
    world.assert_stock_is_equal()
    assert {conflict.entity.removeprefix("stock:") for conflict in world.conflicts()} <= edited
