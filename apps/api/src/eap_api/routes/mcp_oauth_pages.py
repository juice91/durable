"""The two HTML pages of the OAuth authorize step, and the headers they carry. Plain strings: no template engine, no
third-party script, no value from the request except through `html.escape`.

The authorize page shows the short code and waits (a small inline script, allowed by a per-response nonce) for the person
to approve it in Studio; it then sends the browser on to the client's redirect URI. "Approve in this browser" opens Studio
in a new tab, so the waiting page stays; when Studio takes the redirect itself, this page only says so."""

from __future__ import annotations

import html
import secrets

COOKIE_NAME = "__Host-eap_oauth_req"
POLL_SECONDS = 3


def page_headers(nonce: str) -> dict[str, str]:
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        ),
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


_STYLE = (
    "body{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;color:#1a1a1a}"
    "code.user-code{display:block;font:600 2.2rem/1.4 ui-monospace,monospace;letter-spacing:.15em;margin:1rem 0}"
    "a.button{display:inline-block;padding:.6rem 1rem;border-radius:.4rem;background:#1a1a1a;color:#fff;text-decoration:none}"
    "p.muted{color:#555}"
)


def _document(nonce: str, title: str, body: str, script: str = "") -> str:
    tag = f'<script nonce="{nonce}">{script}</script>' if script else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(title)}</title><style nonce="{nonce}">{_STYLE}</style></head>'
        f"<body>{body}{tag}</body></html>"
    )


def new_nonce() -> str:
    return secrets.token_urlsafe(16)


def authorize_page(
    *, nonce: str, client_name: str, user_code_display: str, approve_url: str, status_url: str, poll_secret: str,
) -> str:
    """`status_url` is the same-origin status endpoint; the poll secret is sent as a query value by the script."""
    script = (
        "(function(){var u=%s+'?poll='+encodeURIComponent(%s);"
        "function say(t){document.getElementById('wait').textContent=t}"
        "function tick(){fetch(u,{cache:'no-store',credentials:'omit'}).then(function(r){return r.json()})"
        ".then(function(s){if(s.redirect_to){location.replace(s.redirect_to);return}"
        "if(s.state==='expired'){say('This code ran out of time. Start again from the app.');return}"
        "if(s.state==='done'){say('Approved, and the app has it. You can close this tab.');return}"
        "if(s.state==='approved'){say('Approved. The connection continues in the tab where you approved it.')}"
        "setTimeout(tick,%d)}).catch(function(){setTimeout(tick,%d)})}tick()})();"
    ) % (_js(status_url), _js(poll_secret), POLL_SECONDS * 1000, POLL_SECONDS * 1000 * 2)
    body = (
        f"<h1>Connect {html.escape(client_name)}</h1>"
        "<p>To allow this connection, open Studio, sign in and enter this code:</p>"
        f'<code class="user-code">{html.escape(user_code_display)}</code>'
        f'<p><a class="button" href="{html.escape(approve_url, quote=True)}" target="_blank" rel="noopener noreferrer">Approve in this browser</a></p>'
        '<p class="muted" id="wait">Waiting for approval. This page continues by itself once you approve.</p>'
        "<noscript><p>This page needs JavaScript to continue after you approve. Without it, go back to the app and "
        "try again once the connection is approved.</p></noscript>"
    )
    return _document(nonce, f"Connect {client_name}", body, script)


def error_page(*, nonce: str, message: str) -> str:
    body = f"<h1>This connection cannot be started</h1><p>{html.escape(message)}</p>"
    return _document(nonce, "Connection refused", body)


def _js(value: str) -> str:
    """A JavaScript string literal safe inside an inline script."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace("<", "\\x3c").replace(">", "\\x3e").replace("\n", "")
    return f"'{escaped}'"
