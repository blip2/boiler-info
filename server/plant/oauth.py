from oauth2_provider.cimd import SafeMetadataFetcher

SUPPORTED = {"authorization_code", "refresh_token"}


class MetadataFetcher(SafeMetadataFetcher):
    """Claude's document also lists a sign-in method that isn't offered here. The library would reject it for that."""

    def fetch(self, client_id):
        metadata, max_age = super().fetch(client_id)
        if isinstance(grants := metadata.get("grant_types"), list):
            metadata["grant_types"] = [g for g in grants if g in SUPPORTED]
        return metadata, max_age
