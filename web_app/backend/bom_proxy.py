"""把同機 BOM 服務（127.0.0.1:8010）掛在 DrawBridge 的 /bom/ 下；只轉登入 cookie 與必要標頭，授權由 BOM 服務向 DrawBridge 查。"""
import os
import urllib.error
import urllib.request

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

BOM_URL = os.environ.get("BOM_SERVICE_URL", "http://127.0.0.1:8010")
MAX_BODY = 20 * 1024 * 1024
router = APIRouter()


def _forward(method, url, headers, body):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        r = urllib.request.urlopen(req, timeout=90)
    except urllib.error.HTTPError as e:
        r = e
    except OSError:
        return JSONResponse({"detail": "BOM 服務沒有回應"}, status_code=502)
    with r:
        keep = {k: r.headers[k] for k in ("Content-Type", "Content-Disposition", "Content-Security-Policy") if r.headers.get(k)}
        return Response(r.read(), status_code=r.status, headers=keep)


@router.get("/bom", include_in_schema=False)
def bom_root():
    return RedirectResponse("/bom/")


@router.api_route("/bom/{path:path}", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def bom_proxy(path: str, request: Request):
    raw = request.scope["raw_path"].decode("ascii").split("?", 1)[0]
    query = request.scope.get("query_string", b"").decode("ascii")
    headers = {}
    if token := request.cookies.get("cad_session"):
        headers["Cookie"] = f"cad_session={token}"
    if flag := request.headers.get("x-drawbridge-bom"):
        headers["X-DrawBridge-BOM"] = flag
    body = None
    if request.method == "POST":
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > MAX_BODY:
                return JSONResponse({"detail": "檔案超過 20 MB"}, status_code=413)
        body, headers["Content-Type"] = bytes(data), "application/octet-stream"
    return await run_in_threadpool(_forward, request.method, BOM_URL + raw[len("/bom"):] + (f"?{query}" if query else ""), headers, body)
