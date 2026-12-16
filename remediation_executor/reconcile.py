"""Offline evidence comparison. Never repairs, resets or authorizes a ledger."""
import argparse
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from .filesystem import read_protected
from .gateway import decode, HEX, NAME

MAX_ROWS = 10000


def index(rows, allowed):
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError('Invalid or oversized claim set')
    result, resources, containers = {}, set(), set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'request_id', 'resource', 'container_id', 'status'}:
            raise ValueError('Invalid claim record')
        rid, resource, cid, status = (row[k] for k in ('request_id','resource','container_id','status'))
        if (not all(isinstance(v, str) for v in (rid, resource, cid, status))
                or str(uuid.UUID(rid)) != rid or uuid.UUID(rid).version != 4
                or not NAME.fullmatch(resource) or not HEX.fullmatch(cid)
                or status not in allowed or rid in result or resource in resources or cid in containers):
            raise ValueError('Invalid or duplicate claim')
        result[rid] = (resource, cid, status)
        resources.add(resource)
        containers.add(cid)
    return result


def compare(django, gateway):
    a = index(django, {'claimed', 'unknown', 'acknowledged'})
    b = index(gateway, {'claimed', 'unknown', 'submitted', 'rejected'})
    report = {'django_claims': len(a), 'gateway_claims': len(b), 'consistent_receipts': 0,
              'django_only': 0, 'gateway_only': 0, 'identity_mismatch': 0, 'unresolved': 0}
    for rid in a.keys() | b.keys():
        if rid not in b:
            report['django_only'] += 1
        elif rid not in a:
            report['gateway_only'] += 1
        elif a[rid][:2] != b[rid][:2]:
            report['identity_mismatch'] += 1
        elif a[rid][2] == 'acknowledged' and b[rid][2] == 'submitted':
            report['consistent_receipts'] += 1
        else:
            report['unresolved'] += 1
    return report


def run(export, ledger):
    # Operator supplies a quiesced, protected copy, never a live mutable file.
    data = decode(read_protected(export, 8 * 1024 * 1024))
    if not isinstance(data, dict) or set(data) != {'version', 'claims'} or type(data['version']) is not int or data['version'] != 1:
        raise ValueError('Invalid export')
    path = Path(ledger)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError('Protected absolute ledger snapshot required')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        if db.execute('PRAGMA quick_check(1)').fetchone()[0] != 'ok':
            raise ValueError('Snapshot integrity check failed')
        rows = [dict(row) for row in db.execute(
            'SELECT request_id, resource, container_id, status FROM attempts LIMIT 10001')]
    return compare(data['claims'], rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--claims', required=True)
    parser.add_argument('--ledger-snapshot', required=True)
    args = parser.parse_args()
    try:
        report = run(args.claims, args.ledger_snapshot)
    except (ValueError, OSError, sqlite3.Error, TypeError, RecursionError):
        parser.exit(2, 'Reconciliation blocked: invalid or inaccessible evidence.\n')
    print(json.dumps(report, sort_keys=True))
    # Even zero discrepancies proves receipt alignment only, not recovery.
    return 1 if any(report[key] for key in ('django_only', 'gateway_only', 'identity_mismatch', 'unresolved')) else 0


if __name__ == '__main__':
    raise SystemExit(main())
