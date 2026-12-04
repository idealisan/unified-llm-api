"""网关错误类型与 OpenAI 风格错误响应。"""


class GatewayError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code or "gateway_error"

    def body(self) -> dict:
        return {
            "error": {
                "message": self.message,
                "type": self.code,
                "code": self.code,
                "param": None,
            }
        }


def require(condition: bool, message: str, status: int = 400, code: str = "invalid_request") -> None:
    if not condition:
        raise GatewayError(status, message, code)
