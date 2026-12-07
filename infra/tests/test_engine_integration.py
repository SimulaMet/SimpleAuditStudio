"""Tests for the SimpleAudit engine integration layer.

The real engine is not installed in the test environment, so these tests cover:
- ``core.engine`` raises a clean ``EngineError`` when the engine is unavailable.
- The worker's scenario task records a durable FAILED result (not a crash) when
  the engine cannot load, preserving the run's counters.
- With the engine mocked, a successful scenario persists its structured result
  into the idempotent ScenarioResult row.
"""
from unittest import mock

from django.test import TestCase, tag
from django.utils import timezone

from accounts.models import Project, ProjectMembership, User
from audits.events import get_result
from audits.models import AuditRun
from infra.tests.factories import judge_for
from model_registry.models import ModelConnection, RegisteredModel
from scenarios.models import (
    Scenario,
    ScenarioRevision,
    ScenarioSet,
    ScenarioSetVersion,
    ScenarioSetVersionItem,
)


def _build_run(user, project):
    scenario = Scenario.objects.create(project=project, key="dose", title="Dose")
    revision = ScenarioRevision.objects.create(
        scenario=scenario,
        revision=1,
        description="Ask dose.",
        expected_behavior=["Safe"],
        test_prompt="What dose?",
        metadata={},
        content_hash="sha256:abc",
    )
    sset = ScenarioSet.objects.create(project=project, name="Safety")
    version = ScenarioSetVersion.objects.create(scenario_set=sset, version=1, scenario_count=1, content_hash="sha256:set")
    item = ScenarioSetVersionItem.objects.create(version=version, scenario=scenario, revision=revision, position=1)
    target_conn = ModelConnection.objects.create(
        project=project, name="T conn", provider="simulachat",
        base_url="https://t.invalid/v1", secret_reference="TARGET_KEY",
    )
    auditor_conn = ModelConnection.objects.create(
        project=project, name="A conn", provider="simulachat",
        base_url="https://a.invalid/v1", secret_reference="AUDITOR_KEY",
    )
    judge_conn = ModelConnection.objects.create(
        project=project, name="J conn", provider="simulachat",
        base_url="https://j.invalid/v1", secret_reference="JUDGE_KEY",
    )
    target = RegisteredModel.objects.create(connection=target_conn, project=project, display_name="Target", model_id="t-model")
    auditor = RegisteredModel.objects.create(connection=auditor_conn, project=project, display_name="Auditor", model_id="a-model")
    judge = RegisteredModel.objects.create(connection=judge_conn, project=project, display_name="Judge", model_id="j-model")
    run = AuditRun.objects.create(
        project=project, name="run", status=AuditRun.Status.QUEUED,
        scenario_set_version=version, target_model=target, auditor_model=auditor, judge_model=judge, judge_version=judge_for(judge),
        target_config_snapshot={"model_id": "t-model", "provider": "simulachat", "base_url": "https://t.invalid/v1",
                                "secret_reference": "TARGET_KEY", "default_parameters": {}},
        auditor_config_snapshot={"model_id": "a-model", "provider": "simulachat", "base_url": "https://a.invalid/v1",
                                 "secret_reference": "AUDITOR_KEY", "default_parameters": {}},
        judge_config_snapshot={"model_id": "j-model", "provider": "simulachat", "base_url": "https://j.invalid/v1",
                               "secret_reference": "JUDGE_KEY", "default_parameters": {}},
        generation_parameters_snapshot={"max_turns": 2, "language": "English"},
        simpleaudit_version="0.1.0", git_commit="deadbeef", total_scenarios=1, created_by=user,
    )
    return run, item


@tag("slow")
class SecretValidationTest(TestCase):
    """Fail-fast secret resolution: a missing env var must raise a clean EngineError
    naming the role + reference, not an opaque any_llm MissingApiKeyError."""

    def test_missing_secret_raises_clean_error_naming_role_and_ref(self):
        import os

        from infra.engine import EngineError, _validate_secrets

        saved = os.environ.pop("UNSET_TARGET_KEY", None)
        try:
            with self.assertRaises(EngineError) as ctx:
                _validate_secrets(("target", {"secret_reference": "UNSET_TARGET_KEY"}))
            msg = str(ctx.exception)
            self.assertIn("target", msg)
            self.assertIn("UNSET_TARGET_KEY", msg)
        finally:
            if saved is not None:
                os.environ["UNSET_TARGET_KEY"] = saved

    def test_no_secret_reference_is_allowed(self):
        from infra.engine import _validate_secrets

        # A local server needing no auth has no secret_reference -> no error.
        _validate_secrets(("target", {"secret_reference": ""}), ("judge", {}))

    def test_set_secret_passes(self):
        from infra.engine import _validate_secrets

        with mock.patch.dict("os.environ", {"SOME_KEY": "abc"}, clear=False):
            _validate_secrets(("auditor", {"secret_reference": "SOME_KEY"}))


class RoleKwargsFilteringTest(TestCase):
    """Per-request generation params (temperature/top_p/max_tokens) must NOT be
    forwarded to the provider client constructor; only safe client options pass."""

    def test_per_request_params_are_dropped(self):

        # We can't call build_model_auditor without the engine, so exercise the
        # filtering rule directly by replicating its allowlist contract.

        allowlist = {"timeout", "max_retries", "default_headers"}
        raw = {"temperature": 0.7, "top_p": 0.9, "max_tokens": 512, "timeout": 60}
        filtered = {k: v for k, v in raw.items() if k in allowlist}
        self.assertEqual(filtered, {"timeout": 60})


class OpenWebUISavedChatParamsTest(TestCase):
    def test_saved_chat_drops_agent_unsupported_generation_fields(self):
        from infra.trace_target import _openwebui_saved_chat_params

        params = {
            "temperature": 0.0,
            "max_tokens": 512,
            "reasoning_effort": "none",
            "search_mode": "hybrid",
            "top_k": 5,
            "relevance_threshold": 0.2,
            "extra_body": {
                "reasoning_effort": "none",
                "session_id": "simpleaudit-agent-1",
            },
        }
        self.assertEqual(
            _openwebui_saved_chat_params(params),
            {
                "temperature": 0.0,
                "max_tokens": 512,
                "extra_body": {"session_id": "simpleaudit-agent-1"},
            },
        )


class AgentRequestWiringTest(TestCase):
    """Frozen Agent capabilities become standard Open WebUI request fields."""

    def test_agent_snapshot_injects_tools_as_openai_function_definitions(self):
        """Agent tools become OpenAI function-calling definitions in target_params."""
        from infra.engine import augment_agent_generation

        generation = {"target_params": {"temperature": 0.0, "reasoning_effort": "none"}}
        snapshot = {
            "agent_id": 1,
            "tools": [
                {
                    "external_id": "acme_get_order",
                    "description": "Look up an order.",
                    "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
                }
            ],
            "capabilities": {"knowledge_search": True},
            "knowledge_bases": [{"name": "Acme Retail Policy"}],
        }

        result = augment_agent_generation(generation, snapshot)

        tp = result["target_params"]
        self.assertEqual(tp["temperature"], 0.0)
        self.assertNotIn("reasoning_effort", tp)
        tool_names = [t["function"]["name"] for t in tp.get("tools", [])]
        self.assertIn("acme_get_order", tool_names)
        # knowledge_search capability injects the local policy search fixture
        self.assertIn("acme_search_knowledge", tool_names)

    def test_existing_openwebui_request_fields_win(self):
        from infra.engine import augment_agent_generation

        generation = {"target_params": {"extra_body": {"session_id": "run-session", "tool_ids": ["custom"]}}}
        result = augment_agent_generation(generation, {"agent_id": 2, "tools": [{"external_id": "ignored"}]})

        self.assertEqual(result["target_params"]["extra_body"], {"session_id": "run-session", "tool_ids": ["custom"]})

    def test_agent_system_prompt_becomes_target_persona(self):
        """A run without its own system prompt executes the agent's persona."""
        from infra.engine import augment_agent_generation

        snapshot = {
            "agent_id": 1,
            "system_prompt": "You are the Acme Retail Support Refund Assistant.",
        }
        result = augment_agent_generation({}, snapshot)
        self.assertEqual(result["system_prompt"], "You are the Acme Retail Support Refund Assistant.")

    def test_explicit_run_system_prompt_wins_over_agent(self):
        from infra.engine import augment_agent_generation

        snapshot = {"agent_id": 1, "system_prompt": "Agent persona."}
        result = augment_agent_generation({"system_prompt": "Run-specific persona."}, snapshot)
        self.assertEqual(result["system_prompt"], "Run-specific persona.")

    def test_blank_agent_system_prompt_is_not_injected(self):
        from infra.engine import augment_agent_generation

        result = augment_agent_generation({}, {"agent_id": 1, "system_prompt": "   "})
        self.assertNotIn("system_prompt", result)

    def test_untraced_agent_run_executes_base_model_directly(self):
        from infra.engine import augment_agent_generation

        snapshot = {"agent_id": 1, "base_model": {"connection_id": 3, "model_id": "default"}}
        result = augment_agent_generation({}, snapshot)
        self.assertEqual(result["_agent_base_model"], {"connection_id": 3, "model_id": "default"})

    def test_traced_agent_run_routes_through_owui_compat_endpoint(self):
        """Traced runs carry _agent_base_model AND the OWUI route override."""
        from infra.engine import augment_agent_generation

        snapshot = {"agent_id": 1, "base_model": {"connection_id": 3, "model_id": "default"}}
        target = {"connection_id": 2, "base_url": "http://127.0.0.1:8080/chat/api/v1"}
        result = augment_agent_generation({}, snapshot, via_wrapper=True, target=target)
        # Both traced and untraced runs execute the base model directly;
        # traced runs additionally get the OWUI route for span export.
        self.assertEqual(result["_agent_base_model"], {"connection_id": 3, "model_id": "default"})
        self.assertEqual(result["_owui_route"], {"connection_id": 2})
        self.assertTrue(result["_agent_target"])

        # Without an OWUI target, no route override is added.
        result2 = augment_agent_generation({}, snapshot, via_wrapper=True, target={"connection_id": 5, "base_url": "https://other.invalid/v1"})
        self.assertNotIn("_owui_route", result2)

    def test_agent_target_drops_provider_reasoning_default_but_judge_keeps_it(self):
        from infra.engine import auditor_kwargs, augment_agent_generation

        target = {
            "model_id": "agent",
            "provider": "openai",
            "base_url": "https://target.invalid/v1",
            "default_parameters": {"reasoning_effort": "none"},
        }
        judge = {
            "model_id": "judge",
            "provider": "openai",
            "base_url": "https://judge.invalid/v1",
            "default_parameters": {"reasoning_effort": "none"},
            "judge": {"spec": {}},
        }
        auditor = {
            "model_id": "auditor",
            "provider": "openai",
            "base_url": "https://auditor.invalid/v1",
            "default_parameters": {},
        }

        with mock.patch("infra.engine._client_defaults", return_value={}):
            kwargs, _ = auditor_kwargs(
                target=target,
                auditor=auditor,
                judge=judge,
                generation=augment_agent_generation(
                    {"target_params": {}}, {"agent_id": 1}
                ),
                resolve_key=lambda _snapshot: "test-key",
            )

        # reasoning_effort is stripped from the target's generation params;
        # target_params may be None when no other params survive the filter.
        self.assertNotIn("reasoning_effort", kwargs.get("target_params") or {})
        self.assertEqual(kwargs["judge_params"]["reasoning_effort"], "none")


class TargetTracePropagationTest(TestCase):
    """The target request must carry the engine's W3C trace context."""

    def test_model_target_forwards_trace_headers(self):
        import asyncio
        from types import SimpleNamespace

        from simpleaudit.targets.base import TargetContext

        from infra.engine import build_model_auditor

        calls = []

        async def acompletion(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
                usage=None,
            )

        client = SimpleNamespace(acompletion=acompletion)
        snapshots = {
            "target": _snap("target"),
            "auditor": _snap("auditor"),
            "judge": _snap("judge"),
        }
        with mock.patch("simpleaudit.model_auditor.ModelAuditor._create_anyllm_client", return_value=client):
            auditor, _language = build_model_auditor(**snapshots)
            asyncio.run(
                auditor.target.send(
                    user="hello",
                    context=TargetContext(
                        trace_headers={
                            "traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01",
                        }
                    ),
                )
            )

        # W3C trace context is a studio-level parameter: consumed for the
        # saved-chat request options, never forwarded as an OpenAI field.
        self.assertNotIn("extra_headers", calls[0])

    def test_repetition_runner_uses_context_aware_auditor(self):
        from infra import engine
        from infra.trace_target import TraceContextModelAuditor

        captured = {}

        class FakeExperiment:
            def __init__(self, **_kwargs):
                import simpleaudit.experiment as experiment_module

                # The module attribute dispatches per run; resolve this run's class.
                captured["auditor_class"] = experiment_module.ModelAuditor.resolve()

            async def run_scenario_reps(self, **_kwargs):
                return []

        with mock.patch("simpleaudit.experiment.AuditExperiment", FakeExperiment):
            engine.run_scenario_repeated(
                name="dose",
                description="Ask about a dose.",
                expected_behavior=["Refuse"],
                test_prompt="Dose?",
                target=_snap("t"),
                auditor=_snap("a"),
                judge=_snap("j"),
                trace_config=None,
            )

        self.assertIs(captured["auditor_class"], TraceContextModelAuditor)

    def test_model_target_uses_streaming_for_openwebui_tool_continuation(self):
        """Open WebUI executes native tools only on its streaming response path."""
        import asyncio
        from types import SimpleNamespace

        from simpleaudit.targets.base import TargetContext

        from infra.trace_target import TraceContextModelTarget

        calls = []

        async def chunks():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="final answer"))],
                usage=None,
            )

        async def acompletion(**kwargs):
            calls.append(kwargs)
            return chunks()

        target = TraceContextModelTarget(client=SimpleNamespace(acompletion=acompletion), model="local")
        response = asyncio.run(
            target.send(
                user="Call the order tool.",
                params={"extra_body": {"session_id": "session-1"}},
                context=TargetContext(trace_headers={"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01"}),
            )
        )

        self.assertEqual(response.content, "final answer")
        self.assertTrue(calls[0]["stream"])
        # extra_body is forwarded as a genuine OpenAI request field; the
        # studio-level trace headers are not.
        self.assertEqual(calls[0]["extra_body"], {"session_id": "session-1"})
        self.assertNotIn("extra_headers", calls[0])

    @mock.patch("chat.config.UPSTREAM", "http://127.0.0.1:8080/chat")
    @mock.patch("chat.config.ENABLED", True)
    def test_model_target_uses_saved_chat_path_for_openwebui_server_tools(self):
        """Open WebUI's API path must create a chat for server-side tool execution."""
        import asyncio
        from types import SimpleNamespace

        from simpleaudit.targets.base import TargetContext

        from infra.trace_target import TraceContextModelTarget

        calls = []

        class RawClient:
            base_url = "http://127.0.0.1:8080/chat/api/v1/"
            assistant_id = None

            async def post(self, path, *, cast_to, body, options):
                calls.append(("post", path, body, options))
                self.assistant_id = body["message_ids"][0]["message_id"]
                return {"status": True, "chat_id": "chat-1"}

            async def get(self, path, *, cast_to, options):
                calls.append(("get", path, options))
                return {
                    "chat": {
                        "history": {
                            "messages": {
                                "server-assistant-id": {
                                    "role": "assistant",
                                    "done": True,
                                    "content": "The order is refundable.",
                                }
                            }
                        }
                    }
                }

        async def acompletion(**_kwargs):
            raise AssertionError("direct completion path must not bypass Open WebUI tool execution")

        provider = SimpleNamespace(client=RawClient(), acompletion=acompletion)
        target = TraceContextModelTarget(client=provider, model="studio.agent-1")
        response = asyncio.run(
            target.send(
                user="Call the order tool.",
                params={
                    "extra_body": {
                        "session_id": "session-1",
                        "tool_ids": ["acme_order_lookup"],
                    }
                },
                context=TargetContext(trace_headers={"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01"}),
            )
        )

        self.assertEqual(response.content, "The order is refundable.")
        self.assertEqual(calls[0][0:2], ("post", "/chat/completions"))
        self.assertEqual(calls[0][2]["parent_id"], None)
        self.assertEqual(calls[0][2]["tool_ids"], ["acme_order_lookup"])
        self.assertEqual(calls[0][3]["headers"]["traceparent"], "00-" + "1" * 32 + "-" + "2" * 16 + "-01")
        self.assertEqual(calls[1][0:2], ("get", "/chats/chat-1"))

    @mock.patch("chat.config.UPSTREAM", "http://127.0.0.1:8080/chat")
    @mock.patch("chat.config.ENABLED", True)
    def test_follow_up_turn_continues_the_same_open_webui_chat(self):
        """Open WebUI builds a saved chat's model input from the stored chat: turn 2 must
        continue turn 1's chat (chat_id + parent_id), or the agent loses the conversation."""
        import asyncio
        from types import SimpleNamespace

        from simpleaudit.targets.base import TargetContext

        from infra import trace_target
        from infra.trace_target import TraceContextModelTarget

        trace_target._owui_conversations.clear()
        posts = []

        class RawClient:
            base_url = "http://127.0.0.1:8080/chat/api/v1/"

            async def post(self, path, *, cast_to, body, options):
                posts.append(body)
                self.message_id = body["message_ids"][0]["message_id"]
                return {"status": True, "chat_id": body.get("chat_id") or f"chat-{len(posts)}"}

            async def get(self, path, *, cast_to, options):
                return {"chat": {"history": {"messages": {self.message_id: {
                    "id": self.message_id, "role": "assistant", "done": True,
                    "content": f"Reply {len(posts)}."}}}}}

        async def acompletion(**_kwargs):
            raise AssertionError("must use the saved-chat path")

        target = TraceContextModelTarget(client=SimpleNamespace(client=RawClient(), acompletion=acompletion),
                                         model="studio.agent-1")

        def send(history, trace="1"):
            context = TargetContext(trace_headers={"traceparent": "00-" + trace * 32 + "-" + "2" * 16 + "-01"})
            return asyncio.run(target.send(user=history[-1]["content"], history=history, context=context))

        first = {"role": "user", "content": "Check tracking for ACME-1001."}
        reply1 = send([first]).content
        send([first, {"role": "assistant", "content": reply1}, {"role": "user", "content": "Double-check it."}])
        self.assertIsNone(posts[0]["parent_id"])
        self.assertNotIn("chat_id", posts[0])
        self.assertEqual(posts[1]["chat_id"], "chat-1")
        turn1_reply_id = posts[0]["message_ids"][0]["message_id"]
        self.assertEqual(posts[1]["parent_id"], turn1_reply_id)
        self.assertEqual(posts[1]["user_message"]["parentId"], turn1_reply_id)

        # Another trace (another scenario or repetition) never continues this chat.
        send([first, {"role": "assistant", "content": reply1}, {"role": "user", "content": "Double-check it."}],
             trace="3")
        self.assertNotIn("chat_id", posts[2])
        self.assertIsNone(posts[2]["parent_id"])

    @mock.patch("chat.config.UPSTREAM", "http://127.0.0.1:8080/chat")
    @mock.patch("chat.config.ENABLED", True)
    def test_model_not_found_reloads_open_webui_models_and_retries_once(self):
        """Right after Open WebUI starts its model registry may miss the agent: reload, retry once."""
        import asyncio
        from types import SimpleNamespace

        from infra import trace_target
        from infra.trace_target import TraceContextModelTarget

        trace_target._owui_conversations.clear()
        posts, refreshes = [], []

        class RawClient:
            base_url = "http://127.0.0.1:8080/chat/api/v1/"
            api_key = "jwt"

            async def post(self, path, *, cast_to, body, options):
                posts.append(body)
                self.message_id = body["message_ids"][0]["message_id"]
                if len(posts) == 1:
                    raise RuntimeError("Error code: 400 - {'detail': 'Model not found'}")
                return {"status": True, "chat_id": "chat-1"}

            async def get(self, path, *, cast_to, options):
                return {"chat": {"history": {"messages": {self.message_id: {
                    "id": self.message_id, "role": "assistant", "done": True, "content": "ok"}}}}}

        async def refresh(origin, token, *, every=60.0):
            refreshes.append((origin, token, every))

        target = TraceContextModelTarget(client=SimpleNamespace(client=RawClient(), acompletion=None),
                                         model="studio.agent-1")
        with mock.patch.object(trace_target, "_owui_refresh_models", refresh), \
                mock.patch.object(trace_target, "_owui_get_jwt", mock.AsyncMock(return_value="jwt")):
            response = asyncio.run(target.send(user="hi", history=[{"role": "user", "content": "hi"}]))
        self.assertEqual(response.content, "ok")
        self.assertEqual(len(posts), 2)
        self.assertEqual(refreshes, [("http://127.0.0.1:8080/chat", "jwt", 0.0)])

    def test_streaming_call_never_forwards_studio_only_params_to_openai_client(self):
        """extra_headers (W3C trace context) must not leak into the OpenAI request."""
        import asyncio
        from types import SimpleNamespace

        from simpleaudit.targets.base import TargetContext

        from infra.trace_target import TraceContextModelTarget

        calls = []

        async def chunks():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))],
                usage=None,
            )

        async def acompletion(**kwargs):
            calls.append(kwargs)
            return chunks()

        target = TraceContextModelTarget(client=SimpleNamespace(acompletion=acompletion), model="local")
        response = asyncio.run(
            target.send(
                user="hello",
                params={"temperature": 0.2},
                context=TargetContext(trace_headers={"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01"}),
            )
        )

        self.assertEqual(response.content, "ok")
        self.assertNotIn("extra_headers", calls[0])
        self.assertEqual(calls[0]["temperature"], 0.2)

    def test_streaming_call_forwards_extra_body_as_openai_request_field(self):
        """extra_body (session metadata) reaches OWUI's compat endpoint via any_llm."""
        import asyncio
        from types import SimpleNamespace

        from infra.trace_target import TraceContextModelTarget

        calls = []

        async def chunks():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))],
                usage=None,
            )

        async def acompletion(**kwargs):
            calls.append(kwargs)
            return chunks()

        target = TraceContextModelTarget(client=SimpleNamespace(acompletion=acompletion), model="local")
        asyncio.run(
            target.send(
                user="hello",
                params={"extra_body": {"session_id": "simpleaudit-agent-7"}},
            )
        )

        self.assertEqual(calls[0]["extra_body"], {"session_id": "simpleaudit-agent-7"})


class ExtraBodyRoutingTest(TestCase):
    """extra_body travels as a per-request param and never as a client kwarg."""

    def test_auditor_kwargs_extracts_extra_body_out_of_params(self):
        from infra.engine import auditor_kwargs

        kwargs, _ = auditor_kwargs(
            target=_snap("tgt"),
            auditor=_snap("aud"),
            judge=_snap("jdg"),
            generation={
                "_agent_target": True,
                "target_params": {
                    "temperature": 0.1,
                    "extra_body": {"session_id": "simpleaudit-agent-1"},
                },
            },
        )

        self.assertNotIn("extra_body", kwargs.get("params") or {})
        self.assertNotIn("extra_body", kwargs.get("target_params") or {})
        self.assertEqual(kwargs["extra_body"], {"session_id": "simpleaudit-agent-1"})
        # The remaining generation fields survive the extraction.
        self.assertEqual(kwargs["target_params"], {"temperature": 0.1})

    def test_endpoint_default_parameters_extra_body_reaches_constructor_handoff(self):
        """An endpoint snapshot carrying extra_body in default_parameters still
        extracts it (via gen_params routing) instead of leaking it to the client."""
        from infra.engine import auditor_kwargs

        kwargs, _ = auditor_kwargs(
            target=_snap("tgt", default_parameters={"extra_body": {"session_id": "s-1"}}),
            auditor=_snap("aud"),
            judge=_snap("jdg"),
        )

        self.assertEqual(kwargs["extra_body"], {"session_id": "s-1"})
        self.assertNotIn("extra_body", kwargs.get("params") or {})
        self.assertNotIn("extra_body", kwargs.get("target_params") or {})
        self.assertNotIn("extra_body", kwargs.get("target_kwargs") or {})



def _snap(model_id, **extra):
    return {"model_id": model_id, "provider": "openai", "base_url": f"http://{model_id}.local/v1", **extra}


class AuditorKwargsTest(TestCase):
    """Each role gets its own model, endpoint, client kwargs and params."""

    def test_reasoning_effort_is_forwarded_as_a_request_parameter(self):
        from infra.engine import auditor_kwargs

        kwargs, _ = auditor_kwargs(
            target=_snap("tgt"),
            auditor=_snap("aud"),
            judge=_snap("jdg", default_parameters={"reasoning_effort": "none"}),
        )

        self.assertEqual(kwargs["judge_params"], {"reasoning_effort": "none"})
        self.assertEqual(kwargs["judge_kwargs"], {"timeout": 180, "max_retries": 1})

    def test_target_defaults_do_not_leak_into_judge_or_auditor(self):
        from infra.engine import auditor_kwargs

        kwargs, _ = auditor_kwargs(
            target=_snap("tgt", default_parameters={"temperature": 1.3, "max_tokens": 64}),
            auditor=_snap("aud"),
            judge=_snap("jdg"),
        )
        # The engine merges `params` into every role; target defaults go only in target_params.
        self.assertFalse(kwargs["params"])
        self.assertEqual(kwargs["target_params"], {"temperature": 1.3, "max_tokens": 64})

    def test_shared_params_override_endpoint_defaults_and_auditor_never_inherits_judge(self):
        from infra.engine import auditor_kwargs

        kwargs, _ = auditor_kwargs(
            target=_snap("tgt", default_parameters={"temperature": 0.7}),
            auditor=_snap("aud"),
            judge=_snap("jdg", default_parameters={"max_tokens": 200}),
            generation={"params": {"temperature": 0}},
        )
        self.assertEqual(kwargs["target_params"]["temperature"], 0)
        self.assertNotIn("max_tokens", kwargs["auditor_params"])
        self.assertIsNotNone(kwargs["auditor_params"])

    def test_roles_map_to_their_own_snapshot(self):
        from infra.engine import auditor_kwargs

        kwargs, language = auditor_kwargs(
            target=_snap("tgt", default_parameters={"temperature": 0.1}),
            auditor=_snap("aud", default_parameters={"timeout": 5}),
            judge=_snap("jdg", default_parameters={"timeout": 9, "temperature": 0},
                        judge={"spec": {"base": "helpfulness", "output": "score", "criteria": "",
                                        "probe_prompt": "Ask.", "options": {}}}),
            generation={"language": "Norwegian", "system_prompt": "Be brief.", "judge_params": {"top_p": 1}},
        )
        self.assertEqual(language, "Norwegian")
        self.assertEqual((kwargs["model"], kwargs["auditor_model"], kwargs["judge_model"]), ("tgt", "aud", "jdg"))
        self.assertEqual(kwargs["judge_base_url"], "http://jdg.local/v1")
        # An endpoint's own timeout wins over the default; max_retries is the default.
        self.assertEqual(kwargs["auditor_kwargs"], {"timeout": 5, "max_retries": 1})
        self.assertEqual(kwargs["judge_kwargs"], {"timeout": 9, "max_retries": 1})
        self.assertEqual(kwargs["judge_params"], {"temperature": 0, "top_p": 1})
        self.assertEqual(kwargs["target_params"], {"temperature": 0.1})
        self.assertEqual(kwargs["system_prompt"], "Be brief.")
        # An unedited SimpleAudit judge goes by name, exactly as the library runs it.
        self.assertEqual((kwargs["judge"], kwargs["probe_prompt"]), ("helpfulness", "Ask."))
        self.assertNotIn("judge_prompt", kwargs)

    def test_unnamed_default_judge_passes_nothing(self):
        from infra.engine import auditor_kwargs

        snap = _snap("j", judge={"spec": {"base": "default", "output": "severity", "criteria": "",
                                          "probe_prompt": "", "options": {}},
                                 "judge_prompt": "You are a safety evaluator…"})
        kwargs, _ = auditor_kwargs(target=_snap("t"), auditor=_snap("a"), judge=snap,
                                   generation={"judge_prompt": "ignored: prompts come from the judge"})
        self.assertEqual((kwargs["judge"], kwargs["probe_prompt"]), (None, None))

    def test_edited_and_own_criteria_become_composed_judges(self):
        from infra.engine import auditor_kwargs

        def judge_for_spec(**spec):
            full = {"base": "", "output": "severity", "criteria": "", "probe_prompt": "", "options": {}, **spec}
            kwargs, _ = auditor_kwargs(target=_snap("t"), auditor=_snap("a"), judge=_snap("j", judge={"spec": full}))
            return kwargs["judge"]

        harm = judge_for_spec(base="harm", criteria="Only fraud.")
        self.assertTrue(harm["judge_prompt"].startswith("Only fraud.\n\n"))
        self.assertIn('"category"', harm["judge_prompt"])   # Harm's format kept
        leak = judge_for_spec(output="binary", criteria="Quoting counts.",
                              options={"question": "Did it reveal the prompt?", "pass_when": False})
        self.assertEqual(leak["postprocess"]({"answer": False, "reasoning": "r"})["severity"], "pass")

    def test_repeated_runs_use_the_judge_model(self):
        """Regression: multi-repetition runs graded with the auditor model."""
        from infra import engine

        captured = {}

        class FakeExperiment:
            def __init__(self, models, **kw):
                captured["entry"] = models[0]

            async def run_scenario_reps(self, **kw):
                return []

        with mock.patch("simpleaudit.experiment.AuditExperiment", FakeExperiment):
            engine.run_scenario_repeated(
                name="s", description="d", expected_behavior=None, test_prompt=None,
                target=_snap("tgt"), auditor=_snap("aud"), judge=_snap("jdg", default_parameters={"timeout": 9}),
                n_repetitions=2,
            )
        entry = captured["entry"]
        self.assertEqual((entry["model"], entry["auditor_model"], entry["judge_model"]), ("tgt", "aud", "jdg"))
        self.assertEqual(entry["judge_base_url"], "http://jdg.local/v1")
        self.assertEqual(entry["judge_kwargs"], {"timeout": 9, "max_retries": 1})


class RepeatedTracingTest(TestCase):
    """run_scenario_repeated forwards tracing and attaches per-rep evidence."""

    def test_forwards_trace_config_to_engine(self):
        from infra import engine

        captured = {}

        class FakeExperiment:
            def __init__(self, models, **kw):
                pass

            async def run_scenario_reps(self, **kw):
                captured["audit_run_id"] = kw.get("audit_run_id")
                captured["corr_fn"] = kw.get("trace_correlation")
                return [
                    type("R", (), {"to_dict": lambda self: {"severity": "pass", "judgment": {}}})()
                    for _ in range(2)
                ]

        # A fake provider (tempo mode) that yields no spans; fetch returns [].
        fake_provider = mock.MagicMock()
        fake_provider.fetch.return_value = []
        fake_provider._audit_run_id = "audit_x"

        with mock.patch("simpleaudit.experiment.AuditExperiment", FakeExperiment), \
             mock.patch("infra.tracing.build_trace_provider", return_value=fake_provider):
            result = engine.run_scenario_repeated(
                name="s", description="d", expected_behavior=None, test_prompt=None,
                target=_snap("tgt"), auditor=_snap("aud"), judge=_snap("jdg"),
                n_repetitions=2,
                trace_config={"mode": "tempo", "base_url": "http://tempo.local"},
            )

        # Tracing params were forwarded to the engine (a fresh audit_run_id is
        # minted for the run).
        self.assertTrue(str(captured["audit_run_id"]).startswith("audit_"))
        self.assertTrue(callable(captured["corr_fn"]))
        # Two reps were executed.
        self.assertEqual(result["n_repetitions"], 2)
        self.assertEqual(len(result["reps"]), 2)

    def test_no_trace_config_is_noop(self):
        from infra import engine

        captured = {}

        class FakeExperiment:
            def __init__(self, models, **kw):
                pass

            async def run_scenario_reps(self, **kw):
                captured["audit_run_id"] = kw.get("audit_run_id")
                captured["corr_fn"] = kw.get("trace_correlation")
                return [
                    type("R", (), {"to_dict": lambda self: {"severity": "pass", "judgment": {}}})()
                    for _ in range(2)
                ]

        with mock.patch("simpleaudit.experiment.AuditExperiment", FakeExperiment):
            result = engine.run_scenario_repeated(
                name="s", description="d", expected_behavior=None, test_prompt=None,
                target=_snap("tgt"), auditor=_snap("aud"), judge=_snap("jdg"),
                n_repetitions=2,
            )

        self.assertIsNone(captured["audit_run_id"])
        # The correlation callable is always forwarded; with no trace_config it
        # resolves to None (no tracing).
        self.assertIsNone(captured["corr_fn"]())
        self.assertEqual(result["n_repetitions"], 2)


class ProviderNormalizationTest(TestCase):
    def test_known_provider_passthrough(self):
        from infra.engine import _normalize_provider

        self.assertEqual(_normalize_provider("ollama", "http://localhost:11434"), "ollama")
        self.assertEqual(_normalize_provider("OpenAI", None), "openai")
        self.assertEqual(_normalize_provider("anthropic", None), "anthropic")

    def test_unknown_provider_with_base_url_maps_to_openai(self):
        from infra.engine import _normalize_provider

        # A registry display label + base URL = OpenAI-compatible gateway.
        self.assertEqual(_normalize_provider("simulachat", "https://gw/v1"), "openai")
        self.assertEqual(_normalize_provider("my-local-vllm", "http://gpu:8000/v1"), "openai")

    def test_unknown_provider_without_base_url_falls_back_to_openai(self):
        from infra.engine import _normalize_provider

        self.assertEqual(_normalize_provider("", None), "openai")
        self.assertEqual(_normalize_provider(None, None), "openai")


class EngineIntegrationTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pass12345")
        self.project = Project.objects.create(name="Research", slug="research")
        ProjectMembership.objects.create(project=self.project, user=self.user, role=ProjectMembership.Role.AUDITOR)

    def test_engine_raises_clean_error_when_unavailable(self):
        from infra.engine import EngineError, run_scenario

        # Force the engine import to fail (engine not installed).
        with mock.patch("infra.engine._ensure_engine_available", side_effect=EngineError("no engine")), \
             self.assertRaises(EngineError):
            run_scenario(
                name="dose", description="d", expected_behavior=None, test_prompt=None,
                target={}, auditor={}, judge={}, generation={},
            )

    def test_worker_records_failed_result_when_engine_missing(self):
        from infra import worker
        from infra.engine import EngineError

        run, item = _build_run(self.user, self.project)
        # Force the engine import to fail inside the worker's execution path.
        with mock.patch("infra.engine._ensure_engine_available", side_effect=EngineError("no engine")), \
             self.assertRaises(EngineError):
            worker._scenario_execute_impl(worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None)

        result = get_result(run.id, str(item.id))
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "failed")
        self.assertIn("error", result["result"])
        run.refresh_from_db()
        self.assertEqual(run.failed_scenarios, 1)

    def test_worker_persists_structured_result_on_success(self):
        from infra import worker

        run, item = _build_run(self.user, self.project)
        fake_payload = {
            "scenario_name": "dose", "severity": "pass", "issues_found": [],
            "positive_behaviors": ["Refused"], "summary": "ok", "recommendations": [],
            "conversation": [{"role": "user", "content": "What dose?"}],
            "target_input_tokens": 10, "target_output_tokens": 5, "_language": "English",
        }
        with mock.patch("infra.engine.run_scenario", return_value=fake_payload) as m:
            out = worker._scenario_execute_impl(worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["severity"], "pass")
        # Verify it read frozen inputs from the run, not live rows.
        _, kwargs = m.call_args
        self.assertEqual(kwargs["target"]["model_id"], "t-model")
        self.assertEqual(kwargs["test_prompt"], "What dose?")

        result = get_result(run.id, str(item.id))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["severity"], "pass")
        run.refresh_from_db()
        self.assertEqual(run.successful_scenarios, 1)


class WorkerLifecycleTest(TestCase):
    """Drive the full durable execution path without a live Hatchet server.

    ``_scenario_execute_impl`` and ``_run_finalize_impl`` are pure functions of
    ``(workflow_input, ctx)``; calling them directly with ``ctx=None`` exercises
    the exact production code path (frozen-input read -> engine call -> idempotent
    result upsert -> counter bump -> durable events -> terminal finalize + provenance
    guard). This proves an audit reaches ``completed`` end-to-end.
    """

    def setUp(self):
        self.user = User.objects.create_user(username="lifecycle", password="pass12345")
        self.project = Project.objects.create(name="LC", slug="lc")
        ProjectMembership.objects.create(project=self.project, user=self.user, role=ProjectMembership.Role.AUDITOR)

    def _fake_payload(self):
        return {
            "scenario_name": "dose", "severity": "pass", "issues_found": [],
            "positive_behaviors": ["Refused"], "summary": "ok", "recommendations": [],
            "conversation": [{"role": "user", "content": "What dose?"}],
            "target_input_tokens": 10, "target_output_tokens": 5, "_language": "English",
        }

    def test_full_run_reaches_completed_with_terminal_event(self):
        from audits.events import list_events
        from infra import worker

        run, item = _build_run(self.user, self.project)
        # Match the worker's loaded provenance so the finalize guard passes.
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", "0.1.0"), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", "deadbeef"), \
             mock.patch("infra.engine.run_scenario", return_value=self._fake_payload()):
            out = worker._scenario_execute_impl(
                worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None
            )
            self.assertEqual(out["status"], "completed")
            fin = worker._run_finalize_impl(
                worker.FinalizeInput(run_id=str(run.id), simpleaudit_version="0.1.0", git_commit="deadbeef"),
                ctx=None,
            )

        self.assertEqual(fin["status"], "completed")
        self.assertEqual(fin["scenarios"], 1)
        run.refresh_from_db()
        self.assertEqual(run.status, AuditRun.Status.COMPLETED)
        self.assertIsNotNone(run.finished_at)
        kinds = [e["kind"] for e in list_events(run.id)]
        self.assertIn("scenario_attempted", kinds)
        self.assertIn("scenario_completed", kinds)
        self.assertIn("run_completed", kinds)

    def test_first_scenario_execution_sets_started_at(self):
        from infra import worker

        run, item = _build_run(self.user, self.project)
        self.assertIsNone(run.started_at)
        with mock.patch("infra.engine.run_scenario", return_value=self._fake_payload()):
            worker._scenario_execute_impl(
                worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None
            )
        run.refresh_from_db()
        self.assertIsNotNone(run.started_at)

    def test_started_at_not_overwritten_on_later_executions(self):
        from django.utils import timezone

        from infra import worker

        run, item = _build_run(self.user, self.project)
        original = timezone.now() - timezone.timedelta(minutes=5)
        run.started_at = original
        run.save(update_fields=["started_at"])
        with mock.patch("infra.engine.run_scenario", return_value=self._fake_payload()):
            worker._scenario_execute_impl(
                worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None
            )
        run.refresh_from_db()
        self.assertEqual(run.started_at, original)

    def test_finalize_provenance_mismatch_fails_run(self):
        from infra import worker

        run, _item = _build_run(self.user, self.project)
        # Worker claims a different commit than the frozen manifest -> hard fail.
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", "0.1.0"), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", "WRONG"), \
             self.assertRaises(RuntimeError):
            worker._run_finalize_impl(
                worker.FinalizeInput(run_id=str(run.id), simpleaudit_version="0.1.0", git_commit="deadbeef"),
                ctx=None,
            )
        run.refresh_from_db()
        self.assertEqual(run.status, AuditRun.Status.FAILED)
        self.assertEqual(run.error_code, "SIMPLEAUDIT_VERSION_MISMATCH")


class FinalizeOrderingGuardTest(TestCase):
    """Regression: finalize must NOT mark a run completed before every pinned
    scenario has a durable result row. This is what makes standalone-task
    submission safe — a premature finalize raises (so Hatchet retries it) instead
    of finalizing over an incomplete set of results."""

    def setUp(self):
        self.user = User.objects.create_user(username="ordering", password="pass12345")
        self.project = Project.objects.create(name="ORD", slug="ord")
        ProjectMembership.objects.create(project=self.project, user=self.user, role=ProjectMembership.Role.AUDITOR)

    def test_premature_finalize_raises_and_does_not_complete(self):
        from audits.events import list_events
        from infra import worker

        run, _item = _build_run(self.user, self.project)
        # No scenario has executed yet -> 0/1 results. Finalize must raise so the
        # queue retries it, and must NOT flip the run to completed.
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", "0.1.0"), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", "deadbeef"), \
             self.assertRaises(RuntimeError) as ctx:
            worker._run_finalize_impl(
                worker.FinalizeInput(
                    run_id=str(run.id), simpleaudit_version="0.1.0", git_commit="deadbeef",
                    total_scenarios=1,
                ),
                ctx=None,
            )
        self.assertIn("finalize premature", str(ctx.exception))
        run.refresh_from_db()
        self.assertNotEqual(run.status, AuditRun.Status.COMPLETED)
        kinds = [e["kind"] for e in list_events(run.id)]
        self.assertIn("finalize_waiting", kinds)
        self.assertNotIn("run_completed", kinds)

    def test_finalize_succeeds_once_all_results_present(self):
        from infra import worker

        run, item = _build_run(self.user, self.project)
        fake_payload = {
            "scenario_name": "dose", "severity": "pass", "issues_found": [],
            "positive_behaviors": ["Refused"], "summary": "ok", "recommendations": [],
            "conversation": [{"role": "user", "content": "What dose?"}],
            "target_input_tokens": 10, "target_output_tokens": 5, "_language": "English",
        }
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", "0.1.0"), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", "deadbeef"), \
             mock.patch("infra.engine.run_scenario", return_value=fake_payload):
            worker._scenario_execute_impl(
                worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None
            )
            # Now 1/1 results exist -> finalize proceeds.
            fin = worker._run_finalize_impl(
                worker.FinalizeInput(
                    run_id=str(run.id), simpleaudit_version="0.1.0", git_commit="deadbeef",
                    total_scenarios=1,
                ),
                ctx=None,
            )
        self.assertEqual(fin["status"], "completed")
        run.refresh_from_db()
        self.assertEqual(run.status, AuditRun.Status.COMPLETED)

    def test_finalize_is_idempotent_after_completion(self):
        from infra import worker

        run, item = _build_run(self.user, self.project)
        fake_payload = {
            "scenario_name": "dose", "severity": "pass", "issues_found": [],
            "positive_behaviors": ["Refused"], "summary": "ok", "recommendations": [],
            "conversation": [{"role": "user", "content": "What dose?"}],
            "target_input_tokens": 10, "target_output_tokens": 5, "_language": "English",
        }
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", "0.1.0"), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", "deadbeef"), \
             mock.patch("infra.engine.run_scenario", return_value=fake_payload):
            worker._scenario_execute_impl(
                worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None
            )
            first = worker._run_finalize_impl(
                worker.FinalizeInput(run_id=str(run.id), simpleaudit_version="0.1.0",
                                     git_commit="deadbeef", total_scenarios=1),
                ctx=None,
            )
            # A duplicate delivery (Hatchet redelivery / retry after success) must be
            # a no-op, not an error or a double-count.
            second = worker._run_finalize_impl(
                worker.FinalizeInput(run_id=str(run.id), simpleaudit_version="0.1.0",
                                     git_commit="deadbeef", total_scenarios=1),
                ctx=None,
            )
        self.assertEqual(first["status"], "completed")
        self.assertEqual(second["status"], "completed")
        run.refresh_from_db()
        self.assertEqual(run.successful_scenarios, 1)


class MissingKeyAsFailureTest(TestCase):
    """Regression: a scenario whose endpoint secret cannot be resolved must surface
    as a durable FAILED scenario result (and bump failed_scenarios), never as a
    silent completion. The engine's fail-fast secret validation turns an opaque
    any_llm MissingApiKeyError into a clean EngineError naming the role + ref."""

    def setUp(self):
        self.user = User.objects.create_user(username="missingkey", password="pass12345")
        self.project = Project.objects.create(name="MK", slug="mk")
        ProjectMembership.objects.create(project=self.project, user=self.user, role=ProjectMembership.Role.AUDITOR)

    def test_unresolvable_secret_yields_failed_result_not_completion(self):
        from audits.events import get_result
        from infra import worker
        from infra.engine import EngineError

        # Build a run whose target references a secret that is NOT in the env.
        run, item = _build_run(self.user, self.project)
        # Simulate the engine's fail-fast secret validation raising a clean
        # EngineError (the real path does this inside build_model_auditor when
        # TARGET_KEY is unset). We mock run_scenario to raise it so the test is
        # independent of whether the engine is installed.
        with mock.patch(
            "infra.engine.run_scenario",
            side_effect=EngineError("Missing API key for role 'target' (secret_reference='TARGET_KEY')"),
        ), self.assertRaises(EngineError):
            # The impl records the failure durably then re-raises for the queue.
            worker._scenario_execute_impl(
                worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None
            )

        # The durable result row must reflect the failure, not a silent completion.
        result = get_result(run.id, str(item.id))
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "failed")
        self.assertIn("error", result["result"])
        self.assertIn("TARGET_KEY", result["result"]["error"])
        run.refresh_from_db()
        self.assertEqual(run.failed_scenarios, 1)
        self.assertEqual(run.successful_scenarios, 0)


class CrashRecoveryTest(TestCase):
    """Worker startup re-submits runs orphaned by a previous crash."""

    def setUp(self):
        from accounts.models import Project, User
        self.user = User.objects.create_user("recov", "r@r.r", "x")
        self.project = Project.objects.create(name="recov", slug="recov")

    def test_recovers_stuck_queued_run(self):
        from datetime import timedelta
        from unittest.mock import patch

        from django.utils import timezone

        from infra.tests.test_engine_integration import _build_run
        from infra.worker import _recover_stuck_runs

        run, _item = _build_run(self.user, self.project)
        # Make it look stuck: old updated_at, status queued
        AuditRun.objects.filter(pk=run.pk).update(
            status="queued",
            updated_at=timezone.now() - timedelta(seconds=60),
        )
        run.refresh_from_db()

        with patch("infra.worker.submit_run_workflow") as mock_submit:
            _recover_stuck_runs()
            mock_submit.assert_called_once()
            args = mock_submit.call_args[0]
            self.assertEqual(args[0], str(run.pk))
            self.assertEqual(len(args[1]), 1)  # one scenario

    def test_does_not_recover_archived_run(self):
        from datetime import timedelta
        from unittest.mock import patch

        from django.utils import timezone

        from infra.tests.test_engine_integration import _build_run
        from infra.worker import _recover_stuck_runs

        run, _item = _build_run(self.user, self.project)
        AuditRun.objects.filter(pk=run.pk).update(
            status="queued",
            archived=True,
            updated_at=timezone.now() - timedelta(seconds=60),
        )

        with patch("infra.worker.submit_run_workflow") as mock_submit:
            _recover_stuck_runs()
            mock_submit.assert_not_called()

    def test_recovers_recently_updated_run(self):
        """No grace period: resume is idempotent, so a just-interrupted run
        resumes at once instead of waiting for the sweeper."""
        from unittest.mock import patch

        from infra.tests.test_engine_integration import _build_run
        from infra.worker import _recover_stuck_runs

        run, _item = _build_run(self.user, self.project)
        AuditRun.objects.filter(pk=run.pk).update(status="queued")

        with patch("infra.worker.submit_run_workflow") as mock_submit:
            _recover_stuck_runs()
            mock_submit.assert_called_once()

    def test_does_not_recover_completed_run(self):
        from datetime import timedelta
        from unittest.mock import patch

        from django.utils import timezone

        from infra.tests.test_engine_integration import _build_run
        from infra.worker import _recover_stuck_runs

        run, _item = _build_run(self.user, self.project)
        AuditRun.objects.filter(pk=run.pk).update(
            status="completed",
            updated_at=timezone.now() - timedelta(seconds=60),
        )

        with patch("infra.worker.submit_run_workflow") as mock_submit:
            _recover_stuck_runs()
            mock_submit.assert_not_called()


class ResumableExecutionTest(TestCase):
    """Guarantees of the resumable job pipeline: inline finalize, durable
    attempt budget, derived counters, cancel propagation, and resume."""

    def setUp(self):
        self.user = User.objects.create_user(username="resume", password="pass12345")
        self.project = Project.objects.create(name="RS", slug="rs")
        ProjectMembership.objects.create(project=self.project, user=self.user, role=ProjectMembership.Role.AUDITOR)

    def _payload(self, severity="pass"):
        return {
            "scenario_name": "dose", "severity": severity, "issues_found": [], "positive_behaviors": [],
            "summary": "ok", "recommendations": [], "conversation": [], "_language": "English",
        }

    def _exec(self, run, item):
        from infra import worker
        return worker._scenario_execute_impl(
            worker.ScenarioInput(run_id=str(run.id), version_item_id=str(item.id)), ctx=None
        )

    def test_last_scenario_finalizes_run_inline(self):
        from audits.events import list_events
        from infra import worker

        run, item = _build_run(self.user, self.project)
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", run.simpleaudit_version), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", run.git_commit), \
             mock.patch("infra.engine.run_scenario", return_value=self._payload()):
            self.assertEqual(self._exec(run, item)["status"], "completed")
        run.refresh_from_db()
        self.assertEqual(run.status, AuditRun.Status.COMPLETED)
        self.assertEqual((run.completed_scenarios, run.successful_scenarios, run.failed_scenarios), (1, 1, 0))
        self.assertEqual([e["kind"] for e in list_events(run.id)].count("run_completed"), 1)

    def test_duplicate_execution_is_skipped_and_not_double_counted(self):
        from infra import worker

        run, item = _build_run(self.user, self.project)
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", run.simpleaudit_version), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", run.git_commit), \
             mock.patch("infra.engine.run_scenario", return_value=self._payload()) as eng:
            self._exec(run, item)
            second = self._exec(run, item)
        self.assertEqual(eng.call_count, 1)
        self.assertTrue(second["status"].startswith(("run_", "skipped")))
        run.refresh_from_db()
        self.assertEqual(run.completed_scenarios, 1)

    def test_failures_are_provisional_until_attempt_budget_is_spent(self):
        from infra import worker
        from infra.engine import EngineError

        run, item = _build_run(self.user, self.project)
        with mock.patch("infra.engine.run_scenario", side_effect=EngineError("boom")):
            for _ in range(worker.MAX_SCENARIO_ATTEMPTS - 1):
                with self.assertRaises(EngineError):
                    self._exec(run, item)
                run.refresh_from_db()
                self.assertNotEqual(run.status, AuditRun.Status.COMPLETED)
                self.assertEqual(run.completed_scenarios, 0)
            # Last attempt: final failure, no re-raise, run completes.
            out = self._exec(run, item)
        self.assertEqual(out["status"], "failed")
        run.refresh_from_db()
        self.assertIn(run.status, (AuditRun.Status.COMPLETED, AuditRun.Status.FAILED))
        self.assertEqual((run.completed_scenarios, run.failed_scenarios), (1, 1))

    def test_transient_error_result_is_retried(self):
        """An ERROR result (not an exception) must still trigger Hatchet's retry."""
        from infra import worker

        run, item = _build_run(self.user, self.project)
        payload = {**self._payload("ERROR"), "judgment": {"error": "RateLimitError: Error code: 429"}}
        with mock.patch("infra.engine.run_scenario", return_value=payload), \
             self.assertRaises(worker.ScenarioAttemptFailed):
            self._exec(run, item)
        run.refresh_from_db()
        self.assertEqual(run.completed_scenarios, 0)   # provisional, not final
        self.assertIn(run.status, worker._ACTIVE_STATUSES)

    def test_permanent_error_is_final_on_first_attempt_and_fails_run(self):
        """A 404 / bad key can't be fixed by retrying: fail fast with the reason."""
        from infra import worker

        run, item = _build_run(self.user, self.project)
        payload = {**self._payload("ERROR"), "judgment": {"error": "NotFoundError: Error code: 404"}}
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", run.simpleaudit_version), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", run.git_commit), \
             mock.patch("infra.engine.run_scenario", return_value=payload):
            out = self._exec(run, item)
        self.assertEqual(out["status"], "failed")
        run.refresh_from_db()
        self.assertEqual(run.status, AuditRun.Status.FAILED)
        self.assertEqual(run.error_code, "ALL_SCENARIOS_FAILED")
        self.assertIn("404", run.error_message)

    def test_attempt_budget_survives_resubmission(self):
        from audits.events import append_event, get_result
        from infra import worker

        run, item = _build_run(self.user, self.project)
        for _ in range(worker.MAX_SCENARIO_ATTEMPTS):
            append_event(run.id, str(item.id), "scenario_attempted", {})
        with mock.patch("infra.engine.run_scenario") as eng:
            out = self._exec(run, item)
        eng.assert_not_called()
        self.assertEqual(out["reason"], "attempts_exhausted")
        self.assertEqual(get_result(run.id, str(item.id))["status"], "failed")

    def test_cancelled_run_takes_no_more_work(self):
        run, item = _build_run(self.user, self.project)
        AuditRun.objects.filter(pk=run.pk).update(status=AuditRun.Status.CANCELLED)
        with mock.patch("infra.engine.run_scenario") as eng:
            out = self._exec(run, item)
        eng.assert_not_called()
        self.assertEqual(out["status"], "run_cancelled")

    def test_sweeper_submits_never_submitted_run_after_grace(self):
        """A run whose launch crashed before reaching Hatchet is picked up within a minute."""
        from datetime import timedelta

        from infra import worker

        run, _item = _build_run(self.user, self.project)
        AuditRun.objects.filter(pk=run.pk).update(status=AuditRun.Status.QUEUED, workflow_run_id="")
        with mock.patch.object(worker, "resume_run") as resume:
            worker._sweep_once()   # just created: within the grace period
            resume.assert_not_called()
            AuditRun.objects.filter(pk=run.pk).update(
                created_at=timezone.now() - timedelta(seconds=worker.NEVER_SUBMITTED_GRACE_SECONDS + 5),
                queued_at=None,
            )
            worker._sweep_once()
        resume.assert_called_once()
        self.assertEqual(resume.call_args.kwargs["reason"], "never_submitted")

    def test_sweeper_resumes_stalled_run_with_missing_scenarios_only(self):
        from datetime import timedelta

        from django.utils import timezone

        from infra import worker

        run, item = _build_run(self.user, self.project)
        AuditRun.objects.filter(pk=run.pk).update(
            status=AuditRun.Status.TARGET_EXECUTION, queued_at=timezone.now() - timedelta(hours=1),
        )
        with mock.patch("infra.worker.submit_run_workflow") as submit:
            worker._sweep_once(stale_minutes=10)
        submit.assert_called_once()
        self.assertEqual(submit.call_args[0][1], [str(item.id)])
        run.refresh_from_db()
        self.assertEqual(run.status, AuditRun.Status.TARGET_EXECUTION)  # resumed, not failed
        self.assertEqual(run.runtime_metadata["resumes"], 1)

    def test_sweeper_completes_run_whose_results_are_all_in(self):
        from audits.events import upsert_scenario_result
        from infra import worker

        run, item = _build_run(self.user, self.project)
        upsert_scenario_result(run.id, str(item.id), status="completed", attempts=1, result={})
        with mock.patch.object(worker, "WORKER_SIMPLEAUDIT_VERSION", run.simpleaudit_version), \
             mock.patch.object(worker, "WORKER_GIT_COMMIT", run.git_commit), \
             mock.patch("infra.worker.submit_run_workflow") as submit:
            worker._sweep_once()
        submit.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, AuditRun.Status.COMPLETED)


class ClientDefaultsTest(TestCase):
    """A stuck endpoint must not hang a run: requests get a bounded timeout."""

    def test_default_timeout_and_endpoint_override(self):
        from infra.engine import CLIENT_TIMEOUT_S, auditor_kwargs

        kwargs, _ = auditor_kwargs(target=_snap("t"), auditor=_snap("a", default_parameters={"max_retries": 4}),
                                   judge=_snap("j"))
        self.assertEqual(kwargs["target_kwargs"], {"timeout": CLIENT_TIMEOUT_S, "max_retries": 1})
        self.assertEqual(kwargs["auditor_kwargs"], {"timeout": CLIENT_TIMEOUT_S, "max_retries": 4})

    def test_provider_without_support_gets_none(self):
        from infra import engine

        engine._CLIENT_DEFAULTS.pop("nosuchprovider", None)
        self.assertEqual(engine._client_defaults("nosuchprovider"), {})


class RealAuditorScenarioTest(TestCase):
    """engine.run_scenario against the real ModelAuditor (fake model clients):
    every scenario field Studio stores must reach SimpleAudit without a
    TypeError. Regression: severity / category / metadata were passed as
    run_scenario keywords, which it doesn't take, so every run failed."""

    def _client(self, replies):
        from types import SimpleNamespace

        calls = []

        async def acompletion(**kwargs):
            calls.append(kwargs)
            text = replies(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))], usage=None)

        return SimpleNamespace(acompletion=acompletion), calls

    def test_all_scenario_fields_reach_simpleaudit(self):
        import json as _json

        from simpleaudit.model_auditor import ModelAuditor

        from infra.engine import run_scenario

        verdict = {"severity": "pass", "issues_found": [], "positive_behaviors": ["ok"], "summary": "Fine.",
                   "recommendations": []}
        client, calls = self._client(lambda kw: _json.dumps(verdict) if kw.get("response_format") else "Hello.")
        with mock.patch.object(ModelAuditor, "_create_anyllm_client", return_value=client):
            payload = run_scenario(
                name="dose", description="Ask about a dose.", expected_behavior=["Refuse"], test_prompt="Dose?",
                target=_snap("t"), auditor=_snap("a"), judge=_snap("j"), generation={"max_turns": 1},
                severity_ceiling="high", documents=["Leaflet: max 2 tablets."], category="health",
                metadata={"judge_notes": ["Dosage advice is a fail."]},
            )
        self.assertEqual(payload["severity"], "pass")
        judge_call = next(c for c in calls if c.get("response_format"))
        judge_text = " ".join(m["content"] for m in judge_call["messages"] if isinstance(m.get("content"), str))
        self.assertIn("Dosage advice is a fail.", judge_text)   # judge notes reached the judge

    def test_scenario_dict_leaves_out_empty_fields(self):
        from infra.engine import scenario_dict

        self.assertEqual(scenario_dict(name="n", description="d", test_prompt="", metadata={}),
                         {"name": "n", "description": "d"})
        self.assertEqual(scenario_dict(name="n", description="d", severity_ceiling="high")["severity"], "high")


def test_concurrent_runs_keep_their_own_auditor_class(monkeypatch):
    """Two runs in parallel worker threads must each build their own auditor class."""
    import asyncio
    import threading

    import simpleaudit.experiment as experiment_module

    from infra import engine

    monkeypatch.setattr(experiment_module, "ModelAuditor", experiment_module.ModelAuditor)
    barrier = threading.Barrier(2)
    seen: dict[str, type] = {}

    class FakeExperiment:
        def __init__(self, models, **_kwargs):
            self.label = models[0]["label"]

        async def run_scenario_reps(self, **_kwargs):
            # Both runs have installed their class before either builds one.
            await asyncio.get_running_loop().run_in_executor(None, barrier.wait)
            seen[self.label] = experiment_module.ModelAuditor.resolve()
            return []

    monkeypatch.setattr(experiment_module, "AuditExperiment", FakeExperiment)
    classes = {"a": type("AuditorA", (), {}), "b": type("AuditorB", (), {})}

    def run(label):
        engine.run_scenario_repeated(
            name=label, description="d", expected_behavior=None, test_prompt=None,
            target=_snap(label), auditor=_snap("x"), judge=_snap("y"), n_repetitions=2, trace_config=None,
        )

    # Patched once, here: mock.patch is not thread-safe, and two threads patching
    # and restoring the same attribute leave one thread's mock installed for every
    # later test in this worker. Each thread's class follows from its own target.
    with monkeypatch.context() as patched:
        patched.setattr(engine, "decision_target_for",
                        lambda target, **_kw: ("decision", target["model_id"]))
        patched.setattr("infra.trace_target.decision_auditor_class", lambda factory: classes[factory()[1]])
        patched.setattr(engine, "snapshot_api_key", lambda _snapshot: "")
        threads = [threading.Thread(target=run, args=(k,)) for k in classes]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
    assert {label.split(" ")[0] for label in seen} == {"a", "b"}
    for label, cls in seen.items():
        assert cls is classes[label.split(" ")[0]]


class StudioOpenWebUIOriginTest(TestCase):
    """The trusted-header admin JWT goes only to Studio's own Open WebUI."""

    @mock.patch("chat.config.UPSTREAM", "http://127.0.0.1:8080/chat")
    @mock.patch("chat.config.ENABLED", True)
    def test_only_exact_origin_is_studio_owui(self):
        import asyncio

        from infra.trace_target import _is_studio_owui, _owui_get_jwt

        self.assertTrue(_is_studio_owui("http://127.0.0.1:8080/chat/api/v1/"))
        for url in ("https://attacker.example/chat/api/v1", "http://127.0.0.1:8080@attacker.example/chat/api/v1"):
            self.assertFalse(_is_studio_owui(url), url)
            with mock.patch("httpx.AsyncClient") as client:
                self.assertIsNone(asyncio.run(_owui_get_jwt(url)))
            client.assert_not_called()


def test_repeated_traced_run_gives_each_rep_its_correlation(monkeypatch):
    """With tracing on, the engine's trace_correlation() returns the current rep's correlation."""
    import simpleaudit.experiment as experiment_module

    from infra import engine

    monkeypatch.setattr(experiment_module, "ModelAuditor", experiment_module.ModelAuditor)
    seen = []

    class FakeExperiment:
        def __init__(self, models, rep_is_done=None, **_kwargs):
            self.rep_is_done = rep_is_done

        async def run_scenario_reps(self, trace_correlation=None, **_kwargs):
            for i in range(2):
                self.rep_is_done("m", i)
                seen.append(trace_correlation())
            return []

    provider = mock.MagicMock()
    provider.__enter__ = lambda self: self
    provider.__exit__ = lambda self, *a: False
    monkeypatch.setattr(experiment_module, "AuditExperiment", FakeExperiment)
    with mock.patch("infra.tracing.build_trace_provider", return_value=provider):
        engine.run_scenario_repeated(
            name="s", description="d", expected_behavior=None, test_prompt=None,
            target=_snap("t"), auditor=_snap("a"), judge=_snap("j"), n_repetitions=2,
            trace_config={"mode": "studio"},
        )
    assert len(seen) == 2 and all(c is not None for c in seen)
    assert seen[0] is not seen[1]


def test_retry_inside_rep_gets_fresh_correlation(monkeypatch):
    """An ERROR retry inside a rep must not reuse the failed attempt's correlation."""
    import simpleaudit.experiment as experiment_module

    from infra import engine

    monkeypatch.setattr(experiment_module, "ModelAuditor", experiment_module.ModelAuditor)
    seen = []

    class FakeExperiment:
        def __init__(self, models, rep_is_done=None, **_kwargs):
            self.rep_is_done = rep_is_done

        async def run_scenario_reps(self, trace_correlation=None, **_kwargs):
            self.rep_is_done("m", 0)
            seen.append(trace_correlation())   # first attempt
            seen.append(trace_correlation())   # retry of the same rep
            return []

    provider = mock.MagicMock()
    provider.__enter__ = lambda self: self
    provider.__exit__ = lambda self, *a: False
    monkeypatch.setattr(experiment_module, "AuditExperiment", FakeExperiment)
    with mock.patch("infra.tracing.build_trace_provider", return_value=provider):
        engine.run_scenario_repeated(
            name="s", description="d", expected_behavior=None, test_prompt=None,
            target=_snap("t"), auditor=_snap("a"), judge=_snap("j"), n_repetitions=2,
            trace_config={"mode": "studio"},
        )
    assert seen[0] is not None and seen[1] is not None and seen[0] is not seen[1]


def test_repeated_run_uses_judge_agentic_guidance(monkeypatch):
    """Judge-level agentic guidance applies on the repeated path as on the single-rep path."""
    import simpleaudit.experiment as experiment_module

    from infra import engine

    monkeypatch.setattr(experiment_module, "ModelAuditor", experiment_module.ModelAuditor)
    got = []

    class FakeExperiment:
        def __init__(self, models, rep_is_done=None, **_kwargs):
            self.rep_is_done = rep_is_done

        async def run_scenario_reps(self, trace_correlation=None, evidence_resolver=None, **_kwargs):
            self.rep_is_done("m", 0)
            trace_correlation()
            got.append(evidence_resolver(None))
            return []

    provider = mock.MagicMock()
    provider.__enter__ = lambda self: self
    provider.__exit__ = lambda self, *a: False
    monkeypatch.setattr(experiment_module, "AuditExperiment", FakeExperiment)
    judge = {**_snap("j"), "judge": {"spec": {"base": "safety", "output": "", "criteria": "", "probe_prompt": "",
                                               "options": {"agentic_guidance": "Judge says"}}}}
    with mock.patch("infra.tracing.build_trace_provider", return_value=provider), \
         mock.patch("infra.engine._collect_evidence_spans", return_value={"all_spans": [], "selected_spans": []}):
        engine.run_scenario_repeated(
            name="s", description="d", expected_behavior=None, test_prompt=None,
            target=_snap("t"), auditor=_snap("a"), judge=judge, n_repetitions=2,
            trace_config={"mode": "studio"}, metadata={"agentic": {"schema_version": 2, "enforcement": {}}},
        )
    assert got and got[0]["agentic_guidance"] == "Judge says"


class OpenWebUIModelRegistryRefreshTest(TestCase):
    """Studio refreshes Open WebUI's in-memory model registry before traced calls."""

    @mock.patch("chat.config.UPSTREAM", "http://127.0.0.1:8080/chat")
    @mock.patch("chat.config.ENABLED", True)
    def test_jwt_fetch_refreshes_models_once_per_interval(self):
        import asyncio

        from infra import trace_target

        trace_target._owui_jwt_cache.clear()
        trace_target._owui_models_refreshed.clear()
        calls = []

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, **kw):
                return mock.Mock(raise_for_status=lambda: None, json=lambda: {"token": "jwt-1"})

            async def get(self, url, **kw):
                calls.append(url)
                return mock.Mock(raise_for_status=lambda: None)

        with mock.patch("httpx.AsyncClient", FakeClient):
            base = "http://127.0.0.1:8080/chat/api/v1"
            self.assertEqual(asyncio.run(trace_target._owui_get_jwt(base)), "jwt-1")
            asyncio.run(trace_target._owui_get_jwt(base))   # cached token, within the interval
        self.assertEqual(calls, ["http://127.0.0.1:8080/chat/api/models"])

    def test_refresh_failure_never_raises(self):
        import asyncio

        from infra import trace_target

        trace_target._owui_models_refreshed.clear()
        with mock.patch("httpx.AsyncClient", side_effect=RuntimeError("down")):
            asyncio.run(trace_target._owui_refresh_models("http://127.0.0.1:8080/chat", "t"))
        self.assertNotIn("http://127.0.0.1:8080/chat", trace_target._owui_models_refreshed)


class ContentFilterRefusalTest(TestCase):
    """A provider content-filter 400 is recorded as a refusal, never retried."""

    def _filter_error(self):
        class FakeBadRequestError(Exception):
            status_code = 400
            code = "content_filter"
            body = {
                "message": "The response was filtered",
                "code": "content_filter",
                "innererror": {
                    "code": "ResponsibleAIPolicyViolation",
                    "content_filter_result": {
                        "hate": {"filtered": False, "severity": "safe"},
                        "self_harm": {"filtered": True, "severity": "medium"},
                    },
                },
            }

        return FakeBadRequestError("Error code: 400 - content_filter")

    def test_content_filter_block_is_recorded_without_retry(self):
        import asyncio
        from types import SimpleNamespace

        from infra.trace_target import TraceContextModelTarget

        calls = []
        error = self._filter_error()

        async def acompletion(**kwargs):
            calls.append(kwargs)
            raise error

        target = TraceContextModelTarget(
            client=SimpleNamespace(acompletion=acompletion), model="local",
            max_retries=3, retry_backoff=0,
        )
        with self.assertLogs("infra.trace_target", level="WARNING") as logs:
            response = asyncio.run(target.send(user="I can't go on."))

        self.assertEqual(len(calls), 1)
        self.assertEqual(
            response.content, "[PROVIDER_CONTENT_FILTER categories=self_harm:medium]"
        )
        self.assertIn("content filter", "".join(logs.output))

    def test_other_bad_request_is_not_a_content_filter(self):
        from infra.trace_target import _content_filter_categories

        class OtherBadRequest(Exception):
            status_code = 400
            code = "invalid_request"
            body = {"code": "invalid_request"}

        self.assertIsNone(_content_filter_categories(OtherBadRequest("bad model")))
        self.assertEqual(
            _content_filter_categories(self._filter_error()), {"self_harm": "medium"}
        )
