from eap_oauth_server import user_code


def test_new_code_is_eight_characters_of_the_alphabet():
    for _ in range(50):
        code = user_code.new_code()
        assert len(code) == 8 and set(code) <= set(user_code.ALPHABET)


def test_alphabet_has_no_look_alike_characters():
    assert not set("0O1IL") & set(user_code.ALPHABET)


def test_display_inserts_the_dash():
    assert user_code.display("K7M2QX9R") == "K7M2-QX9R"


def test_normalise_accepts_case_dash_and_spaces():
    assert user_code.normalise("k7m2-qx9r") == "K7M2QX9R"
    assert user_code.normalise(" K7M2 QX9R ") == "K7M2QX9R"


def test_normalise_refuses_characters_outside_the_alphabet_and_wrong_length():
    assert user_code.normalise("K7M2QX0R") is None
    assert user_code.normalise("K7M2QX9") is None
    assert user_code.normalise("K7M2QX9RR") is None
    assert user_code.normalise("") is None


def test_hash_of_is_stable_and_does_not_depend_on_a_request_id():
    assert user_code.hash_of("K7M2QX9R") == user_code.hash_of("K7M2QX9R")
    assert user_code.hash_of("K7M2QX9R") != user_code.hash_of("K7M2QX9S")
    assert len(user_code.hash_of("K7M2QX9R")) == 64
