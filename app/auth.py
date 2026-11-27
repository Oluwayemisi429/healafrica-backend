"""Staff authentication. The browser sends the Supabase access token. The API verifies it, then runs every admin query
as that user with the database role `authenticated`, so row level security decides what they can see, not this code."""
import jwt


_jwks_clients = {}


def _jwks_signing_key(settings, token):
    """Newer Supabase projects sign logins with a public/private key pair. The public keys are published at this address."""
    url = settings.supabase_url + "/auth/v1/.well-known/jwks.json"
    if url not in _jwks_clients:
        _jwks_clients[url] = jwt.PyJWKClient(url, cache_keys=True, lifespan=3600)
    return _jwks_clients[url].get_signing_key_from_jwt(token).key


def verify_token(settings, token: str):
    """Returns the user id (sub) or None. Handles both kinds of Supabase project:
    new ones (ES256 or RS256, checked against the published public keys) and older ones (HS256 with the JWT secret)."""
    if not token:
        return None
    try:
        alg = jwt.get_unverified_header(token).get("alg")
        if alg == "HS256":
            if not settings.jwt_secret:
                return None
            key = settings.jwt_secret
        elif alg in ("ES256", "RS256") and settings.supabase_url:
            key = _jwks_signing_key(settings, token)
        else:
            return None
        claims = jwt.decode(token, key, algorithms=[alg], audience="authenticated", options={"require": ["exp", "sub"]})
    except Exception:
        return None
    return claims.get("sub")


def as_user(conn, uid: str):
    """Everything after this runs under row level security as that staff member, until the transaction ends."""
    conn.execute("set local role authenticated")
    conn.execute("select set_config('request.jwt.claim.sub', %s, true)", (uid,))
    conn.execute("select set_config('request.jwt.claims', %s, true)", ('{"sub":"%s","role":"authenticated"}' % uid,))
