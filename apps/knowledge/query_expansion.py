"""Deterministic, bounded bilingual retrieval aliases; not incident assertions."""
from dataclasses import dataclass
import re
import unicodedata

from . import bm25

VERSION = 'devops_aliases_v1'
MAX_ADDED = 8
ALIAS_WEIGHT = 0.35
# Curated symmetric search hints, not a causal ontology or full translation.
# Require specific phrases (or explicit technical acronyms).
RULES = (
    (('out of memory', 'oomkilled', 'oom killed', 'oom', 'کمبود حافظه', 'اتمام حافظه'),
        ('oom', 'oomkilled', 'memory pressure', 'کمبود حافظه')),
    (('crashloopbackoff', 'crash loop', 'restart loop', 'حلقه راه اندازی مجدد'),
        ('crashloopbackoff', 'restart loop', 'حلقه راه اندازی مجدد')),
    (('imagepullbackoff', 'errimagepull', 'image pull failure', 'خطای دریافت ایمیج'),
        ('imagepullbackoff', 'errimagepull', 'image pull', 'خطای دریافت ایمیج')),
    (('disk full', 'enospc', 'disk pressure', 'پر شدن دیسک', 'کمبود فضای دیسک'),
        ('disk full', 'disk pressure', 'enospc', 'پر شدن دیسک')),
    (('connection refused', 'econnrefused', 'اتصال رد شد', 'رد اتصال'),
        ('connection refused', 'econnrefused', 'رد اتصال')),
    (('gateway timeout', 'http 504', 'http-504', 'خطای ۵۰۴'),
        ('gateway timeout', 'http-504', '504')),
    (('service unavailable', 'http 503', 'http-503', 'خطای ۵۰۳'),
        ('service unavailable', 'http-503', '503')),
    (('build failed', 'build failure', 'شکست بیلد', 'خطای ساخت'),
        ('build failure', 'failed build', 'شکست بیلد')),
    (('deployment rollback', 'release rollback', 'بازگشت نسخه', 'بازگردانی انتشار'),
        ('rollback', 'release rollback', 'بازگشت نسخه')),
    (('high latency', 'latency spike', 'افزایش تاخیر', 'تاخیر زیاد'),
        ('latency spike', 'high latency', 'افزایش تاخیر')),
)
NEGATION = frozenset(('no', 'not', 'without', 'never', 'false', 'بدون', 'نیست', 'نبود', 'عدم', 'نه'))


def normalize(value):
    text = unicodedata.normalize('NFKC', value).casefold()
    text = text.replace('ي', 'ی').replace('ى', 'ی').replace('ك', 'ک').replace('\u200c', ' ')
    text = ''.join(str(unicodedata.decimal(c)) if c.isdecimal() else c
        for c in text if unicodedata.category(c) not in ('Mn', 'Me'))
    return ' '.join(re.findall(r'[^\W_]+', text, re.UNICODE))


@dataclass(frozen=True)
class Expansion:
    weights: dict
    added: tuple
    variant: str | None
    status: str

    def metadata(self):
        return {'algorithm': VERSION, 'status': self.status,
            'added_term_count': len(self.added), 'variant_count': int(self.variant is not None)}


def expand(query, weights, stopwords):
    """Keep original terms/weights, add at most eight lower-weight aliases."""
    query = str(query or '')[:bm25.MAX_QUERY_CHARS]
    normalized = normalize(query)
    padded = ' ' + normalized + ' '
    result = dict(weights)
    if not weights or NEGATION.intersection(normalized.split()):
        return Expansion(result, (), None, 'skipped')
    added = []
    # Variant contains curated alias phrases only, never instructions or
    # query-derived identifiers. Original query remains the first vector query.
    phrases = []
    for triggers, aliases in RULES:
        if not any(' ' + normalize(trigger) + ' ' in padded for trigger in triggers):
            continue
        for alias in aliases:
            new = []
            for token in bm25.tokenize(alias, stopwords):
                if len(added) >= MAX_ADDED or len(result) >= bm25.MAX_TERMS * 2:
                    break
                if token not in result:
                    result[token] = ALIAS_WEIGHT
                    added.append(token)
                    new.append(token)
            if new:
                phrases.append(alias)
            if len(added) >= MAX_ADDED or len(result) >= bm25.MAX_TERMS * 2:
                break
        if len(added) >= MAX_ADDED or len(result) >= bm25.MAX_TERMS * 2:
            break
    return Expansion(result, tuple(added), ' '.join(dict.fromkeys(phrases)) if added else None,
        'applied' if added else 'unchanged')
