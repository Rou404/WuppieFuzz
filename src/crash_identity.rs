#![allow(dead_code)]
//TODO : Remove dead_code for next PR if possible

use crate::openapi::validate_response::ValidationErrorDiscriminants;
use clap::ValueEnum;
use serde::Serialize;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CrashKind {
    Http5xx,
    Validation(ValidationErrorDiscriminants),
    HttpResponseCrash,
    TransportTimeout,
    TransportConnectionError,
    TransportDecodeError,
    TransportUnknownError,
}

impl std::fmt::Display for CrashKind {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Http5xx => f.write_str("http_5xx"),
            Self::Validation(discriminant) => write!(f, "validation_{discriminant:?}"),
            Self::HttpResponseCrash => f.write_str("http_response_crash"),
            Self::TransportTimeout => f.write_str("transport_timeout"),
            Self::TransportConnectionError => f.write_str("transport_connection_error"),
            Self::TransportDecodeError => f.write_str("transport_decode_error"),
            Self::TransportUnknownError => f.write_str("transport_unknown_error"),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum ResponseClass {
    Json,
    Empty,
    Plaintext,
    Html,
    InvalidJson,
    BinaryOrUnknown,
    TransportTimeout,
    TransportConnectionError,
    TransportDecodeError,
    TransportUnknownError,
}

impl std::fmt::Display for ResponseClass {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let value = match self {
            Self::Json => "Json",
            Self::Empty => "Empty",
            Self::Plaintext => "Plaintext",
            Self::Html => "Html",
            Self::InvalidJson => "InvalidJson",
            Self::BinaryOrUnknown => "BinaryOrUnknown",
            Self::TransportTimeout => "TransportTimeout",
            Self::TransportConnectionError => "TransportConnectionError",
            Self::TransportDecodeError => "TransportDecodeError",
            Self::TransportUnknownError => "TransportUnknownError",
        };
        f.write_str(value)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum ObservedExitKind {
    Crash,
    Timeout,
}

impl std::fmt::Display for ObservedExitKind {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Crash => f.write_str("Crash"),
            Self::Timeout => f.write_str("Timeout"),
        }
    }
}

/// Selects which observed identity dimensions participate in crash clustering.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, ValueEnum)]
#[serde(rename_all = "kebab-case")]
pub enum ClusterKeyStrategy {
    /// Use every currently supported crash identity dimension.
    #[default]
    Full,
    /// Ignore the endpoint of the crashing request.
    WithoutEndpoint,
    /// Ignore the exact HTTP status code.
    WithoutHttpStatus,
    /// Ignore the normalized response body class.
    WithoutResponseClass,
    /// Use only exit kind, crash kind, and validation error discriminant.
    Core,
}

impl ClusterKeyStrategy {
    pub const fn included_fields(self) -> &'static [&'static str] {
        match self {
            Self::Full => &[
                "exit_kind",
                "crash_kind",
                "http_status",
                "validation_error_discriminant",
                "endpoint",
                "response_class",
            ],
            Self::WithoutEndpoint => &[
                "exit_kind",
                "crash_kind",
                "http_status",
                "validation_error_discriminant",
                "response_class",
            ],
            Self::WithoutHttpStatus => &[
                "exit_kind",
                "crash_kind",
                "validation_error_discriminant",
                "endpoint",
                "response_class",
            ],
            Self::WithoutResponseClass => &[
                "exit_kind",
                "crash_kind",
                "http_status",
                "validation_error_discriminant",
                "endpoint",
            ],
            Self::Core => &["exit_kind", "crash_kind", "validation_error_discriminant"],
        }
    }
}

/// Typed key used to order and group crash observations.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct CrashClusterKey {
    exit_kind: String,
    crash_kind: String,
    http_status: Option<u16>,
    validation_error_discriminant: Option<String>,
    endpoint: Option<String>,
    response_class: Option<ResponseClass>,
}

impl std::fmt::Display for CrashClusterKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "{}|{}|{}|{}|{}|{}",
            self.exit_kind,
            self.crash_kind,
            self.http_status.map(|s| s.to_string()).unwrap_or_default(),
            self.validation_error_discriminant.as_deref().unwrap_or(""),
            self.endpoint.as_deref().unwrap_or(""),
            self.response_class
                .map(|response_class| response_class.to_string())
                .unwrap_or_default(),
        )
    }
}

/// Coarse identity used to group crashes with similar characteristics.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CrashIdentity {
    pub exit_kind: ObservedExitKind,
    pub crash_kind: CrashKind,
    pub http_status: Option<u16>,
    pub validation_error_discriminant: Option<String>,
    pub endpoint: Option<String>,
    pub response_class: ResponseClass,
}

impl CrashIdentity {
    /// Returns the key used for crash clustering under `strategy`.
    pub fn cluster_key(&self, strategy: ClusterKeyStrategy) -> CrashClusterKey {
        CrashClusterKey {
            exit_kind: self.exit_kind.to_string(),
            crash_kind: self.crash_kind.to_string(),
            http_status: match strategy {
                ClusterKeyStrategy::Full
                | ClusterKeyStrategy::WithoutEndpoint
                | ClusterKeyStrategy::WithoutResponseClass => self.http_status,
                ClusterKeyStrategy::WithoutHttpStatus | ClusterKeyStrategy::Core => None,
            },
            validation_error_discriminant: self.validation_error_discriminant.clone(),
            endpoint: match strategy {
                ClusterKeyStrategy::Full
                | ClusterKeyStrategy::WithoutHttpStatus
                | ClusterKeyStrategy::WithoutResponseClass => self.endpoint.clone(),
                ClusterKeyStrategy::WithoutEndpoint | ClusterKeyStrategy::Core => None,
            },
            response_class: match strategy {
                ClusterKeyStrategy::Full
                | ClusterKeyStrategy::WithoutEndpoint
                | ClusterKeyStrategy::WithoutHttpStatus => Some(self.response_class),
                ClusterKeyStrategy::WithoutResponseClass | ClusterKeyStrategy::Core => None,
            },
        }
    }

    /// Returns whether `candidate` is close enough to this baseline identity
    /// to be accepted during minimization.
    pub fn compatible_with(&self, candidate: &CrashIdentity) -> bool {
        if candidate.exit_kind != self.exit_kind {
            return false;
        }
        if candidate.crash_kind != self.crash_kind {
            return false;
        }
        if candidate.response_class != self.response_class {
            return false;
        }
        if self.endpoint.is_some() && candidate.endpoint != self.endpoint {
            return false;
        }
        if self.http_status.is_some() && candidate.http_status != self.http_status {
            return false;
        }
        if self.validation_error_discriminant.is_some()
            && candidate.validation_error_discriminant != self.validation_error_discriminant
        {
            return false;
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn identity() -> CrashIdentity {
        CrashIdentity {
            exit_kind: ObservedExitKind::Crash,
            crash_kind: CrashKind::Http5xx,
            http_status: Some(500),
            validation_error_discriminant: None,
            endpoint: Some("POST /users".into()),
            response_class: ResponseClass::Json,
        }
    }

    #[test]
    fn cluster_key_is_stable_for_equal_identities() {
        assert_eq!(
            identity().cluster_key(ClusterKeyStrategy::Full),
            identity().cluster_key(ClusterKeyStrategy::Full)
        );
    }

    #[test]
    fn full_cluster_key_preserves_current_string_format() {
        assert_eq!(
            identity().cluster_key(ClusterKeyStrategy::Full).to_string(),
            "Crash|http_5xx|500||POST /users|Json"
        );
    }

    #[test]
    fn strategies_ablate_only_their_declared_dimensions() {
        let baseline = identity();

        let mut different_endpoint = identity();
        different_endpoint.endpoint = Some("GET /users".into());
        assert_ne!(
            baseline.cluster_key(ClusterKeyStrategy::Full),
            different_endpoint.cluster_key(ClusterKeyStrategy::Full)
        );
        assert_eq!(
            baseline.cluster_key(ClusterKeyStrategy::WithoutEndpoint),
            different_endpoint.cluster_key(ClusterKeyStrategy::WithoutEndpoint)
        );

        let mut different_status = identity();
        different_status.http_status = Some(502);
        assert_eq!(
            baseline.cluster_key(ClusterKeyStrategy::WithoutHttpStatus),
            different_status.cluster_key(ClusterKeyStrategy::WithoutHttpStatus)
        );

        let mut different_response_class = identity();
        different_response_class.response_class = ResponseClass::Html;
        assert_eq!(
            baseline.cluster_key(ClusterKeyStrategy::WithoutResponseClass),
            different_response_class.cluster_key(ClusterKeyStrategy::WithoutResponseClass)
        );

        let mut different_all = identity();
        different_all.endpoint = Some("GET /other".into());
        different_all.http_status = Some(503);
        different_all.response_class = ResponseClass::Plaintext;
        assert_eq!(
            baseline.cluster_key(ClusterKeyStrategy::Core),
            different_all.cluster_key(ClusterKeyStrategy::Core)
        );
    }

    #[test]
    fn compatible_with_accepts_same_identity() {
        let baseline = identity();
        let candidate = identity();
        assert!(baseline.compatible_with(&candidate));
    }

    #[test]
    fn compatible_with_rejects_different_crash_kind() {
        let baseline = identity();
        let mut candidate = identity();
        candidate.crash_kind = CrashKind::HttpResponseCrash;

        assert!(!baseline.compatible_with(&candidate));
    }

    #[test]
    fn compatible_with_tolerates_absent_baseline_optional_fields() {
        let mut baseline = identity();
        baseline.endpoint = None;
        baseline.http_status = None;

        let candidate = identity();

        assert!(baseline.compatible_with(&candidate));
    }

    #[test]
    fn compatible_with_rejects_missing_candidate_optional_field_when_baseline_has_it() {
        let baseline = identity();
        let mut candidate = identity();
        candidate.endpoint = None;

        assert!(!baseline.compatible_with(&candidate));
    }
}
