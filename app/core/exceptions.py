
from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.schemas.api_response import APIResponse

async def global_exception_handler(
    request: Request,
    exc: Exception | StarletteHTTPException | RequestValidationError,
):
    if isinstance(exc, StarletteHTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content=APIResponse(
                success=False, message=exc.detail, error_code=str(exc.status_code)
            ).model_dump(mode="json"),
        )

    if isinstance(exc, RequestValidationError):
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=APIResponse(
                success=False,
                message="Validation Error",
                data=exc.errors(),  # Return detailed validation errors in data
                error_code="VALIDATION_ERROR",
            ).model_dump(mode="json"),
        )

    # Catch-all for unhandled exceptions
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=APIResponse(
            success=False, message="Internal Server Error", error_code="INTERNAL_ERROR"
        ).model_dump(mode="json"),
    )
