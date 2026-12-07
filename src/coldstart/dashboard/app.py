"""`coldstart dashboard`: FastAPI on 127.0.0.1 only, one static page (Chart.js) + /api/metrics.
The DB is opened read-only for every request; nothing here can write it or reach Gmail."""
from datetime import date
from pathlib import Path

STATIC = Path(__file__).parent / "static"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def create_app(db_path, *, base_resume_name=None, today=None):
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, JSONResponse

    from . import metrics as M
    app = FastAPI(title="Coldstart dashboard", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.client.host if request.client else ""
        if host not in LOCAL_HOSTS and host != "testclient":
            return JSONResponse({"error": "localhost only"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @app.get("/api/metrics")
    def api_metrics():
        if not Path(db_path).exists():
            raise HTTPException(404, f"no database at {db_path}")
        conn = M.connect_ro(db_path)
        try:
            return M.all_metrics(conn, today=today or date.today(), base_resume_name=base_resume_name)
        finally:
            conn.close()

    return app


def serve(db_path, *, port=8765, host="127.0.0.1", base_resume_name=None):
    if host not in LOCAL_HOSTS:
        raise ValueError("the dashboard only binds to localhost")
    import uvicorn
    uvicorn.run(create_app(db_path, base_resume_name=base_resume_name), host=host, port=port, log_level="warning")
