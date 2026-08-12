#!/usr/bin/env bash
# Build SSH_Client.app on macOS. Run this ON the target Mac (Intel Mac -> x86_64 binary).
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .venv-build
source .venv-build/bin/activate
pip install --upgrade pip
pip install -r requirements.txt pyinstaller

pyinstaller --noconfirm SSH_Client_mac.spec

echo
echo "Done: dist/SSH_Client.app"
echo "First launch: right-click the app -> Open (unsigned app, Gatekeeper warning)."
