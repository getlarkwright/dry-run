"""Check the Forge Invocation Token (FIT) Atlassian signs on every Forge Remote call.

Rules from developer.atlassian.com/platform/forge/remote/essentials (read 12-15):
  - verify the JWT against Atlassian's JWKS, issuer "forge/invocation-token", audience = our app id
  - check the app.id claim against our own configured app id, not the token's say-so
  - never log the token
"""
import dataclasses

import jwt

FORGE_JWKS_URL = "https://forge.cdn.prod.atlassian-dev.net/.well-known/jwks.json"
FORGE_ISSUER = "forge/invocation-token"
MAX_TOKEN_CHARS = 8192


class AuthError(Exception):
    """The call is not a valid Forge call for this app. The message is safe to return."""


@dataclasses.dataclass(frozen=True)
class Caller:
    installation_id: str
    cloud_id: str
    account_id: str | None
    environment: str | None


class FitVerifier:
    def __init__(self, app_id: str, jwks_url: str = FORGE_JWKS_URL, jwks_client=None, leeway_s: int = 30):
        if not app_id.startswith("ari:cloud:ecosystem::app/"):
            raise ValueError("app id must look like ari:cloud:ecosystem::app/<uuid>")
        self.app_id = app_id
        self.leeway = leeway_s
        # The key set is cached for an hour (lifespan); keys are not cached on their own, so a key
        # Atlassian drops from the set stops being trusted within the hour, not at restart.
        self.jwks = jwks_client or jwt.PyJWKClient(jwks_url, cache_keys=False, cache_jwk_set=True,
                                                   lifespan=3600, timeout=10)

    def verify(self, authorization: str | None) -> Caller:
        if not authorization or not authorization.startswith("Bearer "):
            raise AuthError("missing Forge invocation token")
        token = authorization[len("Bearer "):].strip()
        if not token or len(token) > MAX_TOKEN_CHARS:
            raise AuthError("bad Forge invocation token")
        try:
            key = self.jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=self.app_id,
                                issuer=FORGE_ISSUER, leeway=self.leeway,
                                options={"require": ["exp", "iat", "iss", "aud"]})
        except jwt.PyJWKClientError as e:
            raise AuthError("could not check the token signature") from e
        except jwt.InvalidTokenError as e:
            raise AuthError(f"token refused: {type(e).__name__}") from e
        app = claims.get("app") or {}
        if app.get("id") != self.app_id:
            raise AuthError("token is for a different app")
        installation = app.get("installationId")
        context = claims.get("context") or {}
        cloud_id = context.get("cloudId") or ""
        if not isinstance(installation, str) or not installation:
            raise AuthError("token has no installation id")
        env = (app.get("environment") or {}).get("type")
        principal = claims.get("principal")
        return Caller(installation_id=installation, cloud_id=str(cloud_id),
                      account_id=principal if isinstance(principal, str) else None,
                      environment=env if isinstance(env, str) else None)
