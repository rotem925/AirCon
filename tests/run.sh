#!/bin/bash
set -e
cd "$(dirname "$0")/.."
sudo docker build -q -t aircon:test tests/
sudo docker run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src:ro -w /src \
  aircon:test python -m pytest -c tests/pytest.ini -p no:cacheprovider "$@"
