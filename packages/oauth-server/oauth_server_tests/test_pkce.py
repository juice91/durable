from eap_oauth_server import pkce

# RFC 7636 appendix B.
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_rfc_7636_appendix_b_vector_verifies():
    assert pkce.verify_s256(VERIFIER, CHALLENGE) is True


def test_a_plain_challenge_equal_to_the_verifier_is_refused():
    assert pkce.verify_s256(VERIFIER, VERIFIER) is False


def test_a_verifier_of_42_characters_is_refused():
    assert pkce.verify_s256(VERIFIER[:42], CHALLENGE) is False


def test_a_verifier_of_129_characters_or_with_a_bad_character_is_refused():
    assert pkce.verify_s256("a" * 129, CHALLENGE) is False
    assert pkce.verify_s256(VERIFIER[:-1] + "!", CHALLENGE) is False


def test_a_wrong_verifier_is_refused():
    assert pkce.verify_s256("a" * 43, CHALLENGE) is False


def test_challenge_shape():
    assert pkce.looks_like_challenge(CHALLENGE) is True
    assert pkce.looks_like_challenge("short") is False
    assert pkce.looks_like_challenge(CHALLENGE + "=") is False
