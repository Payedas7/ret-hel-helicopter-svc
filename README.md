# Helicopter Flyability Planner

This repository packages the Streamlit application in `app4.py` so it can be version-controlled, iterated on, and deployed like any other service. The app helps rotary-wing pilots evaluate forecast quality using Open-Meteo data, METAR/TAF overlays, G-AIRMET polygons, and optional AVWX NOTAM lookups.

## Project layout

```
ret-heli-helicopter-svc/
├── app4.py          # Streamlit application
├── requirements.txt # Python dependencies for local/dev deploys
├── Dockerfile       # Optional container image for running via `docker run`
├── .dockerignore    # Keeps the image lean
└── .gitignore       # Prevents committing virtualenvs, caches, profiles, etc.
```

The app automatically reads/writes `profiles.json` in the project root. This file stores aircraft presets created through the UI and is ignored by Git.

## Local development

1. Create a virtual environment (any tool works; below uses `python -m venv`).
   ```bash
   cd ret-heli-helicopter-svc
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -U pip
   pip install -r requirements.txt
   ```
2. Run Streamlit:
   ```bash
   streamlit run app4.py
   ```
3. Open the URL that Streamlit prints (defaults to http://localhost:8501) and start interacting with the UI. Make sure outbound HTTPS access is permitted so the app can reach Open-Meteo, Aviation Weather Center, and (optionally) AVWX APIs.

### Optional tokens

The NOTAM pane uses [AVWX](https://avwx.rest). Paste your token into the "AVWX Token" field in the UI when you need NOTAM data; nothing special is required on the backend.

### Linting / formatting

No formatter is enforced yet. If you adopt one (e.g., Ruff or Black), configure it under `pyproject.toml` and add the corresponding dev dependency.

## Container usage

A lightweight Dockerfile is provided for teams that prefer running the service inside a container.

```bash
docker build -t heli-flyability .
docker run -it --rm -p 8501:8501 --env PORT=8501 heli-flyability
```

Streamlit binds to `0.0.0.0` and respects the `PORT` environment variable, so the container is ready for deployment on most PaaS providers.

## Next steps

- Hook up CI (GitHub Actions, GitLab CI, etc.) to lint and optionally run `streamlit test`.
- Decide whether additional secrets management is needed (Streamlit Cloud, container secrets, etc.).
- If this service will be embedded into a larger project, consider splitting reusable logic from the Streamlit UI into dedicated modules.
