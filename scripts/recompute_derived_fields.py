"""
Re-applies the deterministic, no-API fields (stage, on_calendar,
passage_probability, community_category_label) to every tracked bill
and rebuilds all derived data files from data/bills.json.

Use this after changing bill_stage() or any other derived-field logic,
so the fix reaches all tracked bills right away instead of only the
ones Congress.gov reports as changed on the next daily run.

Needs no API keys and makes no network calls. Keeps the existing
updated_at timestamp on purpose: the underlying bill data isn't any
fresher just because the labels were recomputed.

Run from the repo root:  python scripts/recompute_derived_fields.py
"""
import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from fetch_bills import (  # noqa: E402
    BILLS_JSON_PATH,
    apply_derived_fields,
    build_summary,
    write_all_outputs,
)


def main():
    with open(BILLS_JSON_PATH) as f:
        data = json.load(f)

    signals = data.get("signals", [])
    before = collections.Counter(s.get("stage") for s in signals)
    signals = [apply_derived_fields(s) for s in signals]
    after = collections.Counter(s.get("stage") for s in signals)

    old_summary = data.get("summary") or {}
    summary = build_summary(
        signals,
        old_summary.get("new_signals_today", 0),
        old_summary.get("total_bills_this_congress"),
        # Don't touch stats-history.json or invent week-over-week deltas
        # from a relabel - pass an empty "week ago" so deltas are None.
        week_ago={},
    )
    write_all_outputs(signals, summary, data.get("updated_at"))

    print("Stage counts before:", dict(before))
    print("Stage counts after: ", dict(after))


if __name__ == "__main__":
    main()
