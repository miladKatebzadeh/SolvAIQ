"""Deployment-owned rules for manual review. No model calls or execution."""
import json

from django.conf import settings

from apps.mcp.action_schema import ActionError, CATALOG, validate_snapshot

VERSION = 1
CHANGE_KINDS = {key for key, row in CATALOG.items() if row[3] == 'change'}


def _rule(scope):
    try:
        rules = json.loads(settings.OPSHUB_WORKFLOW_POLICY)
        rule = rules.get(scope['source'], {}).get(scope['resource'], {})
    except (AttributeError, ValueError, TypeError, KeyError, RecursionError):
        return {}
    if not isinstance(rule, dict) or set(rule) - {
        'environment', 'blast_radius', 'allow', 'rollback_verified'
    }:
        return {}
    return rule


def assess(plan):
    """Compute stable facts from a validated snapshot and an exact resource match."""
    reasons = []
    actions = []
    rule = _rule(plan.scope)
    environment = rule.get('environment')
    if environment not in ('production', 'staging', 'development'):
        environment = 'unknown'
    radius = rule.get('blast_radius')
    if type(radius) is not int or radius < 1:
        radius = None
    if plan.schema_version == 1 and not plan.action_snapshot:
        # Historical review remains possible, but cannot authorize a start.
        return dict(version=VERSION, risk='unknown', environment=environment,
            blast_radius=radius, actions=[], reasons=[], legacy=True)
    try:
        if plan.schema_version != 2 or not isinstance(plan.report_snapshot, dict):
            raise ActionError('Unsupported plan schema.')
        validate_snapshot(plan.action_snapshot, plan.scope, plan.report_snapshot.get('evidence'))
    except ActionError as exc:
        reasons.append(str(exc))
    else:
        actions = [item['kind'] for item in plan.action_snapshot]
    changes = CHANGE_KINDS.intersection(actions)
    risk = 'medium' if 'escalate' in actions else 'low'
    if changes:
        risk = 'high'
        if environment not in ('development', 'staging'):
            reasons.append('Changes require a known non-production environment.')
        if radius != 1:
            reasons.append('Changes require a verified blast radius of one affected resource.')
        if len(changes) != 1:
            reasons.append('Only one change is permitted per plan.')
        if not plan.rollback.strip() or plan.rollback.strip().casefold() in ('none', 'n/a', 'tbd', '-'):
            reasons.append('Document the rollback procedure and stop conditions.')
        for field, message in (
            ('allow', 'Change is not explicitly allowed for this resource.'),
            ('rollback_verified', 'Rollback capability is not verified for this change.'),
        ):
            values = rule.get(field)
            if not isinstance(values, list) or not all(isinstance(v, str) and v in CHANGE_KINDS
                    for v in values) or not changes.issubset(values):
                reasons.append(message)
    return dict(version=VERSION, risk='critical' if reasons else risk,
        environment=environment, blast_radius=radius, actions=actions, reasons=reasons, legacy=False)


def decision(plan, owner, reviewer=None):
    facts = assess(plan)
    reasons = list(facts['reasons'])
    if plan.policy_snapshot and plan.policy_snapshot != facts:
        reasons.append('Policy changed. Cancel and submit a fresh plan.')
    if CHANGE_KINDS.intersection(facts['actions']):
        if not plan.policy_snapshot:
            reasons.append('Replan this change under the current policy.')
        if not owner.groups.filter(name='OpsHub Change Operators').exists():
            reasons.append('Owner lacks change operator membership.')
        if reviewer is not None and not reviewer.groups.filter(name='OpsHub Change Reviewers').exists():
            reasons.append('Reviewer lacks change reviewer membership.')
    if facts['legacy'] and plan.state == 'approved':
        reasons.append('Legacy text-only plans must be replanned before manual start.')
    return {**facts, 'reasons': reasons}
