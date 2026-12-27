# 10. A cost is fixed when it is saved

2026-12-27. Accepted.

Users need their own prices for local, routed, new, and discounted models. Prices also
change after calls were counted. Metrics are running totals
([decision 6](0006-metrics-are-running-totals.md)), so lowering one looks like a reset,
and raising one puts old cost on today.

**Decision:**

- Users put prices in `prices.json` in `settings_dir()`. A user's entry replaces the
  whole bundled entry for that model. The file can also define aliases.
- An exact user name or alias wins, then the bundled model that a name is known to mean,
  with any user override for it, then the agent's own figure. Match routed names
  automatically only when they clearly mean a known model. A name that does not settle
  the price stays unknown.
- An explicit zero means free and creates a cost series with zero. A missing rate means
  unknown and creates no cost series. Keep known zero-cost series when the host name
  changes ([decision 7](0007-several-directories-and-one-identity.md)).
- Calculate costs with integers and round once at the end.
- The cost of a call is worked out once, when it is saved. Exported metrics and the
  local reports read from SQLite both use this saved cost by default
  ([decision 8](0008-local-history-and-project-privacy.md)). New prices apply to later
  calls and never change saved costs, totals, or traces. Any later option to recalculate
  must label its result as recalculated.
- Bundled prices come from the makers' own pages. Other datasets only check them. Record
  a real price change as a dated change.

**Cost:** usage from before a model had a price stays without a cost in saved reports
and metrics. Users must price regional and private model names themselves. A broken
price file stops the service from starting. A Bedrock ARN reported as a model name can
contain an AWS account id, and an alias does not hide it.
