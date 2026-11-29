"""Application logs on stderr (docker logs), never with card contents or secrets."""

import logging

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger("cardfactory")
    root.setLevel(level)
    if not any(getattr(h, "_cardfactory", False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(FORMAT, "%Y-%m-%d %H:%M:%S"))
        handler._cardfactory = True
        root.addHandler(handler)
        root.propagate = False
