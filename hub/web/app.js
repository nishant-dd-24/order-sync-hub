// Reads /api/status once a second and says whether anything is stuck or lost.
// Every value from the API goes in as text, never as HTML.
"use strict";

const EVERY = 1000;
const PATIENCE = 5000;
const NOBODY = "nobody answered in 24 hours"; // what n8n writes when an approval form runs out

let answer = null; // the last status
let failures = 0;
let asking = null; // null, "asking", "asked" or "failed"

const $ = (id) => document.getElementById(id);
const number = new Intl.NumberFormat();
const count = (n, noun) => `${number.format(n)} ${noun}${n === 1 ? "" : "s"}`;
const are = (n) => (n === 1 ? "is" : "are");

function time(text, seconds = false) {
  const then = new Date(text);
  const clock = then.toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit", second: seconds ? "2-digit" : undefined, hourCycle: "h23",
  });
  const today = then.toDateString() === new Date().toDateString();
  return today ? clock : `${then.toLocaleDateString([], { day: "numeric", month: "short" })} ${clock}`;
}

// What the page says

function describe(status) {
  const { parked, moving, lost, needs_fix: broken, in_erp: done } = status.orders;
  const waiting = parked + moving;
  const erpDown = status.erp.ok ? "" : `The ERP has not answered since ${time(status.erp.since)}.`;
  const shopifyDown = status.shopify.ok ? "" : `Shopify has not answered since ${time(status.shopify.since)}.`;
  const outage = [erpDown, shopifyDown].filter(Boolean);
  const lostToo = lost > 0 && {
    text: `Shopify also has ${count(lost, "order")} that never reached the hub.`,
    link: "Open the backfill form", href: status.backfill_url,
  };

  if (parked > 0) {
    const page = { problem: true, note: lostToo, ...release(status) };
    if (status.left_parked) {
      return { ...page, headline: `${count(parked, "order")} ${are(parked)} parked.`, detail: [whoLeft(status.left_parked, parked), ...outage, ...page.detail] };
    }
    if (broken === parked) {
      const need = parked === 1 ? "order needs a fix before it" : "orders need a fix before they";
      return {
        ...page, headline: `${number.format(parked)} ${need} can be sent.`,
        detail: ["The table says what is wrong. Fix it in Shopify or in the ERP, then replay.", ...outage, ...page.detail],
      };
    }
    const back = status.erp.since && status.waiting.some((order) => order.reason === "erp_unavailable");
    return {
      ...page, headline: `${count(waiting, "order")} ${are(waiting)} waiting${lost === 0 ? ", none lost" : ""}.`,
      detail: [
        erpDown && `${erpDown} New orders are stored here and will be sent once each.`,
        !erpDown && back && `The ERP has been answering again since ${time(status.erp.since)}.`,
        shopifyDown,
        broken > 0 && `${count(broken, "order")} ${broken === 1 ? "needs" : "need"} a fix first, the table says which.`,
        ...page.detail,
      ],
    };
  }
  if (moving > 0) {
    return {
      problem: outage.length > 0, note: lostToo, headline: `${count(moving, "order")} ${are(moving)} on ${moving === 1 ? "its" : "their"} way to the ERP.`,
      detail: erpDown ? [erpDown, "The hub keeps trying.", shopifyDown] : outage,
    };
  }
  if (lost > 0) {
    return {
      problem: true, headline: `${count(lost, "order")} ${are(lost)} in Shopify but never reached the hub.`,
      detail: ["The backfill form finds what is missing and sends it to the ERP.", ...outage],
      open: { text: "Open the backfill form", href: status.backfill_url },
    };
  }
  if (status.parked_stock.count > 0) {
    const { count: updates, newest } = status.parked_stock;
    const page = release(status);
    return {
      ...page, problem: true, headline: `${count(updates, "stock update")} ${are(updates)} parked.`,
      detail: [
        ...newest.map((update) => `${update.sku}: ${update.text}.`),
        updates > newest.length && `And ${number.format(updates - newest.length)} more.`,
        status.left_parked && whoLeft(status.left_parked, updates), ...outage, ...page.detail,
      ],
    };
  }
  if (status.check_alert) {
    return {
      problem: true, headline: `The nightly check found ${count(status.check.differences, "difference")}.`,
      detail: ["Shopify and the ERP disagree. Nothing is repaired before you say so.", ...outage],
      open: { text: "Review differences", href: status.check_alert.approval_url },
    };
  }
  const all = done === 0 ? "No order has arrived yet."
    : lost === 0 ? `${done === 1 ? "The only order is" : `All ${count(done, "order")} are`} in the ERP.`
    : `${count(done, "order")} ${are(done)} in the ERP.`;
  return {
    problem: outage.length > 0, headline: "Nothing is waiting.",
    detail: [erpDown && `${erpDown} New orders are stored here and will be sent once each.`, shopifyDown, all],
  };
}

/** The one action for parked events: answer the open question, or ask it again. */
function release(status) {
  if (status.alert) {
    return { open: { text: "Review and replay", href: status.alert.approval_url }, detail: [] };
  }
  if (status.left_parked) {
    return { press: { text: asking === "asking" ? "Asking" : "Ask again", run: ask, busy: asking === "asking" }, detail: [] };
  }
  return { detail: ["The approval form will open from here in a moment."] };
}

function whoLeft({ by, at }, parked) {
  return by === NOBODY ? `Nobody answered the last request. It ended at ${time(at)}.` : `${by} left ${parked === 1 ? "it" : "them"} parked at ${time(at)}.`;
}

function matches(check) {
  const compared = check.orders_shopify - check.orders_waiting;
  const orders = `${number.format(Math.max(compared - check.order_differences, 0))} of ${count(check.orders_shopify, "order")}`;
  const stock = `${number.format(check.skus - check.stock_differences)} of ${count(check.skus, "stock figure")} match`;
  const rest = [
    check.orders_waiting > 0 && `${number.format(check.orders_waiting)} ${check.orders_waiting === 1 ? "was" : "were"} waiting`,
    check.differences > 0 && (check.repair_approved ? "the repair was approved" : `${count(check.differences, "difference")} not repaired`),
  ].filter(Boolean);
  return [`${orders} and ${stock}`, ...rest].join(", ");
}

// Putting it on the page. Only what changed is touched, so focus and scroll position stay.

function put(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function show(element, visible) {
  element.toggleAttribute("hidden", !visible); // the property does not exist on an SVG
}

function link(element, href) {
  const safe = /^https?:\/\//.test(href || "") ? href : "";
  if (element.getAttribute("href") !== safe) element.setAttribute("href", safe);
}

function render(page) {
  const detail = (page.detail || []).filter(Boolean).join(" ");
  put($("headline"), page.headline);
  put($("detail"), detail);
  show($("detail"), detail);
  show($("problem"), page.problem);
  document.title = `${page.headline.replace(/\.$/, "")} - order-sync-hub`;

  show($("note"), page.note);
  if (page.note) {
    put($("note-text"), page.note.text);
    put($("note-link"), page.note.link);
    link($("note-link"), page.note.href);
  }
  show($("open"), page.open);
  if (page.open) {
    put($("open-text"), page.open.text);
    link($("open"), page.open.href);
  }
  show($("press"), page.press);
  if (page.press) {
    put($("press"), page.press.text);
    $("press").disabled = Boolean(page.press.busy);
    $("press").onclick = page.press.run;
  }
  const failed = asking === "failed" && page.press;
  put($("failed"), failed ? "The hub did not take the request. Check that it is running, then ask again." : "");
  show($("failed"), failed);
}

function renderFigures(status) {
  show($("demo"), status.demo);
  show($("updated"), true);
  put($("clock"), time(status.now, true));

  show($("waiting"), status.waiting.length);
  const rows = status.waiting.map((order) => [order.name, time(order.received_at, true), number.format(order.tries), order.text]);
  const body = $("orders");
  rows.forEach((cells, at) => {
    const row = body.rows[at] || body.insertRow();
    cells.forEach((text, column) => {
      const cell = row.cells[column] || row.insertCell();
      cell.className = column === 2 ? "number" : "";
      put(cell, text);
    });
  });
  while (body.rows.length > rows.length) body.deleteRow(-1);
  const more = status.orders.parked + status.orders.moving - rows.length;
  show($("more"), more > 0);
  put($("more"), more > 0 ? `${count(more, "older order")} ${are(more)} waiting too.` : "");

  fact($("check"), status.check && status.check.finished_at, status.check && matches(status.check));
  fact($("activity"), status.activity && status.activity.at, status.activity && status.activity.text);
  show($("facts"), status.check || status.activity);
}

function fact(row, at, text) {
  show(row, at);
  if (at) {
    put(row.querySelector("time"), time(at));
    put(row.querySelector(".result"), text);
  }
}

// Talking to the hub

async function ask() {
  asking = "asking";
  render(describe(answer));
  try {
    const response = await fetch("api/dead-letters/ask", { method: "POST", signal: AbortSignal.timeout(PATIENCE) });
    asking = response.ok ? "asked" : "failed";
  } catch {
    asking = "failed";
  }
  await read();
}

async function read() {
  let page;
  try {
    const response = await fetch("api/status", { cache: "no-store", signal: AbortSignal.timeout(PATIENCE) });
    if (response.status === 401) {
      page = {
        problem: true, headline: "The hub asks for the password again.", detail: ["Reload the page to sign in."],
        press: { text: "Reload the page", run: () => location.reload() },
      };
    } else if (response.ok) {
      answer = await response.json();
      failures = 0;
      if (asking === "asked" && !answer.left_parked) asking = null;
      renderFigures(answer);
      page = describe(answer);
    }
  } catch {
    // Handled below, like any other answer that is not a status.
  }
  if (!page && ++failures > 1) {
    page = answer
      ? { problem: true, headline: `Cannot reach the hub since ${time(answer.now, true)}.`, detail: ["The figures below are from then. This page tries again every second."] }
      : { problem: true, headline: "Cannot reach the hub.", detail: ["This page tries again every second. If this lasts, check that the hub is running."] };
  }
  if (page) render(page);
}

async function keepReading() {
  await read();
  setTimeout(keepReading, EVERY);
}

keepReading();
