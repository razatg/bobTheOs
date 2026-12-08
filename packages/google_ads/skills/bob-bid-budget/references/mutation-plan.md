# Mutation Plan — Review and Apply

## Workflow

1. Recover a matching saved proposal first. Run `bid-budget-recommend` only for a new or explicitly rebuilt proposal.
2. Show the returned readable review artifact to the user; keep the YAML and approval hash internal.
3. Record/link the decision, get the saved draft's hash with `bid-budget-validate` (offline), and obtain approval for that exact proposal.
4. Only after explicit approval ("make it live", "apply it", "go ahead") — call `bob_make_live` (Step 3). It reads current campaign settings before executing. Campaigns failing live checks are held while eligible campaigns proceed. Report each outcome and reason from receipts and link the refreshed review CSV. If the entire live read times out, no mutation is sent; report the execution blocker without withdrawing the earlier recommendation. Never retry unknown mutation outcomes without reconciliation.

## Step 1 — Generate Plan

```bash
./bob bid-budget-recommend --dry-run   # preview without writing files
./bob bid-budget-recommend              # write CSV + YAML
```

Output files:
- `data/processed/bid-budget-recs/{customer}_{YYYY-MM-DD}.csv`
- `wiki/{customer_id}/action-items/bid-budget-{YYYY-MM-DD}.yaml`

For an existing proposal, search with `./bob search "<proposal or campaign identifier>" --kind action`, read the matching YAML and inspect scope, decision and execution receipts. Missing hash output does not require rebuilding: `./bob bid-budget-validate --plan <saved-plan>` recalculates it offline. Confirm that explicit approval covers that exact saved proposal; a matching hash alone is not consent. If the plan is missing or ambiguous, resolve that before execution. Do not ask for a special phrase to continue.

## Step 2 — Present to User

Present a summary table before asking for approval:

```
Campaign                                       Action              Cur tCPA  New tCPA  Cur Bgt   New Bgt
─────────────────────────────────────────────────────────────────────────────────────────────────────────
Acme_iOS_SEARCH_Stable                         increase_bid        $65.00    $71.50    $5,000    —
Acme_iOS_CONTENT_Promo                         decrease_bid        $90.00    $81.00    $3,000    —
Acme_Android_SEARCH_Growth                     hold                —         —         —         —
```

State the holds and skips with reasons. Bob should call out the 1-2 campaigns that matter most.

## Step 3 — Apply (Only After Explicit Approval)

Call the `bob_make_live` tool: plugin `google-ads`, command `bid-budget-apply`,
plan `wiki/{customer_id}/action-items/bid-budget-YYYY-MM-DD.yaml`, approval_hash = the hash
`bid-budget-validate` printed for it.

Bob:
- Refuses a plan that is already live, changed since approval, or has an unknown outcome
- Checks the user's READ & WRITE permission on the account now
- Runs the apply with the user's own Google sign-in: target CPA changes, then budget changes
- Writes the receipts into the plan: `applied`, `applied_at`, `applied_by: "bid-budget-apply"`, `apply_results`
- Returns each campaign field's receipt and a summary table

`applied` becomes true only when every requested field succeeds. Partial executions keep applied, held, failed and unknown receipts in the plan. Retry unfinished fields from the existing plan; successful fields are never resent. Changed proposal values require approval again. Do not expose hashes or internal YAML links to the user.

## Safety Gates

- Bob must show the plan table before any `bob_make_live` call — no silent applies.
- If the user says "undo" or "revert" after applying, Bob cannot reverse via API. Tell the user to log into Google Ads directly.
- If the YAML cannot be recovered through selected-account search or an existing artifact link, explain the missing evidence and ask for the plan or offer a rebuild for review. Never assume a missing hash means a missing plan.

## Dependencies

```bash
pip install google-ads pyyaml
```

Hosted Bob hands the read command the user's Google sign-in for each job, and hands the apply run its own copy (`bob_make_live`). No credential path is kept in the conversation.
