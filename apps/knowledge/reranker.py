"""Optional bounded local cross-encoder ranking, with deterministic fallback."""
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock
from time import perf_counter

from django.conf import settings
from celery.exceptions import SoftTimeLimitExceeded

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
TIMEOUT = 25
MIN_DEPTH = 24
MAX_DEPTH = 50
MAX_QUERY = 2048
MAX_PASSAGE = 4096
_LOCK = Lock()


def model_path():
    value = settings.OPSHUB_RAG_RERANK_MODEL_DIR
    if not isinstance(value, str):
        raise ValueError('Invalid model directory.')
    path = Path(value)
    if not value or not path.is_absolute() or not path.is_dir() or not (path / 'config.json').is_file():
        raise ValueError('Configure an absolute trusted local model directory.')
    return str(path.resolve())


def predict(query, passages):
    # No Django settings, DB credentials or arbitrary inherited environment.
    # Only deployment-owned local artifacts and a fixed executable are used.
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'LANG', 'LC_ALL') if key in os.environ}
    env.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
        TOKENIZERS_PARALLELISM='false', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
        PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1')
    payload = json.dumps({'query': query[:MAX_QUERY], 'passages': [p[:MAX_PASSAGE] for p in passages]},
        ensure_ascii=True, allow_nan=False)
    result = subprocess.run([sys.executable, '-m', 'apps.knowledge.reranker_worker', model_path()],
        cwd=ROOT, env=env, input=payload, text=True, encoding='utf-8',
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT, check=True)
    if len(result.stdout) > 16384:
        raise ValueError('Invalid reranker response.')
    return json.loads(result.stdout)


def rerank(query, candidates, limit):
    """Reorder only a bounded, diverse prefix. Never add or drop evidence."""
    start = perf_counter()
    meta = {'status': 'no_candidates', 'scored': 0, 'elapsed_ms': 0}
    if not candidates:
        return candidates, meta
    if os.getenv('OPSHUB_WORKSPACE_ID'):
        return candidates, {**meta, 'status': 'unavailable'}
    if not _LOCK.acquire(blocking=False):
        return candidates, {**meta, 'status': 'busy'}
    try:
        depth = min(MAX_DEPTH, max(MIN_DEPTH, limit))
        prefix, tail, counts = [], [], {}
        for item in candidates:
            key = item['document_id']
            if len(prefix) < depth and counts.get(key, 0) < 2:
                prefix.append(item)
                counts[key] = counts.get(key, 0)+1
            else:
                tail.append(item)
        scores = predict(str(query), [item['text'] for item in prefix])
        if not isinstance(scores, list) or len(scores) != len(prefix) or any(
                type(v) not in (int, float) or not -1e6 <= v <= 1e6 or not math.isfinite(v) for v in scores):
            raise ValueError('Invalid scalar scores.')
        order = sorted(range(len(prefix)), key=lambda i: (-scores[i], i))
        ranked = [{**prefix[i], 'rerank_score': scores[i], 'rerank_rank': rank}
            for rank, i in enumerate(order, 1)]
        return ranked + tail, {'status': 'applied', 'scored': len(prefix),
            'elapsed_ms': round((perf_counter()-start)*1000, 3)}
    except SoftTimeLimitExceeded:
        raise
    except (ValueError, TypeError, OSError, subprocess.SubprocessError, OverflowError, RecursionError):
        logger.warning('Local RAG reranker unavailable; retaining hybrid order.')
        return candidates, {'status': 'unavailable', 'scored': 0,
            'elapsed_ms': round((perf_counter()-start)*1000, 3)}
    finally:
        _LOCK.release()
