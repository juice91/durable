from importlib import resources

import pytest
import yaml

from eap_connections import CUSTOM, ServiceDefinition, definitions, host_allowed, resolve_target

FILES = sorted(p.name for p in resources.files("eap_connections").joinpath("services").iterdir() if p.name.endswith(".yaml"))


def test_github_is_the_one_shipped_definition():
    assert FILES == ["github.yaml"]
    assert set(definitions()) == {"github"} and CUSTOM == "custom" and CUSTOM not in definitions()


@pytest.mark.parametrize("name", FILES)
def test_every_shipped_file_validates_and_is_named_by_its_id(name):
    raw = yaml.safe_load(resources.files("eap_connections").joinpath("services", name).read_text(encoding="utf-8"))
    definition = ServiceDefinition.model_validate(raw)
    assert f"{definition.id}.yaml" == name
    assert host_allowed(definition.allowed_hosts, definition.base_url)
    target = resolve_target(definition.id, definition.auth.mode, None, {})  # holds the test path to the path rules
    assert target.test == definition.test


def test_the_definitions_are_read_once_and_cannot_be_changed():
    assert definitions() is definitions()
    with pytest.raises(TypeError):
        definitions()["x"] = definitions()["github"]  # type: ignore[index]


def test_github_takes_a_token_it_can_do_without():
    github = definitions()["github"]
    assert github.own_base_url and github.fields["token"].required is False
    assert github.auth.mode == "api_token"
