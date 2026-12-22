import os
from logging import Logger
from time import perf_counter
from typing import BinaryIO, Callable
from weakref import finalize

from flask import Response


class AccountExportPreparationTimeout(Exception):
    pass


def preparation_checkpoint(server: str, started: float) -> Callable[[], None] | None:
    if not server.lower().startswith("gunicorn"):
        return None
    timeout = int(os.getenv("GUNICORN_TIMEOUT", "60"))
    if timeout <= 0:
        return None
    # Leave time for cleanup and a controlled response before Gunicorn
    # aborts the sync worker. This budget follows the existing worker timeout.
    deadline = started + timeout * 0.9

    def check() -> None:
        if perf_counter() >= deadline:
            raise AccountExportPreparationTimeout()

    return check


class AccountExportBody:
    """Own the download file until the WSGI server closes the response."""

    def __init__(
        self, file: BinaryIO, size: int, *, logger: Logger, request_id: str,
        started: float, send_body: bool,
    ):
        self.file = file
        self.size = size
        self.logger = logger
        self.request_id = request_id
        self.started = started
        self.send_body = send_body
        self.offered_bytes = 0
        self.state = "interrupted"
        # Flask can replace a response before handing its iterable to WSGI.
        self._release = finalize(self, file.close)

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        if self.file.closed or not self.send_body:
            raise StopIteration
        remaining = self.size - self.offered_bytes
        if not remaining:
            self.state = "wsgi_complete"
            self.close()
            raise StopIteration
        try:
            chunk = self.file.read(min(remaining, 256 * 1024))
            if not chunk:
                raise OSError("Unexpected end of account export")
        except OSError:
            self.state = "read_failed"
            self.close()
            raise OSError("Account export response could not be read") from None
        self.offered_bytes += len(chunk)
        return chunk

    def close(self) -> None:
        if self.file.closed:
            return
        try:
            self._release()
        finally:
            if self.send_body:
                self.logger.info(
                    "account_export_delivery request_id=%s state=%s offered_bytes=%d "
                    "expected_bytes=%d elapsed_ms=%d",
                    self.request_id, self.state, self.offered_bytes, self.size,
                    (perf_counter() - self.started) * 1000,
                )


class AccountExportResponse(Response):
    def __call__(self, environ, start_response):
        try:
            return super().__call__(environ, start_response)
        except BaseException:
            # WSGI has no iterable to close if it rejects the headers.
            self.close()
            raise
