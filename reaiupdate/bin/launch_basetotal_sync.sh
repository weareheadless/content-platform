#!/bin/bash
# Cron wrapper for sync_basetotal.py, then the catalog reconciliation.
#
# Two steps, in this order, because the second reads what the first wrote:
#
#   1. sync_basetotal.py   fetch brokercenter.net/basetotal/ -> data/basetotal_snapshot.json
#   2. reconcile_brokercenter.py --apply   record source presence in the catalog
#   3. publish_listings.sh  publish the facts that pass every gate; Wix updates follow
#   4. resolve_locations.py --apply
#                          map points only for developments never looked up (a
#                          saved pin is never re-checked: a location does not
#                          move); a point is
#                          saved only when it is provably that development (in its
#                          own town, not another project's spot), otherwise it is a
#                          review case. Accuracy over filling.
#
# The reconciliation used to not exist at all, which is why a development leaving
# BrokerCenter left no trace: the sync counted it (`Removed (not on basetotal)`)
# and wrote nothing. It marks a development stale and never archives it, so a
# source going quiet keeps its listing with an honest notice.
#
# A failed fetch must not be read as "everything vanished": the reconciler refuses
# a crawl below its coverage floor, and step 2 exits non-zero if the snapshot is
# stale or unreadable.
cd /REAIupdate || exit 1
source reai-venv/bin/activate

python scripts/sync_basetotal.py >> data/logs/basetotal_sync.log 2>&1
sync_status=$?
if [ $sync_status -ne 0 ]; then
    echo "sync_basetotal.py failed ($sync_status); skipping reconciliation" \
        >> data/logs/basetotal_sync.log
    exit $sync_status
fi

# The catalog side lives in the MCP tree. PYTHONPATH is explicit so this does not
# depend on whichever venv happens to be active.
cd /MCP || exit 1
PYTHONPATH=/MCP:/REAIupdate/reai-venv/lib/python3.10/site-packages \
    /REAIupdate/reai-venv/bin/python scripts/reconcile_brokercenter.py --apply \
    >> /REAIupdate/data/logs/basetotal_reconcile.log 2>&1

# Publication: what the scan just produced, through the same gates an operator
# runs, with Wix updates queued for items that are already live. Its own exit
# status is recorded, and a publish failure does not stop the map-point step.
# Paused 2026-12-18 (catalog plan, step 0): website publication waits until the
# catalog checks pass. Restore by uncommenting when the owner releases it.
# /REAIupdate/bin/publish_listings.sh
# publish_status=$?
# if [ $publish_status -ne 0 ]; then
#     echo "publish_listings.sh failed ($publish_status)" >> /REAIupdate/data/logs/basetotal_sync.log
# fi

# Map points for new developments only. Independent of the reconcile result: a failed reconcile must not
# stop pins, and a failed lookup must not undo the reconcile.
PYTHONPATH=/MCP:/REAIupdate/reai-venv/lib/python3.10/site-packages \
    /REAIupdate/reai-venv/bin/python scripts/resolve_locations.py --apply \
    >> /REAIupdate/data/logs/resolve_locations.log 2>&1
