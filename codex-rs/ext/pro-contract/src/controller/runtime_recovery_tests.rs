//! Controller integration tests: rebuild the runtime over the same persistent institution.

use std::sync::Arc;

use pretty_assertions::assert_eq;

use codex_pro_contract_store::ExperimentKind;
use tokio::sync::Notify;

use super::CONTRACT_DRAFT;
use super::FakePorts;
use super::INTAKE;
use super::Lane;
use super::STATUS_KIND;
use super::SUPPORT_REVIEW;
use super::Stores;
use super::ThreadRuntime;
use super::lane;
use crate::StepOutcome;
use crate::SuccessionSettings;

/// A lane admitted under an original task grant, as the headless host configures one.
async fn granted(ports: FakePorts, total_secs: Option<u64>) -> Lane {
    let mut lane = lane(ports).await;
    Arc::get_mut(&mut lane.runtime)
        .expect("no worker yet")
        .settings
        .succession = Some(SuccessionSettings {
        max_sessions: Some(0),
        total_secs,
    });
    lane
}

/// The thread's succession record, exactly as stored.
async fn grant(lane: &Lane) -> Option<serde_json::Value> {
    lane.ledger
        .record("succession", &lane.thread_id.to_string())
        .await
        .expect("grant read")
}

/// The journal's events of `kind` for this thread, in order.
async fn journaled(lane: &Lane, kind: ExperimentKind) -> Vec<serde_json::Value> {
    let thread = lane.thread_id.to_string();
    lane.ledger
        .experiments()
        .await
        .expect("journal")
        .into_iter()
        .filter(|row| row.event.kind == kind)
        .map(|row| row.event.body)
        .filter(|body| body["thread_id"] == thread || body["contract_id"] == format!("{thread}.1"))
        .collect()
}

/// Until `count` drafter requests have been made (the latest one is held at the gate).
async fn drafted(lane: &Lane, count: usize) {
    for _ in 0..500 {
        if lane.ports.draft_prompts.lock().unwrap().len() >= count {
            return;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!(
        "the drafter was asked {} times, not {count}",
        lane.ports.draft_prompts.lock().unwrap().len()
    );
}

#[tokio::test]
async fn an_admission_interrupted_before_it_commits_leaves_nothing_and_the_retry_admits_the_task_once()
 {
    let mut lane = granted(
        FakePorts::new(CONTRACT_DRAFT)
            .checks(&[StepOutcome::Pass])
            .reviews(&[SUPPORT_REVIEW]),
        None,
    )
    .await;
    let (reached, release) = (Arc::new(Notify::new()), Arc::new(Notify::new()));
    *lane.runtime.admission_pause.lock().unwrap() = Some((Arc::clone(&reached), release));
    let runtime = Arc::clone(&lane.runtime);
    let intake = tokio::spawn(async move { runtime.intake(INTAKE.to_string()).await });
    reached.notified().await;
    // The process dies inside the intake: the base is captured, the admission is not committed.
    intake.abort();
    assert!(intake.await.unwrap_err().is_cancelled());
    assert_eq!(grant(&lane).await, None, "no grant without its intake");
    assert!(journaled(&lane, ExperimentKind::Intake).await.is_empty());

    restart(&mut lane).await;
    let restored = lane.status().await.unwrap();
    assert_eq!((restored.phase.as_str(), restored.resting), ("idle", false));
    // The host presents the task's original intake again; it is admitted once, under one grant.
    lane.runtime.intake(INTAKE.to_string()).await;
    lane.wait_for("working").await;
    lane.executor_turn("first", "done").await;
    lane.wait_for("supported").await;
    let intakes = journaled(&lane, ExperimentKind::Intake).await;
    assert_eq!(intakes.len(), 1);
    assert_eq!(intakes[0]["text"], INTAKE);
    assert_eq!(journaled(&lane, ExperimentKind::Issue).await.len(), 1);
    assert_eq!(grant(&lane).await.unwrap()["launches"], 0);
    assert_eq!(lane.ports.draft_prompts.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn an_issuance_interrupted_after_the_admission_resumes_from_the_original_intake_under_the_same_grant()
 {
    let gate = Arc::new(Notify::new());
    let mut ports = FakePorts::new(CONTRACT_DRAFT)
        .checks(&[StepOutcome::Pass])
        .reviews(&[SUPPORT_REVIEW]);
    ports.draft_gate = Some(Arc::clone(&gate));
    let mut lane = granted(ports, Some(3600)).await;
    lane.runtime.intake(INTAKE.to_string()).await;
    drafted(&lane, 1).await;
    let admitted = grant(&lane).await.expect("the admission's grant");
    // The process stops while the drafter runs: admitted, no Contract issued.
    restart(&mut lane).await;
    let restored = lane.status().await.unwrap();
    assert_eq!(
        (
            restored.phase.as_str(),
            restored.resting,
            restored.contract_id
        ),
        ("drafting", false, None)
    );
    assert_eq!(
        restored.detail,
        super::super::recovery::INTERRUPTED_ISSUANCE
    );
    assert_eq!(lane.contract().await, None);

    // The next turn's text is not an intake: the issuance resumes from the original one.
    lane.runtime
        .intake("Continue where you left off.".to_string())
        .await;
    gate.notify_one();
    lane.wait_for("working").await;
    lane.executor_turn("first", "done").await;
    lane.wait_for("supported").await;

    let prompts = lane.ports.draft_prompts.lock().unwrap().clone();
    assert_eq!(
        prompts.len(),
        2,
        "the interrupted draft and the resumed one"
    );
    assert!(
        prompts
            .iter()
            .all(|prompt| prompt.contains(INTAKE)
                && !prompt.contains("Continue where you left off."))
    );
    let intakes = journaled(&lane, ExperimentKind::Intake).await;
    assert_eq!(intakes.len(), 1);
    let resumed = journaled(&lane, ExperimentKind::Execution)
        .await
        .into_iter()
        .filter(|body| body["phase"] == "issuance_resumed")
        .count();
    assert_eq!(resumed, 1);
    assert_eq!(journaled(&lane, ExperimentKind::Issue).await.len(), 1);
    // The original grant stands: its start, deadline and allowance are not renewed.
    assert_eq!(grant(&lane).await, Some(admitted));
    assert!(lane.contract().await.unwrap().support.is_some());
}

#[tokio::test]
async fn repeated_interruptions_of_one_issuance_resume_it_each_time_and_issue_one_contract() {
    let gate = Arc::new(Notify::new());
    let mut ports = FakePorts::new(CONTRACT_DRAFT);
    ports.draft_gate = Some(Arc::clone(&gate));
    let mut lane = granted(ports, None).await;
    lane.runtime.intake(INTAKE.to_string()).await;
    drafted(&lane, 1).await;
    let admitted = grant(&lane).await;
    for (attempt, retry) in ["first retry", "second retry"].into_iter().enumerate() {
        restart(&mut lane).await;
        assert_eq!(
            lane.status().await.unwrap().detail,
            super::super::recovery::INTERRUPTED_ISSUANCE
        );
        lane.runtime.intake(retry.to_string()).await;
        assert_eq!(
            lane.wait_for("drafting").await.detail,
            "issuance resumed from the original intake"
        );
        drafted(&lane, attempt + 2).await;
    }
    restart(&mut lane).await;
    lane.runtime.intake("third retry".to_string()).await;
    gate.notify_one();
    lane.wait_for("working").await;

    let prompts = lane.ports.draft_prompts.lock().unwrap().clone();
    assert_eq!(prompts.len(), 4);
    assert!(prompts.iter().all(|prompt| prompt.contains(INTAKE)));
    assert_eq!(journaled(&lane, ExperimentKind::Intake).await.len(), 1);
    assert_eq!(journaled(&lane, ExperimentKind::Issue).await.len(), 1);
    assert_eq!(
        journaled(&lane, ExperimentKind::Execution)
            .await
            .iter()
            .filter(|body| body["phase"] == "issuance_resumed")
            .count(),
        3
    );
    assert_eq!(grant(&lane).await, admitted);
    let commands: Vec<_> = lane
        .ledger
        .events()
        .await
        .unwrap()
        .into_iter()
        .map(|event| event.command.command)
        .collect();
    assert!(matches!(
        commands.as_slice(),
        [codex_pro_contract::Command::Issue { .. }]
    ));
}

#[tokio::test]
async fn a_grant_without_its_admitted_intake_blocks_recovery_and_is_never_replaced() {
    let mut lane = granted(FakePorts::new(CONTRACT_DRAFT), None).await;
    // Another owner's grant for this thread, or an older runtime's partial admission.
    let foreign = serde_json::json!({"grant":{"max_sessions":0,"total_secs":null},"started_ms":1,
        "deadline_ms":null,"launches":0,"pending":null,"executors":[],"lessons":[],
        "previous_executor_claim":""});
    lane.ledger
        .put_record("succession", &lane.thread_id.to_string(), &foreign)
        .await
        .unwrap();
    restart(&mut lane).await;
    let blocked = lane.status().await.unwrap();
    assert_eq!(
        (
            blocked.phase.as_str(),
            blocked.class.as_str(),
            blocked.resting
        ),
        ("not_verified", "infrastructure", true)
    );
    assert!(
        blocked.detail.contains("without its admitted intake"),
        "{blocked:?}"
    );
    lane.runtime.intake(INTAKE.to_string()).await;
    assert!(journaled(&lane, ExperimentKind::Intake).await.is_empty());
    assert_eq!(grant(&lane).await, Some(foreign));
    assert!(lane.ports.draft_prompts.lock().unwrap().is_empty());
    assert_eq!(lane.contract().await, None);
}

#[tokio::test]
async fn an_admission_that_meets_a_grant_it_did_not_create_commits_nothing() {
    let mut lane = granted(FakePorts::new(CONTRACT_DRAFT), None).await;
    restart(&mut lane).await;
    // A competing owner claims the thread's grant after this runtime restored it as idle.
    let competing = serde_json::json!({"grant":{"max_sessions":0,"total_secs":null},"started_ms":7,
        "deadline_ms":null,"launches":0,"pending":null,"executors":[],"lessons":[],
        "previous_executor_claim":""});
    lane.ledger
        .put_record("succession", &lane.thread_id.to_string(), &competing)
        .await
        .unwrap();
    lane.runtime.intake(INTAKE.to_string()).await;
    let status = lane.status().await.unwrap();
    assert_eq!((status.phase.as_str(), status.resting), ("abstained", true));
    assert!(journaled(&lane, ExperimentKind::Intake).await.is_empty());
    assert_eq!(grant(&lane).await, Some(competing));
    assert!(lane.ports.draft_prompts.lock().unwrap().is_empty());
}

pub(super) async fn restart(lane: &mut Lane) {
    lane.runtime.stop().await;
    let old = &lane.runtime;
    let runtime = Arc::new(ThreadRuntime::new(
        lane.thread_id,
        old.settings.clone(),
        old.profile.clone(),
        old.policies.clone(),
        Stores {
            dir: old.dir.clone(),
            ledger: old.ledger.clone(),
            store: old.store.clone(),
        },
        old.ports.clone(),
    ));
    runtime.restore().await;
    lane.runtime = runtime;
}

#[tokio::test]
async fn supported_contract_restores_and_verifies_a_new_handoff_without_redrafting() {
    let mut lane = lane(
        FakePorts::new(CONTRACT_DRAFT)
            .checks(&[StepOutcome::Pass, StepOutcome::Pass])
            .reviews(&[SUPPORT_REVIEW, SUPPORT_REVIEW]),
    )
    .await;
    lane.runtime.intake(INTAKE.to_string()).await;
    lane.wait_for("working").await;
    lane.executor_turn("first", "done").await;
    let status = lane.wait_for("supported").await;
    let contract = lane.contract().await;
    let events = lane.ledger.events().await.unwrap();
    let base = lane.runtime.work_dir().join("base/answer.txt");
    std::fs::write(&base, "tampered scratch copy").unwrap();
    restart(&mut lane).await;
    assert_eq!(std::fs::read_to_string(base).unwrap(), "not yet");
    assert_eq!(lane.status().await, Some(status));
    assert_eq!(lane.contract().await, contract);
    assert_eq!(lane.ledger.events().await.unwrap(), events);
    assert!(lane.runtime.brief().await.is_some());
    lane.runtime
        .intake("Do not issue another contract".to_string())
        .await;
    lane.executor_turn("second", "done").await;
    lane.wait_for("supported").await;
    assert_eq!(lane.ports.draft_prompts.lock().unwrap().len(), 1);
    assert_eq!(lane.contract().await.unwrap().generation, 2);
    assert_eq!(*lane.ports.checked.lock().unwrap(), vec!["done", "done"]);
}

#[tokio::test]
async fn interrupted_repair_is_not_replayed_or_refunded() {
    let mut lane =
        lane(FakePorts::new(CONTRACT_DRAFT).checks(&[StepOutcome::Fail, StepOutcome::Fail])).await;
    lane.runtime.intake(INTAKE.to_string()).await;
    lane.wait_for("working").await;
    lane.executor_turn("first", "almost").await;
    let repairing = lane.wait_for("repairing").await;
    restart(&mut lane).await;
    let restored = lane.status().await.unwrap();
    assert_eq!(
        (
            restored.contract_id,
            restored.repairs_used,
            restored.phase.as_str()
        ),
        (repairing.contract_id, 1, "not_verified")
    );
    assert_eq!(lane.ports.repairs.lock().unwrap().len(), 1);
    lane.executor_turn("next-human-turn", "still not").await;
    let failed = lane.wait_for("did_not_pass").await;
    assert_eq!(failed.repairs_used, 1);
    assert_eq!(lane.ports.repairs.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn accepted_defeat_consumes_allowance_even_with_stale_status() {
    let mut lane =
        lane(FakePorts::new(CONTRACT_DRAFT).checks(&[StepOutcome::Fail, StepOutcome::Fail])).await;
    lane.runtime.intake(INTAKE.to_string()).await;
    let before_repair = lane.wait_for("working").await;
    lane.executor_turn("first", "almost").await;
    lane.wait_for("repairing").await;
    lane.ledger
        .put_record(STATUS_KIND, &lane.thread_id.to_string(), &before_repair)
        .await
        .unwrap();
    restart(&mut lane).await;
    assert_eq!(lane.status().await.unwrap().repairs_used, 1);
    lane.executor_turn("second", "still not").await;
    lane.wait_for("did_not_pass").await;
    assert_eq!(lane.ports.repairs.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn changed_capture_policy_blocks_recovery_without_erasing_responsibility() {
    let mut lane = lane(FakePorts::new(CONTRACT_DRAFT)).await;
    lane.runtime.intake(INTAKE.to_string()).await;
    lane.wait_for("working").await;
    let contract = lane.contract().await.unwrap();
    lane.runtime.stop().await;
    Arc::get_mut(&mut lane.runtime)
        .expect("no active worker")
        .profile
        .excluded_paths
        .push("answer.txt".to_string());
    restart(&mut lane).await;
    assert_eq!(lane.contract().await, Some(contract.clone()));
    let blocked = lane.status().await.unwrap();
    assert_eq!(
        lane.runtime.state.lock().await.phase,
        super::super::Phase::RecoveryBlocked
    );
    assert_eq!(
        (
            blocked.contract_id,
            blocked.phase.as_str(),
            blocked.class.as_str()
        ),
        (Some(contract.id.0), "not_verified", "infrastructure")
    );
    lane.runtime.intake(INTAKE.to_string()).await;
    lane.executor_turn("must-not-verify", "done").await;
    assert!(lane.ports.checked.lock().unwrap().is_empty());
    assert_eq!(lane.ports.draft_prompts.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn a_drafter_aborted_by_shutdown_leaves_the_issuance_to_resume_not_an_abstention() {
    let ports = FakePorts::new(CONTRACT_DRAFT)
        .checks(&[StepOutcome::Pass])
        .reviews(&[SUPPORT_REVIEW]);
    *ports.draft_aborts.lock().unwrap() = 1;
    let mut lane = granted(ports, None).await;
    lane.runtime.intake(INTAKE.to_string()).await;
    // Codex aborts the drafter's worker turn as its process stops: nothing was decided
    let interrupted = lane.wait_for("not_verified").await;
    assert_eq!(
        (
            interrupted.class.as_str(),
            interrupted.resting,
            interrupted.contract_id
        ),
        ("execution_interrupted", true, None)
    );
    let admitted = grant(&lane).await;
    restart(&mut lane).await;
    let restored = lane.status().await.unwrap();
    assert_eq!(
        (restored.phase.as_str(), restored.resting),
        ("drafting", false)
    );
    lane.runtime.intake("Continue.".to_string()).await;
    lane.wait_for("working").await;
    lane.executor_turn("first", "done").await;
    lane.wait_for("supported").await;
    let prompts = lane.ports.draft_prompts.lock().unwrap().clone();
    assert_eq!(prompts.len(), 2);
    assert!(
        prompts
            .iter()
            .all(|prompt| prompt.contains(INTAKE) && !prompt.contains("Continue."))
    );
    assert_eq!(journaled(&lane, ExperimentKind::Intake).await.len(), 1);
    assert_eq!(journaled(&lane, ExperimentKind::Issue).await.len(), 1);
    assert_eq!(grant(&lane).await, admitted);
}
