//! Crash deduplication command entry point.

use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
};

use anyhow::{Context, Result, anyhow};
use libafl::inputs::Input;
use serde::Serialize;
use walkdir::WalkDir;

use crate::{
    configuration::{Configuration, MinimizationMode, ReplayOrder},
    crash_identity::{ClusterKeyStrategy, CrashClusterKey, CrashIdentity},
    crash_replay::{ObservedCrash, ReplayOutcome, replay_input},
    input::OpenApiInput,
    minimizer::{
        MinimizationReport, MinimizationResult, MinimizationStatus, failed, minimize_with,
    },
    openapi::parse_api_spec,
};

const DEDUP_PROGRESS_INTERVAL: usize = 100;
const MINIMIZATION_PROGRESS_INTERVAL: usize = 100;

/// Deduplicates crash files from `crash_directory` into `output_directory`.
pub fn dedup_crashes(
    crash_directory: &Path,
    output_directory: &Path,
    force: bool,
    minimize: Option<MinimizationMode>,
    replay_order: ReplayOrder,
    cluster_key_strategy: ClusterKeyStrategy,
) -> Result<()> {
    let output_directory = prepare_output_directory(crash_directory, output_directory, force)?;
    let config = Configuration::get().map_err(anyhow::Error::msg)?;
    crate::setup_logging(config);

    let api = parse_api_spec(config)?;
    let crash_files = get_crash_files(crash_directory, replay_order)?;
    let mut clusters = BTreeMap::new();
    let mut non_reproducible = Vec::new();
    let mut skipped = Vec::new();

    for (index, crash_file) in crash_files.iter().enumerate() {
        let source_path = relative_string(crash_directory, crash_file);
        match OpenApiInput::from_file(crash_file) {
            Ok(input) => match replay_input(&input, &api, config) {
                Ok(ReplayOutcome::Crash(observed_crash)) => match fs::metadata(crash_file) {
                    Ok(metadata) => {
                        add_observed_crash_to_clusters(
                            &mut clusters,
                            crash_file,
                            source_path,
                            metadata.len(),
                            observed_crash,
                            cluster_key_strategy,
                        );
                    }
                    Err(error) => {
                        skipped.push(CrashFileResult {
                            path: source_path,
                            reason: format!("Could not read crash input metadata: {error}"),
                        });
                    }
                },
                Ok(ReplayOutcome::Completed) => {
                    non_reproducible.push(CrashFileResult {
                        path: source_path,
                        reason: String::from("Replay did not reproduce a crash"),
                    });
                }
                Ok(ReplayOutcome::Stopped(reason)) => {
                    non_reproducible.push(CrashFileResult {
                        path: source_path,
                        reason: format!("Replay stopped: {reason}"),
                    });
                }
                Err(error) => {
                    skipped.push(CrashFileResult {
                        path: source_path,
                        reason: format!("Could not replay crash input: {error}"),
                    });
                }
            },
            Err(error) => {
                skipped.push(CrashFileResult {
                    path: source_path,
                    reason: format!("Could not read crash input: {error}"),
                });
            }
        };

        log_progress(
            index + 1,
            crash_files.len(),
            clusters.len(),
            non_reproducible.len(),
            skipped.len(),
        );
    }

    write_minimized_outputs(
        crash_directory,
        &output_directory,
        &mut clusters,
        &api,
        config,
        minimize,
        cluster_key_strategy,
    )?;

    let report = DedupReport::new(
        crash_files.len(),
        clusters,
        non_reproducible,
        skipped,
        cluster_key_strategy,
    );
    write_report(&output_directory, &report)?;
    log_summary(&report.summary, &output_directory);
    Ok(())
}

#[derive(Debug, Serialize)]
struct DedupReport {
    cluster_key_strategy: ClusterKeyStrategy,
    included_key_fields: &'static [&'static str],
    summary: DedupSummary,
    clusters: Vec<CrashCluster>,
    non_reproducible: Vec<CrashFileResult>,
    skipped: Vec<CrashFileResult>,
}

impl DedupReport {
    fn new(
        total_files: usize,
        clusters: BTreeMap<CrashClusterKey, CrashCluster>,
        non_reproducible: Vec<CrashFileResult>,
        skipped: Vec<CrashFileResult>,
        cluster_key_strategy: ClusterKeyStrategy,
    ) -> Self {
        let clusters: Vec<_> = clusters.into_values().collect();
        let reproduced = clusters.iter().map(|cluster| cluster.member_count).sum();
        let unique_clusters = clusters.len();
        let minimization = minimization_summary(&clusters);
        Self {
            cluster_key_strategy,
            included_key_fields: cluster_key_strategy.included_fields(),
            summary: DedupSummary {
                total_files,
                reproduced,
                unique_clusters,
                non_reproducible: non_reproducible.len(),
                skipped: skipped.len(),
                minimization,
            },
            clusters,
            non_reproducible,
            skipped,
        }
    }
}

#[derive(Debug, Serialize)]
struct DedupSummary {
    total_files: usize,
    reproduced: usize,
    unique_clusters: usize,
    non_reproducible: usize,
    skipped: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    minimization: Option<MinimizationSummary>,
}

#[derive(Debug, Serialize)]
struct MinimizationSummary {
    minimized: usize,
    unchanged: usize,
    failed: usize,
}

#[derive(Debug, Serialize)]
struct ClusterMinimizationReport {
    mode: MinimizationMode,
    files: BTreeMap<String, MinimizationReport>,
}

#[derive(Debug, Serialize)]
struct CrashCluster {
    key: String,
    #[serde(skip)]
    cluster_key: CrashClusterKey,
    #[serde(skip)]
    representative_source: PathBuf,
    #[serde(skip)]
    representative_size: u64,
    representative: String,
    members: Vec<String>,
    member_count: usize,
    oracle_crash_ids: Vec<String>,
    oracle_crash_id_counts: BTreeMap<String, usize>,
    oracle_mixed: bool,
    representative_crashing_request_index: usize,
    identity: SerializableCrashIdentity,
    #[serde(skip_serializing_if = "Option::is_none")]
    minimization: Option<ClusterMinimizationReport>,
}

#[derive(Debug, Serialize)]
struct SerializableCrashIdentity {
    exit_kind: String,
    crash_kind: String,
    http_status: Option<u16>,
    validation_error_discriminant: Option<String>,
    endpoint: Option<String>,
    response_class: String,
}

impl From<&CrashIdentity> for SerializableCrashIdentity {
    fn from(identity: &CrashIdentity) -> Self {
        Self {
            exit_kind: identity.exit_kind.to_string(),
            crash_kind: identity.crash_kind.to_string(),
            http_status: identity.http_status,
            validation_error_discriminant: identity.validation_error_discriminant.clone(),
            endpoint: identity.endpoint.clone(),
            response_class: identity.response_class.to_string(),
        }
    }
}

#[derive(Debug, Serialize)]
struct CrashFileResult {
    path: String,
    reason: String,
}

fn prepare_output_directory(
    crash_directory: &Path,
    output_directory: &Path,
    force: bool,
) -> Result<PathBuf> {
    ensure_crash_directory(crash_directory)?;

    let crash_directory = std::path::absolute(crash_directory)?;
    let output_directory = std::path::absolute(output_directory)?;
    if output_directory.starts_with(&crash_directory) {
        return Err(anyhow!(
            "Output directory {} must not be inside or equal to crash directory {} because crash collection is recursive",
            output_directory.display(),
            crash_directory.display()
        ));
    }
    if output_directory.exists() && !output_directory.is_dir() {
        return Err(anyhow!(
            "Output path {} exists but is not a directory",
            output_directory.display()
        ));
    }
    if output_directory.exists() && !force && !is_empty_directory(&output_directory)? {
        return Err(anyhow!(
            "Output directory {} already exists and is not empty; use --force to overwrite previous dedup output",
            output_directory.display()
        ));
    }

    fs::create_dir_all(&output_directory)?;
    if force {
        remove_if_exists(&output_directory.join("clusters.json"))?;
        remove_if_exists(&output_directory.join("unique"))?;
        remove_if_exists(&output_directory.join("minimized"))?;
    }

    Ok(output_directory)
}

fn is_empty_directory(directory: &Path) -> Result<bool> {
    let mut entries = fs::read_dir(directory)?;
    Ok(entries.next().transpose()?.is_none())
}

fn remove_if_exists(path: &Path) -> Result<()> {
    if path.is_dir() {
        fs::remove_dir_all(path)?;
    } else if path.exists() {
        fs::remove_file(path)?;
    }
    Ok(())
}

fn get_crash_files(crash_directory: &Path, replay_order: ReplayOrder) -> Result<Vec<PathBuf>> {
    ensure_crash_directory(crash_directory)?;

    let mut files = Vec::new();
    for entry in WalkDir::new(crash_directory).min_depth(1) {
        let entry = entry.with_context(|| {
            format!(
                "Walking crash directory {}",
                crash_directory.to_string_lossy()
            )
        })?;

        if entry.file_type().is_file() && is_crash_input_file(entry.path()) {
            files.push(entry.path().to_path_buf());
        }
    }

    files.sort();
    if replay_order == ReplayOrder::Reverse {
        files.reverse();
    }
    Ok(files)
}

fn ensure_crash_directory(crash_directory: &Path) -> Result<()> {
    if !crash_directory.exists() {
        return Err(anyhow!(
            "Crash directory {} does not exist",
            crash_directory.display()
        ));
    }
    if !crash_directory.is_dir() {
        return Err(anyhow!(
            "Crash path {} is not a directory",
            crash_directory.display()
        ));
    }

    Ok(())
}

fn is_crash_input_file(path: &Path) -> bool {
    let Some(file_name) = path.file_name().and_then(|file_name| file_name.to_str()) else {
        return false;
    };

    !file_name.starts_with('.') && !file_name.ends_with(".metadata")
}

fn add_observed_crash_to_clusters(
    clusters: &mut BTreeMap<CrashClusterKey, CrashCluster>,
    source_file: &Path,
    source_path: String,
    source_size: u64,
    observed_crash: ObservedCrash,
    cluster_key_strategy: ClusterKeyStrategy,
) {
    let key = observed_crash.identity.cluster_key(cluster_key_strategy);
    match clusters.get_mut(&key) {
        Some(cluster) => {
            cluster.members.push(source_path.clone());
            cluster.member_count = cluster.members.len();
            record_oracle_crash_id(cluster, observed_crash.oracle_crash_id.as_deref());
            if source_size < cluster.representative_size {
                cluster.representative_source = source_file.to_path_buf();
                cluster.representative_size = source_size;
                cluster.representative = source_path;
                cluster.representative_crashing_request_index =
                    observed_crash.crashing_request_index;
            }
        }
        None => {
            let mut cluster = CrashCluster {
                key: key.to_string(),
                cluster_key: key.clone(),
                representative_source: source_file.to_path_buf(),
                representative_size: source_size,
                representative: source_path.clone(),
                members: vec![source_path],
                member_count: 1,
                oracle_crash_ids: Vec::new(),
                oracle_crash_id_counts: BTreeMap::new(),
                oracle_mixed: false,
                representative_crashing_request_index: observed_crash.crashing_request_index,
                identity: SerializableCrashIdentity::from(&observed_crash.identity),
                minimization: None,
            };
            record_oracle_crash_id(&mut cluster, observed_crash.oracle_crash_id.as_deref());
            clusters.insert(key, cluster);
        }
    }
}

fn record_oracle_crash_id(cluster: &mut CrashCluster, oracle_crash_id: Option<&str>) {
    let Some(oracle_crash_id) = oracle_crash_id
        .map(str::trim)
        .filter(|oracle_crash_id| !oracle_crash_id.is_empty())
    else {
        return;
    };

    *cluster
        .oracle_crash_id_counts
        .entry(oracle_crash_id.to_owned())
        .or_insert(0) += 1;
    cluster.oracle_crash_ids = cluster.oracle_crash_id_counts.keys().cloned().collect();
    cluster.oracle_mixed = cluster.oracle_crash_id_counts.len() > 1;
}

fn write_minimized_outputs(
    crash_directory: &Path,
    output_directory: &Path,
    clusters: &mut BTreeMap<CrashClusterKey, CrashCluster>,
    api: &crate::openapi::spec::Spec,
    config: &Configuration,
    mode: Option<MinimizationMode>,
    cluster_key_strategy: ClusterKeyStrategy,
) -> Result<()> {
    let Some(mode) = mode else {
        return copy_unique_representatives(output_directory, clusters);
    };

    let unique_directory = output_directory.join("unique");
    fs::create_dir_all(&unique_directory).with_context(|| {
        format!(
            "Creating dedup unique crash directory {}",
            unique_directory.display()
        )
    })?;

    let total = match mode {
        MinimizationMode::Representative => clusters.len(),
        MinimizationMode::All => clusters.values().map(|cluster| cluster.members.len()).sum(),
    };
    let mut processed = 0;
    log::info!("Starting crash minimization ({mode:?}): {total} files");

    for (index, cluster) in clusters.values_mut().enumerate() {
        let unique_destination =
            unique_directory.join(unique_file_name(index, &cluster.representative_source));
        let representative_member = cluster.representative.clone();
        let mut files = BTreeMap::new();

        match mode {
            MinimizationMode::Representative => {
                let mut result = minimize_source(
                    &cluster.representative_source,
                    &cluster.cluster_key,
                    cluster_key_strategy,
                    api,
                    config,
                );
                write_minimization_output(
                    &cluster.representative_source,
                    &unique_destination,
                    &mut result,
                )?;
                if let Some(crashing_request_index) = result.crashing_request_index {
                    cluster.representative_crashing_request_index = crashing_request_index;
                }
                result.report.output = Some(relative_string(output_directory, &unique_destination));
                files.insert(representative_member, result.report);
                processed += 1;
                log_minimization_progress(processed, total);
            }
            MinimizationMode::All => {
                let minimized_directory = output_directory.join("minimized");
                let mut representative_output = None;
                let mut representative_crashing_request_index = None;

                for member in &cluster.members {
                    let source = crash_directory.join(member);
                    let destination = minimized_directory.join(member);
                    let mut result = minimize_source(
                        &source,
                        &cluster.cluster_key,
                        cluster_key_strategy,
                        api,
                        config,
                    );
                    write_minimization_output(&source, &destination, &mut result)?;
                    result.report.output = Some(relative_string(output_directory, &destination));

                    if member == &representative_member {
                        representative_output = Some(destination);
                        representative_crashing_request_index = result.crashing_request_index;
                    }
                    files.insert(member.clone(), result.report);
                    processed += 1;
                    log_minimization_progress(processed, total);
                }

                let representative_output = representative_output.with_context(|| {
                    format!(
                        "Locating minimized representative {}",
                        cluster.representative_source.display()
                    )
                })?;
                fs::copy(&representative_output, &unique_destination).with_context(|| {
                    format!(
                        "Copying minimized representative {} to {}",
                        representative_output.display(),
                        unique_destination.display()
                    )
                })?;
                if let Some(crashing_request_index) = representative_crashing_request_index {
                    cluster.representative_crashing_request_index = crashing_request_index;
                }
            }
        }

        cluster.minimization = Some(ClusterMinimizationReport { mode, files });
        cluster.representative = relative_string(output_directory, &unique_destination);
    }

    Ok(())
}

fn copy_unique_representatives(
    output_directory: &Path,
    clusters: &mut BTreeMap<CrashClusterKey, CrashCluster>,
) -> Result<()> {
    let unique_directory = output_directory.join("unique");
    fs::create_dir_all(&unique_directory).with_context(|| {
        format!(
            "Creating dedup unique crash directory {}",
            unique_directory.display()
        )
    })?;

    for (index, cluster) in clusters.values_mut().enumerate() {
        let destination =
            unique_directory.join(unique_file_name(index, &cluster.representative_source));
        copy_representative(cluster, &destination)?;
        cluster.representative = relative_string(output_directory, &destination);
    }

    Ok(())
}

fn copy_representative(cluster: &CrashCluster, destination: &Path) -> Result<()> {
    fs::copy(&cluster.representative_source, destination).with_context(|| {
        format!(
            "Copying representative crash {} to {}",
            cluster.representative_source.display(),
            destination.display()
        )
    })?;
    Ok(())
}

fn minimize_source(
    source: &Path,
    cluster_key: &CrashClusterKey,
    cluster_key_strategy: ClusterKeyStrategy,
    api: &crate::openapi::spec::Spec,
    config: &Configuration,
) -> MinimizationResult {
    let input = match OpenApiInput::from_file(source) {
        Ok(input) => input,
        Err(error) => {
            return failed(0, 0, format!("Could not read crash input: {error}"));
        }
    };

    minimize_with(input, cluster_key, cluster_key_strategy, |candidate| {
        replay_input(candidate, api, config)
    })
}

fn write_minimization_output(
    source: &Path,
    destination: &Path,
    result: &mut MinimizationResult,
) -> Result<()> {
    if let Some(parent) = destination.parent() {
        fs::create_dir_all(parent)
            .with_context(|| format!("Creating minimization directory {}", parent.display()))?;
    }

    if let Some(input) = result.input.take() {
        input.to_file(destination).map_err(anyhow::Error::msg)?;
    } else {
        fs::copy(source, destination).with_context(|| {
            format!(
                "Copying crash input {} to {}",
                source.display(),
                destination.display()
            )
        })?;
    }

    Ok(())
}

fn minimization_summary(clusters: &[CrashCluster]) -> Option<MinimizationSummary> {
    let mut summary = MinimizationSummary {
        minimized: 0,
        unchanged: 0,
        failed: 0,
    };
    let mut present = false;

    for report in clusters
        .iter()
        .filter_map(|cluster| cluster.minimization.as_ref())
        .flat_map(|minimization| minimization.files.values())
    {
        present = true;
        match report.status {
            MinimizationStatus::Minimized => summary.minimized += 1,
            MinimizationStatus::Unchanged => summary.unchanged += 1,
            MinimizationStatus::Failed => summary.failed += 1,
        }
    }

    present.then_some(summary)
}

fn unique_file_name(index: usize, source_path: &Path) -> String {
    let file_name = source_path
        .file_name()
        .and_then(|file_name| file_name.to_str())
        .unwrap_or("crash");
    format!("{index:06}_{file_name}")
}

fn write_report(output_directory: &Path, report: &DedupReport) -> Result<()> {
    fs::create_dir_all(output_directory).with_context(|| {
        format!(
            "Creating dedup output directory {}",
            output_directory.display()
        )
    })?;

    let report_path = output_directory.join("clusters.json");
    let report_file = fs::File::create(&report_path)
        .with_context(|| format!("Creating dedup report {}", report_path.display()))?;
    serde_json::to_writer_pretty(report_file, &report)
        .with_context(|| format!("Writing dedup report {}", report_path.display()))?;

    Ok(())
}

fn log_progress(
    processed: usize,
    total: usize,
    unique_clusters: usize,
    non_reproducible: usize,
    skipped: usize,
) {
    if should_log_progress(processed, total) {
        log::info!(
            "Dedup progress: {processed}/{total} crash files processed, {unique_clusters} unique clusters, {non_reproducible} non-reproducible, {skipped} skipped"
        );
    }
}

fn should_log_progress(processed: usize, total: usize) -> bool {
    processed < total && processed.is_multiple_of(DEDUP_PROGRESS_INTERVAL)
}

fn log_minimization_progress(processed: usize, total: usize) {
    if should_log_minimization_progress(processed, total) {
        log::info!("Crash minimization progress: {processed}/{total} files processed");
    }
}

fn should_log_minimization_progress(processed: usize, total: usize) -> bool {
    processed == total || processed.is_multiple_of(MINIMIZATION_PROGRESS_INTERVAL)
}

fn log_summary(summary: &DedupSummary, output_directory: &Path) {
    log::info!(
        "Dedup processed {} crash files: {} reproduced, {} unique clusters, {} non-reproducible, {} skipped. Output: {}",
        summary.total_files,
        summary.reproduced,
        summary.unique_clusters,
        summary.non_reproducible,
        summary.skipped,
        output_directory.display()
    );
    if let Some(minimization) = &summary.minimization {
        log::info!(
            "Crash minimization: {} minimized, {} unchanged, {} failed",
            minimization.minimized,
            minimization.unchanged,
            minimization.failed
        );
    }
}

fn relative_string(base: &Path, path: &Path) -> String {
    path.strip_prefix(base)
        .unwrap_or(path)
        .to_string_lossy()
        .replace('\\', "/")
}

#[cfg(test)]
mod tests {
    use std::fs;

    use tempfile::TempDir;

    use super::*;
    use crate::crash_identity::{CrashKind, ObservedExitKind, ResponseClass};

    #[test]
    fn get_crash_files_ignores_metadata_and_hidden_files() -> Result<()> {
        let temp_dir = TempDir::new()?;
        fs::write(temp_dir.path().join("crash-a"), b"")?;
        fs::write(temp_dir.path().join("crash-b.metadata"), b"")?;
        fs::write(temp_dir.path().join(".hidden"), b"")?;

        let files = get_crash_files(temp_dir.path(), ReplayOrder::Forward)?;

        assert_eq!(files, vec![temp_dir.path().join("crash-a")]);
        Ok(())
    }

    #[test]
    fn get_crash_files_recurses_and_sorts_results() -> Result<()> {
        let temp_dir = TempDir::new()?;
        let nested = temp_dir.path().join("nested");
        fs::create_dir(&nested)?;
        fs::write(temp_dir.path().join("z-crash"), b"")?;
        fs::write(nested.join("a-crash"), b"")?;

        let files = get_crash_files(temp_dir.path(), ReplayOrder::Forward)?;

        assert_eq!(
            files,
            vec![nested.join("a-crash"), temp_dir.path().join("z-crash")]
        );
        Ok(())
    }

    #[test]
    fn get_crash_files_reverses_sorted_results() -> Result<()> {
        let temp_dir = TempDir::new()?;
        fs::write(temp_dir.path().join("a-crash"), b"")?;
        fs::write(temp_dir.path().join("z-crash"), b"")?;

        let files = get_crash_files(temp_dir.path(), ReplayOrder::Reverse)?;

        assert_eq!(
            files,
            vec![
                temp_dir.path().join("z-crash"),
                temp_dir.path().join("a-crash"),
            ]
        );
        Ok(())
    }

    #[test]
    fn replay_order_defaults_to_forward() {
        assert_eq!(ReplayOrder::default(), ReplayOrder::Forward);
    }

    #[test]
    fn prepare_output_directory_rejects_unsafe_outputs() -> Result<()> {
        let temp_dir = TempDir::new()?;
        let crash_dir = temp_dir.path().join("crashes");
        let output_dir = temp_dir.path().join("dedup");
        fs::create_dir(&crash_dir)?;
        fs::create_dir(&output_dir)?;
        fs::write(output_dir.join("old-file"), b"old")?;

        let nested_error =
            prepare_output_directory(&crash_dir, &crash_dir.join("dedup"), false).unwrap_err();
        assert_error_contains(
            nested_error,
            "must not be inside or equal to crash directory",
        );

        let non_empty_error = prepare_output_directory(&crash_dir, &output_dir, false).unwrap_err();
        assert_error_contains(non_empty_error, "already exists and is not empty");
        Ok(())
    }

    #[test]
    fn prepare_output_directory_force_removes_stale_outputs() -> Result<()> {
        let temp_dir = TempDir::new()?;
        let crash_dir = temp_dir.path().join("crashes");
        let output_dir = temp_dir.path().join("dedup");
        fs::create_dir(&crash_dir)?;
        fs::create_dir(&output_dir)?;
        fs::write(output_dir.join("clusters.json"), b"old report")?;
        fs::create_dir(output_dir.join("unique"))?;
        fs::write(output_dir.join("unique/stale-crash"), b"old crash")?;
        fs::create_dir(output_dir.join("minimized"))?;
        fs::write(output_dir.join("minimized/stale-crash"), b"old crash")?;
        fs::write(output_dir.join("notes.txt"), b"keep")?;

        let prepared = prepare_output_directory(&crash_dir, &output_dir, true)?;

        assert_eq!(prepared, output_dir);
        assert!(!prepared.join("clusters.json").exists());
        assert!(!prepared.join("unique").exists());
        assert!(!prepared.join("minimized").exists());
        assert!(prepared.join("notes.txt").exists());
        assert!(prepared.is_dir());
        Ok(())
    }

    #[test]
    fn add_observed_crash_groups_by_cluster_key() {
        let mut clusters = BTreeMap::new();
        let first = observed_crash_with_oracle("GET /items", "BUG-001");
        let duplicate = observed_crash_with_oracle("GET /items", "BUG-002");
        let repeated = observed_crash_with_oracle("GET /items", "BUG-001");

        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("first"),
            String::from("first"),
            10,
            first,
            ClusterKeyStrategy::Full,
        );
        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("second"),
            String::from("second"),
            10,
            duplicate,
            ClusterKeyStrategy::Full,
        );
        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("third"),
            String::from("third"),
            10,
            repeated,
            ClusterKeyStrategy::Full,
        );

        assert_eq!(clusters.len(), 1);
        let cluster = clusters.values().next().unwrap();
        assert_eq!(cluster.representative, "first");
        assert_eq!(cluster.member_count, 3);
        assert_eq!(cluster.members, vec!["first", "second", "third"]);
        assert_eq!(cluster.oracle_crash_ids, vec!["BUG-001", "BUG-002"]);
        assert_eq!(cluster.oracle_crash_id_counts.get("BUG-001"), Some(&2));
        assert_eq!(cluster.oracle_crash_id_counts.get("BUG-002"), Some(&1));
        assert!(cluster.oracle_mixed);
    }

    #[test]
    fn add_observed_crash_prefers_smaller_representative() {
        let mut clusters = BTreeMap::new();
        let first = observed_crash_with_index("GET /items", 2);
        let smaller = observed_crash_with_index("GET /items", 1);

        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("larger"),
            String::from("larger"),
            100,
            first,
            ClusterKeyStrategy::Full,
        );
        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("smaller"),
            String::from("smaller"),
            10,
            smaller,
            ClusterKeyStrategy::Full,
        );

        let cluster = clusters.values().next().unwrap();
        assert_eq!(cluster.representative, "smaller");
        assert_eq!(cluster.representative_source, PathBuf::from("smaller"));
        assert_eq!(cluster.representative_size, 10);
        assert_eq!(cluster.representative_crashing_request_index, 1);
        assert_eq!(cluster.members, vec!["larger", "smaller"]);
    }

    #[test]
    fn add_observed_crash_splits_distinct_cluster_keys() {
        let mut clusters = BTreeMap::new();

        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("first"),
            String::from("first"),
            10,
            observed_crash("GET /items"),
            ClusterKeyStrategy::Full,
        );
        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("second"),
            String::from("second"),
            10,
            observed_crash("POST /items"),
            ClusterKeyStrategy::Full,
        );

        assert_eq!(clusters.len(), 2);
    }

    #[test]
    fn ablation_strategies_merge_only_the_selected_identity_dimension() {
        assert_strategy_cluster_count(
            ClusterKeyStrategy::WithoutEndpoint,
            observed_crash("GET /items"),
            observed_crash("POST /items"),
            1,
        );

        let baseline = observed_crash("GET /items");
        let mut different_status = baseline.clone();
        different_status.identity.http_status = Some(502);
        assert_strategy_cluster_count(
            ClusterKeyStrategy::WithoutHttpStatus,
            baseline.clone(),
            different_status,
            1,
        );

        let mut different_response_class = baseline.clone();
        different_response_class.identity.response_class = ResponseClass::Html;
        assert_strategy_cluster_count(
            ClusterKeyStrategy::WithoutResponseClass,
            baseline.clone(),
            different_response_class,
            1,
        );

        let mut different_all = baseline.clone();
        different_all.identity.endpoint = Some(String::from("POST /other"));
        different_all.identity.http_status = Some(503);
        different_all.identity.response_class = ResponseClass::Plaintext;
        assert_strategy_cluster_count(ClusterKeyStrategy::Core, baseline, different_all, 1);
    }

    #[test]
    fn report_serializes_cluster_key_strategy_metadata() {
        let mut clusters = BTreeMap::new();
        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("first"),
            String::from("first"),
            10,
            observed_crash("GET /items"),
            ClusterKeyStrategy::WithoutEndpoint,
        );
        let report = DedupReport::new(
            1,
            clusters,
            Vec::new(),
            Vec::new(),
            ClusterKeyStrategy::WithoutEndpoint,
        );

        let value = serde_json::to_value(report).unwrap();
        assert_eq!(value["cluster_key_strategy"], "without-endpoint");
        assert_eq!(
            value["included_key_fields"],
            serde_json::json!([
                "exit_kind",
                "crash_kind",
                "http_status",
                "validation_error_discriminant",
                "response_class"
            ])
        );
        assert_eq!(value["clusters"][0]["identity"]["endpoint"], "GET /items");
    }

    #[test]
    fn copy_unique_representatives_copies_files_and_updates_representative_paths() -> Result<()> {
        let temp_dir = TempDir::new()?;
        let crash_dir = temp_dir.path().join("crashes");
        let output_dir = temp_dir.path().join("dedup");
        fs::create_dir(&crash_dir)?;
        let first_crash = crash_dir.join("same-name");
        let nested_dir = crash_dir.join("nested");
        fs::create_dir(&nested_dir)?;
        let second_crash = nested_dir.join("same-name");
        fs::write(&first_crash, b"first")?;
        fs::write(&second_crash, b"second")?;

        let mut clusters = BTreeMap::new();
        add_observed_crash_to_clusters(
            &mut clusters,
            &first_crash,
            String::from("same-name"),
            first_crash.metadata()?.len(),
            observed_crash("GET /items"),
            ClusterKeyStrategy::Full,
        );
        add_observed_crash_to_clusters(
            &mut clusters,
            &second_crash,
            String::from("nested/same-name"),
            second_crash.metadata()?.len(),
            observed_crash("POST /items"),
            ClusterKeyStrategy::Full,
        );

        copy_unique_representatives(&output_dir, &mut clusters)?;

        let representatives: Vec<_> = clusters
            .values()
            .map(|cluster| cluster.representative.as_str())
            .collect();
        assert_eq!(
            representatives,
            vec!["unique/000000_same-name", "unique/000001_same-name"]
        );
        assert_eq!(
            fs::read(output_dir.join("unique/000000_same-name"))?,
            b"first"
        );
        assert_eq!(
            fs::read(output_dir.join("unique/000001_same-name"))?,
            b"second"
        );

        Ok(())
    }

    #[test]
    fn minimization_progress_logs_at_intervals_and_completion() {
        assert!(!should_log_minimization_progress(1, 250));
        assert!(should_log_minimization_progress(100, 250));
        assert!(should_log_minimization_progress(200, 250));
        assert!(should_log_minimization_progress(250, 250));
    }

    fn observed_crash(endpoint: &str) -> ObservedCrash {
        observed_crash_with_index(endpoint, 0)
    }

    fn observed_crash_with_oracle(endpoint: &str, oracle_crash_id: &str) -> ObservedCrash {
        ObservedCrash {
            oracle_crash_id: Some(oracle_crash_id.to_string()),
            ..observed_crash_with_index(endpoint, 0)
        }
    }

    fn observed_crash_with_index(endpoint: &str, crashing_request_index: usize) -> ObservedCrash {
        ObservedCrash {
            identity: CrashIdentity {
                exit_kind: ObservedExitKind::Crash,
                crash_kind: CrashKind::Http5xx,
                http_status: Some(500),
                validation_error_discriminant: None,
                endpoint: Some(endpoint.to_string()),
                response_class: ResponseClass::Json,
            },
            crashing_request_index,
            oracle_crash_id: None,
        }
    }

    fn assert_strategy_cluster_count(
        strategy: ClusterKeyStrategy,
        first: ObservedCrash,
        second: ObservedCrash,
        expected: usize,
    ) {
        let mut clusters = BTreeMap::new();
        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("first"),
            String::from("first"),
            10,
            first,
            strategy,
        );
        add_observed_crash_to_clusters(
            &mut clusters,
            Path::new("second"),
            String::from("second"),
            10,
            second,
            strategy,
        );
        assert_eq!(clusters.len(), expected);
    }

    fn assert_error_contains(error: anyhow::Error, expected: &str) {
        assert!(error.to_string().contains(expected));
    }
}
