#!/usr/bin/env bash
# Runs inside the `screenshots` Compose service (Playwright image): installs corpus-transfer from the
# mounted repository, builds the demo runs, starts the web UI and captures Figs. 3 (mapping review) and 4 (report).
set -euo pipefail
build=$(mktemp -d)
cp -r /repo/src /repo/pyproject.toml /repo/README.md /repo/LICENSE "$build/"
pip install -q --root-user-action=ignore "$build[inception,web]" playwright==1.65.0
export PYTHONPATH=/repo/benchmarks
python /repo/experiments/make_demo_runs.py /work/demo
rm -rf /work/demo/web
python /repo/experiments/web_demo_account.py /work/demo /work/demo/web
corpus-transfer serve --port 18001 --data /work/demo/web > /work/demo/serve.log 2>&1 &
for _ in $(seq 1 30); do
  python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18001/healthz')" 2>/dev/null && break
  sleep 1
done
mkdir -p /work/figures
python /repo/experiments/screenshots.py /work/demo http://127.0.0.1:18001 /work/figures
echo "screenshots written to /work/figures"
