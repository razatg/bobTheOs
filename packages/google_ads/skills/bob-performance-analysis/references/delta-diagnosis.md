# Delta Diagnosis

Use for questions asking what caused performance to improve or deteriorate.

## Intent

`performance_delta_diagnosis`

## Required Inputs

- The account's settings and goals (`./bob resources google-ads` names the account; commands read its settings themselves)
- `account_network_period` slices for both comparison periods (Tier 1)
- `campaign_network_period` slices for both comparison periods (Tier 2a)
- `change_history` raw output for the same date window (Tier 2b — no extra fetch needed)
- `adgroup_primary_conversion_period` slices on demand for top deviating campaigns (Tier 3)

## CLI Commands

**Tier 1 — Account × Network (aggregated from bootstrap raw files):**
```bash
./bob data-manifest --query account_network_period --from <start> --to <end>
./bob aggregate --grain account_network_period --from <start> --to <end>
```

**Tier 2a — Campaign × Network:**
```bash
./bob data-manifest --query campaign_network_period --from <start> --to <end>
./bob aggregate --grain campaign_network_period --from <start> --to <end>
```

**Tier 2b — Change history correlation (no new fetch — reuse bootstrap output):**
```bash
./bob data-manifest --query change_history --from <start> --to <end>

# Filter for a campaign and date window (read CSV and filter by campaign_id and changed_at date)
# changed_at format: YYYY-MM-DD HH:MM:SS — compare first 10 chars to date range
# campaign_id column matches the campaign IDs from Tier 2a output
```

**Tier 3 — Ad Group × Network (on demand; reuse complete local coverage first):**
```bash
./bob data-manifest --query adgroup_primary_conversion_period --from <start> --to <end>
# Fetch only missing evidence, including --reason and --question.
./bob fetch --query adgroup_primary_conversion_period --from <start> --to <end> --reason "ad-group drill-down" --question "<user question>"
./bob aggregate --grain adgroup_primary_conversion_period --from <start> --to <end>
```

## Diagnosis Order

Work top-down. Show each tier's result before drilling deeper.

**Step 1 — Confirm account movement.**
Read Tier 1 slices. State what moved: primary goal, cost, CTR %, CTI %, conversion_rate %. Confirm direction and magnitude.

**Step 2 — Attribute by network.**
From Tier 1 network breakdown: which network(s) drove the majority of the absolute delta? Rank by absolute delta contribution, not percent change alone.

**Step 3 — Top campaign contributors.**
From Tier 2a: rank campaigns by absolute delta in primary goal and cost. Separate:
- High-volume campaigns with meaningful delta (most important).
- Low-volume campaigns with high percent change (note but do not overstate).
- Volume drivers: impressions / clicks changed, efficiency stable.
- Efficiency drivers: CTI % / conversion_rate % changed, impressions stable.

**Step 4 — Ad group drill-down (Tier 3).**
Trigger when: a single campaign accounts for > 30% of total delta OR user explicitly asks "which ad group". Prepare `adgroup_primary_conversion_period` for the same date window and inspect those campaign(s). This supplies impressions, clicks, cost and primary conversions by ad group/network. Primary conversions are not separate installs or in-app conversions: label them explicitly and do not attribute an install/in-app delta using a different conversion definition.

**Step 5 — Change history overlay.**
For every campaign identified in Steps 3–4, call `correlate_change_history()` for the comparison period. Surface any bid, budget, conversion action, status, or asset changes that overlap in time and entity. State the change and its proximity to the performance shift. Do not assert causality from timing alone — say "change coincides with shift" not "change caused shift".

## Driver Rules

- Contribution to delta > percent change alone.
- Do not overstate low-volume movements.
- Volume movement: impressions / clicks changed, efficiency stable → budget, targeting, or auction competitiveness.
- Efficiency movement: conversions per click changed, impressions stable → bid strategy, creative quality, or conversion action change.

## Output

1. Account movement confirmation (one sentence).
2. Network attribution table: network | current | baseline | Δ abs | Δ %.
3. Top campaign drivers table: campaign | network | metric | Δ abs | Δ % | driver type.
4. Ad group table if Tier 3 triggered.
5. Change history events for implicated campaigns: changed_at | campaign | change_type | old_value | new_value.
6. Most likely cause (one sentence).
7. What needs follow-up before recommending bid or budget changes.

## Wiki / Artefact

Once the diagnosis is on screen, proactively offer to save — don't wait to be asked:

```
Save diagnosis to wiki? → wiki/analyses/delta-<period>-<YYYY-MM-DD>.md
```

File structure:

```markdown
---
date: <YYYY-MM-DD>
intent: performance_delta_diagnosis
period: <period>
---

# Delta Diagnosis: <period> (<start>–<end> vs <baseline_start>–<baseline_end>)

## Account Movement
<sentence>

## Network Attribution
| Network | Current | Baseline | Δ abs | Δ % |
|---|---|---|---|---|

## Top Campaign Drivers
| Campaign | Network | Metric | Δ abs | Δ % | Driver type |
|---|---|---|---|---|---|

## Ad Group Breakdown
| Campaign | Ad Group | Network | Metric | Δ abs | Δ % |
|---|---|---|---|---|---|

## Change History Events
| Date | Campaign | Change type | Old value | New value |
|---|---|---|---|---|

## Most Likely Cause
<sentence>

## Open Questions / Follow-up
- <list>
```
