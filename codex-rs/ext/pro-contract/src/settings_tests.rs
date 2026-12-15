use std::path::PathBuf;

use pretty_assertions::assert_eq;

use super::CheckEnvironment;
use super::CheckExecution;
use super::EvaluationProfile;
use super::EvidenceSettings;
use super::Settings;
use super::SettingsError;
use super::WorkerSettings;

fn write_settings(home: &std::path::Path, text: &str) {
    std::fs::create_dir_all(home.join("pro_contract")).expect("mkdir");
    std::fs::write(home.join("pro_contract/settings.json"), text).expect("write");
}

#[test]
fn a_missing_settings_file_means_no_settings() {
    let home = tempfile::tempdir().expect("tempdir");
    assert_eq!(Settings::load(home.path()).expect("load"), None);
}

#[test]
fn an_evaluation_profile_loads_with_defaults() {
    let home = tempfile::tempdir().expect("tempdir");
    write_settings(
        home.path(),
        r#"{
          "evaluation": {
            "environment_id": "cleanroom",
            "workspace_container_root": "/workspace",
            "workspace_host_root": "/tmp/ws",
            "excluded_paths": [".git", "target", "executable"],
            "check": {
              "docker": "docker",
              "image": "img:tag",
              "user": "1000:1000",
              "candidate_mount": "/candidate",
              "timeout_secs": 600,
              "build_command": "./compile.sh",
              "candidate_command": "./executable"
            },
            "reference_command": "/workspace/executable"
          }
        }"#,
    );
    assert_eq!(
        Settings::load(home.path()).expect("load"),
        Some(Settings {
            resource_snapshot: None,
            selector_capture: None,
            review_execution: None,
            progress: None,
            authorized_mcp_servers: Vec::new(),
            evaluation: Some(EvaluationProfile {
                capture_provider: None,
                environment_id: "cleanroom".to_string(),
                workspace_container_root: "/workspace".to_string(),
                workspace_host_root: PathBuf::from("/tmp/ws"),
                excluded_paths: vec![
                    ".git".to_string(),
                    "target".to_string(),
                    "executable".to_string()
                ],
                check: CheckEnvironment {
                    execution: crate::CheckExecution::Container,
                    inputs: Vec::new(),
                    docker: "docker".to_string(),
                    image: "img:tag".to_string(),
                    user: "1000:1000".to_string(),
                    candidate_mount: "/candidate".to_string(),
                    timeout_secs: 600,
                    build_command: Some("./compile.sh".to_string()),
                    candidate_command: Some("./executable".to_string()),
                },
                reference_command: Some("/workspace/executable".to_string()),
            }),
            repair_attempts: 1,
            succession: None,
            worker: WorkerSettings {
                model: None,
                reasoning_effort: None,
                deadline_secs: 900,
            },
            evidence: EvidenceSettings {
                sealed_threshold_permille: None,
                min_sealed_qualified: None,
                min_success_permille: None,
            },
            policy: None,
        })
    );
}

#[test]
fn evidence_settings_are_read_and_default_field_by_field() {
    let home = tempfile::tempdir().expect("tempdir");
    write_settings(
        home.path(),
        r#"{"evaluation": null, "evidence": {"sealed_threshold_permille": 900}}"#,
    );
    assert_eq!(
        Settings::load(home.path())
            .expect("load")
            .expect("settings")
            .evidence,
        EvidenceSettings {
            sealed_threshold_permille: Some(900),
            min_sealed_qualified: None,
            min_success_permille: None,
        }
    );
}

#[test]
fn authorized_mcp_servers_are_read_and_absent_unless_granted() {
    let home = tempfile::tempdir().expect("tempdir");
    write_settings(
        home.path(),
        r#"{"evaluation": null, "authorized_mcp_servers": ["host"]}"#,
    );
    let granted = Settings::load(home.path())
        .expect("load")
        .expect("settings");
    assert_eq!(granted.authorized_mcp_servers, vec!["host".to_string()]);
    // settings written without a grant stay as they were: no field, so no server is authorized
    let value = serde_json::to_value(Settings {
        authorized_mcp_servers: Vec::new(),
        ..granted
    })
    .unwrap();
    assert!(value.get("authorized_mcp_servers").is_none());
}

#[test]
fn checks_run_in_containers_unless_the_host_manages_them() {
    let check = |execution: &str| {
        serde_json::from_str::<CheckEnvironment>(&format!(
            r#"{{"docker":"d","image":"i","user":"1:1","candidate_mount":"/c","timeout_secs":1,
                "build_command":null,"candidate_command":null{execution}}}"#
        ))
    };
    let default = check("").unwrap();
    assert_eq!(default.execution, CheckExecution::Container);
    // a check environment without the mode serializes as it did
    assert!(
        serde_json::to_value(&default)
            .unwrap()
            .get("execution")
            .is_none()
    );
    assert_eq!(
        check(r#","execution":"host_managed""#).unwrap().execution,
        CheckExecution::HostManaged
    );
    assert!(check(r#","execution":"sandbox""#).is_err());
}

#[test]
fn unknown_fields_are_rejected() {
    let home = tempfile::tempdir().expect("tempdir");
    write_settings(home.path(), r#"{"evaluation": null, "surprise": true}"#);
    assert!(matches!(
        Settings::load(home.path()),
        Err(SettingsError::Parse { .. })
    ));
}
#[test]
fn progress_does_not_invent_an_executor_window_or_publication_quota() {
    let progress: super::ProgressSettings = serde_json::from_value(serde_json::json!({
        "executor_label":"procontract.task=test", "assessment_secs":120
    }))
    .unwrap();
    assert_eq!(progress.executor_slice_secs, None);
    assert_eq!(progress.max_publications, None);
    let value = serde_json::to_value(progress).unwrap();
    assert!(value.get("executor_slice_secs").is_none());
    assert!(value.get("max_publications").is_none());
}

#[test]
fn legacy_review_execution_serialization_does_not_change() {
    let legacy = r#"{"max_calls":2,"timeout_secs":10,"max_output_bytes":4096}"#;
    let execution: super::ReviewExecution = serde_json::from_str(legacy).unwrap();
    assert_eq!(execution.image, None);
    assert_eq!(serde_json::to_string(&execution).unwrap(), legacy);
    let independent: super::ReviewExecution = serde_json::from_value(serde_json::json!({
        "max_calls":2,"timeout_secs":10,"max_output_bytes":4096,"image":"analysis-image"
    }))
    .unwrap();
    assert_eq!(independent.image.as_deref(), Some("analysis-image"));
}
