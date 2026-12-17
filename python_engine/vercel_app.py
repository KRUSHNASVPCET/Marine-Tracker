"""Vercel entrypoint for the engine service.

Vercel hands each service the full request path, so the public rewrite
`/engine/*` arrives here as `/engine/...`, while the backend's private service
binding calls routes such as `/pipeline/run` directly. Mounting the engine at
both prefixes serves either form without touching its routes.

Local development keeps using `uvicorn api.app:app`.
"""
from fastapi import FastAPI

from api.app import app as engine

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/engine", engine)
app.mount("/", engine)
