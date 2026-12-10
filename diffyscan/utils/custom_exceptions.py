class BaseCustomException(Exception):
    prefix = ""
    # The HTTP status of the failed request, when the error came from one.
    status: int | None = None

    def __init__(self, reason: str):
        message = f"{self.prefix}: {reason}" if self.prefix else reason
        super().__init__(message)


class CompileError(BaseCustomException):
    prefix = "Failed to compile contract"


class NodeError(BaseCustomException):
    prefix = "Failed to communicate with RPC node"


class DeploymentSimulationError(NodeError):
    prefix = "Failed to simulate deployment"


class CalldataError(BaseCustomException):
    prefix = "Failed to get calldata"


class EncoderError(BaseCustomException):
    prefix = "Failed to encode calldata arguments"


class ExplorerError(BaseCustomException):
    prefix = "Failed to communicate with a remote resource"
