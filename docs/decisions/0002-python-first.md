# 2. Python first, Blood as an experiment

2026-12-24. Accepted.

Working Python parsers for these agents already exist and are the hardest part to
get right. Trying a new language is also a goal of the project.

**Decision:** the service is Python, using only the standard library. Blood is
tested beside it under [written rules](../blood-experiment.md), and replaces it only
by meeting them.

**Cost:** two versions of one parser must be kept in step while the experiment runs,
and users need Python installed.
