# Local v2 soak and restore check

Run the diagnostic from a source checkout with the normal development/HTTP dependencies:

```sh
python -m eval.soak_v2                     # roughly 30 seconds
python -m eval.soak_v2 --seconds 86400 --reads-per-second 2 --write-every 120 --maintain-every 1200
```

It creates only fresh temporary synthetic SQLite files. It does not use the
installed Millerled configuration, personal records, online rerankers, or VPS.
Adjust read rate and the write/maintenance intervals to reflect the intended
workload. Set the number of writes per maintenance batch low enough that the
normal safety circuit doesn't pause promotion.

It reports per-operation p50/p95/p99 (at most 8,192 uniformly sampled latencies
per operation), once-per-second process and SQLite on-disk measurements, and a
normal snapshot/restore check into a new directory. The restore check compares
the expected current facts and detects an old revision returning as a match. A
failed retrieval or restore causes the diagnostic to fail rather than returning
a passing timing summary. Configured rate is a ceiling, not achieved throughput.

Compare runs on the same platform and with the same rates. Windows private
bytes/handle counts and Linux RSS/file-descriptor counts are not interchangeable.
The maxima are sampled, not continuous. File growth is not on its own a leak:
the fixture writes retrieval usage events and keeps historical revisions. This
checks a paced single-process workload and a quiescent snapshot, not real-world
recall quality, concurrent backup atomicity, power loss, or VPS capacity. A
successful short run does not stand in for an overnight run.
