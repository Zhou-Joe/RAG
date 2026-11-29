"""Use a compatible personal replica for vectors, retaining the site's index identity."""
import math

from .personal_services import client, current, failed


def embed(route, method, value, *, timeout=None):
    from .pipeline import _build_embeddings
    cfg = {"model": route.model, "dimensions": route.dimensions, "api_key": route.key, "base_url": route.base}
    with client(route, 45 if timeout is None else timeout) as http:
        replica = _build_embeddings(cfg, http_client=http, timeout=timeout)
        result = getattr(replica, method)(value)
    vectors = [result] if method == "embed_query" else result
    expected = 1 if method == "embed_query" else len(value)
    if len(vectors) != expected or any(len(v) != route.dimensions or
            not all(math.isfinite(x) for x in v) for v in vectors):
        raise ValueError("Personal embedding response does not match the index.")
    return result


class AccountEmbeddings:
    """Cached vector stores retain only their site client. Lookup the caller on each use."""
    def __init__(self, default, config, *, timeout=None):
        self.default = default
        self.config = config
        self.timeout = timeout

    def __getattr__(self, name):
        fallback = getattr(self.default, name)
        if name not in {"embed_query", "embed_documents", "embed_contents", "_embed_raw"}:
            return fallback

        def invoke(value):
            route = current("embedding")
            if route and route.model == self.config["model"] and route.dimensions == self.config["dimensions"]:
                try:
                    return embed(route, name, value, timeout=self.timeout)
                except Exception:
                    failed(route)
            return fallback(value)
        return invoke
