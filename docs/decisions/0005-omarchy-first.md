# 5. Omarchy first

2026-12-24. Accepted.

System trays differ between desktops, and Wayland does not let an app place a window
beside its tray icon. Omarchy's bar takes plugins that can.

**Decision:** the first live view is an Omarchy bar plugin. The service itself runs
on any Linux with systemd. Other desktops and macOS come later.

**Cost:** other users have only the command line and Grafana at first.
