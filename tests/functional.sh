#!/usr/bin/env sh
# Hermetic make-room/status cycle (tests/functional.py): fake nvidia-smi,
# fake /proc and fake service APIs. No GPU, network, root or nix needed.
set -eu
exec python3 "$(dirname "$0")/functional.py"
