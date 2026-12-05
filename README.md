# Crystals Houston Photo Booth

The public website is `main.html`. The same Python service serves the public page and the
password-protected studio desk at `admin.html`.

## Run locally

From this folder, run:

```sh
python3 server.py
```

Open `http://127.0.0.1:8765/` for the public site and
`http://127.0.0.1:8765/admin.html` for the studio desk. The server prints a generated admin
password at startup. To use your own, set `ADMIN_PASSWORD` to at least 12 characters first.

The default server binds only to `127.0.0.1`. Do not expose it directly to the internet.

## Online test deployment

Railway is the recommended test host for this Python app because it can run the service and mount
a persistent volume for SQLite data and uploaded photos. GitHub stores the source; Railway runs
the application. The hosted app and its login page will be reachable on the internet, so use only
fictitious test bookings, reviews, and photos. This prototype is not for real customer or payment
records.

1. Connect the GitHub repository to a Railway service. The included `Procfile` starts the app.
2. Generate a Railway public domain and attach a volume mounted at `/data`.
3. Configure these service variables (use the exact HTTPS origin with no trailing slash):

   ```text
   BIND_HOST=0.0.0.0
   PUBLIC_ORIGIN=https://your-app-domain.up.railway.app
   ADMIN_PASSWORD=<a random value of at least 24 characters>
   SNAPGATHER_DB_PATH=/data/management.sqlite3
   SNAPGATHER_UPLOAD_DIR=/data/uploads
   ```

   Railway supplies `PORT`. Generate a password locally with
   `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` and enter it directly in
   Railway's environment settings; do not commit it.
4. Deploy and visit the service's `/` and `/admin.html` routes.

Hosted mode refuses to start on a public bind address without `PUBLIC_ORIGIN` and a long
`ADMIN_PASSWORD`. It validates the request host and HTTPS origin and marks the session cookie
`Secure`. The mounted volume keeps the database and uploaded images across restarts; without it,
that data may be lost.

Railway's free plan currently includes monthly usage credits and has a limited volume size, and
services may sleep while idle. Review [current pricing](https://railway.com/pricing) and
[volume setup](https://docs.railway.com/volumes) before deploying; usage beyond included credits
may incur charges.

## Data and behavior

- Public booking inquiries open an email; confirmed or pending bookings are added manually in the
  studio desk.
- Future bookings on the first day of a month are rejected. Past events can be recorded for history.
- The payment book records agreed event prices and paid or scheduled amounts. It does not process
  payments or store card details.
- Reviews and photos marked “published” appear on the public page when served by the backend.
- Uploaded JPEG, PNG, and WebP files are limited to 8 MB.
- Local SQLite data is stored in `data/management.sqlite3`; uploads are stored in `uploads/`.
  These directories, environment files, and SQLite files are excluded from Git. Back them up
  separately if you need to preserve local test data.
- Currency display defaults to USD. Set `CURRENCY` to another three-letter ISO currency code if
  needed.

## Tests

Run the backend tests with:

```sh
python3 -m unittest discover -s tests -v
```
