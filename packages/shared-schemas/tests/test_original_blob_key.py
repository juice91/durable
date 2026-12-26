import pytest

from eap_schemas.knowledge import original_blob_key

SHA = "a" * 64


def test_the_key_starts_with_the_tenant_like_image_keys():
    assert original_blob_key("acme", "kb1", SHA) == f"kb-originals/acme/kb1/{SHA}"


@pytest.mark.parametrize("sha", ["", "A" * 64, "a" * 63, "../" + "a" * 61])
def test_only_a_sha256_makes_a_key(sha):
    with pytest.raises(ValueError):
        original_blob_key("acme", "kb1", sha)
