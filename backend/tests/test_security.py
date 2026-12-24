from backend.app.security import RateLimiter, SecurityHeadersMiddleware
from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_rate_limiter():
    rl = RateLimiter()
    for i in range(3):
        ok, _ = rl.check('u1', 3, 60)
        assert ok is True
    ok, retry = rl.check('u1', 3, 60)
    assert ok is False
    assert retry >= 1
    # other key unaffected
    assert rl.check('u2', 3, 60)[0] is True
    rl.reset('u1')
    assert rl.check('u1', 3, 60)[0] is True


def test_security_headers():
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get('/')
    def index():
        return {'ok': True}

    client = TestClient(app)
    r = client.get('/')
    csp = r.headers['content-security-policy']
    assert "default-src 'self'" in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "img-src 'self' data:" in csp
    assert "connect-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert r.headers['x-content-type-options'] == 'nosniff'
    assert r.headers['referrer-policy'] == 'no-referrer'
