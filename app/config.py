"""Typed runtime settings loaded from environment, .env, then .env.example.

Defaults live in .env.example so deploy-time values have one editable source.
Configuration is read at startup; restart the process after changing .env.
"""
from __future__ import annotations

import json
import os
import re
from ipaddress import ip_address
from pathlib import Path
from string import Formatter
from typing import Literal, get_origin
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, model_validator

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_ENV_NAMES = {
    "embedding_force_hash": "DEEPSEARCH_EMBED_FORCE_HASH",
    "simple_reranker": "DEEPSEARCH_SIMPLE_RERANKER",
}
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ACCESS_ISSUER = re.compile(rf"https://{_DNS_LABEL}\.cloudflareaccess\.com")
_HTTPS_ORIGIN = re.compile(
    rf"https://(?:{_DNS_LABEL}(?:\.{_DNS_LABEL})*|\[[a-f0-9:.]+\])(?::[0-9]{{1,5}})?",
    re.ASCII | re.IGNORECASE,
)
_NGROK_EMAIL = re.compile(rf"[a-z0-9.!#$%&'+/=?^_`{{|}}~-]+@{_DNS_LABEL}(?:\.{_DNS_LABEL})+")


def _http_url(value: str, name: str, *, optional: bool = False) -> None:
    if optional and not value:
        return
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme in {"http", "https"} and parsed.hostname
                 and not parsed.username and not parsed.password)
        parsed.port  # Reject malformed ports.
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be an HTTP(S) URL without credentials")


def _template(value: str, name: str, placeholder: str) -> None:
    try:
        fields = [(field, spec, conversion) for _, field, spec, conversion
                  in Formatter().parse(value) if field is not None]
    except ValueError:
        raise ValueError(f"{name} contains an invalid template") from None
    if not fields or any(field != placeholder or spec or conversion
                         for field, spec, conversion in fields):
        raise ValueError(f"{name} must use only {{{placeholder}}} as a placeholder")


def _public_origin(value: str) -> str:
    message = "PUBLIC_ORIGIN must be an HTTPS origin with no path, query or fragment"
    if not _HTTPS_ORIGIN.fullmatch(value):
        raise ValueError(message)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError(message) from None
    if port == 0:
        raise ValueError(message)
    authority = parsed.netloc.lower()
    if port is not None:
        authority = authority.rsplit(":", 1)[0]
        if port != 443:
            authority = f"{authority}:{port}"
    return f"https://{authority}"


def _loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class Settings(BaseModel):
    """Validated configuration; explicit constructor arguments override file values."""

    model_config = ConfigDict(hide_input_in_errors=True, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def load_environment(cls, values):
        example = PROJECT_ROOT / ".env.example"
        if not example.is_file():
            raise ValueError("Missing .env.example in the project root")
        defaults = dotenv_values(example, interpolate=False)
        local = dotenv_values(PROJECT_ROOT / ".env", interpolate=False)
        resolved = dict(values)
        for name, field in cls.model_fields.items():
            if name in resolved:
                continue
            key = _ENV_NAMES.get(name, name.upper())
            raw = os.environ.get(key, local.get(key, defaults.get(key)))
            if raw is None:
                raise ValueError(f"Missing configuration: {key}")
            origin = get_origin(field.annotation)
            if origin in (list, dict):
                try:
                    if origin is list and not raw.lstrip().startswith("["):
                        raw = [item.strip() for item in raw.split(",") if item.strip()]
                    else:
                        raw = json.loads(raw)
                except (ValueError, TypeError):
                    raise ValueError(f"{key} must contain a valid JSON {'array' if origin is list else 'object'}") from None
            resolved[name] = raw
        return resolved

    # Server and browser / 服务与前端
    server_host: str = Field(min_length=1)
    server_port: int = Field(ge=1, le=65535)
    server_reload: bool
    log_level: Literal['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
    log_format: str = Field(min_length=1)
    cors_allow_origins: list[str]
    cors_allow_credentials: bool
    cors_allow_methods: list[str]
    cors_allow_headers: list[str]
    startup_auto_index: bool
    api_base_url: str
    chat_db_path: str = Field(min_length=1)
    chat_db_timeout: float = Field(gt=0)

    # Optional operator-only Opik tracing; content capture is explicitly opt-in.
    opik_enabled: bool
    opik_capture_content: bool
    opik_url_override: str
    opik_project_name: str = Field(min_length=1, max_length=150)
    opik_workspace: str
    opik_api_key: str = Field(repr=False)
    opik_outbox_path: str = Field(min_length=1)
    opik_export_timeout_seconds: float = Field(gt=0, le=15)
    opik_export_poll_seconds: float = Field(gt=0, le=60)
    opik_max_content_chars: int = Field(ge=256, le=100000)
    opik_max_pending_records: int = Field(ge=100, le=100000)

    # Optional public HTTPS deployment through Cloudflare Access or ngrok
    public_access_mode: Literal['local', 'cloudflare', 'ngrok']
    public_origin: str
    cloudflare_access_issuer: str
    cloudflare_access_audience: str
    ngrok_origin_secret: str = Field(repr=False)
    ngrok_allowed_emails: list[str]
    ngrok_authtoken: str = Field(repr=False)
    auth_mode: Literal['edge', 'password']
    auth_db_path: str = Field(min_length=1)
    auth_redis_url: str = Field(repr=False)
    auth_redis_managed: bool
    auth_redis_key_prefix: str = Field(pattern=r'^[A-Za-z0-9:_-]{1,100}$')
    auth_redis_timeout_seconds: float = Field(gt=0, le=30)
    auth_redis_max_connections: int = Field(ge=1, le=1000)
    auth_session_ttl_seconds: int = Field(ge=1, le=86400)
    auth_password_min_length: int = Field(ge=15, le=128)
    auth_password_max_length: int = Field(ge=64, le=1024)
    auth_argon2_memory_kib: int = Field(ge=19456, le=1048576)
    auth_argon2_time_cost: int = Field(ge=2, le=10)
    auth_argon2_parallelism: int = Field(ge=1, le=16)
    auth_password_max_concurrent: int = Field(ge=1, le=32)
    auth_login_window_seconds: int = Field(ge=1, le=86400)
    auth_login_account_attempts: int = Field(ge=1)
    auth_login_ip_attempts: int = Field(ge=1)
    auth_login_global_attempts: int = Field(ge=1)
    auth_login_max_body_bytes: int = Field(ge=256, le=65536)
    auth_captcha_length: int = Field(ge=4, le=8)
    auth_captcha_ttl_seconds: int = Field(ge=1, le=600)
    auth_captcha_window_seconds: int = Field(ge=1, le=3600)
    auth_captcha_ip_attempts: int = Field(ge=1, le=300)
    auth_captcha_global_attempts: int = Field(ge=1, le=3000)
    auth_captcha_render_concurrency: int = Field(ge=1, le=8)
    access_jwks_timeout_seconds: float = Field(gt=0)
    access_jwks_cache_seconds: float = Field(gt=0)
    public_user_data_dir: str = Field(min_length=1)
    public_request_db_path: str = Field(min_length=1)
    public_requests_per_minute: int = Field(gt=0)
    public_requests_per_day: int = Field(gt=0)
    public_global_requests_per_day: int = Field(gt=0)
    public_max_concurrent_runs: int = Field(gt=0)
    public_max_session_id_chars: int = Field(ge=32, le=256)
    public_max_session_title_chars: int = Field(ge=30, le=1000)
    public_max_query_chars: int = Field(gt=0)
    public_max_body_bytes: int = Field(gt=0)
    public_upload_max_files: int = Field(gt=0)
    public_upload_max_file_bytes: int = Field(gt=0)
    public_upload_max_total_bytes: int = Field(gt=0)
    public_user_storage_bytes: int = Field(gt=0)
    public_sse_heartbeat_seconds: float = Field(gt=0)
    cloudflare_tunnel_token_file: str

    # Models / 模型
    llm_provider: str = Field(min_length=1)
    llm_api_key: str = Field(repr=False)
    llm_base_url: str
    llm_model_name: str = Field(min_length=1)
    llm_temperature: float = Field(ge=0)
    llm_max_tokens: int = Field(gt=0)
    # Whole call (all attempts/backoff), further bounded by the Harness deadline.
    llm_request_timeout_seconds: float = Field(gt=0)
    llm_connect_timeout_seconds: float = Field(gt=0)
    llm_max_retries: int = Field(ge=0)
    llm_provider_base_urls: dict[str, str]
    embedding_model_name: str = Field(min_length=1)
    embedding_dim: int = Field(gt=0)
    embedding_batch_size: int = Field(gt=0)
    embedding_force_hash: bool
    reranker_model_name: str = Field(min_length=1)
    simple_reranker: bool
    reranker_top_n: int = Field(gt=0)

    # Documents and retrieval / 文档与检索
    docs_dir: str = Field(min_length=1)
    index_dir: str = Field(min_length=1)
    chunks_json_path: str
    faiss_index_path: str
    chunk_size: int = Field(gt=0)
    chunk_overlap: int = Field(ge=0)
    chunk_overlap_sentences: int = Field(ge=0)
    min_chunk_size: int = Field(gt=0)
    chunker_classifier: Literal['auto', 'rule', 'distilbert']
    classifier_model_dir: str = Field(min_length=1)
    classifier_cache_size: int = Field(ge=0)
    classifier_max_length: int = Field(gt=0)
    rag_top_k: int = Field(gt=0)
    hybrid_alpha: float = Field(ge=0, le=1)
    hybrid_top_k_bm25: int = Field(ge=0)
    hybrid_top_k_dense: int = Field(ge=0)
    hybrid_fusion_top_k: int = Field(gt=0)
    rag_score_threshold: float
    rag_max_docs: int = Field(gt=0)
    rag_score_gap_ratio: float = Field(ge=0, le=1)
    citation_excerpt_chars: int = Field(gt=0)

    # Agent and context / Agent 与上下文
    react_max_rounds: int = Field(gt=0)
    react_skill_files: list[str]
    # Intent routing / 意图识别
    intent_router_enabled: bool
    typesafe_api_key: str = Field(repr=False)
    typesafe_api_url: str
    typesafe_model: str = Field(min_length=1)
    typesafe_timeout_seconds: float = Field(gt=0)
    intent_history_messages: int = Field(ge=0, le=50)
    intent_history_chars: int = Field(gt=0)
    intent_skill_files: list[str]
    intent_route_instructions: str = Field(min_length=1)
    intent_team_definition: str = Field(min_length=1)
    intent_general_definition: str = Field(min_length=1)
    retrieval_routing_prompt: str = Field(min_length=1)
    retrieval_disabled_message: str = Field(min_length=1)
    structured_llm_timeout_seconds: float = Field(gt=0)
    structured_llm_max_tokens: int = Field(gt=0)
    workflow_parameter_prompt: str = Field(min_length=1)
    workflow_max_companies: int = Field(ge=1, le=10)
    workflow_max_searches: int = Field(ge=1, le=10)
    workflow_default_years: int = Field(ge=1, le=10)
    context_window_tokens: int = Field(gt=0)
    token_budget_history_ratio: float = Field(ge=0, le=1)
    tokenizer_model_name: str = Field(min_length=1)
    token_output_reserve_ratio: float = Field(gt=0, lt=1)
    token_query_overhead: int = Field(ge=0)
    history_recent_messages: int = Field(gt=0)
    history_summary_chars: int = Field(gt=0)

    # Memory / 记忆
    memory_context_ratio: float = Field(gt=0, lt=1)
    memory_compaction_trigger_ratio: float = Field(gt=0, lt=1)
    memory_compaction_target_ratio: float = Field(gt=0, lt=1)
    memory_recent_ratio: float = Field(gt=0, lt=1)
    memory_summary_ratio: float = Field(gt=0, lt=1)
    memory_compaction_input_ratio: float = Field(gt=0, lt=1)
    memory_compaction_max_passes: int = Field(ge=1, le=100)
    memory_fixed_reserve_ratio: float = Field(ge=0, lt=1)
    memory_tool_inline_ratio: float = Field(gt=0, lt=1)
    memory_lookup_ratio: float = Field(gt=0, lt=1)
    # Mandatory processing of returned retrieval evidence / 返回证据强制分批处理
    evidence_input_ratio: float = Field(gt=0, lt=1)
    evidence_max_batch_items: int = Field(ge=1, le=20)
    evidence_max_batches: int = Field(ge=1, le=100)
    evidence_refine_max_attempts: int = Field(ge=0, le=2)
    evidence_note_max_chars: int = Field(ge=1, le=2000)
    evidence_quote_max_chars: int = Field(ge=1, le=1000)
    evidence_reserve_calls: int = Field(ge=1, le=20)
    evidence_reserve_seconds: float = Field(gt=0)
    evidence_envelope_reserve_ratio: float = Field(gt=0, lt=1)
    evidence_system_prompt: str = Field(min_length=1)
    memory_history_page_size: int = Field(ge=1, le=100)
    memory_compaction_system_prompt: str = Field(min_length=1)
    memory_profile_extraction_ratio: float = Field(gt=0, lt=1)
    memory_profile_context_ratio: float = Field(gt=0, lt=1)
    memory_profile_max_candidates: int = Field(ge=1, le=20)
    memory_profile_system_prompt: str = Field(min_length=1)
    memory_archive_context_ratio: float = Field(gt=0, lt=1)
    memory_archive_search_limit: int = Field(ge=1, le=100)
    memory_archive_query_pattern: str = Field(min_length=1)
    memory_temporal_enabled: bool
    memory_time_blend: float = Field(ge=0, le=1)
    memory_direction_half_life_days: float = Field(gt=0)
    memory_archive_half_life_days: float = Field(gt=0)
    memory_legacy_half_life_days: float = Field(gt=0)
    memory_scope_idle_seconds: float = Field(gt=0)
    memory_historical_query_pattern: str = Field(min_length=1)
    # Canonical Wiki and background consolidation / Wiki 与后台沉淀
    memory_wiki_enabled: bool
    memory_wiki_root: str = Field(min_length=1)
    memory_wiki_index_path: str = Field(min_length=1)
    memory_auto_learning_enabled: bool
    memory_consolidation_turn_threshold: int = Field(ge=1, le=1000)
    memory_job_max_wait_seconds: float = Field(gt=0)
    memory_worker_poll_seconds: float = Field(gt=0)
    memory_job_lease_seconds: float = Field(gt=0)
    memory_job_max_attempts: int = Field(ge=1, le=20)
    memory_job_retry_seconds: list[int]
    memory_job_batch_limit: int = Field(ge=1, le=20)
    memory_worker_timeout_seconds: float = Field(gt=0)
    memory_model_name: str
    memory_model_context_window_tokens: int = Field(ge=0)
    memory_workflow_guidance_prompt: str = Field(min_length=1)
    memory_consolidation_system_prompt: str = Field(min_length=1)
    memory_consolidation_input_ratio: float = Field(gt=0, lt=1)
    memory_consolidation_output_ratio: float = Field(gt=0, lt=1)
    memory_consolidation_max_candidates: int = Field(ge=1, le=100)
    memory_inference_window_days: float = Field(gt=0)
    memory_inference_min_messages: int = Field(ge=2)
    memory_inference_min_tasks: int = Field(ge=2)
    memory_inference_support_ratio: float = Field(gt=0, le=1)
    memory_experience_min_outcomes: int = Field(ge=2)
    memory_ui_poll_seconds: float = Field(gt=0)
    redis_url: str
    short_term_max_rounds: int = Field(gt=0)
    short_term_keep_rounds: int = Field(ge=0)
    short_term_max_traces: int = Field(gt=0)
    short_term_context_traces: int = Field(ge=0)
    short_term_trace_summary_chars: int = Field(gt=0)
    short_term_key_prefix: str = Field(min_length=1)
    memory_index_dir: str = Field(min_length=1)
    memory_dedup_threshold: float = Field(ge=0, le=1)
    memory_recall_top_k: int = Field(gt=0)
    memory_recall_candidate_multiplier: int = Field(gt=0)
    memory_confidence_weight: float = Field(ge=0)
    memory_importance_weight: float = Field(ge=0)
    memory_recency_weight: float = Field(ge=0)
    memory_gate_threshold: int = Field(ge=0)
    memory_task_summary_chars: int = Field(gt=0)

    # Financial sources / 金融数据源
    edgar_user_agent: str = Field(repr=False)
    alphavantage_api_key: str = Field(repr=False)
    finance_docs_dir: str = Field(min_length=1)
    finance_state_path: str = Field(min_length=1)
    financial_cache_dir: str = Field(min_length=1)
    finance_tracked_tickers: list[str]
    finance_ingest_sources: list[str]
    edgar_forms: list[str]
    edgar_backfill_days: int = Field(ge=0)
    alphavantage_backfill_days: int = Field(ge=0)
    sec_cache_ttl_seconds: float = Field(ge=0)
    sec_min_request_interval_seconds: float = Field(ge=0)
    sec_request_timeout_seconds: float = Field(gt=0)
    sec_request_attempts: int = Field(ge=1)
    sec_retry_backoff_base_seconds: float = Field(ge=0)
    sec_max_inline_retry_seconds: float = Field(ge=0)
    sec_tickers_url: str
    sec_company_facts_url_template: str
    alphavantage_api_url: str
    alphavantage_request_interval_seconds: float = Field(ge=0)
    alphavantage_request_timeout_seconds: float = Field(gt=0)
    alphavantage_limit_per_ticker: int = Field(ge=1)
    financial_default_limit: int = Field(ge=1, le=10)
    financial_default_metrics: list[str]
    financial_calculation_default_metrics: list[str]

    # Harness execution limits / 运行边界
    team_enabled: bool
    team_skill_files: list[str]
    team_workflow_store_path: str = Field(min_length=1)
    team_workflow_version: str = Field(min_length=1)
    team_workflow_spec: dict[str, object]
    rsi_max_candidates: int = Field(ge=0, le=100)
    rsi_max_model_calls: int = Field(ge=1)
    rsi_max_operations: int = Field(ge=1)
    rsi_max_cost_ratio: float = Field(ge=1)
    rsi_min_call_reduction: float = Field(gt=0, le=1)
    team_max_parallel: int = Field(ge=1, le=3)
    team_peer_rounds: int = Field(ge=1, le=3)
    team_plan_attempts: int = Field(ge=1, le=2)
    team_synthesis_attempts: int = Field(ge=1, le=2)
    team_child_max_calls: int = Field(ge=4, le=64)
    team_reserved_calls: int = Field(ge=3, le=16)
    team_context_ratio: float = Field(gt=0, le=0.5)
    team_planner_prompt: str = Field(min_length=1)
    team_review_prompt: str = Field(min_length=1)
    team_followup_prompt: str = Field(min_length=1)
    team_answer_prompt: str = Field(min_length=1)
    team_synthesis_prompt: str = Field(min_length=1)
    team_synthesis_correction_prompt: str = Field(min_length=1)
    harness_max_calls: int = Field(ge=1)
    harness_run_timeout_seconds: float = Field(gt=0)
    harness_repair_max_rounds: int = Field(ge=0, le=3)
    harness_acceptance_input_ratio: float = Field(gt=0, lt=1)
    harness_acceptance_system_prompt: str = Field(min_length=1)
    harness_review_model: str = Field(min_length=1)
    harness_review_reasoning_effort: str
    harness_review_max_tokens: int = Field(gt=0)
    harness_review_timeout_seconds: float = Field(gt=0)

    # Durable task execution; secrets stay in this process, not Temporal history.
    execution_backend: Literal['inline', 'temporal']
    temporal_address: str = Field(min_length=1)
    temporal_namespace: str = Field(min_length=1)
    temporal_task_queue: str = Field(min_length=1)
    temporal_binary: str = Field(min_length=1)
    temporal_db_path: str = Field(min_length=1)
    temporal_ui_port: int = Field(ge=1024, le=65535)
    temporal_worker_concurrency: int = Field(ge=1, le=8)
    temporal_activity_max_attempts: int = Field(ge=1, le=5)
    temporal_retry_initial_seconds: float = Field(gt=0)
    temporal_retry_max_seconds: float = Field(gt=0)
    temporal_retry_backoff: float = Field(ge=1, le=5)
    temporal_heartbeat_interval_seconds: float = Field(gt=0)
    temporal_heartbeat_timeout_seconds: float = Field(gt=0)
    temporal_activity_grace_seconds: float = Field(gt=0)
    temporal_wait_retry_seconds: float = Field(gt=0)
    temporal_max_manual_resumes: int = Field(ge=0, le=10)
    temporal_workflow_timeout_seconds: float = Field(gt=0)
    temporal_payload_max_bytes: int = Field(ge=1024, le=65536)
    temporal_metadata_timeout_seconds: float = Field(gt=0)
    temporal_poll_seconds: float = Field(ge=0.1, le=30)
    temporal_chat_wait_seconds: float = Field(gt=0)

    # Fixed-function Docker sandbox / 固定工具的 Docker 执行边界
    sandbox_docker_binary: str = Field(min_length=1)
    sandbox_docker_host: str = Field(pattern=r'^unix:///[^\r\n\x00]+$')
    sandbox_image: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_./:@-]+$')
    sandbox_cpu_limit: float = Field(gt=0, le=8)
    sandbox_memory_mb: int = Field(ge=128, le=8192)
    sandbox_pids_limit: int = Field(ge=16, le=512)
    sandbox_tmp_mb: int = Field(ge=1, le=512)
    sandbox_max_concurrent: int = Field(ge=1, le=16)
    sandbox_calc_timeout_seconds: float = Field(gt=0, le=300)
    sandbox_pdf_timeout_seconds: float = Field(gt=0, le=300)
    sandbox_input_max_mb: int = Field(ge=1, le=32)
    sandbox_output_max_mb: int = Field(ge=1, le=32)

    # PDF export / PDF 导出
    pdf_exports_dir: str = Field(min_length=1)
    pdf_font_name: str = Field(min_length=1)

    # Prompts / 提示词（保留输出标签和模板占位符）
    react_system_prompt: str = Field(min_length=1)
    rag_system_prompt: str = Field(min_length=1)
    chat_only_system_prompt: str = Field(min_length=1)
    memory_extract_system_prompt: str = Field(min_length=1)
    memory_extract_user_template: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_runtime(self):
        if self.public_access_mode != "local":
            self.public_origin = _public_origin(self.public_origin)
            if self.api_base_url:
                raise ValueError("API_BASE_URL must be empty in public mode")
            if not _loopback_host(self.server_host):
                raise ValueError("SERVER_HOST must be a loopback address in public mode")
            if self.server_reload:
                raise ValueError("SERVER_RELOAD must be false in public mode")
        if self.public_access_mode == "cloudflare":
            if not _ACCESS_ISSUER.fullmatch(self.cloudflare_access_issuer):
                raise ValueError("CLOUDFLARE_ACCESS_ISSUER must be https://<team>.cloudflareaccess.com")
            if not self.cloudflare_access_audience.strip():
                raise ValueError("CLOUDFLARE_ACCESS_AUDIENCE is required in cloudflare mode")
        if self.public_access_mode == "ngrok":
            secret = self.ngrok_origin_secret
            if len(secret) < 32 or any(not 33 <= ord(char) <= 126 or char == "," for char in secret):
                raise ValueError("NGROK_ORIGIN_SECRET must contain at least 32 visible ASCII characters without commas")
            emails = [email.strip().lower() for email in self.ngrok_allowed_emails]
            if self.auth_mode == "edge" and (not emails or any(len(email) > 254 or not _NGROK_EMAIL.fullmatch(email) for email in emails)):
                raise ValueError("NGROK_ALLOWED_EMAILS must contain explicit email addresses in ngrok mode")
            self.ngrok_allowed_emails = list(dict.fromkeys(emails))
        if self.auth_mode == "password":
            if self.public_access_mode != "ngrok":
                raise ValueError("AUTH_MODE=password requires PUBLIC_ACCESS_MODE=ngrok")
            if self.auth_password_min_length > self.auth_password_max_length:
                raise ValueError("AUTH_PASSWORD_MIN_LENGTH must not exceed AUTH_PASSWORD_MAX_LENGTH")
            try:
                redis = urlsplit(self.auth_redis_url)
                port = redis.port or 6379
                valid = (redis.scheme in {"redis", "rediss"} and redis.hostname
                         and 0 < port <= 65535 and not redis.query and not redis.fragment
                         and re.fullmatch(r'/[0-9]+', redis.path))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("AUTH_REDIS_URL must be a Redis URL with a database number and no query or fragment")
            if self.auth_redis_managed:
                if redis.scheme != "redis" or redis.hostname != "127.0.0.1" or redis.username or redis.password:
                    raise ValueError("Managed AUTH_REDIS_URL must use redis://127.0.0.1:port/db without credentials")
            elif redis.scheme != "rediss" and not _loopback_host(redis.hostname):
                raise ValueError("Remote AUTH_REDIS_URL must use rediss:// for TLS")
        try:
            re.compile(self.memory_historical_query_pattern)
        except re.error:
            raise ValueError("MEMORY_HISTORICAL_QUERY_PATTERN must be a valid regular expression") from None
        if self.execution_backend == 'temporal' and not self.memory_wiki_enabled:
            raise ValueError('EXECUTION_BACKEND=temporal requires MEMORY_WIKI_ENABLED=true for durable memory recovery')
        if self.temporal_heartbeat_interval_seconds >= self.temporal_heartbeat_timeout_seconds:
            raise ValueError('Temporal heartbeat interval must be below its timeout')
        if self.temporal_retry_initial_seconds > self.temporal_retry_max_seconds:
            raise ValueError('Temporal initial retry delay must not exceed maximum delay')
        if self.chunk_overlap >= self.chunk_size or self.min_chunk_size > self.chunk_size:
            raise ValueError("CHUNK_OVERLAP must be smaller than CHUNK_SIZE; MIN_CHUNK_SIZE must not exceed CHUNK_SIZE")
        if self.short_term_keep_rounds > self.short_term_max_rounds:
            raise ValueError("SHORT_TERM_KEEP_ROUNDS must not exceed SHORT_TERM_MAX_ROUNDS")
        if max(self.llm_max_tokens, self.structured_llm_max_tokens) >= self.context_window_tokens:
            raise ValueError("LLM_MAX_TOKENS and STRUCTURED_LLM_MAX_TOKENS must be smaller than CONTEXT_WINDOW_TOKENS")
        if self.token_output_reserve_ratio + self.memory_fixed_reserve_ratio >= 1:
            raise ValueError("Output and fixed reserve ratios must leave input space")
        if not self.memory_recent_ratio < self.memory_compaction_target_ratio < self.memory_compaction_trigger_ratio:
            raise ValueError("MEMORY_RECENT_RATIO < MEMORY_COMPACTION_TARGET_RATIO < MEMORY_COMPACTION_TRIGGER_RATIO is required")
        if self.memory_summary_ratio + self.memory_recent_ratio >= self.memory_compaction_target_ratio:
            raise ValueError("MEMORY_SUMMARY_RATIO + MEMORY_RECENT_RATIO must be smaller than MEMORY_COMPACTION_TARGET_RATIO")
        if self.memory_lookup_ratio > self.memory_tool_inline_ratio:
            raise ValueError("MEMORY_LOOKUP_RATIO must not exceed MEMORY_TOOL_INLINE_RATIO")
        if self.memory_confidence_weight + self.memory_importance_weight + self.memory_recency_weight <= 0:
            raise ValueError("At least one MEMORY_*_WEIGHT must be positive")
        for name in ("llm_base_url", "api_base_url"):
            value = getattr(self, name)
            if name == "api_base_url" and value.startswith("/") and not value.startswith("//"):
                continue
            _http_url(value, name.upper(), optional=True)
        for value in self.llm_provider_base_urls.values():
            _http_url(value, "LLM_PROVIDER_BASE_URLS")
        _http_url(self.typesafe_api_url, "TYPESAFE_API_URL")
        _http_url(self.opik_url_override, 'OPIK_URL_OVERRIDE')
        if urlsplit(self.typesafe_api_url).scheme != "https":
            raise ValueError("TYPESAFE_API_URL must use HTTPS")
        if not self.intent_skill_files or len(self.intent_skill_files) != len(set(self.intent_skill_files)):
            raise ValueError("INTENT_SKILL_FILES must contain unique skill paths")
        for name in ("sec_tickers_url", "sec_company_facts_url_template", "alphavantage_api_url"):
            _http_url(getattr(self, name), name.upper())
        _template(self.sec_company_facts_url_template, "SEC_COMPANY_FACTS_URL_TEMPLATE", "cik")
        _template(self.memory_extract_user_template, "MEMORY_EXTRACT_USER_TEMPLATE", "conversation")
        if not self.finance_ingest_sources or set(self.finance_ingest_sources) - {"edgar", "av"}:
            raise ValueError("FINANCE_INGEST_SOURCES must contain edgar and/or av")
        fact_names = {"revenue", "net_income", "assets", "equity", "cash", "operating_cash_flow"}
        metric_names = {"revenue_growth_yoy", "net_income_growth_yoy", "net_margin", "operating_cash_flow_margin"}
        if not self.financial_default_metrics or set(self.financial_default_metrics) - fact_names:
            raise ValueError("FINANCIAL_DEFAULT_METRICS contains an unsupported financial fact")
        if not self.financial_calculation_default_metrics or set(self.financial_calculation_default_metrics) - metric_names:
            raise ValueError("FINANCIAL_CALCULATION_DEFAULT_METRICS contains an unsupported metric")
        for name in ("financial_default_metrics", "financial_calculation_default_metrics"):
            items = getattr(self, name)
            if len(items) != len(set(items)):
                raise ValueError(f"{name.upper()} must not contain duplicates")
        for name in ("edgar_forms", "finance_tracked_tickers"):
            if not getattr(self, name):
                raise ValueError(f"{name.upper()} must not be empty")
        self.chunks_json_path = self.chunks_json_path or str(Path(self.index_dir) / "chunks.json")
        self.faiss_index_path = self.faiss_index_path or str(Path(self.index_dir) / "faiss.index")
        classifier_dir = Path(self.classifier_model_dir).expanduser()
        if not classifier_dir.is_absolute():
            classifier_dir = PROJECT_ROOT / classifier_dir
        self.classifier_model_dir = str(classifier_dir)
        return self

    def ensure_data_dirs(self) -> None:
        Path(self.docs_dir).mkdir(parents=True, exist_ok=True)
        Path(self.index_dir).mkdir(parents=True, exist_ok=True)
        Path(self.chunks_json_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.faiss_index_path).parent.mkdir(parents=True, exist_ok=True)

    def ensure_finance_dirs(self) -> None:
        Path(self.finance_docs_dir).mkdir(parents=True, exist_ok=True)
        (Path(self.finance_docs_dir) / "edgar").mkdir(parents=True, exist_ok=True)
        (Path(self.finance_docs_dir) / "alphavantage").mkdir(parents=True, exist_ok=True)


settings = Settings()
