# CampusBite

## Project layout

- `frontend/templates/` contains the pages rendered by Flask.
- `frontend/static/` contains the site's CSS and static assets.
- `frontend/prototype/` keeps the original standalone, frontend-only mockup.
- `backend/app.py` contains the Flask routes, authentication, and JSON storage.
- `instance/campusbite.json` stores accounts, carts, sign-ins, and orders.
- `app.py` is the single local startup entry point.

## Run locally

From the project folder, set the admin account and start the website once:

```powershell
$env:ADMIN_REGISTRATION_ID = "12345678"
.\.venv\Scripts\python.exe app.py
```

Set `ADMIN_REGISTRATION_ID` to the 8-digit registration ID of an existing
account (or register that account first). Only that account can open
`/admin`; other signed-in accounts receive a forbidden response. Keep this
environment variable private and do not commit it.

Anyone can register with an 8-digit ID; university enrollment is not checked.
Login requires the registered ID, its password, and the per-login math CAPTCHA.

Accounts, failed login attempts, sign-ins, carts, and demo orders are stored in
`instance/campusbite.json`. When the JSON file does not exist but the old
`instance/campusbite.sqlite3` file does, the app migrates its records to JSON
once on startup. The SQLite file is left untouched; after migration, JSON is
the active store. Keep both data files private and do not commit them.

The admin dashboard shows all-time totals and daily order and order-value
charts for the latest seven calendar days, plus the full order history. Orders
are illustrative only and are not sent to canteens or payment services. The
admin-only order table can be searched by order details and filtered by date;
each order expands to show its item categories, portions, quantities, unit
prices, and line totals. The **Admin dashboard** button appears in the site
navigation for the configured administrator.

After signing in with the configured admin account, open `/api/admin/summary`
to view the backend's JSON response. The admin dashboard also has an
**Open backend JSON** link. Opening the API creates or refreshes
`backend/dashboard_output.json` with the latest summary. Signed-out and
non-admin requests are rejected. The snapshot contains account IDs, cart
contents and order details; treat it as private local data and do not commit it.

Keep that PowerShell window open while using the site. Flask serves both the
frontend and backend from this one process; there is no separate frontend
server to start. Use the Flask website at `http://127.0.0.1:5000/`; the
standalone prototype is only a static mockup and does not connect to the JSON
store.

Run the backend checks with `py -m unittest discover -s tests -v`.

## Deploy to Render

`render.yaml` configures a Singapore-region free Python web service. It runs one
Gunicorn worker and stores JSON at `/tmp/campusbite.json`.

1. Push the project code to GitHub.
2. In Render, choose **New → Blueprint**, connect this repository, and apply
   the `render.yaml` Blueprint.
3. When prompted, set `ADMIN_REGISTRATION_ID` to the 8-digit ID you will use
   for the admin account. Render generates `SECRET_KEY` automatically.
4. Once the service is live, open its `onrender.com` URL, register that ID,
   then sign in and open **Admin dashboard**.

The free service has ephemeral storage: accounts and orders can be lost when
Render restarts or redeploys it. The local `instance/campusbite.json` file is
private and is not included in a Git deployment, so the service starts with an
empty store. Local accounts and orders are not copied. For durable storage,
switch to a paid Render web-service plan and attach a persistent disk before
using this for real orders. Keep `SECRET_KEY`, the admin ID, and all data files
private.

The existing `vercel.json` is for optional Vercel deployments only. Vercel's
function filesystem is ephemeral, so it is not suitable for durable JSON
storage.
