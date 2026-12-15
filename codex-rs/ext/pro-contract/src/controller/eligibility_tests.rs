use std::path::PathBuf;

use pretty_assertions::assert_eq;

use super::Eligibility;
use super::EligibilityFacts;
use super::eligibility;
use crate::CheckEnvironment;
use crate::EvaluationProfile;
use crate::Settings;
use crate::WorkerSettings;

fn settings() -> Settings {
    Settings {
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
            excluded_paths: vec![],
            check: CheckEnvironment {
                execution: crate::CheckExecution::Container,
                inputs: Vec::new(),
                docker: "docker".to_string(),
                image: "img".to_string(),
                user: "1000:1000".to_string(),
                candidate_mount: "/candidate".to_string(),
                timeout_secs: 60,
                build_command: None,
                candidate_command: None,
            },
            reference_command: None,
        }),
        repair_attempts: 1,
        succession: None,
        worker: WorkerSettings::default(),
        evidence: Default::default(),
        policy: None,
    }
}

fn facts(settings: &Settings) -> EligibilityFacts<'_> {
    EligibilityFacts {
        feature_enabled: true,
        internal_or_subagent: false,
        persistent: true,
        settings: Some(settings),
        environment_ids: vec!["cleanroom"],
        mcp_servers: vec![],
        notify_configured: false,
        hooks_enabled: false,
    }
}

#[test]
fn the_configured_isolated_environment_is_eligible() {
    let settings = settings();
    assert_eq!(
        eligibility(&facts(&settings)),
        Eligibility::Eligible(settings.evaluation.as_ref().expect("profile"))
    );
}

#[test]
fn a_disabled_feature_or_an_internal_thread_is_inactive() {
    let settings = settings();
    let off = EligibilityFacts {
        feature_enabled: false,
        ..facts(&settings)
    };
    let worker = EligibilityFacts {
        internal_or_subagent: true,
        ..facts(&settings)
    };
    assert_eq!(
        (eligibility(&off), eligibility(&worker)),
        (Eligibility::Inactive, Eligibility::Inactive)
    );
}

#[test]
fn without_the_evaluation_grant_the_thread_abstains() {
    let settings = Settings {
        resource_snapshot: None,
        selector_capture: None,
        review_execution: None,
        progress: None,
        evaluation: None,
        ..settings()
    };
    let no_file = EligibilityFacts {
        settings: None,
        ..facts(&settings)
    };
    assert!(matches!(
        eligibility(&facts(&settings)),
        Eligibility::Abstain(_)
    ));
    assert!(matches!(eligibility(&no_file), Eligibility::Abstain(_)));
}

#[test]
fn any_other_environment_selection_abstains() {
    let settings = settings();
    for ids in [vec![], vec!["local"], vec!["cleanroom", "local"]] {
        let case = EligibilityFacts {
            environment_ids: ids.clone(),
            ..facts(&settings)
        };
        assert!(
            matches!(eligibility(&case), Eligibility::Abstain(_)),
            "{ids:?}"
        );
    }
}

fn authorizing(servers: &[&str]) -> Settings {
    Settings {
        authorized_mcp_servers: servers.iter().map(ToString::to_string).collect(),
        ..settings()
    }
}

fn unauthorized(server: &str) -> Eligibility<'static> {
    Eligibility::Abstain(format!(
        "MCP server `{server}` is reachable outside the isolated environment and the host \
         settings do not authorize it"
    ))
}

#[test]
fn reachable_host_capabilities_abstain() {
    // an authorized MCP server leaves every other host capability a reason to abstain
    let settings = authorizing(&["host"]);
    let with_host = || EligibilityFacts {
        mcp_servers: vec!["host"],
        ..facts(&settings)
    };
    let cases = [
        EligibilityFacts {
            notify_configured: true,
            ..with_host()
        },
        EligibilityFacts {
            hooks_enabled: true,
            ..with_host()
        },
        EligibilityFacts {
            persistent: false,
            ..with_host()
        },
    ];
    for case in cases {
        assert!(
            matches!(eligibility(&case), Eligibility::Abstain(reason) if !reason.contains("MCP"))
        );
    }
}

#[test]
fn an_mcp_server_the_host_settings_do_not_name_abstains() {
    let settings = settings();
    let granted = authorizing(&["host"]);
    // by default, as upstream: any configured server
    let default = EligibilityFacts {
        mcp_servers: vec!["host"],
        ..facts(&settings)
    };
    // a server beside the authorized one, and a grant that names another server
    let extra = EligibilityFacts {
        mcp_servers: vec!["extra", "host"],
        ..facts(&granted)
    };
    let elsewhere = authorizing(&["other"]);
    let other = EligibilityFacts {
        mcp_servers: vec!["host"],
        ..facts(&elsewhere)
    };
    assert_eq!(
        [
            eligibility(&default),
            eligibility(&extra),
            eligibility(&other)
        ],
        [
            unauthorized("host"),
            unauthorized("extra"),
            unauthorized("host")
        ]
    );
}

#[test]
fn mcp_servers_the_host_settings_name_are_eligible() {
    let settings = authorizing(&["host"]);
    let case = EligibilityFacts {
        mcp_servers: vec!["host"],
        ..facts(&settings)
    };
    assert_eq!(
        eligibility(&case),
        Eligibility::Eligible(settings.evaluation.as_ref().expect("profile"))
    );
}
