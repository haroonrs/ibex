# leadscraping-backend

Standalone FastAPI lead-sourcing service, including agents, orchestration, scraping tools, prompts, skills, database support, and the CLI. This folder can be moved or maintained as its own repository. It requires no frontend or original-project files.

## Local setup (PowerShell)

Run from this folder using Python 3.11 or 3.12:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
Copy-Item .env.example .env
```

Configure provider keys and optional database settings in your new .env, then start:

```powershell
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

Health: http://localhost:8000/health. API documentation: http://localhost:8000/docs. Configure the separate frontend's BACKEND_URL to reach this service.

Original credentials and generated lead data have not been copied. Configure the providers needed by your campaigns; cloud model/discovery calls require valid credentials, and local Ollama requires a reachable Ollama service. Database persistence is optional. The service retains the original API behavior.

## Docker

After configuring .env:

```powershell
docker compose up --build
```

The image installs Chromium and its OS dependencies. For services outside the container, use reachable hostnames; localhost points to the container itself.

## CLI and checks

```powershell
python main.py https://example.com
python -m unittest discover -s tests -v
```

Keep commands rooted in this directory so .env and relative output paths resolve consistently. SQL definitions are in sql/; database utilities are in scripts/. Tests use the service dependencies above.
