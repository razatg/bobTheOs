"""Which Google Ads commands give a post its ledger type (kernel.memory.ledger)."""

POST_KINDS = {
    "bid-budget-propose": "proposal",
    "bid-budget-validate": "proposal",
    "creative-copy-propose": "proposal",
    "suggest-static-variants": "proposal",
    "bid-budget-apply": "receipt",
    "creative-copy-apply": "receipt",
    "static-variants-apply": "receipt",
    "bid-budget-retrospective": "review",
}
