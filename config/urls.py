"""Root URL configuration for SimpleAudit Studio."""
import os as _os

from django.conf import settings
from django.contrib import admin
from django.http import Http404
from django.shortcuts import redirect
from django.urls import include, path
from django.views.static import serve as _static_serve
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from accounts.views import healthz, readyz
from infra.health_api import health_panel_api
from infra.runs_table import PreferenceView, RunsBulkView, RunsDataView, RunsExportView
from infra.seo import LandingView, llms_txt, robots_txt, sitemap_xml
from infra.ui import (
    AdminView,
    AgentDeleteView,
    AgentDetailView,
    AgentResourcesView,
    AgentsView,
    AgentSyncView,
    AgentTestChatView,
    CompareView,
    ConnectionCheckView,
    ConnectionDeleteView,
    ConnectionsView,
    DashboardView,
    DiscoverModelsView,
    EmbeddingModelDetailView,
    EmbeddingModelSearchView,
    ExperimentAddRunsView,
    ExperimentDeleteView,
    ExperimentDetailView,
    ExperimentRemoveRunsView,
    ExperimentRenameView,
    ExperimentSetVisibilityView,
    ExperimentsView,
    HealthView,
    JudgeScriptView,
    LoginView,
    MonitorActionView,
    MonitorDetailView,
    MonitorsView,
    NewExperimentView,
    OTLPCredentialCreateView,
    OTLPCredentialRotateView,
    OTLPCredentialStatusView,
    OTLPCredentialTestView,
    OTLPCredentialToggleView,
    ProfileView,
    PublicExperimentsView,
    RegisterView,
    RunArchiveView,
    RunCalibrationLabelsCSVView,
    RunCalibrationView,
    RunCancelView,
    RunDetailView,
    RunExportView,
    RunRejudgeView,
    RunRenameView,
    RunResultLabelRemoveView,
    RunResultLabelView,
    RunResultReviewView,
    RunResultsFragmentView,
    RunResultView,
    RunReviewStartView,
    RunScriptView,
    ScenarioBulkDeleteView,
    ScenarioCreateView,
    ScenarioDeleteView,
    ScenarioDiffView,
    ScenarioDraftsView,
    ScenarioEditFormView,
    ScenarioEditView,
    ScenarioExportView,
    ScenarioImportView,
    ScenarioRevertView,
    ScenarioSetCreateView,
    ScenarioSetDeleteView,
    ScenarioSetRenameView,
    ScenarioSetSharedExpectationsView,
    ScenarioSetVersionDeleteView,
    ScenariosView,
    WorkOSLoginView,
    WorkOSVerifyView,
    WorkspacesView,
    auto_login_view,
    logout_view,
)
from infra.visualizer import (
    RunExportHtmlView,
    ScenarioViewerView,
    VisualizerAuthView,
    VisualizerFilesView,
    VisualizerImageView,
    VisualizerJsonView,
    VisualizerView,
)
from judges.views import JudgeDetailView, JudgePreviewView, JudgesView
from model_registry import otlp_config, otlp_views
from prompts.views import PromptDetailView, PromptsView

# --- Static file serving ---------------------------------------------------
# For the canonical Docker Compose self-hosted deployment Django serves its
# own static files (no reverse proxy needed). collectstatic runs at image
# build time (see Dockerfile). We use django.views.static.serve (not the
# staticfiles app's serve) because the latter refuses to serve when DEBUG=False.
_STATIC_ROOT = str(settings.STATIC_ROOT)


def _serve_static(request, path):
    response = _serve_static_file(request, path)
    # Assets are not content-hashed, so keep the cache short; Last-Modified
    # still lets the browser revalidate cheaply after it expires.
    if response.status_code in (200, 304):
        response.setdefault("Cache-Control", "public, max-age=300")
    return response


def _serve_static_file(request, path):
    """Serve from STATIC_ROOT, then source dirs, then finders.

    Order matters for resilience against stale Docker layer caches (a known
    HF Spaces issue): collectstatic runs at build time, so a freshly added
    asset can be missing from STATIC_ROOT even after a "rebuild" if the
    collectstatic layer was cached. Falling back to the source static dirs
    (which COPY . . always brings up to date) means new assets serve as soon
    as the app code layer is fresh, independent of collectstatic caching.
    """
    full_path = _os.path.join(_STATIC_ROOT, path)
    if _os.path.isfile(full_path):
        return _static_serve(request, path, document_root=_STATIC_ROOT)

    # Fall back to the configured source static dirs (e.g. <repo>/static).
    for source_dir in getattr(settings, "STATICFILES_DIRS", []):
        candidate = _os.path.join(str(source_dir), path)
        if _os.path.isfile(candidate):
            return _static_serve(request, path, document_root=str(source_dir))

    from django.contrib.staticfiles.finders import find

    found = find(path)
    if found:
        import posixpath

        return _static_serve(request, path, document_root=posixpath.dirname(found))
    raise Http404(f"Static file not found: {path}")


def _favicon(request):
    """Serve the favicon at /favicon.ico (browsers auto-request this path).

    The real icon is referenced via <link> in base.html, but browsers also probe
    /favicon.ico by default. We redirect to the SVG favicon so the tab icon loads
    even for clients that ignore <link> tags, avoiding a 404 in logs.
    """
    return redirect("static-serve", path="favicon.svg")


# --- URL patterns ----------------------------------------------------------
_landing_view = LandingView.as_view()
_dashboard_view = DashboardView.as_view()


def home_view(request, *args, **kwargs):
    """Signed in: the dashboard. Signed out: the public landing page."""
    if request.user.is_authenticated:
        return _dashboard_view(request, *args, **kwargs)
    return _landing_view(request, *args, **kwargs)


urlpatterns = [
    path("static/<path:path>", _serve_static, name="static-serve"),
    path("favicon.ico", _favicon, name="favicon"),
    path("admin/", admin.site.urls),
    path("healthz", healthz, name="healthz"),
    path("readyz", readyz, name="readyz"),
    # Technical SEO (public, no auth)
    path("sitemap.xml", sitemap_xml, name="sitemap"),
    path("robots.txt", robots_txt, name="robots"),
    path("llms.txt", llms_txt, name="llms"),
    # API
    path("api/health/", health_panel_api, name="health_panel_api"),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/auth/", include("accounts.auth_urls")),
    path("api/projects/", include("accounts.project_urls")),
    path("api/admin/", include("accounts.admin_urls")),
    path("api/", include("scenarios.urls")),
    path("api/", include("model_registry.urls")),
    path("api/", include("audits.urls")),
    # Shared OTLP ingestion endpoint (machine-to-machine, Basic/******
    # Only wired while the OTLP listener is on (SIMPLEAUDIT_OTLP); otherwise
    # these paths 404 so a deployment that doesn't want the listener exposes
    # no OTLP surface at all. See model_registry/otlp_config.py.
    # Public landing page (indexable, no auth) — the site's SEO surface
    # "/" is the dashboard when signed in and the public landing page otherwise.
    path("", home_view, name="dashboard"),
    path("landing/", LandingView.as_view(always_show=True), name="landing_page"),
    # Public experiment gallery — readable without login (the target of the
    # "See public experiments" buttons on / and /login/).
    path("public-experiments/", PublicExperimentsView.as_view(), name="public_experiments"),
    # UI (server-rendered CBVs)
    path("login/", LoginView.as_view(), name="login"),
    # Local one-liner demo only (404 unless MINIMAL_CONFIG): the CLI opens this
    # in the default browser with a single-use ?token=... to sign the user in.
    path("auto-login/", auto_login_view, name="auto_login"),
    path("register/", RegisterView.as_view(), name="register"),
    path("logout/", logout_view, name="logout"),
    path("auth/workos/login/", WorkOSLoginView.as_view(), name="workos_login"),
    path("auth/workos/verify/", WorkOSVerifyView.as_view(), name="workos_verify"),
    path("workspaces/", WorkspacesView.as_view(), name="workspaces"),
    path("admin-settings/", AdminView.as_view(), name="admin_settings"),
    path(
        "api/admin/embedding-models/search/",
        EmbeddingModelSearchView.as_view(),
        name="embedding_model_search",
    ),
    path(
        "api/admin/embedding-models/detail/",
        EmbeddingModelDetailView.as_view(),
        name="embedding_model_detail",
    ),
    path("profile/", ProfileView.as_view(), name="profile"),
    path("health/", HealthView.as_view(), name="health"),
    path("experiments/new/", NewExperimentView.as_view(), name="new_experiment"),
    path("experiments/", ExperimentsView.as_view(), name="experiments"),
    path("experiments/<int:experiment_id>/", ExperimentDetailView.as_view(), name="experiment_detail"),
    path("experiments/<int:experiment_id>/rename/", ExperimentRenameView.as_view(), name="experiment_rename"),
    path(
        "experiments/<int:experiment_id>/set-visibility/",
        ExperimentSetVisibilityView.as_view(),
        name="experiment_set_visibility",
    ),
    path("experiments/<int:experiment_id>/delete/", ExperimentDeleteView.as_view(), name="experiment_delete"),
    path("experiments/<int:experiment_id>/add-runs/", ExperimentAddRunsView.as_view(), name="experiment_add_runs"),
    path("experiments/<int:experiment_id>/remove-runs/", ExperimentRemoveRunsView.as_view(), name="experiment_remove_runs"),
    path("monitors/", MonitorsView.as_view(), name="monitors"),
    path("monitors/<int:monitor_id>/", MonitorDetailView.as_view(), name="monitor_detail"),
    path(
        "monitors/<int:monitor_id>/<str:action>/",
        MonitorActionView.as_view(),
        name="monitor_action",
    ),
    path("scenarios/", ScenariosView.as_view(), name="scenarios"),
    path("scenarios/set-create/", ScenarioSetCreateView.as_view(), name="scenario_set_create"),
    path("scenarios/set-rename/<int:set_id>/", ScenarioSetRenameView.as_view(), name="scenario_set_rename"),
    path("scenarios/set-delete/<int:set_id>/", ScenarioSetDeleteView.as_view(), name="scenario_set_delete"),
    path("scenarios/version-delete/<int:set_id>/", ScenarioSetVersionDeleteView.as_view(), name="scenario_version_delete"),
    path("scenarios/create/", ScenarioCreateView.as_view(), name="scenario_create"),
    path("scenarios/edit/<int:scenario_id>/", ScenarioEditView.as_view(), name="scenario_edit"),
    path("scenarios/edit-form/<int:item_id>/", ScenarioEditFormView.as_view(), name="scenario_edit_form"),
    path("scenarios/delete/<int:scenario_id>/", ScenarioDeleteView.as_view(), name="scenario_delete"),
    path("scenarios/bulk-delete/<int:set_id>/", ScenarioBulkDeleteView.as_view(), name="scenario_bulk_delete"),
    path("scenarios/revert/<int:set_id>/", ScenarioRevertView.as_view(), name="scenario_revert"),
    path("scenarios/shared/<int:set_id>/", ScenarioSetSharedExpectationsView.as_view(), name="scenario_set_shared"),
    path("scenarios/drafts/<int:set_id>/", ScenarioDraftsView.as_view(), name="scenario_drafts"),
    path("scenarios/diff/<int:set_id>/", ScenarioDiffView.as_view(), name="scenario_diff"),
    path("scenarios/<int:set_id>/export/", ScenarioExportView.as_view(), name="scenario_export"),
    path("scenarios/<int:set_id>/import/", ScenarioImportView.as_view(), name="scenario_import"),
    path("agents/", AgentsView.as_view(), name="agents"),
    path("agents/knowledge/", AgentResourcesView.as_view(), name="agents_knowledge"),
    path("agents/tools/", AgentResourcesView.as_view(), name="agents_tools"),
    path("agents/new/", AgentDetailView.as_view(), name="agent_new"),
    path("agents/sync/", AgentSyncView.as_view(), name="agent_sync"),
    path("agents/<int:agent_id>/", AgentDetailView.as_view(), name="agent_detail"),
    path("agents/<int:agent_id>/delete/", AgentDeleteView.as_view(), name="agent_delete"),
    path("agents/<int:agent_id>/test-chat/", AgentTestChatView.as_view(), name="agent_test_chat"),
    path("connections/", ConnectionsView.as_view(), name="connections"),
    path("connections/discover/", DiscoverModelsView.as_view(), name="models_discover"),
    path("connections/check/", ConnectionCheckView.as_view(), name="connection_check"),
    path("connections/<int:conn_id>/delete/", ConnectionDeleteView.as_view(), name="connection_delete"),
    path("connections/otlp-credential/", OTLPCredentialCreateView.as_view(), name="otlp_credential_create"),
    path("connections/otlp-credential/toggle/", OTLPCredentialToggleView.as_view(), name="otlp_credential_toggle"),
    path("connections/otlp-credential/rotate/", OTLPCredentialRotateView.as_view(), name="otlp_credential_rotate"),
    path("connections/otlp-credential/status/", OTLPCredentialStatusView.as_view(), name="otlp_credential_status"),
    path("connections/otlp-credential/test/", OTLPCredentialTestView.as_view(), name="otlp_credential_test"),
    path("judges/", JudgesView.as_view(), name="judges"),
    path("judges/new/", JudgeDetailView.as_view(), name="judge_new"),
    path("judges/preview/", JudgePreviewView.as_view(), name="judge_preview"),
    path("judges/<int:judge_id>/", JudgeDetailView.as_view(), name="judge_detail"),
    path("prompts/", PromptsView.as_view(), name="prompts"),
    path("prompts/new/", PromptDetailView.as_view(), name="prompt_new"),
    path("prompts/<int:prompt_id>/", PromptDetailView.as_view(), name="prompt_detail"),
    path("compare/", CompareView.as_view(), name="compare"),
    path("runs/<int:run_id>/", RunDetailView.as_view(), name="run_detail"),
    path("runs/<int:run_id>/cancel/", RunCancelView.as_view(), name="run_cancel"),
    path("runs/<int:run_id>/archive/", RunArchiveView.as_view(), name="run_archive"),
    path("runs/<int:run_id>/rename/", RunRenameView.as_view(), name="run_rename"),
    path("runs/<int:run_id>/rejudge/", RunRejudgeView.as_view(), name="run_rejudge"),
    path("runs/<int:run_id>/calibration/", RunCalibrationView.as_view(), name="run_calibration"),
    path("runs/<int:run_id>/calibration/labels.csv", RunCalibrationLabelsCSVView.as_view(), name="run_calibration_labels_csv"),
    path("runs/<int:run_id>/results/<int:result_id>/", RunResultView.as_view(), name="run_result"),
    path("runs/<int:run_id>/results/<int:result_id>/label/", RunResultLabelView.as_view(), name="run_result_label"),
    path(
        "runs/<int:run_id>/results/<int:result_id>/labels/<int:label_id>/remove/",
        RunResultLabelRemoveView.as_view(), name="run_result_label_remove",
    ),
    path("runs/<int:run_id>/review/", RunReviewStartView.as_view(), name="run_review"),
    path("runs/<int:run_id>/results/<int:result_id>/review/", RunResultReviewView.as_view(), name="run_result_review"),
    path("runs/<int:run_id>/export/", RunExportView.as_view(), name="run_export"),
    path("runs/<int:run_id>/export-html/", RunExportHtmlView.as_view(), name="run_export_html"),
    path("runs/<int:run_id>/script/", RunScriptView.as_view(), name="run_script"),
    path("judges/<int:judge_id>/script/", JudgeScriptView.as_view(), name="judge_script"),
    path("runs/<int:run_id>/results-fragment/", RunResultsFragmentView.as_view(), name="run_results_fragment"),
    path("runs/data/", RunsDataView.as_view(), name="runs_data"),
    path("runs/bulk/", RunsBulkView.as_view(), name="runs_bulk"),
    path("runs/export.csv", RunsExportView.as_view(), name="runs_export"),
    path("me/preferences/", PreferenceView.as_view(), name="preferences"),
    # Result visualizer — the absorbed SimpleAudit single-file HTML viewer.
    # The SPA pages and their file-tree/image APIs read a local results dir
    # (set via --results_dir); the drag-drop page is fully client-side.
    path("visualizer/", VisualizerView.as_view(), name="visualizer"),
    path("visualizer/upload/", ScenarioViewerView.as_view(), name="visualizer_upload"),
    # The visualizer SPA hardcodes "/api/*" in its fetch paths and prefixes them
    # with window.__VISUALIZER_API_BASE (set to "/api/visualizer"), so the full
    # URL is /api/visualizer/api/<endpoint>. Keep the routes in that shape.
    path("api/visualizer/api/auth/", VisualizerAuthView.as_view(), name="visualizer_auth"),
    path("api/visualizer/api/files/", VisualizerFilesView.as_view(), name="visualizer_files"),
    path("api/visualizer/api/json/<path:file_path>", VisualizerJsonView.as_view(), name="visualizer_json"),
    path("api/visualizer/api/image/", VisualizerImageView.as_view(), name="visualizer_image"),
]

# Optional Open WebUI module (the `chat` app). Open WebUI itself is served at
# /chat/ by Caddy (the subpath build); Studio owns /playground/ — the wrapper page with
# the model-picker bar — plus /chat/authz, the forward-auth endpoint Caddy
# calls. All 404 unless SIMPLEAUDIT_CHAT is set. See chat/config.py.
from chat import api_passthrough
from chat.views import authz as _chat_authz
from chat.views import css_mask as _chat_css_mask
from chat.views import loader_mask as _chat_loader_mask

urlpatterns += [
    path("playground/", include("chat.urls")),
    path("chat/authz", _chat_authz, name="chat_authz"),
    path("chat/css-mask", _chat_css_mask, name="chat_css_mask"),
    path("chat/loader-mask", _chat_loader_mask, name="chat_loader_mask"),
    # Studio's OpenAI-compatible model API (issue #24): external clients call
    # these with a personal API key (Authorization: Bearer sa_api_…). They live
    # under Studio's own routing — NOT /chat/* — so Caddy's forward-auth (which
    # bounces cookie-less requests to /login/) never sees them. All 404 unless
    # SIMPLEAUDIT_CHAT is set (checked inside each view).
    path("api/v1/models", api_passthrough.api_models, name="api-v1-models"),
    path("api/v1/chat/completions", api_passthrough.api_chat_completions, name="api-v1-chat-completions"),
    path("api/v1/keys/issue/", api_passthrough.issue_api_key, name="api-v1-key-issue"),
    path("api/v1/keys/revoke/", api_passthrough.revoke_api_key, name="api-v1-key-revoke"),
]

# OTLP listener (machine-to-machine span ingestion + credential management).
# Wired only while SIMPLEAUDIT_OTLP is on (the default); otherwise the
# /otlp/* and /api/otlp/* paths 404. See model_registry/otlp_config.py.
if otlp_config.ENABLED:
    urlpatterns += [
        path("otlp/v1/traces", otlp_views.otlp_traces, name="otlp-traces"),
        path("api/otlp/credentials/", otlp_views.list_credentials, name="otlp-credentials-list"),
        path("api/otlp/credentials/create/", otlp_views.create_credential, name="otlp-credentials-create"),
        path("api/otlp/credentials/<int:cred_id>/revoke/", otlp_views.revoke_credential, name="otlp-credentials-revoke"),
    ]

# Operator extensions (issue #83): embed pages and forward-auth for companion
# apps. Both 404 unless SIMPLEAUDIT_EXTENSIONS is set. See docs/extensions.md.
from infra import extension_views

urlpatterns += [
    path("x/<slug:slug>/", extension_views.embed_page, name="extension_embed"),
    path("ext/authz", extension_views.authz, name="extension_authz"),
]
