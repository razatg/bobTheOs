---
name: e2e-ads
description: Spend, clicks and budgets on the e2e test ad platform (Bob's end-to-end tests only).
---

Run `report --from YYYY-MM-DD --to YYYY-MM-DD` for spend and clicks. To change a daily budget, run
`budget-propose --budget N`, show the user the change, and after their approval call `bob_make_live` with
`budget-apply`, the proposal it saved and the approval hash it printed.
