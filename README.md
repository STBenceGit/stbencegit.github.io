# Threadline

Threadline is a small web chat for people with accounts on the same server. It is
not connected to Apple ID, iMessage, or SMS. Messages are stored in SQLite on
the server and are not end-to-end encrypted.

## Run locally

Requires Python 3.10 or later; there are no third-party packages.

```sh
python3 server.py
```

Open <http://127.0.0.1:8000>. Create an account, then share this address only
with people using the same computer. To try two users locally, open a private
browser window or a second browser profile and register another email.

The database is created as `threadline.sqlite3` beside the app. Back it up to
preserve accounts and messages. Set `THREADLINE_DB` to move it elsewhere.

## Let friends use it online

The local address above is only available on your computer. Friends need a
public URL, which means deploying `server.py`, `index.html`, and `app.js` to a
host that supports a persistent Python process and persistent disk. Put it
behind HTTPS (for example, with a TLS reverse proxy) and set
`THREADLINE_HTTPS=1` so browsers only send session cookies over HTTPS. Keep the
SQLite file on persistent storage and back it up. Do not expose the built-in
HTTP server directly to the public internet or use it as-is for sensitive or
large-scale use.

New users can create accounts. They can start a chat by entering the exact
email address another account registered with. Email addresses are not
verified, and password reset, moderation, and end-to-end encryption are not
implemented. Use unique passwords and only invite people you trust.
