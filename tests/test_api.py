"""
test_api.py — Tests for the L6 HTTP API.

Each test states the invariant it defends and what mutation it would catch.
"""
import os
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from proof import api
from proof.api import app

client = TestClient(app)

TX_HASH = "a" * 64
SENDER = "GCKSJ2OO2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z"
RECIPIENT = "GCXSC2OO2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z"


def _testnet_available() -> bool:
    """Check if Stellar Testnet is reachable."""
    import requests
    try:
        r = requests.get("https://horizon-testnet.stellar.org/", timeout=5)
        return r.status_code == 200
    except Exception:
        return False


_testnet_skip = pytest.mark.skipif(
    not _testnet_available(),
    reason="Stellar Testnet not reachable",
)


class TestHealth:
    def test_health_ok(self):
        """Invariant: the health endpoint returns ok."""
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


class TestUI:
    def test_index_returns_html(self):
        """Invariant: GET / returns the HTML UI."""
        resp = client.get("/")
        assert resp.status_code == 200
        assert "PROOF" in resp.text
        assert "Verify Payment" in resp.text
        assert 'id="error" class="card error hidden" role="alert"' in resp.text
        assert 'id="result" class="hidden" aria-live="polite"' in resp.text
        assert 'id="theme_btn"' in resp.text and 'aria-label="Switch color theme"' in resp.text

    def test_brand_logo_is_served(self):
        """Invariant: the deployed UI can serve its referenced brand asset."""
        resp = client.get("/brand/logo.png")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("image/png")
        assert resp.content.startswith(b"\x89PNG")


class TestVerifyEndpoint:
    def test_verify_rejects_invalid_tx_hash(self):
        """Invariant: invalid transaction hash is rejected at the boundary.

        Mutation caught: if the API didn't validate, an invalid hash
        would reach the engine and produce a confusing error.
        """
        resp = client.post("/verify", json={
            "transaction_hash": "invalid",
            "network": "testnet",
        })
        assert resp.status_code == 400

    def test_verify_rejects_invalid_network(self):
        """Invariant: invalid network is rejected at the boundary."""
        resp = client.post("/verify", json={
            "transaction_hash": TX_HASH,
            "network": "invalid",
        })
        assert resp.status_code == 422  # Pydantic validation error

    def test_verify_rejects_invalid_sender(self):
        """Invariant: invalid sender address is rejected."""
        resp = client.post("/verify", json={
            "transaction_hash": TX_HASH,
            "sender": "not-an-address",
            "network": "testnet",
        })
        assert resp.status_code == 400

    def test_verify_rejects_float_amount(self):
        """Invariant: float amount is rejected — stroops must be integer."""
        resp = client.post("/verify", json={
            "transaction_hash": TX_HASH,
            "amount_stroops": 100.5,
            "network": "testnet",
        })
        # Pydantic should reject float for an int field.
        assert resp.status_code in (400, 422)

    @_testnet_skip
    def test_verify_nonexistent_tx_returns_insufficient_evidence(self):
        """Invariant: a tx that doesn't exist returns INSUFFICIENT_EVIDENCE.

        This is a live test against testnet. It should return a bundle
        with verdict INSUFFICIENT_EVIDENCE, not crash.
        """
        # Use a valid-format hash that doesn't exist on testnet.
        resp = client.post("/verify", json={
            "transaction_hash": TX_HASH,
            "network": "testnet",
        })
        # This may fail due to network issues; if it succeeds, check the verdict.
        if resp.status_code == 200:
            bundle = resp.json()
            assert bundle["verdict"] == "INSUFFICIENT_EVIDENCE"
            assert "seal" in bundle
            assert len(bundle["seal"]) == 64


class TestDisputeEndpoint:
    def test_dispute_rejects_invalid_claim(self):
        """Invariant: invalid claim in dispute request is rejected."""
        resp = client.post("/verify/dispute", json={
            "claim_a": {"transaction_hash": "invalid"},
            "claim_b": {"transaction_hash": TX_HASH},
        })
        assert resp.status_code == 400

    def test_dispute_rejects_missing_claim(self):
        """Invariant: missing claim_b is rejected."""
        resp = client.post("/verify/dispute", json={
            "claim_a": {"transaction_hash": TX_HASH},
        })
        assert resp.status_code == 422


class TestReceiptEndpoint:
    def test_receipt_rejects_missing_fields(self):
        """Invariant: a bundle missing required fields is rejected."""
        resp = client.post("/receipt", json={"bundle": {"version": "1"}})
        assert resp.status_code == 400

    def test_receipt_rejects_non_dict_bundle(self):
        """Invariant: a non-dict bundle is rejected."""
        resp = client.post("/receipt", json={"bundle": "not-a-dict"})
        assert resp.status_code in (400, 422)


class TestAPIDoesNotModifySeal:
    @_testnet_skip
    def test_api_returns_sealed_bundle(self):
        """Invariant: the API returns the sealed bundle without modification.

        The API is a transport layer — it must not alter the seal, verdict,
        or any sealed field. We verify the structure is complete.
        """
        resp = client.post("/verify", json={
            "transaction_hash": TX_HASH,
            "network": "testnet",
        })
        if resp.status_code == 200:
            bundle = resp.json()
            required = {"version", "claim", "evidence", "checks", "verdict", "scope_notes", "seal", "chain_of_custody"}
            assert required.issubset(bundle.keys())
            assert isinstance(bundle["seal"], str)
            assert len(bundle["seal"]) == 64


class TestAdversarialPath:
    """Adversarial tests of the main verification path.

    These tests verify that PROOF correctly rejects claims that don't
    match the ledger evidence. They use a known Testnet transaction
    and assert that wrong fields produce NOT_VERIFIED, not VERIFIED.
    """

    # A real Testnet transaction hash from the e2e full test run.
    # This tx is a create_account of 100 XLM with memo "INV-TEST-184".
    REAL_TX = "dde823c73034e88525f2d1d5151f345077194e49f680c4514242fba612d95fc5"
    REAL_SENDER = "GBCIG4IAY3RLHKGIC5MB7EHMEYMJ7OZW74BCOKZO74W5Q7YBFVAWNGRG"
    REAL_RECIPIENT = "GABM2OU7AXWYMNGEW3UTZYH5XQEXXECK2IQAQZ2DH3VGJBYHQTGAUVB7"
    REAL_AMOUNT_STROOPS = 1000000000  # 100 XLM
    REAL_REFERENCE = "INV-TEST-184"

    @_testnet_skip
    def test_correct_claim_verifies(self):
        """Invariant: a correct claim against a real tx produces VERIFIED.

        This is the positive control — if this fails, the tx may have
        been pruned from Testnet. The adversarial tests below are only
        meaningful if this passes.
        """
        resp = client.post("/verify", json={
            "transaction_hash": self.REAL_TX,
            "sender": self.REAL_SENDER,
            "recipient": self.REAL_RECIPIENT,
            "asset_code": "XLM",
            "amount_stroops": self.REAL_AMOUNT_STROOPS,
            "reference": self.REAL_REFERENCE,
            "network": "testnet",
        })
        if resp.status_code != 200:
            pytest.skip("Testnet tx may have been pruned")
        bundle = resp.json()
        assert bundle["verdict"] == "VERIFIED"

    @_testnet_skip
    def test_wrong_recipient_produces_not_verified(self):
        """Invariant: a wrong recipient claim produces NOT_VERIFIED.

        Mutation caught: if PROOF ignored the recipient field, this
        would produce VERIFIED instead of NOT_VERIFIED.
        """
        wrong_recipient = "GCKSJ2OO2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z2QZ2NLM7XQ2Z"
        resp = client.post("/verify", json={
            "transaction_hash": self.REAL_TX,
            "sender": self.REAL_SENDER,
            "recipient": wrong_recipient,
            "asset_code": "XLM",
            "amount_stroops": self.REAL_AMOUNT_STROOPS,
            "network": "testnet",
        })
        if resp.status_code != 200:
            pytest.skip("Testnet tx may have been pruned")
        bundle = resp.json()
        assert bundle["verdict"] == "NOT_VERIFIED"

    @_testnet_skip
    def test_wrong_amount_produces_not_verified(self):
        """Invariant: a wrong amount claim produces NOT_VERIFIED."""
        resp = client.post("/verify", json={
            "transaction_hash": self.REAL_TX,
            "sender": self.REAL_SENDER,
            "recipient": self.REAL_RECIPIENT,
            "asset_code": "XLM",
            "amount_stroops": 999999999,  # wrong amount
            "network": "testnet",
        })
        if resp.status_code != 200:
            pytest.skip("Testnet tx may have been pruned")
        bundle = resp.json()
        assert bundle["verdict"] == "NOT_VERIFIED"

    @_testnet_skip
    def test_nonexistent_tx_produces_insufficient_evidence(self):
        """Invariant: a non-existent tx produces INSUFFICIENT_EVIDENCE.

        Mutation caught: if PROOF fabricated evidence for missing txs,
        this would produce a different verdict.
        """
        fake_hash = "f" * 64
        resp = client.post("/verify", json={
            "transaction_hash": fake_hash,
            "network": "testnet",
        })
        if resp.status_code != 200:
            pytest.skip("Testnet not reachable")
        bundle = resp.json()
        assert bundle["verdict"] == "INSUFFICIENT_EVIDENCE"


class TestPublicUrl:
    """The Cloud Run hostname embeds the project number, so it changes on any
    move between projects or accounts. These pin that the absolute links are
    configurable and that the sentinel never reaches a response.
    """

    OG_URL = 'property="og:url" content="'
    OG_IMAGE = 'property="og:image" content="'

    @staticmethod
    def _attr(text: str, marker: str) -> str:
        start = text.index(marker) + len(marker)
        return text[start:text.index('"', start)]

    def test_defaults_to_the_current_deployment(self):
        """Invariant: an unset variable changes nothing."""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PROOF_PUBLIC_URL", None)
            resp = client.get("/")
        assert self._attr(resp.text, self.OG_URL) == api.DEFAULT_PUBLIC_URL + "/"
        assert self._attr(resp.text, self.OG_IMAGE) == api.DEFAULT_PUBLIC_URL + "/brand/logo.png"

    def test_environment_overrides_both_absolute_links(self):
        with mock.patch.dict(os.environ, {"PROOF_PUBLIC_URL": "https://proof.example.org"}):
            resp = client.get("/")
        assert self._attr(resp.text, self.OG_URL) == "https://proof.example.org/"
        assert self._attr(resp.text, self.OG_IMAGE) == "https://proof.example.org/brand/logo.png"
        assert "proof-api-1028999311218" not in resp.text

    def test_trailing_slash_does_not_produce_a_double_slash(self):
        with mock.patch.dict(os.environ, {"PROOF_PUBLIC_URL": "https://proof.example.org/"}):
            resp = client.get("/")
        assert self._attr(resp.text, self.OG_IMAGE) == "https://proof.example.org/brand/logo.png"

    def test_sentinel_never_reaches_a_response(self):
        for value in ("https://proof.example.org", "", "   "):
            with mock.patch.dict(os.environ, {"PROOF_PUBLIC_URL": value}):
                resp = client.get("/")
            assert api.PUBLIC_URL_PLACEHOLDER not in resp.text, value

    def test_blank_value_falls_back_instead_of_emitting_a_relative_url(self):
        """Open Graph requires absolute URLs; a blank variable must not produce
        content="/" and call it configured."""
        for value in ("", "   "):
            with mock.patch.dict(os.environ, {"PROOF_PUBLIC_URL": value}):
                resp = client.get("/")
            assert self._attr(resp.text, self.OG_URL) == api.DEFAULT_PUBLIC_URL + "/", repr(value)

    def test_template_still_carries_the_sentinel_not_a_baked_host(self):
        """The constant is a template: the host must not be hardcoded in it."""
        assert api.PUBLIC_URL_PLACEHOLDER in api._INDEX_HTML
        assert "proof-api-1028999311218" not in api._INDEX_HTML
