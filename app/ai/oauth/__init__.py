"""OAuth 2.1 for `/mcp`: the endpoint definition, the policy and the dashboard consent service."""

from app.ai.oauth.setup import b2b_resource, oauth_enabled, oauth_policy, resource_metadata_url

__all__ = ["b2b_resource", "oauth_enabled", "oauth_policy", "resource_metadata_url"]
