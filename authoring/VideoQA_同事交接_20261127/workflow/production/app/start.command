#!/bin/zsh
cd "$(dirname "$0")"
python3 server.py --root "$(cd .. && pwd)" --port 18830
