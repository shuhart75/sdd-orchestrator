"""Logging configuration helper following operator_web.py pattern.

Provides consistent logging setup for orchestrator modules:
- File output to logs/{module}.log
- Format: timestamp [LEVEL] [module] message
- Permissions: 0o600 (owner read/write only)
- Symlink safety check

Zero external dependencies - Python 3.10+ stdlib only.
"""
import logging
import os
from pathlib import Path


def setup_logger(name: str, log_dir: Path) -> logging.Logger:
    """Create logger with file handler following operator_web.py pattern.

    Args:
        name: Logger name (typically __name__ from calling module)
        log_dir: Directory for log files (typically Path(__file__).parent / 'logs')

    Returns:
        Configured logger instance

    Raises:
        ValueError: If log path is a symlink (security check)
    """
    logger = logging.getLogger(name)

    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    logger.propagate = False

    log_dir.mkdir(exist_ok=True)

    module_name = name.split('.')[-1]
    log_path = log_dir / f'{module_name}.log'

    if log_path.is_symlink():
        raise ValueError(f'Log path cannot be a symlink: {log_path}')

    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    log_stream = os.fdopen(fd, 'a', encoding='utf-8')

    handler = logging.StreamHandler(log_stream)
    handler.setFormatter(
        logging.Formatter('%(asctime)s [%(levelname)s] [%(name)s] %(message)s')
    )

    logger.addHandler(handler)

    return logger


def get_logger(name: str) -> logging.Logger:
    """Get existing logger or create inline logger for one-off use.

    Args:
        name: Logger name

    Returns:
        Logger instance (may not have handlers configured)
    """
    return logging.getLogger(name)
