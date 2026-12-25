create table events (
  id              bigint generated always as identity primary key,
  source          text not null check (source in ('shopify','erp','backfill','repair')),
  delivery_id     text not null,
  topic           text not null,
  entity          text not null,                 -- 'order:1001' or 'stock:SKU-001'
  order_id        bigint generated always as (case when entity like 'order:%' then substr(entity, 7)::bigint end) stored,
  version         bigint not null,               -- orders and Shopify stock: microseconds; ERP stock: seq
  payload         jsonb not null,
  status          text not null default 'pending' check (status in ('pending','in_progress','applied','skipped','dead')),
  reason          text,
  attempts        int not null default 0,        -- retry budget, reset by a replay
  claim_no        int not null default 0,        -- fencing token, never reset
  replays         int not null default 0,
  next_attempt_at timestamptz not null default now(),
  lease_until     timestamptz,
  settled         boolean not null default false,
  last_error      text,
  notified_at     timestamptz,
  received_at     timestamptz not null default now(),
  finished_at     timestamptz,
  unique (source, delivery_id)
);
create unique index events_one_in_flight on events (entity) where status = 'in_progress';
create index events_ready on events (next_attempt_at, id) where status = 'pending';
create index events_open  on events (order_id, version desc) where status in ('pending','in_progress','dead');

create table sku_map (
  sku               text primary key,
  inventory_item_id bigint not null unique
);
create table order_state (                       -- what the ERP holds, as far as the hub knows
  order_id     bigint primary key,
  version      bigint not null,
  content_hash text not null,
  erp_id       text not null,
  units        jsonb not null,                   -- {"SKU-001": 2}; {} once cancelled
  synced_at    timestamptz not null default now()
);
create table stock_state (
  sku               text primary key references sku_map on delete cascade,
  erp_available     int not null,
  erp_seq           bigint not null,
  sold              bigint not null default 0,   -- net units on orders the ERP has accepted since the hub started
  shopify_available int not null,                -- last figure seen in, or written to, Shopify
  shopify_sold      bigint not null default 0,   -- units the hub knew to be sold when it saw that figure
  shopify_version   bigint not null default 0,
  updated_at        timestamptz not null default now()
);

-- Orders the ERP has not accepted in their newest known version.
create view waiting_orders as
select distinct on (e.order_id)
       e.order_id, e.entity, e.payload, e.status, e.reason, e.attempts,
       e.next_attempt_at, e.received_at, s.units as erp_units
  from events e left join order_state s using (order_id)
 where e.order_id is not null and e.status in ('pending','in_progress','dead')
   and e.version > coalesce(s.version, -1)
 order by e.order_id, e.version desc;

-- Units on those orders, net of what the ERP already holds for the same order.
create view waiting_units as
select sku, sum(units)::int as units
  from (select l.sku, l.quantity as units
          from waiting_orders w, jsonb_to_recordset(w.payload -> 'lines') as l(sku text, quantity int)
         where not coalesce((w.payload ->> 'cancelled')::boolean, false)
        union all
        select u.key, -u.value::int from waiting_orders w, jsonb_each_text(coalesce(w.erp_units, '{}')) u) x
 group by sku having sum(units) <> 0;

create view stock_view as
select s.*, m.inventory_item_id, s.sold + w.units as known_sold,
       greatest(s.erp_available - w.units, 0) as expected,
       (s.shopify_available - (s.sold + w.units - s.shopify_sold))::int as explained
  from stock_state s join sku_map m using (sku)
  cross join lateral (select coalesce(sum(u.units), 0)::int as units from waiting_units u where u.sku = s.sku) w;

create table conflicts (                         -- both sides changed it; the owner's value won
  id          bigint generated always as identity primary key,
  event_id    bigint not null references events,
  entity      text not null,
  field       text not null,
  owner       text not null check (owner in ('shopify','erp')),
  owner_value text,
  other_value text,
  created_at  timestamptz not null default now()
);
create table alerts (
  id           bigint generated always as identity primary key,
  kind         text not null check (kind in ('dead_letters','drift')),
  text         text not null,
  approval_url text not null,
  status       text not null default 'open' check (status in ('open','closed')),
  created_at   timestamptz not null default now(),
  closed_at    timestamptz,
  closed_by    text,
  in_slack     boolean not null default false  -- Slack has a message about this alert or the one it replaced
);
create table audit_log (
  id     bigint generated always as identity primary key,
  at     timestamptz not null default now(),
  actor  text not null check (actor <> ''),
  action text not null,
  detail jsonb not null default '{}'
);
create table drift_runs (
  id             bigint generated always as identity primary key,
  started_at     timestamptz not null default now(),
  finished_at    timestamptz,
  orders_shopify int,
  orders_erp     int,
  orders_waiting int,
  skus           int,
  differences    int
);
create table drift_items (
  id               bigint generated always as identity primary key,
  run_id           bigint not null references drift_runs on delete cascade,
  entity           text not null,
  kind             text not null check (kind in ('missing_in_erp','extra_in_erp','field_mismatch')),
  field            text,
  shopify_value    text,
  erp_value        text,
  payload          jsonb,
  repair_queued_at timestamptz
);
create table endpoints (                         -- written only when ok changes, so since is true
  name       text primary key check (name in ('shopify','erp')),
  ok         boolean not null,
  since      timestamptz not null default now(),
  last_error text
);

-- One row each. The first holds a fresh count until it is old enough to be compared.
create table order_count_reading (
  only_row   boolean primary key default true check (only_row),
  shopify    int not null,
  counted_at timestamptz not null
);
create table order_count (
  only_row   boolean primary key default true check (only_row),
  shopify    int not null,
  counted_at timestamptz not null,
  missing    int not null
);
