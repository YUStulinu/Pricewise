# Sample price histories

Made-up histories of three products, recorded the way price-history sites keep them: one row each
time the price changed, with the crossed-out "was" price when the shop showed one. Check one with:

    cd ml && python -m pricewise_ml.discounts ../samples/robot-vacuum-raised-then-cut.csv --fill

| File | What happened | Expected verdict |
|---|---|---|
| `headphones-genuine.csv` | 349 for six weeks, then 279 "was 349" | looks genuine |
| `robot-vacuum-raised-then-cut.csv` | 399, raised to 529 for six weeks, then "399, was 529" | suspicious: raised, then "cut" (legal on paper under the 30-day rule) |
| `laptop-never-charged.csv` | 1,199 then 1,149, then "1,099, was 1,599" | suspicious: the "was" price was never charged |
