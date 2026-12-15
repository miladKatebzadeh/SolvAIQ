"""Standalone CPU-only model worker. No Django startup, tools or network API."""
import json
import sys
from pathlib import Path


def main():
    if len(sys.argv) != 2:
        return 1
    path = Path(sys.argv[1])
    if not path.is_absolute() or not path.is_dir():
        return 1
    # Bounded stdin; the parent only sends a fixed JSON schema.
    raw = sys.stdin.read(1500000)
    data = json.loads(raw)
    if set(data) != {'query', 'passages'} or not isinstance(data['query'], str) or len(data['query']) > 2048:
        return 1
    passages = data['passages']
    if not isinstance(passages, list) or not 1 <= len(passages) <= 50 or any(
            not isinstance(p, str) or len(p) > 4096 for p in passages):
        return 1
    import torch
    from sentence_transformers import CrossEncoder
    torch.set_num_threads(1)
    model = CrossEncoder(str(path), device='cpu', max_length=384,
        local_files_only=True, trust_remote_code=False,
        model_kwargs={'use_safetensors': True})
    # Only single-output relevance models are supported, not NLI classifiers.
    if model.num_labels != 1:
        return 1
    scores = model.predict([(data['query'], p) for p in passages],
        batch_size=4, show_progress_bar=False, convert_to_numpy=True)
    if scores.shape != (len(passages),):
        return 1
    sys.stdout.write(json.dumps(scores.tolist(), allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
