"""What a plug-in declares about itself: the chain puts an identity provider's declaration on the principals it makes,
and a plug-in that declares nothing gets the safe default."""

import asyncio

from eap_iam import (
    IdentityChain,
    MembershipDeclaration,
    Principal,
    RequestView,
    SignInDeclaration,
    account_subject_prefixes,
    interactive_person,
    membership_declaration,
    sign_in_declaration,
)

DECLARED = SignInDeclaration(personal_api_keys=True, connected_accounts=True, subject_prefix="acme:", display_name="Acme")


class Silent:
    name = "silent"
    kinds = frozenset({"user"})

    def __init__(self, principal=None):
        self.principal = principal or Principal(tenant_id="t", kind="user", subject="s", provider="silent")

    async def authenticate(self, request):
        return self.principal


class Declaring(Silent):
    name = "declaring"
    sign_in_declaration = DECLARED


def authenticate(provider):
    view = RequestView(headers={"authorization": "Bearer x"}, accepts=frozenset({"user"}))
    return asyncio.run(IdentityChain([provider]).authenticate(view))


def test_the_default_declares_nothing():
    nothing = SignInDeclaration()
    assert not nothing.personal_api_keys and not nothing.connected_accounts
    assert nothing.subject_prefix is None and nothing.display_name is None and nothing.account_url is None
    assert Principal(tenant_id="t", kind="user", subject="s", provider="p").sign_in == nothing
    assert sign_in_declaration(Silent()) == nothing


def test_the_chain_puts_the_providers_declaration_on_its_principal():
    assert authenticate(Declaring()).sign_in == DECLARED


def test_a_provider_that_declares_nothing_gets_the_default_whatever_its_principal_says():
    claimed = Principal(tenant_id="t", kind="user", subject="s", provider="silent", sign_in=DECLARED)
    assert authenticate(Silent(claimed)).sign_in == SignInDeclaration()


def test_a_declaration_of_the_wrong_type_is_ignored():
    class Wrong(Silent):
        sign_in_declaration = {"personal_api_keys": True}

    assert authenticate(Wrong()).sign_in == SignInDeclaration()


def test_account_prefixes_are_those_of_the_providers_that_may_hold_accounts():
    class KeysOnly(Silent):
        sign_in_declaration = SignInDeclaration(personal_api_keys=True, subject_prefix="keys:")

    class Other(Silent):
        sign_in_declaration = SignInDeclaration(connected_accounts=True, subject_prefix="b:")

    assert account_subject_prefixes([Declaring(), KeysOnly(), Other(), Silent()]) == ("acme:", "b:")


def test_a_membership_source_declares_how_it_reads():
    class Source:
        membership_declaration = MembershipDeclaration(display_name="Acme", subject_prefix="acme:")

    assert membership_declaration(Source()).display_name == "Acme"
    assert membership_declaration(object()) == MembershipDeclaration()
    assert membership_declaration(None) == MembershipDeclaration()


def test_interactive_defaults_to_false():
    assert SignInDeclaration().interactive is False
    assert Principal(tenant_id="t", kind="user", subject="s", provider="p").sign_in.interactive is False


def test_interactive_person_truth_table():
    kinds = ("user", "api_key", "service", "run", "webhook")
    for kind in kinds:
        for flag in (True, False):
            principal = Principal(
                tenant_id="t", kind=kind, subject="s", provider="p", sign_in=SignInDeclaration(interactive=flag)
            )
            assert interactive_person(principal) is (kind == "user" and flag), (kind, flag)


def test_the_chain_puts_the_interactive_declaration_on_the_principal():
    class Browser(Silent):
        name = "browser"
        sign_in_declaration = SignInDeclaration(interactive=True)

    assert interactive_person(authenticate(Browser()))
    assert not interactive_person(authenticate(Silent()))


def test_a_principal_built_outside_the_chain_is_not_interactive():
    # A principal a provider (or any code) builds with its own claim is overwritten by the chain, and one made by
    # `owner_principal` declares nothing: the owner of a personal key is not a person at a screen.
    from eap_iam import owner_principal

    key = Principal(
        tenant_id="t", kind="api_key", subject="k", provider="api-key", extra={"owner": "someone"},
        sign_in=SignInDeclaration(interactive=True),
    )
    assert not interactive_person(owner_principal(key))
