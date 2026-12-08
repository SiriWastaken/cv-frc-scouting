#!/bin/bash
# One-time setup on an Apple Silicon Mac. Run from anywhere.
set -euo pipefail
cd "$(dirname "$0")/../.."

command -v brew >/dev/null || { echo "Install Homebrew first: https://brew.sh"; exit 1; }
brew install git-lfs ffmpeg tesseract uv deno
git lfs install
git lfs pull

uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --index-strategy unsafe-best-match \
  --override deploy/runpod/requirements-runpod-overrides.txt -r deploy/mac/requirements-mac.txt
uv pip uninstall --python .venv/bin/python opencv-python || true
uv pip install --python .venv/bin/python --reinstall --no-deps opencv-python-headless==5.1.0.95

[ -f .env ] || cp .env.example .env
.venv/bin/python -c "import torch; print('MPS available:', torch.backends.mps.is_available())"
echo "Done. Fill in .env, then run deploy/mac/start.sh"
