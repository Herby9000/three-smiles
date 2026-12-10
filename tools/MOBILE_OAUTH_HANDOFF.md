# Temporary mobile OAuth handoff

`mobile_oauth_handoff.py` performs a single, temporary Gmail read-only OAuth
handoff. It is separate from the application server. It accepts an existing
Google **Desktop app** (installed-client) JSON file, the one intended Gmail
address, and the token destination at runtime. Do not place any of those files
in this repository.

The helper listens only on IPv4 loopback. An operator-created ephemeral HTTPS
tunnel exposes only an unguessable start path. The OAuth redirect remains a
random loopback URL; after that redirect fails on the phone, the operator pastes
the complete failed address into the private form. The handoff expires after ten
minutes and the first POST consumes it, successful or not.

## Exact operator commands

From the repository root, create the isolated environment once:

```sh
python3 -m venv .oauth-handoff-venv
.oauth-handoff-venv/bin/python -m pip install --requirement tools/mobile-oauth-handoff-requirements.txt
```

Set runtime values. The output directory must already exist:

```sh
export OAUTH_CLIENT_FILE='/absolute/path/to/existing-installed-client.json'
export OAUTH_EXPECTED_EMAIL='intended-account@example.com'
export OAUTH_TOKEN_FILE='/absolute/path/to/private/google-authorized-user.json'
export OAUTH_HANDOFF_PORT='8766'
```

In terminal 1, start the helper:

```sh
.oauth-handoff-venv/bin/python tools/mobile_oauth_handoff.py --client-secrets "$OAUTH_CLIENT_FILE" --expected-email "$OAUTH_EXPECTED_EMAIL" --output "$OAUTH_TOKEN_FILE" --port "$OAUTH_HANDOFF_PORT"
```

Its sole stdout line is an unguessable `/start/...` path. It does not print the
authorization state, authorization code, client secret, or token.

In terminal 2, start a temporary Cloudflare quick tunnel to the same loopback
port (using an already-installed `cloudflared`):

```sh
cloudflared tunnel --url "http://127.0.0.1:$OAUTH_HANDOFF_PORT" --no-autoupdate
```

Open the tunnel's generated HTTPS origin with the helper's `/start/...` path
appended. Follow the page instructions. Stop `cloudflared` after the helper
exits. Do not reuse either URL.

## Offline verification

The tests use only fake OAuth credentials and loopback HTTP; they do not contact
Google or read private files:

```sh
python3 tools/test_mobile_oauth_handoff.py
npm run check
```