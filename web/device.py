"""Torch device selection, with Apple Silicon (MPS) support.

FRC_DEVICE=auto|cuda|mps|cpu (default auto: cuda, then mps, then cpu).
Set FRC_DEVICE=cpu to rule MPS out if an op misbehaves on it.
"""
from __future__ import annotations

import os

_VALID = ("cuda", "mps", "cpu")


def torch_device() -> str:
    import torch
    want = os.environ.get("FRC_DEVICE", "auto").strip().lower()
    if want in _VALID:
        return want
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def apply_yolo_device() -> str:
    """Default every Ultralytics YOLO model to MPS on Apple Silicon.

    Ultralytics never picks MPS on its own, and call sites here don't pass a
    device, so this sets it once at startup instead of touching each call.
    An explicit device= at a call site still wins.
    """
    dev = torch_device()
    if dev != "mps":
        return dev
    from ultralytics import YOLO
    if getattr(YOLO, "_frc_default_device", None):
        return dev
    orig_init = YOLO.__init__

    def _init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.overrides.setdefault("device", dev)

    YOLO.__init__ = _init
    YOLO._frc_default_device = dev
    return dev
