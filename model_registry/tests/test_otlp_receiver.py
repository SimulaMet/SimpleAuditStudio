"""Tests for the shared OTLP receiver: credential services + ingestion endpoint.

Covers the two auth modes (basic / bearer), header parsing, span tagging,
auth failures, method handling, and revocation.
"""
import base64
import json
from unittest import mock

from django.test import Client, TestCase
from simpleaudit.tracing.auth import parse_basic_header, parse_bearer_header

import chat.config as chat_config
from infra.tests.factories import (
    MembershipFactory,
    ModelConnectionFactory,
    ProjectFactory,
    UserFactory,
)
from model_registry import otlp_services as otlp
from model_registry import otlp_views
from model_registry.models import OTLPCredential


def _basic_header(username, password):
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def _otlp_body():
    # One auditable span (a tool call); the receiver drops transport spans.
    span = {
        "traceId": "ab" * 16, "spanId": "cd" * 8, "name": "turn",
        "attributes": [{"key": "gen_ai.tool.name", "value": {"stringValue": "acme_get_order"}}],
    }
    return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]})


class OTLPHeaderParsingTest(TestCase):
    def test_parse_basic(self):
        self.assertEqual(parse_basic_header(_basic_header("u", "p")), ("u", "p"))

    def test_parse_basic_with_colon_in_password(self):
        self.assertEqual(parse_basic_header(_basic_header("u", "a:b:c")), ("u", "a:b:c"))

    def test_parse_bearer(self):
        self.assertEqual(parse_bearer_header("Bearer tok123"), "tok123")

    def test_scheme_mismatch_returns_none(self):
        self.assertIsNone(parse_basic_header("Bearer x"))
        self.assertIsNone(parse_bearer_header("Basic x"))

    def test_missing_header(self):
        self.assertIsNone(parse_basic_header(None))
        self.assertIsNone(parse_bearer_header(""))

    def test_invalid_base64(self):
        self.assertIsNone(parse_basic_header("Basic !!!not-base64!!!"))


class OTLPCredentialServiceTest(TestCase):
    def setUp(self):
        self.user = UserFactory()
        self.project = ProjectFactory()
        self.conn = ModelConnectionFactory(project=self.project, name="owui-a")

    def test_create_basic_returns_secret_and_stores_hash(self):
        nc = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="basic", user=self.user)
        self.assertTrue(nc.secret)
        self.assertEqual(nc.credential.auth_mode, OTLPCredential.AuthMode.BASIC)
        self.assertTrue(nc.credential.username.startswith("sa_"))
        # The plaintext is not stored; only a hash.
        self.assertNotEqual(nc.credential.secret_hash, nc.secret.encode())
        # Round-trip verification succeeds.
        self.assertIsNotNone(otlp.verify_basic(nc.credential.username, nc.secret))

    def test_create_bearer_returns_token(self):
        nb = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="bearer", user=self.user)
        self.assertTrue(nb.secret.startswith("sa_otlp_"))
        self.assertEqual(nb.credential.username, "")
        self.assertIsNotNone(otlp.verify_bearer(nb.secret))

    def test_verify_wrong_password_returns_none(self):
        nc = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="basic", user=self.user)
        self.assertIsNone(otlp.verify_basic(nc.credential.username, "wrong"))

    def test_verify_wrong_bearer_returns_none(self):
        self.assertIsNone(otlp.verify_bearer("sa_otlp_not_a_real_token"))

    def test_bearer_stores_lookup_prefix(self):
        nb = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="bearer", user=self.user)
        self.assertEqual(nb.credential.token_prefix, otlp.token_lookup_prefix(nb.secret))
        # A token sharing the prefix but differing in the hash body must not match.
        fake = nb.secret[:16] + "0" * (len(nb.secret) - 16)
        self.assertNotEqual(fake, nb.secret)
        self.assertIsNone(otlp.verify_bearer(fake))

    def test_bearer_legacy_row_without_prefix_still_verifies(self):
        """Rows created before token_prefix existed (empty prefix) still verify via fallback."""
        nb = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="bearer", user=self.user)
        nb.credential.token_prefix = ""
        nb.credential.save(update_fields=["token_prefix"])
        self.assertIsNotNone(otlp.verify_bearer(nb.secret))

    def test_disabled_credential_not_verified(self):
        nc = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="basic", user=self.user)
        nc.credential.enabled = False
        nc.credential.save()
        self.assertIsNone(otlp.verify_basic(nc.credential.username, nc.secret))

    def test_invalid_mode_raises(self):
        with self.assertRaises(ValueError):
            otlp.create_credential(project=self.project, connection=self.conn, auth_mode="mtls")

    def test_create_none_has_no_secret(self):
        nc = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="none", user=self.user)
        self.assertEqual(nc.credential.auth_mode, OTLPCredential.AuthMode.NONE)
        self.assertEqual(nc.secret, "")
        self.assertIsNone(nc.credential.secret_hash)
        self.assertIsNone(nc.credential.salt)

    def test_rotate_basic(self):
        """Rotation re-issues the secret; the old one stops working."""
        cred = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="basic", user=self.user)
        old = cred.secret
        new = otlp.rotate_credential(cred.credential)
        self.assertNotEqual(new.secret, old)
        self.assertIsNone(otlp.verify_basic(cred.credential.username, old))
        self.assertIsNotNone(otlp.verify_basic(cred.credential.username, new.secret))

    def test_rotate_bearer(self):
        cred = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="bearer", user=self.user)
        old = cred.secret
        new = otlp.rotate_credential(cred.credential)
        self.assertNotEqual(new.secret, old)
        self.assertIsNone(otlp.verify_bearer(old))
        self.assertIsNotNone(otlp.verify_bearer(new.secret))

    def test_rotate_reenables_revoked(self):
        cred = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="basic", user=self.user)
        cred.credential.enabled = False
        cred.credential.save()
        new = otlp.rotate_credential(cred.credential)
        self.assertTrue(new.credential.enabled)
        self.assertIsNotNone(otlp.verify_basic(new.credential.username, new.secret))

    def test_rotate_none_raises(self):
        cred = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="none", user=self.user)
        with self.assertRaises(ValueError):
            otlp.rotate_credential(cred.credential)


class OTLPIngestionEndpointTest(TestCase):
    def setUp(self):
        self.user = UserFactory()
        self.project = ProjectFactory()
        MembershipFactory(user=self.user, project=self.project, role="admin")
        self.conn = ModelConnectionFactory(project=self.project, name="owui-a")
        self.client = Client(SERVER_NAME="localhost")

    def _cred(self, mode):
        return otlp.create_credential(project=self.project, connection=self.conn, auth_mode=mode, user=self.user)

    def test_valid_basic_ingests_and_tags(self):
        nc = self._cred("basic")
        otlp_views.clear_target_spans(nc.credential.target_id)
        resp = self.client.post(
            "/otlp/v1/traces", data=_otlp_body(), content_type="application/json",
            HTTP_AUTHORIZATION=_basic_header(nc.credential.username, nc.secret),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["authenticated"])
        spans = otlp_views.get_spans_for_target(nc.credential.target_id)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["attributes"]["simpleaudit.target_id"], nc.credential.target_id)

    def test_valid_bearer_ingests(self):
        nb = self._cred("bearer")
        resp = self.client.post(
            "/otlp/v1/traces", data=_otlp_body(), content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {nb.secret}",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(otlp_views.get_spans_for_target(nb.credential.target_id)), 1)

    def test_wrong_password_401(self):
        nc = self._cred("basic")
        resp = self.client.post(
            "/otlp/v1/traces", data=_otlp_body(), content_type="application/json",
            HTTP_AUTHORIZATION=_basic_header(nc.credential.username, "wrong"),
        )
        self.assertEqual(resp.status_code, 401)

    def test_no_auth_401(self):
        resp = self.client.post("/otlp/v1/traces", data=_otlp_body(), content_type="application/json")
        self.assertEqual(resp.status_code, 401)

    def test_get_rejected(self):
        self.assertEqual(self.client.get("/otlp/v1/traces").status_code, 405)

    def test_revoke_blocks_subsequent_push(self):
        nc = self._cred("basic")
        header = _basic_header(nc.credential.username, nc.secret)
        self.assertEqual(
            self.client.post("/otlp/v1/traces", data=_otlp_body(), content_type="application/json",
                             HTTP_AUTHORIZATION=header).status_code, 200)
        nc.credential.enabled = False
        nc.credential.save()
        self.assertEqual(
            self.client.post("/otlp/v1/traces", data=_otlp_body(), content_type="application/json",
                             HTTP_AUTHORIZATION=header).status_code, 401)

    def test_malformed_body_ack_not_500(self):
        nc = self._cred("basic")
        resp = self.client.post(
            "/otlp/v1/traces", data="{not json", content_type="application/json",
            HTTP_AUTHORIZATION=_basic_header(nc.credential.username, nc.secret),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["partialSuccess"]["rejectedSpans"], 1)

    def test_none_mode_accepts_unauthenticated(self):
        nc = self._cred("none")
        resp = self.client.post("/otlp/v1/traces", data=_otlp_body(), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["authenticated"])
        spans = otlp_views.get_spans_for_target(nc.credential.target_id)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["attributes"]["simpleaudit.target_id"], nc.credential.target_id)

    def test_none_mode_disabled_blocks_unauthenticated(self):
        nc = self._cred("none")
        nc.credential.enabled = False
        nc.credential.save()
        resp = self.client.post("/otlp/v1/traces", data=_otlp_body(), content_type="application/json")
        self.assertEqual(resp.status_code, 401)


class OtlpSpanPersistenceTest(TestCase):
    """Ingested spans are persisted to OtlpSpan so a separate worker process
    (the auditor) can read what the web process's listener received, by
    (target_id, trace_id)."""

    TRACE_ID = "ef" * 16

    def setUp(self):
        self.user = UserFactory()
        self.project = ProjectFactory()
        MembershipFactory(user=self.user, project=self.project, role="admin")
        self.conn = ModelConnectionFactory(project=self.project, name="owui-a")
        self.client = Client(SERVER_NAME="localhost")
        self.nc = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="basic", user=self.user)

    def _body(self, spans):
        # Spans without an explicit kind are tool steps here, so they're auditable.
        for span in spans:
            span.setdefault("attributes", [
                {"key": "gen_ai.tool.name", "value": {"stringValue": span["name"]}},
            ])
        return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})

    def test_ingest_persists_normalized_span(self):
        body = self._body([{
            "traceId": self.TRACE_ID, "spanId": "11" * 8, "name": "llm chat", "kind": 1,
            "startTimeUnixNano": 1_700_000_000_000_000_000, "endTimeUnixNano": 1_700_000_001_000_000_000,
            "attributes": [{"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}}],
            "status": {"code": 0},
        }])
        resp = self.client.post(
            "/otlp/v1/traces", data=body, content_type="application/json",
            HTTP_AUTHORIZATION=_basic_header(self.nc.credential.username, self.nc.secret),
        )
        self.assertEqual(resp.status_code, 200)

        rows = otlp_views.get_spans_for_trace_db(self.nc.credential.target_id, self.TRACE_ID)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["span_id"], "11" * 8)
        self.assertEqual(row["name"], "llm chat")
        self.assertEqual(row["kind"], "LLM")
        # The target tag survives normalization and persistence.
        self.assertEqual(row["attributes"]["simpleaudit.target_id"], self.nc.credential.target_id)

    def test_persist_is_idempotent_on_resend(self):
        """OpenWebUI batches + retries exports; a re-sent span must not duplicate."""
        body = self._body([{"traceId": self.TRACE_ID, "spanId": "22" * 8, "name": "turn", "kind": 1}])
        header = _basic_header(self.nc.credential.username, self.nc.secret)
        for _ in range(3):
            self.assertEqual(
                self.client.post("/otlp/v1/traces", data=body, content_type="application/json",
                                 HTTP_AUTHORIZATION=header).status_code, 200)
        rows = otlp_views.get_spans_for_trace_db(self.nc.credential.target_id, self.TRACE_ID)
        self.assertEqual(len(rows), 1)

    def test_trace_lookup_isolated_per_trace_and_target(self):
        body = self._body([
            {"traceId": self.TRACE_ID, "spanId": "33" * 8, "name": "a", "kind": 1},
            {"traceId": "ab" * 16, "spanId": "44" * 8, "name": "b", "kind": 1},
        ])
        self.client.post(
            "/otlp/v1/traces", data=body, content_type="application/json",
            HTTP_AUTHORIZATION=_basic_header(self.nc.credential.username, self.nc.secret),
        )
        # Per-trace isolation: each trace id returns only its own span.
        self.assertEqual(
            [s["span_id"] for s in otlp_views.get_spans_for_trace_db(self.nc.credential.target_id, self.TRACE_ID)],
            ["33" * 8],
        )
        self.assertEqual(
            [s["span_id"] for s in otlp_views.get_spans_for_trace_db(self.nc.credential.target_id, "ab" * 16)],
            ["44" * 8],
        )
        # Per-target isolation: another target sees none of this target's spans.
        self.assertEqual(otlp_views.get_spans_for_trace_db("other-target", self.TRACE_ID), [])

    def test_persistence_failure_still_acks(self):
        """A DB failure must not fail the export (the target would retry/flood)."""
        with mock.patch("model_registry.otlp_views._persist_spans", side_effect=RuntimeError("db down")):
            resp = self.client.post(
                "/otlp/v1/traces", data=_otlp_body(), content_type="application/json",
                HTTP_AUTHORIZATION=_basic_header(self.nc.credential.username, self.nc.secret),
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["authenticated"])
        # The in-memory store still holds the span.
        self.assertEqual(len(otlp_views.get_spans_for_target(self.nc.credential.target_id)), 1)



class OTLPProtobufIngestionTest(TestCase):
    """The listener accepts the protobuf wire format, not just JSON.

    Regression: Open WebUI's exporter (``OTEL_OTLP_SPAN_EXPORTER=http``)
    posts ``application/x-protobuf`` and passes the endpoint to the OTLP
    exporter explicitly (no ``/v1/traces`` append). When the listener only
    parsed JSON, ``json.loads`` raised on the protobuf body and the catch-all
    "never fail the export" handler swallowed it — every export was
    acknowledged 200 but silently dropped.
    """

    def setUp(self):
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
        from opentelemetry.proto.trace.v1 import trace_pb2

        self.user = UserFactory()
        self.project = ProjectFactory()
        MembershipFactory(user=self.user, project=self.project, role="admin")
        self.conn = ModelConnectionFactory(project=self.project, name="owui-pb")
        self.client = Client(SERVER_NAME="localhost")
        self.nc = otlp.create_credential(project=self.project, connection=self.conn, auth_mode="basic", user=self.user)

        req = ExportTraceServiceRequest()
        rs = req.resource_spans.add()
        rs.resource.attributes.add(key="service.name", value={"string_value": "owui-test"})
        ss = rs.scope_spans.add()
        sp = ss.spans.add()
        self.TRACE_ID = "1a2b" * 8
        self.SPAN_ID = "cd34" * 4
        sp.trace_id = bytes.fromhex(self.TRACE_ID)
        sp.span_id = bytes.fromhex(self.SPAN_ID)
        sp.name = "invoke_model test-model"
        sp.kind = trace_pb2.Span.SpanKind.SPAN_KIND_SERVER
        sp.start_time_unix_nano = 1_700_000_000_000_000_000
        sp.end_time_unix_nano = 1_700_000_001_500_000_000
        sp.attributes.add(key="gen_ai.operation.name", value={"string_value": "chat"})
        sp.attributes.add(key="gen_ai.request.model", value={"string_value": "test-model"})
        self.BODY = req.SerializeToString()

    def _post(self, body, content_type="application/x-protobuf"):
        return self.client.post(
            "/otlp/v1/traces", data=body, content_type=content_type,
            HTTP_AUTHORIZATION=_basic_header(self.nc.credential.username, self.nc.secret),
        )

    def test_protobuf_export_is_persisted_with_hex_ids(self):
        resp = self._post(self.BODY)
        self.assertEqual(resp.status_code, 200)
        rows = otlp_views.get_spans_for_trace_db(self.nc.credential.target_id, self.TRACE_ID)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # protobuf-JSON base64 ids are normalized to hex (the pipeline's format).
        self.assertEqual(row["span_id"], self.SPAN_ID)
        self.assertEqual(row["name"], "invoke_model test-model")
        self.assertEqual(row["kind"], "LLM")
        self.assertEqual(row["attributes"]["gen_ai.request.model"], "test-model")
        self.assertEqual(row["attributes"]["simpleaudit.target_id"], self.nc.credential.target_id)

    def test_octet_stream_content_type_also_decodes(self):
        resp = self._post(self.BODY, content_type="application/octet-stream")
        self.assertEqual(resp.status_code, 200)
        rows = otlp_views.get_spans_for_trace_db(self.nc.credential.target_id, self.TRACE_ID)
        self.assertEqual(len(rows), 1)

    def test_json_export_still_works_alongside_protobuf(self):
        body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [
            {"traceId": self.TRACE_ID, "spanId": "55" * 8, "name": "json span",
             "attributes": [{"key": "gen_ai.tool.name", "value": {"stringValue": "json_tool"}}]}]}]}]})
        self.assertEqual(self._post(body.encode(), "application/json").status_code, 200)
        self.assertEqual(self._post(self.BODY).status_code, 200)
        rows = otlp_views.get_spans_for_trace_db(self.nc.credential.target_id, self.TRACE_ID)
        self.assertEqual(sorted(r["name"] for r in rows), ["invoke_model test-model", "json span"])


class ChatOTLPEndpointTest(TestCase):
    """Open WebUI's OTLP endpoint must be the full /otlp/v1/traces URL.

    Open WebUI passes ``OTEL_EXPORTER_OTLP_ENDPOINT`` explicitly to
    ``HttpOTLPSpanExporter``; an explicit endpoint is used as-is (no
    ``/v1/traces`` append — verified against open-webui/backend
    ``utils/telemetry/setup.py``). A base-only URL 404s.
    """

    def test_default_endpoint_is_full_path(self):
        # Passing an explicit port keeps the assertion independent of $PORT.
        with mock.patch.object(chat_config, "OTLP_ENDPOINT", ""):
            self.assertEqual(chat_config.otlp_endpoint_url(8001), "http://127.0.0.1:8001/otlp/v1/traces")

    def test_override_endpoint_used_verbatim(self):
        with mock.patch.object(chat_config, "OTLP_ENDPOINT", "https://example.com/otlp/v1/traces"):
            self.assertEqual(chat_config.otlp_endpoint_url(), "https://example.com/otlp/v1/traces")


class OTLPFlagTest(TestCase):
    """The OTLP listener is on by default and can be switched off.

    The routes are wired at URLconf import time based on
    ``model_registry.otlp_config.ENABLED``. When off, the ``/otlp/*`` and
    ``/api/otlp/*`` paths are not registered, so a deployment that doesn't
    want the listener exposes no OTLP surface.
    """

    def setUp(self):
        self.user = UserFactory()
        self.project = ProjectFactory()
        MembershipFactory(user=self.user, project=self.project, role="admin")
        self.client = Client(SERVER_NAME="localhost")

    def _reload_urlconf(self):
        """Re-import config.urls so the otlp routes reflect the current flag."""
        import importlib

        from django.urls import clear_url_caches, set_urlconf

        import config.urls

        importlib.reload(config.urls)
        set_urlconf("config.urls")
        clear_url_caches()

    def _resolvable(self, name):
        """Whether a named route currently resolves (fresh resolver)."""
        from django.urls import NoReverseMatch, reverse

        try:
            reverse(name)
            return True
        except NoReverseMatch:
            return False

    def test_enabled_by_default(self):
        from model_registry import otlp_config

        self.assertTrue(otlp_config.ENABLED)

    def test_routes_present_when_enabled(self):
        from model_registry import otlp_config

        self.assertTrue(otlp_config.ENABLED)
        self._reload_urlconf()
        for name in ("otlp-traces", "otlp-credentials-list", "otlp-credentials-create"):
            self.assertTrue(self._resolvable(name), f"{name} should resolve when enabled")

    def test_routes_absent_when_disabled(self):
        from model_registry import otlp_config

        old = otlp_config.ENABLED
        otlp_config.ENABLED = False
        try:
            self._reload_urlconf()
            for name in ("otlp-traces", "otlp-credentials-list", "otlp-credentials-create"):
                self.assertFalse(self._resolvable(name), f"{name} should not resolve when disabled")
        finally:
            otlp_config.ENABLED = old
            self._reload_urlconf()


def _span_with_attrs(span_id, name, attrs, *, kind=None):
    """Build one OTLP/HTTP-JSON span with the given string attributes."""
    span = {"traceId": "ab" * 16, "spanId": span_id, "name": name}
    if kind is not None:
        span["kind"] = kind
    if attrs:
        span["attributes"] = [
            {"key": k, "value": {"stringValue": str(v)}} for k, v in attrs.items()
        ]
    return span


class SpanKindRefinementTest(TestCase):
    """Tool/retrieval spans are classified by their gen_ai operation, not the
    generic OTLP proto kind (which would mislabel them as LLM/INTERNAL)."""

    def setUp(self):
        self.user = UserFactory()
        self.project = ProjectFactory()
        MembershipFactory(user=self.user, project=self.project, role="admin")
        self.conn = ModelConnectionFactory(project=self.project, name="owui-a")
        self.client = Client(SERVER_NAME="localhost")
        nc = otlp.create_credential(
            project=self.project, connection=self.conn, auth_mode="basic", user=self.user
        )
        self.target_id = nc.credential.target_id
        self.auth = _basic_header(nc.credential.username, nc.secret)

    def _post_spans(self, spans):
        body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})
        resp = self.client.post(
            "/otlp/v1/traces", data=body, content_type="application/json",
            HTTP_AUTHORIZATION=self.auth,
        )
        self.assertEqual(resp.status_code, 200)
        return otlp_views.get_spans_for_target(self.target_id)

    def test_execute_tool_operation_is_stored_as_tool_kind(self):
        spans = self._post_spans([
            _span_with_attrs("s1" * 8, "acme_get_order", {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "acme_get_order",
            }, kind=3),  # OTLP CLIENT proto int -> would normalize to CLIENT
        ])
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["kind"], "TOOL")

    def test_retrieval_operation_is_stored_as_retriever_kind(self):
        spans = self._post_spans([
            _span_with_attrs("s2" * 8, "retrieval", {
                "gen_ai.operation.name": "retrieval",
            }, kind=1),
        ])
        self.assertEqual(spans[0]["kind"], "RETRIEVER")

    def test_other_spellings_of_retrieval_are_stored_as_retriever_kind(self):
        # No documents attribute: the operation name alone must classify the span.
        spans = self._post_spans([
            _span_with_attrs("s5" * 8, "retrieve knowledge", {"gen_ai.operation.name": "retrieve"}),
            _span_with_attrs("s6" * 8, "retriever", {"gen_ai.operation.name": "retriever"}),
        ])
        self.assertEqual([span["kind"] for span in spans], ["RETRIEVER", "RETRIEVER"])

    def test_genai_operation_is_authoritative(self):
        spans = self._post_spans([
            _span_with_attrs("s3" * 8, "some_span", {
                "gen_ai.operation.name": "execute_tool",
            }),
        ])
        self.assertEqual(spans[0]["kind"], "TOOL")

    def test_plain_llm_span_keeps_llm_kind(self):
        spans = self._post_spans([
            _span_with_attrs("s4" * 8, "chat", {
                "gen_ai.operation.name": "chat",
            }),
        ])
        self.assertEqual(spans[0]["kind"], "LLM")

    def test_refine_helper_requires_genai_semantics(self):
        from model_registry.otlp_views import _refine_span_kind

        # A span already classified TOOL must not be demoted by an unrelated op.
        self.assertEqual(_refine_span_kind({"kind": "TOOL", "attributes": {}}), "CHAIN")
        # CHAIN + execute_tool upgrades to TOOL.
        self.assertEqual(
            _refine_span_kind({"kind": "CHAIN", "attributes": {"gen_ai.operation.name": "execute_tool"}}),
            "TOOL",
        )


class OTLPJsonIdEncodingTest(TestCase):
    """OTLP/JSON ids are hex; some exporters send protobuf's base64 form instead."""

    def _decode(self, trace_id, span_id, parent_id=""):
        body = {"resourceSpans": [{"scopeSpans": [{"spans": [
            {"traceId": trace_id, "spanId": span_id, "parentSpanId": parent_id, "name": "x"},
        ]}]}]}
        out = otlp_views._otlp_body_to_dict(json.dumps(body).encode(), "application/json")
        return out["resourceSpans"][0]["scopeSpans"][0]["spans"][0]

    def test_base64_ids_become_hex(self):
        trace_hex, span_hex, parent_hex = "e16305ea3aba0b1e4ca29b0cdbfdb077", "8987ec11ca698f06", "0102030405060708"
        b64 = lambda h: base64.b64encode(bytes.fromhex(h)).decode()
        span = self._decode(b64(trace_hex), b64(span_hex), b64(parent_hex))
        self.assertEqual(
            (span["traceId"], span["spanId"], span["parentSpanId"]), (trace_hex, span_hex, parent_hex)
        )

    def test_hex_ids_unchanged(self):
        # A 16-character hex span id is also valid base64; it must stay hex.
        span = self._decode("3255316a4a0b4a96be7e574eb18e085e", "a99359bd4636b7cd")
        self.assertEqual((span["traceId"], span["spanId"]), ("3255316a4a0b4a96be7e574eb18e085e", "a99359bd4636b7cd"))
        self.assertEqual(span["parentSpanId"], "")
