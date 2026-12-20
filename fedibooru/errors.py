class ServiceError(Exception):
    """Something the person asked for can't be done. The message is shown to them."""

    def __init__(self, message: str, status: int = 400, wait: int = 0):
        super().__init__(message)
        self.message, self.status, self.wait = message, status, wait          # wait: seconds until it may work
