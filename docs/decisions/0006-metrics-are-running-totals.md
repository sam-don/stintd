# 6. Metrics are running totals

2026-12-25. Accepted.

Sending only what changed needs a queue, and a lost or repeated message makes the total
wrong for ever. It also needs a collector to add the changes up for Prometheus.

**Decision:** keep each total in the local database and send the total. A failed send
is covered by the next one. A new series is sent with a zero first, so its first
increase is visible.

**Cost:** deleting the database restarts the totals. Prometheus treats that as a normal
counter reset.
