# Deploying MemoryLink on Linux

This directory contains a systemd unit, an Apache 2.4 reverse-proxy example and
an installer for a Debian/Ubuntu-style host. The server itself is a FastAPI app
served by uvicorn; Apache terminates TLS and proxies to loopback.

## Storage locations

| Path | Purpose |
| --- | --- |
| `/opt/memorylink/server` | Application code and its virtualenv |
| `/var/lib/memorylink` | Database, uploaded images, thumbnails, scaled cache, queued APK and GitHub token |
| `/etc/memorylink.env` | Environment overrides (data path, optional GitHub repo) |
| `/etc/systemd/system/memorylink.service` | systemd unit |
| `/etc/apache2/sites-available/memorylink.conf` | Apache vhost example |
| journald | Service logs (`journalctl -u memorylink`) |

`MEMORYLINK_DATA_DIR` selects the data directory. The unit sets it to
`/var/lib/memorylink`; `/etc/memorylink.env` can override it, but if you change
it, update `ReadWritePaths=` in the unit too.

The data directory is owned by the dedicated `memorylink` user and mode `0750`.
The GitHub token is a `0600` file inside it. Back up `/var/lib/memorylink`; the
code and virtualenv can be rebuilt from git.

## Install

On Debian/Ubuntu, install the prerequisites:

```bash
apt install python3 python3-venv apache2 certbot python3-certbot-apache
```

Clone the server repository and run the installer as root:

```bash
git clone https://github.com/rsnel/memorylink-server.git
cd memorylink-server
sudo deploy/install.sh
```

The installer creates the `memorylink` user and `/var/lib/memorylink`, copies
the code to `/opt/memorylink/server`, creates the virtualenv, installs
`requirements.txt`, installs the unit and enables it. It does **not** start the
service or touch `/var/lib/memorylink` on upgrades.

Review `/etc/memorylink.env`, then start it:

```bash
systemctl start memorylink
systemctl status memorylink
curl http://127.0.0.1:8000/api/health
```

## Apache reverse proxy

```bash
a2enmod proxy proxy_http ssl headers
cp deploy/apache2-memorylink.conf /etc/apache2/sites-available/memorylink.conf
# edit ServerName and certificate paths
a2ensite memorylink
apache2ctl configtest
systemctl reload apache2
```

Obtain a certificate first, for example:

```bash
certbot certonly --standalone -d frame.example.com
```

The example config enables HSTS, a 75-second proxy timeout for the frame's
15-second long polls, and a 250 MB request limit for APK/image uploads. It also
contains an optional HTTP Basic auth block; if enabled, use
`https://user:password@frame.example.com` as the app's server URL.

### One account per frame

With Basic auth on, the server reads the (already checked) username from the
request. Set `MEMORYLINK_ADMIN_USERS=admin` in `/etc/memorylink.env` and
restart; then:

- `admin` (and any other listed name) has full access to the web app.
- Every other username is a frame account. It can only fetch the frame's
  state, photos and updates and report back, and only for the frame that
  first logs in with it. The web app, settings, uploads and other frames are
  refused (HTTP 403).

Add a frame account with `htpasswd /etc/memorylink.htpasswd oma` and enter
`https://oma:password@frame.example.com` in the app on that tablet. Settings ›
This frame shows which login a frame uses. If a tablet is reinstalled (it
gets a new frame id), press **Unlink account** there so the account can link
to the new frame. To lock out a lost tablet, `htpasswd -D
/etc/memorylink.htpasswd oma`.

Frames that still log in with an admin account keep working; switch them over
one at a time.

### Logging out

With Basic auth on, the web app and the upload page show a **Log out**
button. Browsers keep a Basic auth login until they are closed, so the button
replaces it with a dummy login; the browser then asks for a username and
password again (the same or another account). This needs Apache to let
`/api/logout` through without checking the login; add this after the
`<Location />` block:

```apache
<Location /api/logout>
    Require all granted
</Location>
```

`AuthName` must match `MEMORYLINK_AUTH_REALM` (default `MemoryLink`). Without
the exception the button says the server did not accept the logout.

### Upload-only accounts

Usernames listed in `MEMORYLINK_UPLOAD_USERS` (for example
`MEMORYLINK_UPLOAD_USERS=tante, neef`, together with
`MEMORYLINK_ADMIN_USERS`) see a simple page at the server URL instead of the
web app: all photos, newest first, without tags, with their own uploads
marked, and an **Upload photos** button (or drag and drop). Each photo they
upload gets the tag `source:<username>` plus the configured upload tags; they
can't choose tags, delete or change anything. Uploading a photo that is
already there adds a new copy with that tag and leaves the existing one as it
is. Create the account with `htpasswd` as above.

They can also delete photos they uploaded themselves (in the full-screen
view). A deleted photo leaves the library and the frames, but its file is
kept in `<data dir>/deleted/<username>/` (thumbnail in `thumbs/` below it).
In the web app, **Settings › Deleted photos › Show deleted photos** lists them
per user, with **Restore** (back with its tags and place in the order) and
**Delete for good**. Deleting by an admin in the web app is permanent, as
before.

Only ports 80/443 need to be reachable from outside. Uvicorn stays bound to
`127.0.0.1:8000`.

## Upgrades

Pull the repository and rerun the installer:

```bash
git pull
sudo deploy/install.sh
sudo systemctl restart memorylink
```

On an upgrade the installer keeps the data directory, host and port of the
installed service (from `/etc/systemd/system/memorylink.service`, and the
data directory from `/etc/memorylink.env` if it is set there) and never
touches `/etc/memorylink.env`. If the regenerated unit differs from the
installed one, the old one is saved as `memorylink.service.bak`. For a fresh
install you can pick them with e.g. `sudo PORT=8100 DATA_DIR=/srv/memorylink
deploy/install.sh`; then remember to use the same port in the Apache config.

Alternatively, with the web UI's **Restart server** button, you can replace the
code first and then restart without shell access. Re-running the installer
preserves `/var/lib/memorylink`.

The installer replaces the code and virtualenv while the old process may still
be running; restart the service afterwards. The server's own restart button
re-execs the uvicorn process and reads the new code.

## Security notes

- Run uvicorn as the unprivileged `memorylink` user; it needs no capabilities to
  bind port 8000.
- The web UI has no login of its own. Restrict access with Apache Basic auth
  (ideally with one account per frame, see above), a VPN or firewall rules.
- The GitHub token is stored server-side in `data/github_token` (mode 600);
  `.gitignore` excludes the data directory, so it never enters git.
- The unit uses `ProtectSystem=strict`, `ProtectHome`, `NoNewPrivileges` and an
  empty capability set. If you relocate the code or data, adjust
  `WorkingDirectory=`, `ReadWritePaths=` and the venv path.
