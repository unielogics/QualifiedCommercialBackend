"""Read-only, offline acceptance check for the reviewed acquisition export."""

import argparse
from collections import Counter, defaultdict
from datetime import date, timedelta

from app.services.acquisition_spend import HEADER, read_snapshot


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", nargs="?")
    parser.add_argument("--header", action="store_true")
    parser.add_argument("--from", dest="start", type=date.fromisoformat)
    parser.add_argument("--through", dest="end", type=date.fromisoformat)
    args = parser.parse_args(argv)
    if args.header:
        print(",".join(HEADER))
        return 0
    if (
        not args.snapshot
        or not args.start
        or not args.end
        or not 0 <= (args.end - args.start).days < 732
    ):
        parser.error(
            "Supply an absolute CSV path and an inclusive 1–732 day --from / --through range"
        )
    snapshot = read_snapshot(args.snapshot)
    if snapshot.status != "ready":
        parser.exit(1, "Invalid snapshot. No data imported.\n")
    counts = defaultdict(Counter)
    cohorts = defaultdict(set)
    for (day, scope, destination, key), metrics in snapshot.rows.items():
        group = (scope, destination, key[0])
        cohorts[group].add(key)
        if args.start <= day <= args.end:
            counts[group, day].update(
                spend=metrics.spend, impressions=metrics.impressions, clicks=metrics.clicks, rows=1
            )
    print("scope,destination,source,as_of_utc,day,complete,spend_usd,clicks,impressions")
    missing = False
    for group, keys in sorted(cohorts.items()):
        stamp = snapshot.source_as_of[group[2]].strftime("%Y-%m-%dT%H:%M:%SZ")
        for offset in range((args.end - args.start).days + 1):
            day = args.start + timedelta(days=offset)
            row = counts[group, day]
            complete = row["rows"] == len(keys)
            fields = (
                [f"{row['spend']:.2f}", row["clicks"], row["impressions"]]
                if complete
                else ("", "", "")
            )
            print(*group, stamp, day, "yes" if complete else "no", *fields, sep=",")
            missing |= not complete
    return int(missing)


if __name__ == "__main__":
    raise SystemExit(main())
