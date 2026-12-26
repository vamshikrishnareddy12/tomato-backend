from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException

class APIError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message

def error_response(status, code, message, details=None):
    body = {"error": {"code": code, "message": message}}
    if details is not None:
        body["error"]["details"] = details
    return JSONResponse(status_code=status, content=body)

def install(app):
    @app.exception_handler(APIError)
    async def api_error(request: Request, exc: APIError):
        return error_response(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return error_response(422, "VALIDATION_ERROR", "Invalid request",
                              [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()])

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error_response(exc.status_code, "HTTP_ERROR", str(exc.detail))

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        import logging
        logging.getLogger(__name__).exception("Unhandled API error", exc_info=exc)
        return error_response(500, "INTERNAL_ERROR", "Internal server error")
