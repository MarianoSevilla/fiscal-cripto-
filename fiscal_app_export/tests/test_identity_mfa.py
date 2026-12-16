"""Run the MFA/session/owner suite in a fresh, offline process and temporary SQLite DB."""
import os
from pathlib import Path
import subprocess
import sys


def test_identity_mfa_isolated(tmp_path):
    from cryptography.fernet import Fernet
    worker = Path(__file__).with_name('qa_identity_mfa.py')
    env = {
        'PATH': os.defpath, 'FLASK_ENV': 'testing',
        'SECRET_KEY': 'mfa-fixture-key-not-a-production-secret',
        'MFA_ENCRYPTION_KEY': Fernet.generate_key().decode(),
        'DATABASE_URL': 'sqlite:///' + str(tmp_path / 'identity.sqlite'),
        'MPLCONFIGDIR': str(tmp_path / 'mpl'), 'PYTHONDONTWRITEBYTECODE': '1',
        'ADMIN_EMAILS': '', 'FISCAL_ADVISOR_EMAILS': '',
        'PROCESSING_ERROR_EMAILS_ENABLED': 'false',
    }
    script = '''
import socket, sys
sys.path.insert(0, '.')
from unittest.mock import patch
import pytest
def forbidden(*a, **kw):
    raise AssertionError('Identity tests forbid network and DNS')
with patch.object(socket.socket, 'connect', forbidden), patch.object(socket, 'create_connection', forbidden), patch.object(socket, 'getaddrinfo', forbidden):
    raise SystemExit(pytest.main(['-q','--tb=short','--disable-warnings','-p','no:cacheprovider',sys.argv[1]]))
'''
    r = subprocess.run([sys.executable, '-c', script, str(worker.resolve())],
                       cwd=worker.parent.parent, env=env, capture_output=True,
                       text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-12000:] + r.stderr[-4000:]
