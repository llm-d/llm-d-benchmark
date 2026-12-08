"""Policy-driven artifact co-scrubber and HMAC pseudonymization primitives.

Provides a lightweight, pure-stdlib + PyYAML scrubbing engine shared across
``StackRecord``, ``MetricTimeSeries``, ``RequestLog``, and ``BenchmarkReport``.
Callers choose a built-in profile (``public`` or ``secrets-only``) or load a
custom YAML policy file; every emitted artifact stamps its
:class:`ScrubPolicyRef` so consumers can enforce their own ingest bar.
"""

from .scrubber import (
    ALIAS_HEX_CHARS,
    CANONICAL_SALT,
    DEFAULT_POLICY_PATH,
    IDENTIFIER_SCOPE,
    SECRETS_ONLY_POLICY_PATH,
    WITHHELD_KEY,
    WITHHELD_VALUE,
    AliasRegistry,
    ConfigMapUsage,
    IdentityMap,
    PolicyScrubber,
    Scrubber,
    ScrubPolicy,
    ScrubPolicyRef,
    ScrubProfile,
    ScrubStats,
    alias_marker,
    alias_scope,
    anonymize_run_bundle,
    find_config_flag_configmap_keys,
    find_env_configmap_keys,
    find_mounted_configmap_refs,
    generate_run_salt,
    is_configmap_mounted,
    is_withheld_token,
    parse_allowlisted_configmap_yaml,
    parse_structured_config_payload,
    pseudonymize,
    withheld_key,
    withheld_token,
)

__all__ = [
    "ALIAS_HEX_CHARS",
    "CANONICAL_SALT",
    "DEFAULT_POLICY_PATH",
    "IDENTIFIER_SCOPE",
    "SECRETS_ONLY_POLICY_PATH",
    "WITHHELD_KEY",
    "WITHHELD_VALUE",
    "AliasRegistry",
    "ConfigMapUsage",
    "IdentityMap",
    "PolicyScrubber",
    "ScrubPolicy",
    "ScrubPolicyRef",
    "ScrubProfile",
    "ScrubStats",
    "Scrubber",
    "alias_marker",
    "alias_scope",
    "anonymize_run_bundle",
    "find_config_flag_configmap_keys",
    "find_env_configmap_keys",
    "find_mounted_configmap_refs",
    "generate_run_salt",
    "is_configmap_mounted",
    "is_withheld_token",
    "parse_allowlisted_configmap_yaml",
    "parse_structured_config_payload",
    "pseudonymize",
    "withheld_key",
    "withheld_token",
]
