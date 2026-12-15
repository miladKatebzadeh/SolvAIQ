"""Mine a single Docker tail without retaining arbitrary log text."""

MAX_CHARS = 32768
MAX_LINES = 20
ERRORS = frozenset('error fatal panic exception failed failure critical traceback'.split())
TERMS = ERRORS | frozenset("""
debug info warn warning trace success started stopped starting running ready
request response get post put delete patch http https status server client
connection connect connected refused reset timed out timeout retry retrying
database cache redis postgres docker worker task queue job build disk full
memory killed oom unavailable denied permission invalid missing not found
read write open close closed file socket host port service upstream gateway
""".split())


def normalize(line):
    # Only emit exact vocabulary tokens and fixed placeholders.
    tokens = [t.strip('[]():,."{}').lower() for t in line.split()[:64]]
    level = 'fault' if ERRORS.intersection(tokens) else 'other'
    return ' '.join([level] + [t if t in TERMS else '<var>' for t in tokens])


def mine(tail, recent=5):
    from drain3.drain import Drain

    if not 1 <= recent < MAX_LINES:
        raise ValueError('recent must be between 1 and 19')
    lines = [line for line in tail[-MAX_CHARS:].splitlines() if line.strip()]
    truncated = len(tail) > MAX_CHARS or len(lines) > MAX_LINES
    selected = lines[-MAX_LINES:]
    limited = any(len(line) > 2048 or len(line.split(None, 64)) > 64 for line in selected)
    messages = [normalize(line[:2048]) for line in selected]
    reference, current = messages[:-recent], messages[-recent:]
    baseline = Drain(sim_th=0.8)
    for message in reference:
        baseline.add_log_message(message)
    # Separate miners prevent new and known messages from coalescing.
    buckets = {}
    for message in current:
        state = 'unclassified'
        if reference:
            state = 'known' if baseline.match(message, 'always') else 'new'
        if state not in buckets:
            buckets[state] = Drain(sim_th=0.8)
        miner = buckets[state]
        miner.add_log_message(message)
    templates = []
    for state, miner in buckets.items():
        for cluster in miner.clusters:
            level, _, pattern = cluster.get_template().partition(' ')
            templates.append(dict(status=state, error=level == 'fault',
                                  template=pattern, count=cluster.size))
    return dict(reference_lines=len(reference), recent_lines=len(current),
                truncated=truncated or limited, templates=templates)
