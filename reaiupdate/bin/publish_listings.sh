#!/bin/bash
# Weekly listing publication: approved-shaped facts -> MCP publication -> Wix.
#
# Runs after the Monday BrokerCenter fetch, reconciliation and map points, because
# it publishes what that scan produced. Publishing already queues a Wix update for
# an item that is live; it never creates a new Wix listing. The first publication
# of a new development stays an explicit operator action, so this job cannot put a
# development live that nobody has looked at.
#
# `publish_mcp_facts.py --apply` is the same command an operator runs; the gates
# (price, description, images, source, region) are its own. A development that
# fails a gate is counted and skipped, never forced, and the run exits non-zero so
# the failure is visible in the log rather than silent.
cd /MCP || exit 1
PYTHONPATH=/MCP:/REAIupdate/reai-venv/lib/python3.10/site-packages \
    /REAIupdate/reai-venv/bin/python scripts/publish_mcp_facts.py --apply \
    >> /REAIupdate/data/logs/publish_listings.log 2>&1
status=$?
echo "$(date -Is) publish_listings exit=$status" >> /REAIupdate/data/logs/publish_listings.log
exit $status
