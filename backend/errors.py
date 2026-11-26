"""服务层业务错误。status 供 HTTP 适配层使用。"""
from __future__ import annotations


class ServiceError(Exception):
    def __init__(self, code: str, message: str, status: int = 422, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}

    def to_dict(self) -> dict:
        body = {"error": self.code, "message": self.message}
        if self.details:
            body["details"] = self.details
        return body


class NotFound(ServiceError):
    def __init__(self, what: str, key: str):
        super().__init__("not_found", f"{what} 不存在: {key}", 404,
                         {"resource": what, "key": key})


class Conflict(ServiceError):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(code, message, 409, details)


class ValidationFailed(ServiceError):
    def __init__(self, message: str, details=None):
        super().__init__("validation_failed", message, 422, details)
