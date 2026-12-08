"""RFC 6749 error bodies from a fixed catalogue: no value from the request ever reaches an error text."""

from __future__ import annotations

CATALOGUE: dict[str, str] = {
    "invalid_request": "The request is missing a parameter, repeats one or has an unsupported value.",
    "invalid_client": "Client authentication failed.",
    "invalid_grant": "The authorization code or refresh token is invalid, expired or already used.",
    "invalid_scope": "The requested scope is not allowed.",
    "invalid_target": "The requested resource is not served by this authorization server.",
    "unauthorized_client": "The client may not use this grant type.",
    "unsupported_grant_type": "The grant type is not supported.",
    "unsupported_response_type": "Only the authorization code flow is supported.",
    "access_denied": "The request was denied.",
    "server_error": "The authorization server could not complete the request.",
}


class OAuthError(Exception):
    def __init__(self, code: str) -> None:
        if code not in CATALOGUE:
            raise ValueError(f"unknown OAuth error code: {code}")
        super().__init__(code)
        self.code = code

    @property
    def status(self) -> int:
        return 401 if self.code == "invalid_client" else 400

    @property
    def body(self) -> dict[str, str]:
        return {"error": self.code, "error_description": CATALOGUE[self.code]}
