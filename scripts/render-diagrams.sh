#!/bin/sh
# Renders docs/diagrams/*.puml with excaliplant in the Grethel Labs light and dark
# themes and records the checksums that tests/test_diagrams.py compares.
# Needs Node.js 20+ and Python 3; downloads the pinned excaliplant release from npm.
set -eu
cd "$(dirname "$0")/.."
EXCALIPLANT_VERSION=1.15.0
# EXCALIPLANT may name an installed bin/excaliplant.mjs of this version instead.
render() {
  if [ -n "${EXCALIPLANT:-}" ]; then
    node "$EXCALIPLANT" "$@"
  else
    npx --yes "@grethel-labs/excaliplant@$EXCALIPLANT_VERSION" "$@"
  fi
}
for source in docs/diagrams/*.puml; do
  base=${source%.puml}
  render "$source" -o "$base-light.svg" --theme grethel-labs-light --aspect-ratio 16:10
  render "$source" -o "$base-dark.svg" --theme grethel-labs-dark --aspect-ratio 16:10
done
python3 - <<'PY'
import hashlib
from pathlib import Path
here = Path("docs/diagrams")
names = sorted(p.name for p in here.iterdir() if p.suffix in (".puml", ".svg"))
lines = [f"{hashlib.sha256((here / n).read_bytes()).hexdigest()}  {n}\n" for n in names]
(here / "checksums.sha256").write_text("".join(lines), encoding="utf-8")
PY
echo "Rendered with excaliplant $EXCALIPLANT_VERSION; commit docs/diagrams/."
