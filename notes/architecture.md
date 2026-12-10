# AI Station Security Architecture

## Sandbox Boundaries
- Container runs with `read_only: true`, non-root user (`10001:10001`), `cap_drop: ALL`, and `no-new-privileges:true`.
- Network is `internal: true` with an allowlist egress proxy permitting HTTPS CONNECT strictly to the model API host (`generativelanguage.googleapis.com:443`).
- Security hook (`station/guard.py`) blocks `.env`, private keys, credentials, and `rm -rf` variants.
