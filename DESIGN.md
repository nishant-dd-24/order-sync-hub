# Design

```
Product: order-sync-hub. Audience: an operations lead who opens it when orders look wrong. Web, one page. Surface: tool.
Primary task: see whether anything is stuck or lost, and release it.
Direction: a dispatch ledger. One sentence answers the question, one button acts, a ruled table lists the orders. No cards, stat tiles or charts.
Type: system-ui, chosen because the page must load offline with no font file. 28/600 headline, 16/400 body, 14/400 table, 14/600 table head. Tabular figures.
Color, light: bg #F3F5F1, ink #1B2420, muted #52605A, line #76837B, action #0B5D4E, problem #9A3412
Color, dark:  bg #141A17, ink #E6ECE8, muted #A3B1AA, line #66746C, action #7CC7B2, problem #F0946A
Shape: radius 4 px on the button, 0 on the table, no shadows. Spacing: 4 px base; 8, 12, 16, 24, 40.
Motion: none. Figures change in place.
Icons: one warning triangle, inline SVG, 16 px, only beside a problem.
Copy voice: plain; what happened, then what to do. Sentence case.
Defaults rejected: a grid of stat cards -> one sentence, because equal numbers hide the one that matters; status pills -> plain text.
Allowed exceptions: none.
```
