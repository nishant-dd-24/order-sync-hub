// Shows the newest orders of this mock and reads them again every second.
"use strict";

const $ = (id) => document.getElementById(id);
const NUMBERS = ["Units", "Total"];
let name = "This system";

function put(element, text) {
  if (element.textContent !== String(text)) element.textContent = text;
}

function fill(row, cells, tag, columns) {
  cells.forEach((text, at) => {
    const cell = row.children[at] || row.appendChild(document.createElement(tag));
    cell.className = NUMBERS.includes(columns[at]) ? "number short" : "short";
    put(cell, text);
  });
}

async function read() {
  try {
    const response = await fetch("_mock/orders", { cache: "no-store", signal: AbortSignal.timeout(3000) });
    const { title, count, columns, rows } = await response.json();
    name = title === "ERP" ? "The ERP" : title;
    document.title = title;
    put($("title"), title);
    put($("headline"), `${count.toLocaleString()} ${count === 1 ? "order" : "orders"}`);
    $("detail").hidden = true;
    $("list").hidden = rows.length === 0;
    fill($("columns"), columns, "th", columns);
    rows.forEach((cells, at) => fill($("orders").rows[at] || $("orders").insertRow(), cells, "td", columns));
    while ($("orders").rows.length > rows.length) $("orders").deleteRow(-1);
  } catch {
    put($("headline"), `${name} is not answering.`);
    put($("detail"), "The orders below are from before. This page tries again every second.");
    $("detail").hidden = $("list").hidden;
  }
  setTimeout(read, 1000);
}

read();
