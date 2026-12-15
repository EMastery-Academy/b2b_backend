"""Client ID metadata documents: only clients usable as public (PKCE, no client auth at /token)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.mcp.oauth.cimd import ClientMetadataError, check_document

URL = "https://chatgpt.com/oauth/client.json"
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
POLICY = SimpleNamespace(redirect_kind=lambda uri: "web" if uri.startswith("https://chatgpt.com/") else None)


def _doc(**over) -> dict:
    return {"client_id": URL, "client_name": "ChatGPT", "redirect_uris": [REDIRECT]} | over


def test_public_client_is_accepted() -> None:
    out = check_document(POLICY, URL, _doc(token_endpoint_auth_method="none"))
    assert out["token_endpoint_auth_method"] == "none" and out["redirect_uris"] == [REDIRECT]
    assert check_document(POLICY, URL, _doc())["token_endpoint_auth_method"] == "none"


def test_client_preferring_private_key_jwt_but_supporting_none_is_stored_as_public() -> None:
    doc = _doc(token_endpoint_auth_method="private_key_jwt",
               token_endpoint_auth_methods_supported=["private_key_jwt", "none"])
    assert check_document(POLICY, URL, doc)["token_endpoint_auth_method"] == "none"


@pytest.mark.parametrize("supported", [None, [], ["private_key_jwt"], "none", ["client_secret_basic"]])
def test_confidential_only_clients_are_refused(supported) -> None:
    doc = _doc(token_endpoint_auth_method="private_key_jwt")
    if supported is not None:
        doc["token_endpoint_auth_methods_supported"] = supported
    with pytest.raises(ClientMetadataError, match="public clients"):
        check_document(POLICY, URL, doc)


def test_other_checks_still_apply() -> None:
    with pytest.raises(ClientMetadataError, match="client_id"):
        check_document(POLICY, URL, _doc(client_id="https://evil.example/x.json"))
    with pytest.raises(ClientMetadataError, match="Redirect URI"):
        check_document(POLICY, URL, _doc(redirect_uris=["https://evil.example/cb"],
                                         token_endpoint_auth_methods_supported=["none"]))
