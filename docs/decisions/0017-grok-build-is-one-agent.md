# 17. Grok Build is one agent, whatever its parts are called

2027-01-01. Accepted.

Cursor became the Grok Build desktop app on 30 November 2026, and its command line merged into Grok
Build's. Folders, the SDK, and T3 Code's driver still say "Cursor". Naming agents after them would
split one product in two.

**Decision:**

- The agent is the product its maker sells now, not the name of a folder, package, or program.
  Everything from Grok Build is `grok`.
- `client` says which part ran: `cli`, `app`, or `sdk`. `model` comes from the data.
- Each store has one source id, the same on every platform: `grok`, `grok-app`, and `grok-sdk`. Only
  the folder differs.
- A path is added when the app's own code, its documentation, or a real store confirms it. Until then
  it is listed as not read in [events](../events.md#grok-build).
- T3 Code's `cursor` driver always means `grok`, whatever the session id looks like. T3 Code runs
  Grok Build with the SDK, so in the live view the sessions that only T3 Code knows belong to
  `grok-sdk` and not to `grok`, as [decision 14](0014-t3-code-antigravity-folders.md) does for
  Antigravity. Turning off `grok-sdk` hides them, and turning off `grok` no longer does.
- Grok Build also runs models of other makers. A trace names xAI as the provider of a model call only
  when the name of its model starts with `grok-`. Any other call, and every turn and tool call, has no
  provider, also when the name shows another maker.
- If a product is renamed later, its saved agent name stays.

Considered and not chosen:

- `cursor` for the SDK only: it splits one product.
- `cursor` for the app and the SDK: it renames saved history and goes against the maker's own name.

**Cost:** people who look for "Cursor" must learn that it is `grok`. Usage from before the rename also
shows as `grok`. Traces sent before this name xAI as the provider of every Grok Build call, and are not
changed.
