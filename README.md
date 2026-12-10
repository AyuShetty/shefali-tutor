# Shefali's Personalized 3rd Year MBBS AI Study Partner (OinkyMD)

Personalized AI study companion for **Shefali** (3rd Year MBBS, RGUHS CBME/RS4 curriculum at **BGS Global Institute of Medical Sciences, Bangalore**).

Grounded in RGUHS standard textbooks:
- **FMT:** K.S. Narayan Reddy & Gautam Biswas
- **PSM:** A.H. Suryakantha & K. Park
- **ENT:** P.L. Dhingra & Shruti Dhingra
- **Ophthalmology:** Sanjeev Kumar Mittal

## Project Structure

```
shefali-tutor/
├── app/
│   ├── __init__.py
│   ├── db.py          # SQLite persistence (messages, tasks, flashcards, schedule_config)
│   ├── tutor.py       # Gemini AI engine + RGUHS RS4 modes (Normal / Crisis / Simplify / Clinical)
│   ├── scheduler.py   # Auto-rescheduling engine for missed/overdue tasks
│   └── main.py        # FastAPI server & REST API
├── static/
│   └── index.html     # Pastel pink pig/cat/hearts Study Den SPA
├── telegram_bot.py    # Synced Telegram bot sharing the exact same SQLite DB & tutor
├── requirements.txt
├── .env.example
└── README.md
```

---

## 1. Local Setup & Running

```bash
cd /home/ayush/Projects/shefali-tutor

# 1. Create .env from template and add your keys
cp .env.example .env
nano .env

# 2. (Optional) Create virtualenv and install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. Start the FastAPI web app (Terminal 1)
uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload

# 4. Start the synced Telegram bot (Terminal 2)
python3 telegram_bot.py
```

Open `http://localhost:8080` in your browser!

### Telegram Bot Commands
- `/start` — Welcome & quick guide
- `/crisis <topic>` — Night-before-exam headings, mnemonics & flowcharts only
- `/simplify <topic>` — Analogy-first explanation
- `/clinical <topic>` — OPD / ward posting case guide
- `/flashcard <subject> | <topic>` — Generate & save flashcards to the shared DB
- `/missed` — Auto-reschedule today's & missed tasks across upcoming days
- `/tasks` — List pending/missed tasks
- `/done <id>` — Mark a task completed

---

## 2. Exposing `shefali.ayushetty.me`

### Option A: Cloudflare Tunnel (`cloudflared`) — Recommended (No open firewall ports)

1. Authenticate and create a tunnel (if you don't already have one):
   ```bash
   cloudflared tunnel login
   cloudflared tunnel create shefali-tutor
   ```
2. Add DNS CNAME route:
   ```bash
   cloudflared tunnel route dns shefali-tutor shefali.ayushetty.me
   ```
3. Configure `~/.cloudflared/config.yml`:
   ```yaml
   tunnel: <TUNNEL_UUID>
   credentials-file: /home/ayush/.cloudflared/<TUNNEL_UUID>.json

   ingress:
     - hostname: shefali.ayushetty.me
       service: http://127.0.0.1:8080
     - service: http_status:404
   ```
4. Run tunnel:
   ```bash
   cloudflared tunnel run shefali-tutor
   ```

### Option B: Nginx Reverse Proxy + Certbot TLS

Create `/etc/nginx/sites-available/shefali.ayushetty.me`:

```nginx
server {
    listen 80;
    server_name shefali.ayushetty.me;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Enable and issue HTTPS cert:
```bash
sudo ln -s /etc/nginx/sites-available/shefali.ayushetty.me /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d shefali.ayushetty.me
```

---

## 3. Running 24/7 via `systemd` (User Services)

Create `~/.config/systemd/user/shefali-tutor-web.service`:

```ini
[Unit]
Description=Shefali MBBS Study Partner (FastAPI Web App)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/ayush/Projects/shefali-tutor
EnvironmentFile=/home/ayush/Projects/shefali-tutor/.env
ExecStart=/usr/bin/python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8080
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

Create `~/.config/systemd/user/shefali-tutor-bot.service`:

```ini
[Unit]
Description=Shefali MBBS Study Partner (Telegram Bot)
After=network-online.target shefali-tutor-web.service

[Service]
Type=simple
WorkingDirectory=/home/ayush/Projects/shefali-tutor
EnvironmentFile=/home/ayush/Projects/shefali-tutor/.env
ExecStart=/usr/bin/python3 /home/ayush/Projects/shefali-tutor/telegram_bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

Enable and start both services:
```bash
systemctl --user daemon-reload
systemctl --user enable --now shefali-tutor-web.service shefali-tutor-bot.service
loginctl enable-linger ayush
systemctl --user status shefali-tutor-web.service shefali-tutor-bot.service
```
