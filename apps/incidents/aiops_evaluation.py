"""Retrospective, independently labeled AIOps evaluation; no model or writes."""
from collections import Counter
from datetime import datetime, timedelta, timezone as utc
import hashlib
import json
import math
import re
from statistics import fmean
from time import perf_counter

from django.conf import settings
from django.utils import timezone

from apps.dashboard.models import DiagnosticJob
from apps.knowledge.evaluation import unique_keys
from .models import Incident
from .ml_signal_review import require_local
from .signals import stamp, valid_resource
from .signal_correlation import _events, correlate

MAX_BYTES=1024*1024
MAX_CASES=50
MAX_EVENTS=100
MAX_JOBS=20
MAX_LABELS=20
CASE_ID=re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
DIGEST=re.compile(r'[a-f0-9]{64}\Z')


class EvaluationError(ValueError):
    pass


def fail(message):
    raise EvaluationError(message)


def pk(value):
    return type(value) is int and 1<=value<2**63


def instant(value):
    if not isinstance(value,str) or len(value)>40 or 'T' not in value:
        fail('Invalid timestamp.')
    try:
        at=datetime.fromisoformat(value)
        if not timezone.is_aware(at):
            raise ValueError
        return at.astimezone(utc.utc)
    except (ValueError,OverflowError):
        fail('Invalid aware timestamp.')


def parse_dataset(raw):
    if not isinstance(raw,bytes) or len(raw)>MAX_BYTES:
        fail('Dataset exceeds 1 MiB.')
    try:
        data=json.loads(raw.decode('utf-8'),object_pairs_hook=unique_keys)
    except (ValueError,RecursionError):
        fail('Invalid JSON.')
    if (not isinstance(data,dict) or set(data)!={'version','cases'}
            or type(data['version']) is not int or data['version']!=1
            or not isinstance(data['cases'],list) or not 1<=len(data['cases'])<=MAX_CASES):
        fail('Expected version 1 and 1..50 cases.')
    cases=[]
    ids=set()
    job_ids=set()
    windows={}
    for row in data['cases']:
        if not isinstance(row,dict) or set(row)!={'id','source','resource','start','end',
                'failure','recovered_at','correlation_event_ids','diagnostic_labels'}:
            fail('Invalid case fields.')
        key,source,resource=row['id'],row['source'],row['resource']
        if (not isinstance(key,str) or not CASE_ID.fullmatch(key) or key in ids
                or source not in Incident.Source.values or not valid_resource(resource)
                or type(row['failure']) is not bool):
            fail('Invalid case identity or label.')
        start,end=instant(row['start']),instant(row['end'])
        if not timedelta(0)<end-start<=timedelta(days=7):
            fail('Invalid case window.')
        recovered=instant(row['recovered_at']) if row['recovered_at'] is not None else None
        if recovered is not None and (not row['failure'] or not start<=recovered<end):
            fail('Invalid recovery label.')
        expected=row['correlation_event_ids']
        if expected is not None and (not row['failure'] or not isinstance(expected,list)
                or len(expected)>MAX_LABELS or not all(pk(x) for x in expected)
                or len(set(expected))!=len(expected)):
            fail('Invalid correlation labels.')
        labels=row['diagnostic_labels']
        if not isinstance(labels,list) or len(labels)>MAX_LABELS:
            fail('Invalid diagnostic labels.')
        for label in labels:
            if (not isinstance(label,dict) or set(label)!={'job_id','report_sha256','correct'}
                    or not pk(label['job_id']) or label['job_id'] in job_ids
                    or type(label['correct']) is not bool
                    or not isinstance(label['report_sha256'],str) or not DIGEST.fullmatch(label['report_sha256'])):
                fail('Invalid or duplicate diagnostic label.')
            job_ids.add(label['job_id'])
        ids.add(key)
        windows.setdefault((source,resource),[]).append((start,end))
        cases.append({**row,'start':start,'end':end,'recovered_at':recovered})
    for intervals in windows.values():
        intervals.sort()
        if any(a[1]>b[0] for a,b in zip(intervals,intervals[1:])):
            fail('Overlapping windows for the same resource.')
    return cases,hashlib.sha256(raw).hexdigest()


def ratio(a,b):
    return a/b if b else None


def distribution(values):
    ordered=sorted(values)
    def quantile(q):
        return ordered[max(0,math.ceil(q*len(ordered))-1)] if ordered else None
    return {'count':len(ordered),'mean_seconds':fmean(ordered) if ordered else None,
        'p50_seconds':quantile(.5),'p95_seconds':quantile(.95),'max_seconds':ordered[-1] if ordered else None}


def report_digest(report):
    return hashlib.sha256(json.dumps(report,sort_keys=True,ensure_ascii=True,
        separators=(',',':'),allow_nan=False).encode()).hexdigest()


def _duration(a,b):
    return (b-a).total_seconds()


def evaluate(cases, *, include_dependencies=False, now=None):
    require_local()
    now=now or timezone.now()
    stamp(now)
    if type(include_dependencies) is not bool or include_dependencies and not settings.OPSHUB_RAG_GRAPH_ENABLED:
        fail('Declared graph unavailable.')
    if not 1<=len(cases)<=MAX_CASES or any(case['end']>now for case in cases):
        fail('Only completed labeled windows can be evaluated.')
    counts=Counter()
    times={k:[] for k in ('mttd','labeled_time_to_restore','detected_to_labeled_restore',
        'diagnostic_queue','diagnostic_run','diagnostic_end_to_end','detection_to_diagnostic_complete')}
    reports=[]
    events=_events()
    started=perf_counter()
    for case in cases:
        tick=perf_counter()
        # Exclude ML advisory events even when their metadata marker was removed.
        rows=list(events.filter(incident__source=case['source'],incident__resource=case['resource'],
            created_at__gte=case['start'],created_at__lt=case['end']).order_by('created_at','pk')[:MAX_EVENTS+1])
        if len(rows)>MAX_EVENTS:
            fail('Event cap exceeded; narrow the labeled window.')
        recovered=case['recovered_at']
        timely=[r for r in rows if recovered is None or r.created_at<=recovered]
        first=timely[0] if timely else None
        actual=case['failure']
        predicted=bool(first)
        outcome=('tp' if predicted else 'fn') if actual else ('fp' if predicted else 'tn')
        counts[outcome]+=1
        unique={r.incident_id for r in timely}
        counts['event_records']+=len(rows)
        counts['late_event_records']+=len(rows)-len(timely)
        if actual:
            if first:
                times['mttd'].append(_duration(case['start'],first.created_at))
                counts['detected_positive_windows']+=1
                counts['additional_incident_ids']+=max(0,len(unique)-1)
                counts['multi_incident_positive_windows']+=int(len(unique)>1)
            if recovered is not None:
                times['labeled_time_to_restore'].append(_duration(case['start'],recovered))
                if first:
                    times['detected_to_labeled_restore'].append(_duration(first.created_at,recovered))
            else:
                counts['recovery_unlabeled']+=1
        record={'id':case['id'],'outcome':outcome,'event_records':len(rows),
            'late_event_records':len(rows)-len(timely),'distinct_timely_incidents':len(unique),
            'detection_seconds':_duration(case['start'],first.created_at) if actual and first else None}
        expected=case['correlation_event_ids']
        if expected is not None:
            counts['correlation_labeled']+=1
            if first is None:
                counts['correlation_no_anchor']+=1
            else:
                # Labels may include independent upstream resources missing from the
                # configured graph. They still count as false negatives.
                valid=set(events.filter(pk__in=expected,created_at__range=(
                    first.created_at-timedelta(seconds=300),first.created_at)).exclude(pk=first.pk)
                    .values_list('pk',flat=True))
                if valid!=set(expected):
                    fail('Correlation label is not an eligible preceding event.')
                result=correlate(event_id=first.pk,seconds=300,
                    include_dependencies=include_dependencies,now=now)
                found={item['provenance']['event_id'] for group in result['groups']
                    for item in group['evidence'] if item['kind']=='incident_event'}
                tp=len(found&valid); fp=len(found-valid); fn=len(valid-found)
                counts.update({'correlation_tp':tp,'correlation_fp':fp,'correlation_fn':fn,
                    'correlation_scored':1})
                truncated=result['graph_truncated'] or any(
                    g['coverage']['events_truncated'] or g['coverage']['skipped'] for g in result['groups'])
                counts['correlation_limited']+=int(bool(truncated))
                record['correlation']={'tp':tp,'fp':fp,'fn':fn,'limited':bool(truncated)}
        earliest={}
        for event in timely:
            earliest.setdefault(event.incident_id,event.created_at)
        # A job queued before its own incident's first event in this window
        # is not attributable to that detected episode.
        jobs=list(DiagnosticJob.objects.filter(incident_id__in=unique,
            created_at__gte=case['start'],created_at__lt=case['end']).order_by('created_at','pk')[:MAX_JOBS+1])
        if len(jobs)>MAX_JOBS:
            fail('Diagnostic job cap exceeded; narrow the labeled window.')
        eligible={}
        for job in jobs:
            detected=earliest[job.incident_id]
            if job.created_at<detected:
                counts['diagnostic_pre_detection_excluded']+=1
                continue
            counts['diagnostic_jobs']+=1
            if job.status not in ('complete','failed'):
                counts['diagnostic_unfinished']+=1
                continue
            if (job.started_at is None or job.finished_at is None or
                    not job.created_at<=job.started_at<=job.finished_at<=now):
                counts['diagnostic_invalid_timing']+=1
                continue
            times['diagnostic_queue'].append(_duration(job.created_at,job.started_at))
            times['diagnostic_run'].append(_duration(job.started_at,job.finished_at))
            times['diagnostic_end_to_end'].append(_duration(job.created_at,job.finished_at))
            if job.status=='complete' and isinstance(job.result,dict) and job.result.get('engine_status')=='ok':
                counts['diagnostic_success']+=1
                times['detection_to_diagnostic_complete'].append(_duration(detected,job.finished_at))
                eligible[job.pk]=job
            else:
                counts['diagnostic_failed']+=1
        for label in case['diagnostic_labels']:
            job=eligible.get(label['job_id'])
            if job is None or report_digest(job.result)!=label['report_sha256']:
                fail('Diagnostic label does not match a successful report in this window.')
            counts['diagnostic_reviewed']+=1
            counts['diagnostic_correct']+=int(label['correct'])
        record['evaluation_elapsed_seconds']=perf_counter()-tick
        reports.append(record)
    tp,fp,fn,tn=(counts[k] for k in ('tp','fp','fn','tn'))
    ct,cf,cm=(counts[k] for k in ('correlation_tp','correlation_fp','correlation_fn'))
    return {'schema_version':1,'generated_at':stamp(now),'cases':reports,
        'classification':{'tp':tp,'fp':fp,'fn':fn,'tn':tn,'precision':ratio(tp,tp+fp),
            'recall':ratio(tp,tp+fn),'false_positive_rate':ratio(fp,fp+tn),'f1':ratio(2*tp,2*tp+fp+fn)},
        'durations':{k:distribution(v) for k,v in times.items()},
        'deduplication':{'detected_positive_windows':counts['detected_positive_windows'],
            'multi_incident_positive_windows':counts['multi_incident_positive_windows'],
            'additional_incident_ids':counts['additional_incident_ids'],
            'multi_incident_rate':ratio(counts['multi_incident_positive_windows'],counts['detected_positive_windows'])},
        'correlation':{'labeled':counts['correlation_labeled'],'scored':counts['correlation_scored'],
            'no_anchor':counts['correlation_no_anchor'],'limited':counts['correlation_limited'],
            'tp':ct,'fp':cf,'fn':cm,'precision':ratio(ct,ct+cf),'recall':ratio(ct,ct+cm),
            'f1':ratio(2*ct,2*ct+cf+cm),'include_dependencies':include_dependencies},
        'diagnostic_quality':{'reviewed':counts['diagnostic_reviewed'],'correct':counts['diagnostic_correct'],
            'accuracy':ratio(counts['diagnostic_correct'],counts['diagnostic_reviewed']),
            'successful_unreviewed':counts['diagnostic_success']-counts['diagnostic_reviewed']},
        'coverage':{k:counts[k] for k in ('event_records','late_event_records','recovery_unlabeled',
            'diagnostic_jobs','diagnostic_pre_detection_excluded','diagnostic_unfinished',
            'diagnostic_invalid_timing','diagnostic_success','diagnostic_failed')},
        'evaluation_elapsed_seconds':perf_counter()-started,'execution_authorized':False,
        'note':'Retrospective labeled windows; no causal attribution, live replay or proof of production quality.'}
