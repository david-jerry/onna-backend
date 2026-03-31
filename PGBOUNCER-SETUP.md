# PGBOUNCER setup for WSL ubuntu

Follow these steps exactly in order:

**Step 1 — Import PGDG signing key**

```bash
sudo apt install curl ca-certificates
sudo install -d /usr/share/postgresql-common/pgdg
sudo curl -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc --fail \
  https://www.postgresql.org/media/keys/ACCC4CF8.asc
```

**Step 2 — Add PGDG repository**

```bash
sudo sh -c 'echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] \
  https://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" \
  > /etc/apt/sources.list.d/pgdg.list'
```

**Step 3 — Install pgBouncer**

```bash
sudo apt update && sudo apt install pgbouncer -y

# Verify install
pgbouncer --version
```

---

**Step 4 — Configure `/etc/pgbouncer/pgbouncer.ini`**

```bash
sudo nano /etc/pgbouncer/pgbouncer.ini
```

Replace the entire file contents with:

```ini
[databases]
onna_lga_db = host=127.0.0.1 port=5432 dbname=onna_lga_db

[pgbouncer]
listen_addr = 127.0.0.1
listen_port = 6432

; Auth
auth_type = hba
auth_hba_file = /etc/pgbouncer/pb_hba.conf
auth_file = /etc/pgbouncer/userlist.txt

; Pooling — transaction mode required for asyncpg/FastAPI
pool_mode = transaction

; Pool sizing
; default_pool_size = tortoise maxsize × uvicorn worker count
; e.g. maxsize=10, 2 workers = 20
default_pool_size = 20
max_client_conn = 100
reserve_pool_size = 5
reserve_pool_timeout = 3

; Connection hygiene
; server_idle_timeout must always be > max_inactive_connection_lifetime in tortoise_config (300)
server_idle_timeout = 600
server_lifetime = 3600
client_idle_timeout = 300

; Critical for asyncpg — without this pgBouncer rejects the connection
ignore_startup_parameters = extra_float_digits,options

; Observability
application_name_add_host = 1
log_connections = 1
log_disconnections = 1
log_pooler_errors = 1

; Admin console access
admin_users = pgbouncer
stats_users = pgbouncer
```

---

**Step 5 — Create `/etc/pgbouncer/pb_hba.conf`**

```bash
sudo nano /etc/pgbouncer/pb_hba.conf
```

```txt
# TYPE  DATABASE  USER  ADDRESS         METHOD

# IPv4 local connections
host    all       all   127.0.0.1/32    scram-sha-256

# IPv6 local connections
host    all       all   ::1/128         scram-sha-256
```

---

**Step 6 — Get the scram hash from Postgres and create `userlist.txt`**

```bash
# Get the hashed password for your db user
sudo -u postgres psql -c "SELECT usename, passwd FROM pg_shadow WHERE usename='your_db_user';"
```

It will output something like:

```bash
  usename   |                                passwd
------------+-----------------------------------------------------------------------
 your_db_user | SCRAM-SHA-256$4096:abc123...
```

Copy that full hash and write it to `userlist.txt`:

```bash
sudo nano /etc/pgbouncer/userlist.txt
```

```txt
"your_db_user" "SCRAM-SHA-256$4096:abc123..."
"pgbouncer"    "your_pgbouncer_admin_password"
```

---

**Step 7 — Update Postgres `pg_hba.conf` to trust pgBouncer**

```bash
# Find your pg_hba.conf — adjust version number to match yours
sudo nano /etc/postgresql/16/main/pg_hba.conf
```

Add this line:

```txt
# Allow pgBouncer
host    all    all    127.0.0.1/32    scram-sha-256
```

Reload Postgres to apply:

```bash
sudo systemctl reload postgresql
```

---

**Step 8 — Set correct ownership and reload pgBouncer**

```bash
# pgBouncer runs as postgres user — fix permissions
sudo chown postgres:postgres /etc/pgbouncer/pgbouncer.ini
sudo chown postgres:postgres /etc/pgbouncer/userlist.txt
sudo chown postgres:postgres /etc/pgbouncer/pb_hba.conf

# Start and enable
sudo systemctl enable pgbouncer
sudo systemctl restart pgbouncer

# Check it started cleanly
sudo systemctl status pgbouncer
```

---

**Step 9 — Verify the connection works**

```bash
# Install psql client if not already installed
sudo apt install postgresql-client -y

# Test connecting through pgBouncer (port 6432, not 5432)
psql -h 127.0.0.1 -U your_db_user -d onna_lga_db -p 6432 -c "SELECT 1"

# Check pool stats via admin console
psql -h 127.0.0.1 -U pgbouncer -d pgbouncer -p 6432 -c "SHOW POOLS"
```

---

**Step 10 — Update your `.env`**

```bash
# Change port from 5432 to 6432
DATABASE_URL=postgresql://your_db_user:your_password@127.0.0.1:6432/onna_lga_db
```

Then restart your FastAPI app and ARQ worker to pick up the new URL:

```bash
# Restart app
uv run start  # or however you run it

# Restart worker
uv run worker
```
