"""Pair the SKUs of both sides."""


def pair_skus(conn, shopify, erp) -> dict:
    """Bring sku_map up to date and take a first stock reading of every new pair.

    Pairs the hub already knows keep their figures. Return how many there are and what has no partner.
    """
    in_shopify, seen, repeated = {}, set(), set()
    for sku, item, available, version in shopify.inventory():
        if sku in seen:
            repeated.add(sku)
        seen.add(sku)
        if available is not None:
            in_shopify[sku] = (item, available, version)
    if repeated:
        raise ValueError(f"These SKUs belong to more than one Shopify variant: {', '.join(sorted(repeated))}")
    in_erp = erp.stock()

    pairs = sorted(in_shopify.keys() & in_erp.keys())
    with conn.transaction():
        conn.execute(
            """delete from sku_map m where not exists (
                 select 1 from unnest(%s::text[], %s::bigint[]) p(sku, item)
                  where p.sku = m.sku and p.item = m.inventory_item_id)""",
            (pairs, [in_shopify[sku][0] for sku in pairs]))
        for sku in pairs:
            item, available, version = in_shopify[sku]
            new = conn.execute("insert into sku_map values (%s, %s) on conflict do nothing", (sku, item)).rowcount
            if new:
                # Shopify's figure already leaves out the units on orders the hub knows.
                conn.execute(
                    """insert into stock_state (sku, erp_available, erp_seq, shopify_available, shopify_version,
                                                shopify_sold)
                       values (%s, %s, %s, %s, %s,
                               coalesce((select units from waiting_units where sku = %s), 0))""",
                    (sku, *in_erp[sku], available, version, sku))
    return {"paired": len(pairs), "only_in_shopify": sorted(in_shopify.keys() - in_erp.keys()),
            "only_in_erp": sorted(in_erp.keys() - in_shopify.keys())}
