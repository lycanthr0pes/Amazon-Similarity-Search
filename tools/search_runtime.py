"""Provider budgets and bounded image services for a single search."""

import hashlib

from src.search_v2.counterfactual_cloudflare_http import RequestsCounterfactualCloudflareTransport
from src.search_v2.counterfactual_cloudflare_request import CounterfactualCloudflareRequest
from src.search_v2.orchestrator import ProviderAttemptBudget
from src.search_v2.orchestrator import SearchBackendPolicy
from src.search_v2.product_normalization import ProductNormalizationProfile
from src.search_v2.typed_ranking import TYPED_RANKING_PROFILE_V4
from src.search_v2.usage_ledger import InMemoryUsageLedger
from src.search_v2.usage_ledger import UsageAmount
from src.search_v2.usage_ledger import build_no_quota_usage_policies


_MAX_PRODUCT_IMAGES = 24
_MAX_CLIP_BATCHES = 7


class SearchRuntimeError(RuntimeError):
    def __init__(self, stage: str) -> None:
        super().__init__("Search runtime failed")
        self.stage = stage
        self.counts = {}

    def safe_metadata(self):
        return {"status": "failed", "failure_stage": self.stage, "retry_count": 0, **self.counts}


class RequestsBackendImageTransport:
    def post_multipart(self, **kwargs):
        request = kwargs.get("request")
        if type(request) is CounterfactualCloudflareRequest:
            return RequestsCounterfactualCloudflareTransport().post_multipart(**kwargs)
        raise SearchRuntimeError("image_request_type")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def policy_and_ledger():
    # Persisted approvals depend on these original policy and implementation IDs.
    digests = {
        name: _digest(f"backend-e2e-{name}-manual-no-money-cap-v1")
        for name in ("bonsai", "cloudflare", "outscraper")
    }
    ledger = InMemoryUsageLedger(
        build_no_quota_usage_policies(
            bonsai_pricing_policy_sha256=digests["bonsai"],
            cloudflare_pricing_policy_sha256=digests["cloudflare"],
            outscraper_pricing_policy_sha256=digests["outscraper"],
        )
    )
    policy = SearchBackendPolicy(
        schema_version="3.0",
        bonsai_intent=ProviderAttemptBudget(
            amount=UsageAmount(calls=1, tokens=2_000_000, cost_microusd=0),
            pricing_policy_sha256=digests["bonsai"],
        ),
        cloudflare_image_set=ProviderAttemptBudget(
            amount=UsageAmount(calls=4, tokens=0, cost_microusd=0),
            pricing_policy_sha256=digests["cloudflare"],
        ),
        outscraper_search=ProviderAttemptBudget(
            amount=UsageAmount(calls=1, tokens=0, cost_microusd=0),
            pricing_policy_sha256=digests["outscraper"],
        ),
        normalization_profile=ProductNormalizationProfile(
            schema_version="2.0",
            profile_id="observed-only-v2",
            usd_to_jpy_rate=160,
        ),
        ranking_profile=TYPED_RANKING_PROFILE_V4,
        implementation_sha256=_digest("backend-search-live-e2e-v1"),
    )
    return policy, ledger


class CountedProxy:
    def __init__(self, inner):
        self.inner = inner
        self.calls = 0
        self.succeeded = 0

    def fetch_image(self, url):
        if self.calls >= _MAX_PRODUCT_IMAGES:
            raise SearchRuntimeError("product_image_limit")
        self.calls += 1
        result = self.inner.fetch_image(url)
        self.succeeded += 1
        return result


class CountedEncoder:
    def __init__(self, inner):
        self.inner = inner
        self.calls = 0
        self.text_calls = 0

    def encode_texts(self, **kwargs):
        if self.text_calls >= 1:
            raise SearchRuntimeError("visual_text_limit")
        self.text_calls += 1
        return self.inner.encode_texts(**kwargs)

    def encode_images(self, **kwargs):
        if self.calls >= _MAX_CLIP_BATCHES:
            raise SearchRuntimeError("clip_limit")
        self.calls += 1
        return self.inner.encode_images(**kwargs)
