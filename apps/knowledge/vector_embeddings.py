"""Local embeddings compatible with Chroma's default MiniLM model."""
import hashlib
import os
import tarfile
import tempfile
from functools import lru_cache
from pathlib import Path
from urllib.request import urlopen

_MODEL = 'all-MiniLM-L6-v2'
_URL = 'https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz'
_SHA = '913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3'


def _model_dir():
    root = Path.home() / '.cache' / 'chroma' / 'onnx_models' / _MODEL / 'onnx'
    files = ('tokenizer.json', 'model.onnx')
    if all((root / name).is_file() for name in files):
        return root
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as work:
        archive = Path(work) / 'model.tar.gz'
        digest = hashlib.sha256()
        with urlopen(_URL, timeout=30) as source, archive.open('wb') as output:
            while block := source.read(1024 * 1024):
                if output.tell() + len(block) > 128 * 1024 * 1024:
                    raise ValueError('Oversized MiniLM download')
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != _SHA:
            raise ValueError('MiniLM checksum mismatch')
        with tarfile.open(archive, 'r:gz') as bundle:
            for name in files:
                member = bundle.getmember('onnx/' + name)
                if not member.isfile():
                    raise ValueError('Invalid model member')
                with bundle.extractfile(member) as src:
                    (Path(work) / name).write_bytes(src.read())
        for name in files:
            os.replace(Path(work) / name, root / name)
    return root


@lru_cache(maxsize=2)
def encoder(name):
    if name not in ('default', _MODEL):
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(name, device='cpu', trust_remote_code=False)
        return lambda texts: model.encode(texts, normalize_embeddings=False).tolist()

    import numpy as np
    from onnxruntime import InferenceSession
    from tokenizers import Tokenizer

    root = _model_dir()
    tokenizer = Tokenizer.from_file(str(root / 'tokenizer.json'))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.enable_padding(length=256, pad_id=0, pad_token='[PAD]')
    session = InferenceSession(str(root / 'model.onnx'), providers=['CPUExecutionProvider'])

    def encode(texts):
        vectors = []
        for start in range(0, len(texts), 32):
            batch = tokenizer.encode_batch(texts[start:start + 32])
            ids = np.asarray([item.ids for item in batch], dtype=np.int64)
            mask = np.asarray([item.attention_mask for item in batch], dtype=np.int64)
            hidden = session.run(None, {'input_ids': ids, 'attention_mask': mask,
                                        'token_type_ids': np.zeros_like(ids)})[0]
            pooled = (hidden * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True).clip(min=1)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            if not np.isfinite(norms).all() or (norms == 0).any():
                raise ValueError('Invalid MiniLM output')
            vectors.extend((pooled / norms).astype(np.float32).tolist())
        return vectors
    return encode
