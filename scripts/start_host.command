#!/bin/zsh
cd "$(dirname "$0")/.."
/usr/bin/python3 ./server/bridge_daemon.py --mode host --port 19765
