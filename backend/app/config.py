"""Shared, location-independent configuration for HTTP, CLI and workers."""
from __future__ import annotations

import os
from pathlib import Path
import secrets

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]


def runtime_path() -> Path:
    """Allow isolated smoke-test instances to keep their control and backup files separate."""
    return Path(os.getenv('IFUND_RUNTIME_DIR') or BACKEND_DIR / 'runtime').resolve()


def load_config() -> None:
    """Environment takes precedence over the UTF-8 backend/.env file."""
    load_dotenv(BACKEND_DIR / '.env', override=False, encoding='utf-8')
    path = os.getenv('DB_PATH', '')
    if path and not Path(path).is_absolute() and path != ':memory:':
        os.environ['DB_PATH'] = str((BACKEND_DIR / path).resolve())


def jwt_secret() -> str:
    """Generate a stable local key once; reject explicitly configured weak keys."""
    load_config()
    configured = os.getenv('SECRET_KEY')
    if configured:
        if len(configured.encode('utf-8')) < 32 or configured == 'dev-secret':
            raise ValueError('SECRET_KEY 必须至少 32 字节；请更新 backend/.env')
        return configured
    path = BACKEND_DIR / '.local-secret'
    try:
        with path.open('x', encoding='utf-8') as handle:
            handle.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    secret = path.read_text('utf-8').strip()
    if len(secret) < 32:
        raise ValueError('本机密钥文件无效，请恢复备份')
    return secret
