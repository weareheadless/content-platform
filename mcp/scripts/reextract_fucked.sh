#!/usr/bin/env bash
# Re-extract the 18 developments whose extraction was polluted by mismatch
# (other-project/junk) documents. The mismatch docs are now skipped by the MCP
# extractor, so each --force re-extracts from the remaining CORRECT docs.
#
# Usage: bash reextract_fucked.sh        (one dev at a time, serial)
#        bash reextract_fucked.sh --all  (all devs sequentially)
#
# Verify: python scripts/smart_re_extract.py --dev <slug> --dry-run  (preview)
set -euo pipefail

cd /MCP
PY=/REAIupdate/reai-venv/bin/python

DEVS=(
  amour-by-giada
  carey
  costa-residences
  downtown
  elementus
  giada-towers
  grand-aston-alquimia
  habaneros
  hideaways
  mareazul
  nhoa
  omara
  punta-laguna
  regina-black
  sole-blu
  tulix
  zelen-chalets
  zonna
)

run_one() {
  local slug="$1"
  echo "──────────────────────────────────────────────"
  echo "Re-extracting: $slug"
  echo "──────────────────────────────────────────────"
  if "$PY" scripts/smart_re_extract.py --dev "$slug" --dry-run; then
    echo "[$slug] dry-run OK — executing real re-extract..."
    "$PY" scripts/smart_re_extract.py --dev "$slug" --force
    echo "[$slug] done."
  else
    echo "[$slug] dry-run FAILED — skipped (check manually)."
  fi
  echo
}

if [[ "${1:-}" == "--all" ]]; then
  for slug in "${DEVS[@]}"; do
    run_one "$slug"
  done
else
  # default: one at a time, pause for confirmation
  for slug in "${DEVS[@]}"; do
    echo "Next: $slug"
    read -r -p "  Run now? [y/N/q] " ans
    case "$ans" in
      y|Y) run_one "$slug" ;;
      q|Q) echo "Stopping."; exit 0 ;;
      *)   echo "  skipped." ;;
    esac
  done
fi

echo "All requested re-extractions complete."