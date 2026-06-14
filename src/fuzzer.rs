#[cfg(windows)]
use std::ptr::write_volatile;
use std::sync::{Arc, Mutex};

use anyhow::{Context, Result};
#[allow(unused_imports)]
use libafl::Fuzzer; // This may be marked unused, but will make the compiler give you crucial error messages
use libafl::{
    corpus::{Corpus, Testcase, minimizer::MapCorpusMinimizer},
    events::{Event, EventFirer, EventWithStats, ExecStats},
    executors::HasObservers,
    feedback_or,
    feedbacks::{CrashFeedback, Feedback, MapFeedback, TimeFeedback},
    fuzzer::{ExecutesInput, HasObjective, StdFuzzer},
    mutators::HavocScheduledMutator,
    observers::{CanTrack, MultiMapObserver, TimeObserver},
    schedulers::{
        IndexesLenTimeMinimizerScheduler, PowerQueueScheduler, powersched::PowerSchedule,
        testcase_score::LenTimeMulTestcasePenalty,
    },
    stages::{CalibrationStage, StdPowerMutationalStage},
    state::{HasCorpus, HasExecutions, HasSolutions},
};
use libafl_bolts::{current_time, prelude::OwnedMutSlice, tuples::tuple_list};
use log::error;

use crate::{
    configuration::Configuration,
    coverage_clients::{
        CoverageClient,
        endpoint::{EndpointCoverageClient, setup_endpoint_coverage},
        setup_line_coverage, validate_instrumentation,
    },
    executor::SequenceExecutor,
    initial_corpus::minimize_corpus,
    input::OpenApiInput,
    monitors::construct_event_mgr,
    openapi::{parse_api_spec, spec::Spec},
    openapi_mutator::havoc_mutations_openapi,
    reporting::generate_report_path,
    state::OpenApiFuzzerState,
    types::{
        CombinedMapObserverType, CoverageFeedbackType, EventManagerType, ExecutorType, FuzzerType,
        ObserversTupleType, OpenApiFuzzerStateType, SchedulerType,
    },
};

lazy_static! {
    static ref API: Result<Box<Spec>, anyhow::Error> = Configuration::get()
        .map_err(anyhow::Error::msg)
        .and_then(parse_api_spec);
}

/// Main fuzzer function.
///
/// Sets up the various nuts and bolts required by LibAFL and runs the fuzzer until the configured
/// timeout is reached, or until a (ctrl-c) interrupt is caught.
pub fn fuzz() -> Result<()> {
    // Preparatory stuff
    let config = &Configuration::get().map_err(anyhow::Error::msg)?;
    let api = API.as_ref().map_err(anyhow::Error::msg)?;

    crate::setup_logging(config);
    let report_path = config.report.then(generate_report_path);

    let initial_corpus = crate::initial_corpus::initialize_corpus(
        api,
        config.initial_corpus.as_deref(),
        &report_path.as_deref(),
    );
    let mut state_uninit = OpenApiFuzzerState::new_uninit(initial_corpus, *api.clone())?;

    let mutator_openapi = HavocScheduledMutator::new(havoc_mutations_openapi());

    // Event manager
    let mut mgr = construct_event_mgr();

    // Observers & feedback initialization
    let mut endpoint_coverage_client = setup_endpoint_coverage(api)?;
    let mut code_coverage_client = setup_line_coverage(config, &report_path)?;
    let combined_map_observer: CombinedMapObserverType<'_> =
        construct_observer(&mut endpoint_coverage_client, &mut code_coverage_client);
    let time_observer = TimeObserver::new("time");
    let time_feedback = TimeFeedback::new(&time_observer);
    let coverage_feedback: CoverageFeedbackType = MapFeedback::new(&combined_map_observer);

    // Stages
    let calibration = CalibrationStage::new(&coverage_feedback);
    let power: StdPowerMutationalStage<_, _, OpenApiInput, _, _, _> =
        StdPowerMutationalStage::new(mutator_openapi);
    // The order of the stages matter!
    let mut stages = tuple_list!(calibration, power);

    // Scheduler
    let scheduler = construct_scheduler(config, &mut state_uninit, &combined_map_observer);

    // Corpus minimizer
    let minimizer: MapCorpusMinimizer<_, _, _, _, _, _, LenTimeMulTestcasePenalty> =
        MapCorpusMinimizer::new(&combined_map_observer);

    // Initialize state
    let mut objective = CrashFeedback::new();
    let mut collective_feedback = feedback_or!(
        coverage_feedback,
        time_feedback, // Time feedback, this one does not need a feedback state
    );
    let mut state = state_uninit.initialize(&mut objective, &mut collective_feedback)?;

    // Fuzzer
    let mut fuzzer = StdFuzzer::new(scheduler, collective_feedback, objective);

    // Stop early in case something's wrong with the code instrumentation
    validate_instrumentation(config, &mut code_coverage_client);

    // Create the executor for an in-process function with just one observer
    let collective_observer: ObserversTupleType = tuple_list!(combined_map_observer, time_observer);
    let mut executor = SequenceExecutor::new(
        collective_observer,
        api,
        config,
        code_coverage_client,
        endpoint_coverage_client,
    )?;

    // Initial corpus entries are executed during minimization, but minimization does not feed
    // crashes through the objective path. Import user-supplied crashing seeds first so they are
    // available in ./crashes immediately and can be used by deduplication benchmarks.
    if config.initial_corpus.is_some() {
        import_initial_corpus_crashes(&mut mgr, &mut state, &mut fuzzer, &mut executor)
            .context("Error while importing initial corpus crashes")?;
    }

    // Minimize corpus
    minimize_corpus(&mut mgr, minimizer, &mut state, &mut fuzzer, &mut executor)
        .context("Error during corpus minimization")?;

    log::debug!("Start fuzzing loop");
    executor.start_timer();
    loop {
        match fuzzer.fuzz_one(&mut stages, &mut executor, &mut state, &mut mgr) {
            Ok(_) => (),
            Err(libafl_bolts::Error::ShuttingDown) => {
                log::info!("[Fuzzing campaign ended] Thanks for using WuppieFuzz!");
                break;
            }
            Err(err) => {
                return Err(err).context("Error in the fuzz loop");
            }
        };
        // send update of execution data to the monitor
        let executions = *state.executions();
        if let Err(e) = mgr.fire(
            &mut state,
            EventWithStats::new(Event::Heartbeat, ExecStats::new(current_time(), executions)),
        ) {
            error!("Err: failed to fire event{e:?}")
        }
    }

    // Coverage reporting
    executor.generate_coverage_report_if_path(report_path.as_deref());

    Ok(())
}

fn import_initial_corpus_crashes<'a>(
    mgr: &mut EventManagerType,
    state: &mut OpenApiFuzzerStateType,
    fuzzer: &mut FuzzerType<'a>,
    executor: &mut ExecutorType<'a>,
) -> anyhow::Result<()> {
    let corpus_ids: Vec<_> = state.corpus().ids().collect();
    if corpus_ids.is_empty() {
        return Ok(());
    }

    log::info!(
        "Checking {} initial corpus entries for crashes before minimization",
        corpus_ids.len()
    );

    let mut imported = 0;
    for corpus_id in corpus_ids {
        let input = state.corpus().cloned_input_for_id(corpus_id)?;
        let exit_kind = fuzzer.execute_input(state, executor, mgr, &input)?;
        let observers = executor.observers();
        let is_objective =
            fuzzer
                .objective_mut()
                .is_interesting(state, mgr, &input, &*observers, &exit_kind)?;

        if is_objective {
            let mut testcase = Testcase::from(input.clone());
            testcase.set_parent_id_optional(Some(corpus_id));
            fuzzer
                .objective_mut()
                .append_metadata(state, mgr, &*observers, &mut testcase)?;
            state.solutions_mut().add(testcase)?;
            imported += 1;

            mgr.fire(
                state,
                EventWithStats::new(
                    Event::Objective {
                        input: Some(input),
                        objective_size: state.solutions().count(),
                    },
                    ExecStats::new(current_time(), *state.executions()),
                ),
            )
            .context("Firing objective event for initial corpus crash")?;
        }
    }

    log::info!(
        "Imported {imported}/{} initial corpus entries as crashes",
        state.corpus().count()
    );
    Ok(())
}

fn construct_scheduler<'a>(
    config: &'static Configuration,
    state: &mut OpenApiFuzzerStateType,
    combined_map_observer: &CombinedMapObserverType<'a>,
) -> SchedulerType<'a> {
    IndexesLenTimeMinimizerScheduler::new(
        combined_map_observer,
        PowerQueueScheduler::new(
            state,
            combined_map_observer,
            PowerSchedule::new(config.power_schedule),
        ),
    )
}

fn construct_observer<'a>(
    endpoint_coverage_client: &mut Arc<Mutex<EndpointCoverageClient>>,
    code_coverage_client: &mut Box<dyn CoverageClient>,
) -> CombinedMapObserverType<'a> {
    // Safety: libafl wants to read the coverage map directly that we also update in the harness;
    // this is only possible if it does not touch the map while the harness is running. In
    // single-thread fuzzing this is feasible, but it will likely prevent any kind of
    // multi-threading approach.
    MultiMapObserver::new("all_maps", unsafe {
        vec![
            OwnedMutSlice::from_raw_parts_mut(
                endpoint_coverage_client.get_coverage_ptr(),
                endpoint_coverage_client.get_coverage_len(),
            ),
            OwnedMutSlice::from_raw_parts_mut(
                code_coverage_client.get_coverage_ptr(),
                code_coverage_client.get_coverage_len(),
            ),
        ]
    })
    .track_indices()
}
