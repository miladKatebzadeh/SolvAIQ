"""Versioned, inert action descriptions. No dispatcher or executable code."""
import json
import unicodedata

CATALOG_VERSION = 1
MAX_ACTIONS = 3
ALL_SOURCES = ('docker', 'jenkins', 'prometheus', 'alertmanager')
# The catalog is deployment-owned code, never populated from an LLM or MCP tool.
CATALOG = {
    'review_evidence': ('Review incident evidence', ALL_SOURCES, False, 'read_only'),
    'inspect_container': ('Inspect container state', ('docker',), False, 'read_only'),
    'review_build': ('Review failed build evidence', ('jenkins',), False, 'read_only'),
    'observe_metrics': ('Observe metric trend', ALL_SOURCES, True, 'read_only'),
    'review_alert': ('Review firing alert', ('prometheus', 'alertmanager'), False, 'read_only'),
    'restart_container': ('Manual container restart', ('docker',), False, 'change'),
    'retry_build': ('Manual retry of failed build', ('jenkins',), False, 'change'),
    'escalate': ('Escalate to service owner', ALL_SOURCES, False, 'manual'),
}


class ActionError(ValueError):
    pass


def catalog_for(source):
    return {kind: {'label': label, 'window': window, 'effect': effect}
        for kind, (label, sources, window, effect) in CATALOG.items() if source in sources}


def _text(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ActionError('Action rationale must be nonempty and at most 500 characters.')
    value = value.strip()
    if any(unicodedata.category(c).startswith('C') and c not in '\n\t' for c in value):
        raise ActionError('Action rationale contains unsupported control characters.')
    return value


def _candidate(item, source):
    if not isinstance(item, dict) or set(item) != {'kind', 'parameters', 'rationale'}:
        raise ActionError('Use only the supported action fields.')
    kind = item['kind']
    catalog = catalog_for(source)
    if not isinstance(kind, str) or kind not in catalog:
        raise ActionError('Action is not supported for this incident source.')
    entry = catalog[kind]
    params = item['parameters']
    if not isinstance(params, dict):
        raise ActionError('Parameters must be an object.')
    if entry['window']:
        if set(params) != {'window_minutes'} or type(params['window_minutes']) is not int or not 5 <= params['window_minutes'] <= 60:
            raise ActionError('Metric observation requires an integer window of 5–60 minutes.')
    elif params:
        raise ActionError('This action accepts no parameters.')
    return {'kind': kind, 'parameters': dict(params), 'rationale': _text(item['rationale'], 500)}


def model_prompt(source):
    catalog = catalog_for(source)
    if not catalog:
        return ''
    options = {kind: {'parameters': {'window_minutes': 'integer 5–60'} if row['window'] else {},
        'description': row['label']} for kind, row in catalog.items()}
    return ('\nCONTROLLED MODE: tool_name and tool_target must be empty. No action is authorized. '
        'Optionally include action_candidates (0–3 items) in the JSON response. '
        'Each item must have exactly kind, parameters, rationale (nonempty plain text, max 500 chars). '
        'Do not include target, command, tool name, URL, code, credentials, or extra fields. '
        'Choose only relevant candidates from this server-defined catalog: ' + json.dumps(options)
        + '. Candidates are advisory and require human review; omit them if uncertain.')


def model_candidates(reply, source):
    """Fail closed on malformed optional suggestions; retain the diagnostic report."""
    try:
        if not isinstance(reply, str) or len(reply) > 65536:
            return []
        payload = json.loads(reply)
        if not isinstance(payload, dict) or payload.get('incident_detected') is not True:
            return []
        if payload.get('tool_name') or payload.get('tool_target'):
            return []
        items = payload.get('action_candidates', [])
        if not isinstance(items, list) or len(items) > MAX_ACTIONS:
            return []
        result = [_candidate(item, source) for item in items]
        if len({item['kind'] for item in result}) != len(result):
            return []
        return result
    except (ValueError, TypeError, RecursionError):
        return []


def bind_actions(items, scope, evidence):
    """Build canonical snapshots from operator selections and server-owned data."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ACTIONS:
        raise ActionError('Select between one and three structured actions.')
    if not isinstance(scope, dict) or scope.get('source') not in ALL_SOURCES or not scope.get('resource'):
        raise ActionError('A supported incident target is required.')
    if not isinstance(evidence, list):
        raise ActionError('Analysis evidence is unavailable.')
    result = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {'kind', 'parameters', 'rationale', 'evidence_index'}:
            raise ActionError('Unexpected action fields.')
        candidate = _candidate({k: item[k] for k in ('kind', 'parameters', 'rationale')}, scope['source'])
        index = item['evidence_index']
        if type(index) is not int or not 0 <= index < len(evidence):
            raise ActionError('Select an evidence item from this analysis.')
        quote = evidence[index]
        if not isinstance(quote, str) or not quote.strip() or len(quote) > 1000:
            raise ActionError('Evidence item is not usable.')
        kind = candidate['kind']
        entry = catalog_for(scope['source'])[kind]
        result.append({**candidate, 'catalog_version': CATALOG_VERSION,
            'label': entry['label'], 'effect': entry['effect'],
            'target': {key: scope[key] for key in ('incident_id', 'source', 'resource')},
            'evidence_index': index, 'evidence_text': quote})
    if len({row['kind'] for row in result}) != len(result):
        raise ActionError('Do not repeat the same action type.')
    return result


def validate_snapshot(items, scope, evidence):
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise ActionError('Invalid structured action snapshot.')
    try:
        original = [{key: item[key] for key in ('kind', 'parameters', 'rationale', 'evidence_index')} for item in items]
        expected = bind_actions(original, scope, evidence)
    except (KeyError, TypeError):
        raise ActionError('Invalid structured action snapshot.') from None
    # Canonical serialization also distinguishes bool from int.
    if json.dumps(items, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ActionError('Structured action snapshot changed or is no longer supported.')
