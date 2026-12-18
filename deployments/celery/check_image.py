"""Build-time dependency checks for Linux CPU images."""
from importlib.metadata import distributions
import sys


def check(packages, with_laya):
    names = {name.lower().replace('_', '-') for name in packages}
    blocked = {name for name in names if name.startswith(('nvidia-', 'cuda-', 'triton', 'onnxruntime-gpu'))}
    if not with_laya:
        blocked.update(names.intersection({'torch', 'laya', 'torchvision', 'torchaudio'}))
    if blocked:
        raise SystemExit('Unexpected image dependencies: ' + ', '.join(sorted(blocked)))


if __name__ == '__main__':
    with_laya = sys.argv[1] == '1'
    check([d.metadata['Name'] for d in distributions()], with_laya)
    import onnxruntime
    if 'CPUExecutionProvider' not in onnxruntime.get_available_providers():
        raise SystemExit('Missing ONNX CPU provider')
    if with_laya:
        import torch
        if torch.version.cuda is not None or torch.version.hip is not None:
            raise SystemExit('Expected CPU-only PyTorch')
        from laya import Router
