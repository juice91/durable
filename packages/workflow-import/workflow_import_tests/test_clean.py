from eap_workflow_import.clean import Cleaner


def test_text_drops_control_characters_and_lone_surrogates_and_keeps_the_rest():
    cleaner = Cleaner(lambda code: None)
    dropped = "".join(chr(c) for c in (*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0xD800, 0xDBFF, 0xDFFF))
    kept = "a\tb\nc\rd é 中 \x20\x7f\U0001f600"  # tab, LF, CR, space, DEL, the code points around the surrogates
    assert cleaner.text(f"{dropped}{kept}{dropped}") == kept
