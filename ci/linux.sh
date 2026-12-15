#!/usr/bin/env bash
# Linux x86-64, CPython 3.12. Build and test in a disposable environment.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PIP_DISABLE_PIP_VERSION_CHECK=1
unset PYTHONPATH
"${PYTHON312:-python3.12}" -m venv "$work/env"
export PATH="$work/env/bin:$PATH"
python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r ci/linux-py312.txt
for script in contrib/install-notify.sh contrib/mewie/*.sh; do bash -n "$script"; done
cc -Wall -Wextra -Werror -O2 -o "$work/client" contrib/mewie/client.c
PYTHONPATH=src python -m pytest -p no:cacheprovider
export SOURCE_DATE_EPOCH
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct)
python -m pip wheel --no-deps --no-build-isolation --no-cache-dir -w "$work/out" .
python -m pip install --no-index --no-deps "$work/out/"*.whl
python -m pip check
python -c 'from importlib.metadata import version; import fulcrum; assert version("fulcrum-agents") == fulcrum.__version__'
for cmd in fulcrum fulcrum-bus fulcrum-broker fulcrum-notify fulcrum-trace; do "$cmd" --help >/dev/null; done
python -m pytest -p no:cacheprovider
sha256sum "$work/out/"*.whl
if [[ -n "${1:-}" ]]; then
  mkdir "$1"
  cp "$work/out/"*.whl "$1/"
fi
