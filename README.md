# Reg Panel

Multi-tenant registration panel for the DmPlay mobile web app. Players sign up,
log in, and submit jobs (platform, invite code, IP mode, count). The backend
registers accounts, stores number + password + token per row, and exposes CSV.
Deployed on a VPS with Docker Compose + Caddy TLS.

## Setup

1. `cp .env.example .env` — fill `SECRET`, `ADMIN_KEY`, `DOMAIN`, and the proxy
   provider credentials (`PROXY_GATEWAY`, `PROXY_USER`, `PROXY_PASS`,
   `PROXY_SESSION_FMT`).
2. Point a DNS A record at the VPS for `DOMAIN`.
3. `docker compose up -d --build`
4. Open `https://DOMAIN`. Sign up — **the first user becomes admin**.
5. Give players the domain and their daily quota. Each job's CSV has
   `number, password, proxy, status, user_id, token`.

## Admin endpoints

- `GET /api/admin/proxy?key=ADMIN_KEY` — test the proxy gateway, returns the
  egress IP.
- `GET /api/admin/users?key=ADMIN_KEY` — list players.
- `GET /api/admin/quota?key=ADMIN_KEY&uid=1&quota=100` — set a player's quota.

## Proxy purchase (before deploy)

Buy a rotating residential proxy plan with sticky-session support (IPRoyal,
Decodo, ProxyScrape residential). GB billed; one registration is ~1–2 MB.
Format: `http://USER_session-{sid}_lifetime-15m:PASS@gateway
