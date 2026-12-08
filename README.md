# JSON Dataset Studio

Django web dashboard for inspecting, filtering, visualizing, and converting JSON datasets (including AOVES scan reports and generic nested JSON) into CSV, TSV, JSONL, JSON, Parquet, Excel (`.xlsx`), and SQLite exports, with database persistence and optional Supabase Storage mirroring.

## Local Development

1. Create and activate a virtual environment, then install dependencies:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .\.venv\Scripts\Activate.ps1
   # Linux/macOS:
   # source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and set `DEBUG=True` for local HTTP development:
   ```bash
   cp .env.example .env
   ```
3. Run migrations and start the development server:
   ```bash
   python manage.py migrate
   python manage.py runserver
   ```

## Production Setup

### Required Environment Variables
Set these in your hosting environment (Render, Railway, Fly.io, Docker, VPS):

- `DEBUG=False`
- `SECRET_KEY` (or `DJANGO_SECRET_KEY`): 50+ character random string (`python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"`)
- `ALLOWED_HOSTS`: comma-separated domain(s), e.g. `datasets.example.com` (Render, Railway, and Fly hostnames are auto-detected)
- `CSRF_TRUSTED_ORIGINS`: comma-separated HTTPS origins, e.g. `https://datasets.example.com` (auto-derived from non-local `ALLOWED_HOSTS` if omitted)
- `DATABASE_URL`: Supabase / PostgreSQL connection URI (`postgresql://postgres.<ref>:<password>@...pooler.supabase.com:6543/postgres?sslmode=require`)
- Optional Supabase Storage mirroring: `SUPABASE_URL`, `SUPABASE_SECRET_KEY`, `SUPABASE_BUCKET`

### Static Files & Healthcheck
- Static files are served via **WhiteNoise** (`STATIC_ROOT=staticfiles/`). Run `python manage.py collectstatic --noinput` during build.
- Healthcheck endpoint: `GET /healthz/` returns `200 {"status": "ok", "database": ...}` and is exempt from HTTPS redirects for internal container/load-balancer probes.

### Running with Docker
```bash
docker build -t json-dataset-studio .
docker run -p 8000:8000 --env-file .env json-dataset-studio
```

### Running with Gunicorn (Linux) or Waitress (Windows)
```bash
python manage.py migrate --noinput
python manage.py collectstatic --noinput
# Linux:
gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 --threads 4 --timeout 120
# Windows:
waitress-serve --listen=0.0.0.0:8000 config.wsgi:application
```

### Verify Production Configuration
```bash
python manage.py check --deploy
```

### Deploying to Vercel
Vercel natively detects Django via `manage.py`, `pyproject.toml` (`config.wsgi:application`), and UTF-8 `requirements.txt`. Configure these Environment Variables in your Vercel project settings:
- `DEBUG=False`
- `SECRET_KEY`: 50+ character random string
- `DATABASE_URL`: Supabase / PostgreSQL connection URI (required for persistent storage on serverless functions)
- Optional Supabase Storage mirroring: `SUPABASE_URL`, `SUPABASE_SECRET_KEY`, `SUPABASE_BUCKET`
- Optional if an older Vercel project hits a 250 MB function size limit: `VERCEL_SUPPORT_LARGE_FUNCTIONS=1`
