# Connect-flow contract

`clover gateway connect <platform> [--json]` lets an app connect a messaging
platform with no terminal and no pasted tokens.

A platform opts in by defining `connect_flow(ctx)` (a generator) in
`plugins/platforms/<name>/adapter.py` (or `gateway/platforms/<name>.py`).
`ctx.home` is the Clover home; `ctx.save_env(key, value)` writes `<home>/.env`
the same way the setup wizard does. Without `connect_flow` the command prints
`{"step":"error","text":"<Platform> can't be connected from the app yet"}`.

With `--json` each yielded step is printed as one JSON line:

| step | fields | app action |
|---|---|---|
| `qr` | `data`, `hint` | render `data` as a QR; a new `qr` replaces the last (codes refresh) |
| `open_url` | `url`, `hint` | open the link |
| `ask` | `field`, `label`, `secret` | show a field; reply on stdin with one line `{"field":...,"value":...}` |
| `waiting` | `text` | show progress |
| `done` | `account` | connected; settings are saved; restart gateway to apply |
| `error` | `text` | plain reason; stop |

The flow ends at the first `done` or `error`. Exit code is 0 only after `done`.

## Provenance
- WhatsApp: Baileys `connection.update` `qr` events (WhiskeySockets/Baileys, MIT), streamed as events like Evolution API's QR endpoint (Apache-2.0). The bridge already had `--pair-json`.
- Signal: `signal-cli link` + `sgnl://linkdevice` URI pattern from bbernhard/signal-cli-rest-api `/v1/qrcodelink` (MIT). No code copied.
