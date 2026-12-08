"""Reading the MCP OAuth authorize page, shared by the OAuth tests."""

from __future__ import annotations

import re

from eap_oauth_server import user_code

_CHARS = f"[{user_code.ALPHABET}]{{{user_code.LENGTH // 2}}}"
_SHOWN = re.compile(rf'<code class="user-code">({_CHARS}-{_CHARS})</code>')


def shown_user_code(page_html: str) -> str:
    """The code the person is shown. Only its own element counts: the page also carries a random CSP nonce, ahead of
    the code, that now and then spells something code-shaped."""
    found = _SHOWN.findall(page_html)
    assert len(found) == 1, f"expected one user code element, found {len(found)}"
    return found[0]
