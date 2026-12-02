# IVO Gateway (`muse2api`) — Operasional & Runbook (`vps-dimsum`)

> **Peringatan Kepatuhan (`SEC-07`):** Gateway ini mengotomasi sesi browser `muse.ai` berbasis cookie akun milik organisasi. Gunakan hanya dengan cookie akun resmi yang diizinkan, jaga batas concurrency aman (`LaneTuner` max 4 per akun), dan jangan pernah mengekspos port gateway (`127.0.0.1:18610`) secara publik tanpa autentikasi.

## 1. Arsitektur Ringkas (`Meja Tengah IVO`)

- **Host VM:** `vps-dimsum` (Debian Linux, 4 vCPU, 8 GiB RAM, disk persisten `/data`).
- **Gateway Process:** `systemd` service `ivo-gateway.service` mendengarkan di `127.0.0.1:18610` (`/data/ivo-gateway/app`, venv `/data/ivo-gateway/venv`, data `/data/ivo-gateway/data`).
- **4 Brand Combos (`admin-dj`, `bikin-jingle`, `indovoiceover`, `print-pose`):** Dikelola di `data/combos.json` dengan strategi default `affinity` dan persistent thread URL.
- **File-Gate Tetap Aktif:** Workflow `/data/workspace` (`KANBAN.md`, `campaigns/`, `reports/`, `results/`) tetap berjalan berdampingan tanpa gangguan.
- **Dashboard UI Terpadu (`dashdimsum`):** `https://dashdimsum.vercel.app` (tab **IVO Gateway** + penerima webhook `POST /api/hooks/ivo-gateway`) serta UI lokal gateway di `http://127.0.0.1:18610/dashboard`.

## 2. Perintah Harian Systemd & Kesehatan

```bash
# Cek status service
sudo systemctl status ivo-gateway.service

# Restart aman setelah update kode / .env
sudo systemctl restart ivo-gateway.service

# Pantau log real-time
journalctl -u ivo-gateway.service -f -n 100

# Health check lokal
curl -s http://127.0.0.1:18610/healthz
```

## 3. Memasang Cookie Akun Brand (`muse.ai`)

Saat awal deploy, 4 slot akun brand (`acc_admin_dj`, `acc_bikin_jingle`, `acc_indovoiceover`, `acc_print_pose`) tersedia sebagai placeholder. Pasang cookie live melalui Dashboard **IVO Gateway → Accounts & LaneTuner → Update Cookie**, atau via API admin:

```bash
curl -X PATCH http://127.0.0.1:18610/admin/accounts/acc_admin_dj \
  -H "Authorization: Bearer $MUSE2API_ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"cookies": "hatch_sess=...; hatch_native_auth_device=...", "enabled": true}'
```

## 4. Backup, Restore & Rollback

```bash
# Backup state & konfigurasi sebelum upgrade
mkdir -p /data/ivo-gateway/backup/$(date +%F)
cp -a /data/ivo-gateway/data /data/ivo-gateway/.env /data/ivo-gateway/backup/$(date +%F)/

# Rollback ke tag stabil sebelumnya (mis. v0.5.0-ivo-fase0)
cd /data/ivo-gateway/app
git checkout v0.5.0-ivo-fase0
sudo systemctl restart ivo-gateway.service
```

## 5. Keamanan Token & Webhook

- Kunci awal 6 identitas pimpinan (`claude-orchestrator`, `dashdimsum-dashboard`, `om-bobi`, `ceo`, `coo`, `cto`) dibuat sekali di `/data/ivo-gateway/data/.initial_ivo_keys.json` (`chmod 0600`).
- Jangan pernah menulis cookie, API key, atau `webhook_secret` ke file git atau log.
- Setiap webhook keluar ke `dashdimsum` ditandatangani dengan `X-Muse-Signature: sha256=<hmac>` dan diverifikasi menggunakan `crypto.timingSafeEqual`.
