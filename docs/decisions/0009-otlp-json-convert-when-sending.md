# 9. Keep OTLP JSON, and convert when sending

2026-12-27. Accepted.

Most OTLP backends accept JSON over HTTP. VictoriaMetrics accepts only protobuf, and
Grafana Cloud recommends protobuf. Some backends need custom headers or a private
certificate authority. VictoriaMetrics answers a wrong path or format with HTTP 400,
which stintd treated as bad data and dropped.

Traces wait in the queue as JSON. They are rewritten there when the user chooses a
stricter privacy setting, when the host changes, when the queue is full, and when a
backend says a request is too large.

**Decision:**

- JSON stays the default and the only format in the queue. The user can choose protobuf
  for traces and metrics separately. A small encoder using only the standard library,
  limited to the fields stintd sends, converts each request just before it is sent. Gzip
  is a separate choice for each signal and comes last. Size limits apply to the JSON.
- stintd never changes the format by itself. `stintd doctor` can try the other one with
  an empty request and say which setting to change.
- Custom headers are secret by default. Their values are read from a prompt or standard
  input and kept in `credentials.json`, tied to the configured server. `--public VALUE`
  keeps a nonsecret header in `config.json`, also tied to that server.
- Each signal can use a custom CA file. Certificates and host names are always verified.
- Keep a trace batch and wait before retrying when a backend answers HTTP 400 or 422,
  until that server, path, encoding, and compression have accepted a request. After
  that, drop and count a batch that the backend calls invalid, as before.

Considered and not chosen:

- Only JSON: VictoriaMetrics would need a Collector in between.
- Only protobuf: existing setups would change, and requests would be harder to inspect.
- Protobuf in the queue: privacy rules and splitting would need a full decoder, and
  waiting traces would need a migration.
- The official protobuf package: it breaks [decision 2](0002-python-first.md).

**Cost:** stintd maintains an encoder and must extend it when it sends a new kind of
field. Tests must compare the encoder with the official definitions. If every batch is
invalid, the queue keeps them until it reaches its size limit.
