use codex_pro_contract::AuthenticatedCommand;
use codex_pro_contract::Bindings;
use codex_pro_contract::Command;
use codex_pro_contract::Contract;
use codex_pro_contract::ContractId;
use codex_pro_contract::Coordinate;
use codex_pro_contract::DecisionProvenance;
use codex_pro_contract::Digest;
use codex_pro_contract::OwnerId;
use codex_pro_contract::Provenance;
use codex_pro_contract::Rejection;
use codex_pro_contract::Role;
use codex_state::SqliteConfig;
use codex_utils_absolute_path::AbsolutePathBuf;
use pretty_assertions::assert_eq;
use serde::Deserialize;
use serde::Serialize;

use super::Ledger;
use super::LedgerError;
use super::SubjectBinding;

#[path = "adoption_tests.rs"]
mod adoption;

async fn open(dir: &std::path::Path) -> Ledger {
    let sqlite = SqliteConfig::new_for_testing(
        AbsolutePathBuf::from_absolute_path(dir).expect("absolute tempdir"),
    );
    Ledger::open(&sqlite, dir).await.expect("open ledger")
}

fn id() -> ContractId {
    ContractId("c-1".to_string())
}

fn command(expected_version: u64, role: Role, command: Command) -> AuthenticatedCommand {
    AuthenticatedCommand {
        contract_id: id(),
        expected_version,
        role,
        provenance: Provenance::Human,
        command,
    }
}

fn issue() -> AuthenticatedCommand {
    command(
        0,
        Role::Issuer,
        Command::Issue {
            owner: OwnerId("owner".to_string()),
            bindings: Bindings {
                terms_hash: Digest::of(b"terms"),
                capture_policy_hash: Digest::of(b"capture"),
                evidence_policy_hash: Digest::of(b"evidence"),
            },
        },
    )
}

fn coordinate(contract: &Contract) -> Coordinate {
    let candidate = contract.candidate.expect("candidate");
    Coordinate {
        contract_id: contract.id.clone(),
        revision: contract.revision,
        terms_hash: contract.bindings.terms_hash,
        generation: candidate.generation,
        subject_hash: candidate.subject_hash,
        capture_policy_hash: contract.bindings.capture_policy_hash,
        evidence_policy_hash: contract.bindings.evidence_policy_hash,
        environment_digest: Digest::of(b"env"),
        evaluator_digest: Digest::of(b"evaluator"),
        evidence_hash: Digest::of(b"evidence"),
        basis: Digest::of(b"basis"),
        reach: codex_pro_contract::Reach::Within,
    }
}

#[tokio::test]
async fn an_accepted_sequence_persists_and_reloads_identically() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let issued = ledger.apply(&issue(), "k-issue").await.expect("issue");
    let proposed = ledger
        .apply(
            &command(
                issued.version,
                Role::Executor,
                Command::Propose {
                    subject_hash: Digest::of(b"subject"),
                },
            ),
            "k-propose",
        )
        .await
        .expect("propose");
    let supported = ledger
        .apply(
            &command(
                proposed.version,
                Role::Verifier,
                Command::Support {
                    certificate: Digest::of(b"certificate"),
                    coordinate: coordinate(&proposed),
                },
            ),
            "k-support",
        )
        .await
        .expect("support");
    let discharged = ledger
        .apply(
            &command(
                supported.version,
                Role::Settler,
                Command::Discharge {
                    attestation: Digest::of(b"accept"),
                    coordinate: coordinate(&proposed),
                    decision: DecisionProvenance::Explicit,
                },
            ),
            "k-discharge",
        )
        .await
        .expect("discharge");
    drop(ledger);
    let reopened = open(dir.path()).await;
    assert_eq!(
        reopened.contract(&id()).await.expect("read"),
        Some(discharged)
    );
    assert_eq!(reopened.events().await.expect("events").len(), 4);
}

#[tokio::test]
async fn a_rejected_command_changes_nothing() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let issued = ledger.apply(&issue(), "k-issue").await.expect("issue");
    let result = ledger
        .apply(
            &command(
                issued.version,
                Role::Executor,
                Command::Release {
                    attestation: Digest::of(b"self release"),
                },
            ),
            "k-bad",
        )
        .await;
    assert!(matches!(
        result,
        Err(LedgerError::Rejected(Rejection::WrongRole { .. }))
    ));
    assert_eq!(ledger.contract(&id()).await.expect("read"), Some(issued));
    assert_eq!(ledger.events().await.expect("events").len(), 1);
}

#[tokio::test]
async fn an_identical_retry_returns_the_committed_result_without_a_new_event() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let first = ledger.apply(&issue(), "k-issue").await.expect("issue");
    let retry = ledger.apply(&issue(), "k-issue").await.expect("retry");
    assert_eq!(retry, first);
    assert_eq!(ledger.events().await.expect("events").len(), 1);
}

#[tokio::test]
async fn a_conflicting_retry_under_the_same_key_is_rejected() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let issued = ledger.apply(&issue(), "k-1").await.expect("issue");
    let other = command(
        issued.version,
        Role::Executor,
        Command::Propose {
            subject_hash: Digest::of(b"s"),
        },
    );
    assert!(matches!(
        ledger.apply(&other, "k-1").await,
        Err(LedgerError::IdempotencyConflict)
    ));
}

#[tokio::test]
async fn events_form_a_hash_chain() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let issued = ledger.apply(&issue(), "k-issue").await.expect("issue");
    ledger
        .apply(
            &command(
                issued.version,
                Role::Executor,
                Command::Propose {
                    subject_hash: Digest::of(b"s"),
                },
            ),
            "k-propose",
        )
        .await
        .expect("propose");
    let events = ledger.events().await.expect("events");
    assert_eq!(events[0].prev_hash, Digest::from_bytes([0; 32]));
    assert_eq!(events[1].prev_hash, events[0].hash);
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
struct Status {
    phase: String,
}

#[tokio::test]
async fn record_claims_do_not_overwrite_a_competing_reservation() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let first = Status {
        phase: "reserved-1".into(),
    };
    let second = Status {
        phase: "reserved-2".into(),
    };
    assert!(
        ledger
            .compare_exchange_record("budget", "task", /*previous*/ None, &first)
            .await
            .unwrap()
    );
    assert!(
        !ledger
            .compare_exchange_record("budget", "task", /*previous*/ None, &second)
            .await
            .unwrap()
    );
    assert!(
        ledger
            .compare_exchange_record("budget", "task", Some(&first), &second)
            .await
            .unwrap()
    );
    assert!(
        !ledger
            .compare_exchange_record("budget", "task", Some(&first), &first)
            .await
            .unwrap()
    );
    assert_eq!(
        ledger.record::<Status>("budget", "task").await.unwrap(),
        Some(second)
    );
}

#[tokio::test]
async fn records_upsert_and_read_back() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let first = Status {
        phase: "checking".to_string(),
    };
    let second = Status {
        phase: "supported".to_string(),
    };
    ledger
        .put_record("status", "thread-1", &first)
        .await
        .expect("put");
    ledger
        .put_record("status", "thread-1", &second)
        .await
        .expect("put again");
    assert_eq!(
        ledger
            .record::<Status>("status", "thread-1")
            .await
            .expect("read"),
        Some(second)
    );
    assert_eq!(
        ledger
            .record::<Status>("status", "missing")
            .await
            .expect("read"),
        None
    );
}

#[tokio::test]
async fn a_subject_binding_survives_reopening_and_rejects_rebinding() {
    let dir = tempfile::tempdir().expect("tempdir");
    let subject = Digest::of(b"subject");
    let binding = SubjectBinding {
        manifest: Digest::of(b"manifest"),
        capture_policy: Digest::of(b"policy"),
    };
    {
        let ledger = open(dir.path()).await;
        ledger.bind_subject(&subject, &binding).await.expect("bind");
        ledger
            .bind_subject(&subject, &binding)
            .await
            .expect("identical rebind is a no-op");
    }
    let reopened = open(dir.path()).await;

    assert_eq!(
        reopened.subject_binding(&subject).await.expect("read"),
        Some(binding.clone())
    );
    let different = SubjectBinding {
        manifest: Digest::of(b"other manifest"),
        capture_policy: binding.capture_policy,
    };
    assert!(matches!(
        reopened.bind_subject(&subject, &different).await,
        Err(LedgerError::Corrupt(_))
    ));
}

#[tokio::test]
async fn rebinding_with_another_capture_policy_keeps_the_first_binding() {
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    let subject = Digest::of(b"subject");
    let binding = SubjectBinding {
        manifest: Digest::of(b"manifest"),
        capture_policy: Digest::of(b"policy"),
    };
    ledger.bind_subject(&subject, &binding).await.expect("bind");
    let other_policy = SubjectBinding {
        manifest: binding.manifest,
        capture_policy: Digest::of(b"other policy"),
    };

    ledger
        .bind_subject(&subject, &other_policy)
        .await
        .expect("same manifest under another policy is accepted");

    assert_eq!(
        ledger.subject_binding(&subject).await.expect("read"),
        Some(binding)
    );
}

#[tokio::test]
async fn a_command_and_its_journal_event_commit_together_or_not_at_all() {
    use crate::ExperimentEvent;
    use crate::ExperimentKind;
    use crate::Identities;
    let dir = tempfile::tempdir().expect("tempdir");
    let ledger = open(dir.path()).await;
    // An invalid event (a label without its evaluator epoch) rolls the command back with it.
    let invalid = ExperimentEvent {
        kind: ExperimentKind::Label,
        identities: Identities::default(),
        body: serde_json::json!({"contract_id": "c-1"}),
    };
    assert!(matches!(
        ledger
            .apply_with_experiment(&issue(), "issue:c-1", &invalid)
            .await,
        Err(LedgerError::InvalidEvent(_))
    ));
    assert_eq!(ledger.contract(&id()).await.unwrap(), None);
    assert!(ledger.events().await.unwrap().is_empty());
    assert!(ledger.experiments().await.unwrap().is_empty());

    let issued = ExperimentEvent {
        kind: ExperimentKind::Issue,
        identities: Identities::default(),
        body: serde_json::json!({"contract_id": "c-1", "terms": "t"}),
    };
    let (contract, record) = ledger
        .apply_with_experiment(&issue(), "issue:c-1", &issued)
        .await
        .expect("issue");
    assert!(record.is_some());
    assert_eq!(
        ledger.contract(&id()).await.unwrap(),
        Some(contract.clone())
    );
    // An identical retry returns the committed Contract and journals nothing more.
    let (again, none) = ledger
        .apply_with_experiment(&issue(), "issue:c-1", &issued)
        .await
        .expect("retry");
    assert_eq!((again, none), (contract, None));
    assert_eq!(ledger.events().await.unwrap().len(), 1);
    assert_eq!(ledger.experiments().await.unwrap().len(), 1);
}
