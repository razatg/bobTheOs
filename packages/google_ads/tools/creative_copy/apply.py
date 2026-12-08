"""Creative-copy proposals: the final choices, saved for approval. They go live through bob_make_live
(packages/google_ads/apply/creative_copy.py)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from lib.bob.platform.core import *
from lib.bob.platform.data import *
from packages.google_ads.tools.google_ads import *
from lib.bob.platform.presentation import *
from .suggest import *
from .rules import validate_copy


def _merge_proposal_choices(plan: dict, choices: list[dict]) -> list[dict]:
    """Accept existing agent suggestions or complete candidate rows, retaining evidence."""
    import copy
    baseline = plan.get('changes', [])
    result = []
    editable = {'campaign_id', 'campaign_name', 'ad_group_id', 'ad_group_name', 'ad_id', 'asset_id',
                'field_type', 'current_text', 'suggested_text', 'action', 'rationale'}
    identity = ('ad_group_id', 'ad_id', 'asset_id', 'field_type')
    for choice in choices:
        if not isinstance(choice, dict):
            die('each creative choice must be an object')
        if 'id' in choice or 'text' in choice:
            if set(choice) - {'id', 'text', 'rationale'} or 'id' not in choice or 'text' not in choice:
                die('suggestions require id and text, with optional rationale')
            matches = [row for index, row in enumerate(baseline, 1)
                       if str(row.get('group_id') if plan.get('groups') else index) == str(choice['id'])]
            if not matches:
                die(f"suggestion ID {choice['id']} is absent from the candidate plan")
            for row in matches:
                item = copy.deepcopy(row)
                item.update(suggested_text=choice['text'], action='replace',
                            rationale=choice.get('rationale') or row.get('rationale') or 'Selected by the baseline performance review')
                result.append(item)
        else:
            matches = [row for row in baseline if all(str(row.get(key, '')) == str(choice.get(key, '')) for key in identity)]
            if len(matches) > 1:
                die('candidate identity is ambiguous; regenerate the candidate plan')
            base = matches[0] if matches else {}
            unexpected = set(choice) - editable - set(base)
            if unexpected:
                die('unsupported creative fields: ' + ', '.join(sorted(unexpected)))
            if base and choice.get('current_text', base['current_text']) != base['current_text']:
                die('current copy differs from the candidate evidence')
            item = copy.deepcopy(base)
            item.update(choice)
            if base:
                item.setdefault('rationale', 'Selected by the baseline performance review')
            result.append(item)
    identities = [tuple(str(row.get(key, '')) for key in identity) for row in result]
    if len(set(identities)) != len(identities):
        die('duplicate creative choices; each target may appear only once')
    for index, row in enumerate(result, 1):
        if row.get('apply_status') == 'applied':
            die('an already-applied asset cannot be proposed again')
        row['change_index'] = index
    return result


def creative_copy_propose(args: argparse.Namespace) -> None:
    """Save final asset choices without requiring an agent to hand-edit a mutation file."""
    import copy
    import yaml
    profile = load_profile(required=True)
    account = str(profile['google_ads_customer_id']).replace('-', '')
    original, target = Path(args.plan).resolve(), Path(args.output).resolve()
    wiki = account_wiki_dir(account).resolve()
    if not original.is_relative_to(wiki) or not target.is_relative_to(wiki):
        die('creative proposals must stay in the selected account wiki')
    plan = yaml.safe_load(original.read_text())
    if str(plan.get('customer_id', '')).replace('-', '') != account or plan.get('applied'):
        die('creative baseline must be unapplied and belong to the selected account')
    if plan.get('apply_results') or plan.get('applied_at') or plan.get('last_apply_at'):
        die('execution has started; preserve receipts and reconcile or retry the existing plan')
    changes = json.loads(args.changes_json)
    errors = []
    if not isinstance(changes, list) or len(changes) > 1000:
        die('changes must be a bounded list')
    changes = _merge_proposal_choices(plan, changes)
    for index, change in enumerate(changes, 1):
        if not change.get('rationale'):
            die(f'creative choice #{index} requires an evidence-backed rationale')
        if change.get('action') not in {'replace', 'pause'} or not change.get('current_text'):
            die('creative choices require a supported action and the exact current text')
        if any(not str(change.get(field, '')).isdigit() for field in ('ad_group_id', 'ad_id', 'asset_id')):
            die('creative choices require exact ad group, ad and asset IDs')
        if change['action'] == 'replace':
            text = str(change.get('suggested_text') or '')
            protected = tuple(name for name in profile.get('goals', {}).get('protected_names', [])
                              if name.casefold() in change['current_text'].casefold())
            reasons = validate_copy(text, str(change.get('field_type', '')), protected_terms=protected)
            if reasons:
                errors.append({'row': index, 'asset_id': change['asset_id'], 'field': change.get('field_type'),
                               'text': text, 'characters': len(text),
                               'limit': {'HEADLINE': 30, 'DESCRIPTION': 90}.get(change.get('field_type')),
                               'reasons': list(reasons)})
    if errors:
        print(json.dumps({'saved': False, 'errors': errors}))
        raise SystemExit(2)
    plan.setdefault('baseline_changes', copy.deepcopy(plan.get('changes', [])))
    plan.update(changes=changes, decision_required=True, applied=False)
    for key in ('groups', 'approved_hash', 'apply_results', 'applied_at', 'applied_by', 'decision_id'):
        plan.pop(key, None)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(plan, sort_keys=False, allow_unicode=True))
    from kernel.runtime.make_live import plan_hash
    print(json.dumps({'saved': True, 'proposal': str(target), 'plan_hash': plan_hash(plan),
                      'status': 'Draft saved; not live. After the user approves these exact changes, make them '
                                'live with bob_make_live (google-ads, creative-copy-apply); live checks run then.'}))


__all__ = [name for name in globals() if not name.startswith("__")]
