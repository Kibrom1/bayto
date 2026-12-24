# Bayto readiness log

Read this file first, every session. It is the memory between rounds: do not redo, undo or contradict an
entry below. The Technical Writer appends to it after every approved fix, in the same change as the fix.

## Standing instructions (production-readiness review, open ended, continuous)

Work in small rounds. Each round: take the single highest-risk **Open** item (or find one), fix it with a test,
prove it, get it reviewed, log it. Then the next round.

Review areas, in order of risk:
1. **Reliability**: swallowed failures, sessions stuck in `starting` or `cancelling`, missing timeouts on sandbox
   and `claude -p` calls, unbounded retries, races on the shared sandbox and repository, crash safety of file and DB writes.
2. **Security**: auth bypass, secrets in logs or error text, command injection (control panel, sandbox argv), path
   traversal, host and CORS checks, what each seat's tool permissions really allow.
3. **Data**: migrations up and down, foreign keys and deletes (deleting a task that has a sandbox row fails),
   idempotency of start, stop and resume.
4. **Cost control**: the dollar cap is checked before each turn, runaway loops, token accounting, local-model fallback.
5. **Operability**: readable logs with the real cause, health checks, start-up order, clear user-facing errors.
6. **Usability**: the Services page and the room: states, empty and error cases, keyboard and narrow screens.
7. **Tests**: missing edge cases, flaky tests, anything important that is untested.

Rules:
- One change per round. Smallest diff that fixes it. No drive-by refactors.
- Every fix has a test that fails before and passes after.
- Tester runs the new test alone, then the full suites, and reports the exit codes.
- Reviewer rejects untested changes and any change in behaviour other parts depend on that is not called out.
- Anything that cannot be fixed or tested here goes to **Open** below with severity, evidence and a suggested fix.
- Never touch secrets, `.env` files, git remotes or CI credentials. Do not push.
- When a round finds nothing above `low`, record that here and pick the next area.

Test commands the team may run: `cd agent-comms && uv run pytest`, `cd orchestrator && uv run pytest`,
`cd web && npx vitest run`.

## Fixed (newest first)

| Date | Issue | Severity | Change | Test | PR |
|---|---|---|---|---|---|
| 2026-12-24 | A Build whose tests had passed was paused, because its tester wrote honestly that the tool prints no exit code; a reply did not get it going again. A Build with an old test that cannot run in the sandbox had no way to finish | high | Bayto records how each command ended and goes by that; a reply gives the tester another turn; a failure the person accepts goes on to review, and the result then says the tests did not pass | `test_what_bayto_recorded_decides_whether_the_tests_passed`, `test_a_failing_test_passes_only_when_the_person_accepted_it_and_the_result_says_so`; both cases live | #282 |
| 2026-12-24 | The sections of a result were shown sorted by the length of their names, because the database stores them that way | low | a result is also kept as it was written, and the room, the export and follow-up questions use that; older results stay as they are | `test_a_result_is_shown_with_its_sections_in_the_order_they_were_written` | #281 |
| 2026-12-24 | A discussion in which everybody agreed went on to the round limit, because every added detail counted as a new argument | medium | the moderator also says whether all recommend the same course; once everybody has spoken twice, details no longer keep the discussion going | `test_refining_a_plan_everybody_agrees_on_is_not_a_new_argument_once_all_have_spoken_twice`; replayed on six real discussions | #280 |
| 2026-12-24 | An attached folder skipped its PDF and Office files without saying so | medium | they are read too, each up to the same length as a text file; files that cannot be read are named | `test_a_folder_includes_its_pdf_and_office_files_and_names_the_ones_it_cannot_read` | #279 |
| 2026-12-24 | Word, Excel and PowerPoint files were refused; text saved by older Windows programs reached the agents with damaged accents, and Excel's UTF-16 text export was called binary | medium | the text of Office files is read; text is decoded in the encoding it was saved in; files up to 20 MB, and a larger one is named instead of failing without a reason | `test_office_text.py`; live with a Word offer and a spreadsheet | #278 |
| 2026-12-24 | A note written to a paused session, or a document added to it, did not appear in the transcript until Resume, so it looked lost | medium | the room fetches the transcript again after each of them | `fetches the transcript again after a note to a paused session, whose stream has ended`; in the browser | #277 |
| 2026-12-24 | Documents can only be added inside a running session, so the first agent spoke, and was paid for, before it could see them | medium | "Wait for my documents" on the setup page opens the room paused; Start sets the team going | `test_a_session_can_open_paused_and_take_documents_before_anyone_speaks`; in the browser with two quotes | #276 |
| 2026-12-24 | An attached document was paid for in full on every turn, because each turn is a new process and nothing in the message was reused | medium | whole documents are sent as a block of their own, marked for caching, so a seat pays full price only the first time | `test_reference_material_is_a_block_of_its_own_marked_for_caching`, `test_a_refused_cache_mark_runs_the_turn_again_as_plain_text`; live, one seat's turn went from $0.077 to $0.033 | #275 |
| 2026-12-24 | In open chat the last speaker could get the floor again while others had a hand up | low | everyone else with a hand up goes first | `test_the_last_speaker_goes_on_only_if_nobody_else_wants_the_floor` | #275 |
| 2026-12-24 | With the Claude usage limit reached, starting a session said to sign in again, which changes nothing | medium | the message says the account is out of usage and passes on when Claude says it resets | `test_a_used_up_limit_is_not_called_a_login_problem`; seen live | #274 |
| 2026-12-24 | Every agent the app ran was briefed with this project's own developer rules and with messaging commands it was refused; a task without a repository had Bayto's source mounted; a project's `AGENTS.md` was not loaded | high | app teams get a brief about their own session, an empty project when the task has none, and the sandbox's own `CLAUDE.md` is left out | `test_provision.py`, `test_gateway.py`, `test_dynamic_roster.py`; live debate and Build | #273 |
| 2026-12-24 | Every agent turn loaded the person's own Claude plugins, skills and account connectors (mail, files, a trading account) into the sandbox. Their use was refused, but agents could see the names, and they were more than half of what a discussion turn cost | high | a turn loads only the tools its role may use, no connectors and no skills; the repository's own `CLAUDE.md` / `AGENTS.md` are still read | `test_a_turn_loads_only_the_tools_its_role_may_use_and_nothing_of_the_accounts_own`; live | #272 |
| 2026-12-24 | A Build started after a follow-up would have been given only the follow-up's answer, not the decision itself | high | a Build gets the task's newest answer and up to three newer follow-up answers, each marked with its question | `test_a_build_gets_the_tasks_answer_and_the_newest_follow_ups` | #271 |
| 2026-12-24 | A debate's result opened with who argued better, and the decision came second | low | answer, decision and recommendation come before the verdict, in the room and in the export | `Synthesis.test.tsx`; live | #271 |
| 2026-12-24 | After a discussion there was no way to ask about its answer: a new session started the whole task again | high | "Ask this team about its answer" in a finished room starts a session with the same team, the earlier answer and the question | `test_a_finished_team_can_be_asked_a_follow_up_question`, `test_a_follow_up_gives_the_seats_and_the_write_up_the_earlier_answer_and_the_question`; live | #271 |
| 2026-12-24 | Going from one room straight to the next kept the old conversation and its message counter | medium | one room instance per session | `BaytoRoom.test.tsx` | #271 |
| 2026-12-24 | The setup page estimated $12 for Builds that cost about $0.60 | medium | the estimate uses what the person's last whole sessions of that mode cost (from three on) and says so; the Build fallback is $1 a seat instead of $3 | `test_a_mode_says_what_its_past_sessions_cost`, `SessionSetup.test.tsx` | #270 |
| 2026-12-24 | Every moderator call carried Claude Code's coding instructions, the person's own plugins and CLAUDE.md, and left a folder in `~/.claude/projects` | medium | own system prompt, safe mode, no session file; the smallest call fell from 3,167 to 920 input tokens | `test_moderator_calls_carry_only_what_the_moderator_needs`; live | #270 |
| 2026-12-24 | On the setup page "Add to roster" covered the agents' tags, and all of these buttons had the same name for a screen reader | low | the button reads "Add" and is named after its agent; long tags wrap | browser at 1211 px | #270 |
| 2026-12-24 | A session that ran out of budget was a dead end: a Build with its code already committed had to start again from the plan | high | `POST /sessions/{id}/extend` raises the total and carries on in the same session; "New total budget" in the room | `test_extend_*`, `test_a_new_write_up_replaces_the_one_from_an_earlier_ending`; live, a Build stopped at $0.32 finished at $0.62 | #269 |
| 2026-12-24 | Error messages showed plumbing: "POST /sessions/a32844ba-.../extend failed: 422 ..." before the useful sentence | medium | the app shows only the server's sentence | `errors.test.ts` | #269 |
| 2026-12-24 | The change set named the wrong command ("exit 0 with_tax"): it took the first word in backticks | medium | the task's test command first, then the command with an exit code on its line | `test_the_command_shown_is_the_one_that_was_run_not_the_first_code_word` | #269 |
| 2026-12-24 | A discussion that reached its dollar budget ended with no result: people paid for every turn and got no answer | high | the budget keeps back the price of one average turn for the write-up (two with a chosen writer); it is skipped only if it would cross the cap | `test_a_discussion_that_runs_out_of_budget_still_gets_its_write_up_within_the_cap`; live, $0.59 of $0.70 with a write-up | #268 |
| 2026-12-24 | Brainstorm phases counted turns, not rounds: with three agents, gathering ideas stopped before the third had spoken, and a restart began again at the first phase | high | a phase lasts whole rounds and is worked out from the stored turns; the room is told when the next phase starts | `test_a_phase_lasts_whole_rounds_and_survives_a_restart`; live with three agents | #268 |
| 2026-12-24 | A debate was one more friendly discussion: seats were never told the mode, both agreed in their first turns, and the write-up said nobody argued the other side | high | each mode has a `seat_prompt_hint`; debaters test the main alternative and stop repeating themselves | `test_seats_are_told_how_their_mode_works`; same question live before and after | #267 |
| 2026-12-24 | Two agents with nothing new still had to repeat themselves three times before a debate ended | medium | when seats take turns, one lap without a new argument is enough (never below 2 turns) | `test_a_lap_without_a_new_argument_ends_a_round_robin_discussion` | #267 |
| 2026-12-24 | `POST /sessions` dropped a misspelled budget field and ran with no spending cap | high | unknown budget fields are a 422 | `test_api_sessions.py` (budget cases) | #266 |
| 2026-12-24 | Seats sent without a number had no defined speaking order | medium | they speak in the order they were listed | `test_seats_without_a_number_speak_in_the_order_they_were_listed` | #266 |
| 2026-12-24 | A task's title, brief, output type and success criteria could not be changed after creating it | medium | Edit task (`PUT /tasks/{id}`), refused while a session runs; `GET /tasks` includes the success criteria | `test_a_task_can_be_edited_unless_a_session_is_running`; TaskBoard test; browser | #266 |
| 2026-12-24 | The task list offered "New session" on a running task (refused only at the end of setup), and "Resume" only opened the room | low | not offered while one runs; it says "Open room" | TaskBoard tests | #266 |
| 2026-12-24 | The row menu stayed open over the list after a choice; small lists in a write-up filled a screen with headings | low | the menu closes; short entries are one line per field | TaskBoard and Synthesis tests; browser | #266 |
| 2026-12-24 | A normal Build stopped with "blocked": the developer committed with `git -C <repository> add`, which its rules refused | high | the same git commands are allowed for that exact folder; the prompt says a turn starts in the repository; the pause note says replying can help | `test_git_with_the_repositorys_own_path_is_allowed_for_the_same_commands_only`; live Build finished unaided | #265 |
| 2026-12-24 | A write-up told the reader to doubt a real commit, because the writer's own scratch folder is not a git repository | medium | every moderator call says its own folder means nothing about the team's repository | `test_the_moderator_is_told_its_own_folder_is_not_the_teams_repository` | #265 |
| 2026-12-24 | The Services panel took its port but did not answer for up to half a minute (a computer-name lookup), and the page was blank meanwhile | medium | no lookup; the page says it is looking for the panel and gives up after 8 s | `test_the_panel_opens_without_looking_up_the_computers_name`; Services.buttons tests | #265 |
| 2026-12-24 | Services said the orchestrator and web app were stopped when `bayto-up.sh` had started them, and its settings defaulted to old models | medium | whatever serves the port counts as running and is not started twice; same defaults as `bayto-up.sh` | `test_a_service_started_elsewhere_counts_as_running_and_is_not_started_twice` | #265 |
| 2026-12-24 | New task: typing at once went nowhere, because Chrome focused the scrolling body instead of the title | medium | dialogs put the focus in their first field | `Dialog.test.tsx`; browser | #265 |
| 2026-12-24 | A task marked "changes code" opened setup on Debate | medium | it starts on Build | SessionSetup test; browser | #265 |
| 2026-12-24 | Build result: review and test report showed raw Markdown, and "test_prices.py" became the heading "Test prices.py" | low | rendered; only field names are reworded | ChangeSet and Synthesis tests; browser | #265 |
| 2026-12-24 | Archiving a task's only session made the board say "Not started", and no link led to that discussion or to any earlier one | high | "Archived" status and filter; Past sessions list | `test_a_tasks_archived_and_earlier_sessions_can_still_be_found`; TaskBoard tests; browser | #263 |
| 2026-12-24 | Agents' Markdown was shown raw: asterisks, table pipes, code fences | medium | rendered; images become links, HTML stays text | `Markdown.test.tsx`; live | #263 |
| 2026-12-24 | The result card and the export could put reasons above the decision (the database reorders fields) | low | the answer comes first | `puts the answer first whatever order the fields arrive in` | #263 |
| 2026-12-24 | The agent form said "Standard (Sonnet 5.5)", but such an agent runs on Sonnet 5 | medium | the form names the model really used | `test_get_models_returns_the_catalogue_and_default`; browser | #263 |
| 2026-12-24 | Known high-severity advisories in web packages (react-router, parse5, undici) | medium | patched versions | `npm audit`: 0 | #263 |
| 2026-12-24 | A room left open on a session deleted elsewhere kept asking for it every few seconds and said nothing | low | says it was deleted and stops asking | `says so and stops asking when the session is deleted while the room is open`; live | #262 |
| 2026-12-24 | The start text showed a command ("sbx env create"); the model pickers on the setup page were unstyled | low | plain words, shared field style | seen in a browser | #262 |
| 2026-12-24 | The moderator's own model calls (summaries, scoring, the write-up) were missing from the spend and from the dollar cap | high | every call goes to the session's ledger | `test_the_moderators_own_calls_count_towards_the_dollar_cap`, `test_what_a_call_cost_is_collected_once_and_a_rejected_reply_counts_too` | #260 |
| 2026-12-24 | Room at desktop width: "Team & context" did nothing, the roster line ran out of its panel, "Jump to latest" covered the result | low | hidden, wrapped, hidden once ended | seen in a browser, desktop and phone width | #260 |
| 2026-12-24 | The final write-up can say nobody looked at the files when an agent did: the writer saw the replies, not the tools used | low | each turn keeps the names of its tools and the writer gets them | `test_the_write_up_is_told_which_tools_each_turn_used`; live | #261 |
| 2026-12-24 | After Bayto restarted, a paused session refused messages and attachments, though the room said they were saved for Resume | high | a paused session is written to directly, and the note shows in the transcript at once | `test_a_paused_session_takes_a_message_after_bayto_restarted` | #259 |
| 2026-12-24 | A message to a session that had ended was accepted and then lost | medium | refused (409) | `test_a_message_to_an_ended_session_is_refused_not_lost` | #259 |
| 2026-12-24 | Build-only agents could be added to a discussion, and anyone to a Build, where they never spoke | medium | refused, and not offered in the room | `test_a_build_agent_cannot_join_a_discussion`, `test_nobody_can_be_added_to_a_build` | #259 |
| 2026-12-24 | With auto-resume on, a session that hit the usage limit and was later paused by hand was un-paused | medium | pause, resume and end cancel the schedule | `test_what_the_person_does_cancels_the_automatic_resume` | #258 |
| 2026-12-24 | A repository could be swapped while a Build ran in it, so the change set was read from the wrong one | medium | refused while a session is running (409) | `test_the_repository_cannot_be_swapped_under_a_running_session` | #258 |
| 2026-12-24 | The task board had no fixed order, and showed the old finished session while a new one was starting | medium | newest first; a running session wins; two queries instead of two per task | `test_tasks_are_listed_newest_first_and_do_not_move_when_one_changes`, `test_a_session_that_is_starting_is_shown_instead_of_the_finished_one` | #258 |
| 2026-12-24 | A weekly limit's reset date was not understood, so the pause note gave no reset time | low | dates like `resets Oct 26, 9pm` are read and shown | `test_a_weekly_limit_with_a_date_gives_that_day` | #258 |
| 2026-12-24 | The exported record of a Build said nothing about the code | low | a "Code changes" section with branch, commits, tests, review and pull request | `test_a_build_record_says_what_changed` | #258 |
| 2026-12-24 | On Resume the host ran `git status` in the repository before undoing git settings the agents may have planted | high | the guard runs first; what it undid is still reported in the change set | `test_tampering_found_on_resume_is_undone_and_still_reported_at_the_end` | #257 |
| 2026-12-24 | Work that was tested but never committed was still "ready to merge", so the pull request would lack it | high | uncommitted edits make it "needs you" and are named; new files are named | `test_edits_that_were_tested_but_never_committed_are_not_ready_to_merge` | #257 |
| 2026-12-24 | After `gh` failed once, the retry was refused and blamed on the agents: Bayto's own push had edited `.git/config` | medium | the push no longer writes tracking settings | `test_a_retry_is_not_refused_because_of_baytos_own_push` | #257 |
| 2026-12-24 | Told that `origin` was missing, a person who added it had it removed again by the git guard | medium | harmless additions made outside a run are kept; anything that can run or redirect is still undone | `test_the_remote_the_person_was_told_to_add_is_kept`, `test_a_setting_that_could_redirect_or_run_something_is_still_refused` | #257 |
| 2026-12-24 | A Build paused with unfinished edits could not be resumed ("commit or stash them") | medium | allowed when the repository is already on the build branch | `test_resuming_on_the_build_branch_keeps_the_teams_unfinished_edits` | #257 |
| 2026-12-24 | A pull request that already existed left the session stuck on an error | low | it is found and recorded | `test_a_pull_request_that_already_exists_is_recorded` | #257 |
| 2026-12-24 | Renamed files and names with accents were shown garbled in the change set | low | read with `-z` | `test_renames_and_unusual_file_names_are_listed_as_they_are` | #257 |
| 2026-12-24 | The task board loaded once, so a finished session kept showing as live; a session being cancelled offered Delete | medium | refresh every 10 s while visible; `cancelling` counts as live | `keeps the statuses current while it is open` | #256 |
| 2026-12-24 | When a new session could not start (an expired login, say), every retry left another unused session on the task | low | the session is removed again and the reason stays on screen | `removes the new session when it cannot start, and shows why` | #256 |
| 2026-12-24 | An agent added to a running session had no seat in the sandbox, so its first turn failed and the session paused | high | the sandbox is rebuilt with the current roster before a new seat's first turn | `test_an_agent_added_while_running_gets_a_seat_and_speaks`, `test_a_seat_that_cannot_be_added_pauses_with_the_reason` | #255 |
| 2026-12-24 | Pressing Start or Resume several times at once launched several runners; two sessions of one task could start together | high | row locks on the session and its task | `test_two_starts_at_once_launch_one_runner`, `test_two_sessions_of_one_task_cannot_start_at_once` | #254 |
| 2026-12-24 | Restarting Bayto set an ending session back to `active`, so it ran on | high | a relaunch keeps `stopping`/`cancelling` and never revives an ended or paused session | `test_a_restart_finishes_a_stop_instead_of_running_the_session_again`, `test_a_session_ended_while_it_was_relaunching_stays_ended` | #254 |
| 2026-12-24 | End & synthesize on a paused session closed it without a synthesis | medium | a runner that only writes it up | `test_ending_a_paused_session_still_writes_the_summary` | #254 |
| 2026-12-24 | One failed model call for the summary or synthesis failed the whole session and lost a Build's change set | medium | summary: continue and catch up; synthesis: pause, retry on Resume | `test_a_failed_summary_does_not_end_the_session_and_is_caught_up`, `test_a_failed_write_up_pauses_and_resume_writes_it` | #254 |
| 2026-12-24 | A resumed turn missed the human's notes, and a removed seat got its failed turn back on every Resume | medium | notes since the seat's previous assignment; muted and removed seats are skipped | `test_a_resumed_turn_carries_what_the_human_said`, `test_resume_moves_on_when_the_seat_that_could_not_run_was_removed` | #254 |
| 2026-12-24 | With the first seat muted, `max_rounds` was never reached; with every seat muted the session crashed | medium | rounds count laps; all muted pauses | `test_rounds_still_count_when_the_first_seat_is_muted`, `test_muting_every_agent_pauses_instead_of_crashing` | #254 |
| 2026-12-24 | Discussion seats sent their argument to each other with `crew send` and gave the room only a receipt, so the transcript, summary and synthesis missed the substance | medium | streamed discussions deny `crew`/`handoff`, say the reply is public, start no long-lived seats, and retry a failed turn as a fresh one | `test_discussion_seats_may_message_each_other_only_without_streamed_turns`, `test_a_streamed_discussion_retries_fresh_and_tells_the_seat_its_reply_is_public`, `test_a_streamed_discussion_pauses_when_the_retry_fails_too` | #253 |
| 2026-12-24 | A discussion on a task with a workspace was given this project's repository, not the task's, so it reported the task's files as missing | medium | discussions mount the task's repository; seats outside Build lose every tool that edits or runs commands | `test_a_discussion_gets_the_tasks_repository_and_cannot_change_it`, `test_a_discussion_whose_repository_is_gone_says_so`, `test_discussion_prompt.py` | #252 |
| 2026-12-23 | A new session of a task saw the team's messages, state and long-lived seats of earlier sessions (shared sandbox) | high | `begin_session` ends the old seats and moves their files to `~/.bayto-sessions` in the sandbox, once per session; Resume and restart change nothing | `test_sandbox_sessions.py` | #250 |
| 2026-12-23 | A task's running sandbox was reused whatever team the next session asked for: old models and briefs, no seat for a new role, the wrong repository mounted (Continue as Build) | high | `sandbox.team` records what it was built from; a session it does not fit rebuilds it | `test_a_session_with_another_team_gets_the_sandbox_rebuilt`, `test_team_fits` | #250 |
| 2026-12-23 | A turn that hangs had no time limit | medium | streamed turns stop after `BAYTO_TURN_TIMEOUT_SECONDS` (default 3600) and pause with the reason, without a retry | `test_turn_time_limit.py` | #250 |
| 2026-12-23 | An abandoned turn (limit, Pause, Stop) kept running inside the sandbox after its host client was ended | medium | the turn records its PID and is ended inside the sandbox | `test_a_cancelled_turn_is_ended_inside_the_sandbox_too`, `test_kill_turn_ends_claude_only` (Linux) | #250 |
| 2026-12-23 | `sbx` probes, notify, stop, remove and `ls` had no time limit; a stuck `sbx` hung start-up | medium | every call has one | `SessionRunner` in `test_sandbox_sessions.py` | #250 |
| 2026-12-23 | Deleting a task that has a sandbox row failed with a foreign key error | medium | the sandbox is removed (best effort) and its row deleted | `test_deleting_a_task_removes_its_sandbox_and_survives_a_failing_sbx` | #250 |
| 2026-12-23 | Start-up showed the step but not how long it had run; an expired sandbox login was shown as "sandbox couldn't be created" | low | `stage_seconds` on `GET /sessions/{id}`, shown in the room; its own banner text | `BaytoRoom.test.tsx` | #250 |
| 2026-11-05 | Sandbox `claude` login expiry was only discovered on the first turn | medium | `check_login` probes it at start | `test_local_sandbox.py` | 68da80b |
| 2026-11-02 | Build seats worked on a stale local `main`, so fixed issues were found again | medium | `readiness-loop.py --repo` fast-forwards the Build repo before each round | `scripts/tests` | #245 |
| 2026-11-02 | `handoff wait --to <typo>` waited out the whole timeout; `wait --interval -1/nan/inf` crashed; extra arguments to `ack`/`claim`/`stage`/`reports` were silently ignored | medium | unknown roles, bad timings and extra arguments exit 2 with a `handoff:` message before anything is written | `test_wait_unknown_role_is_a_usage_error`, `test_wait_bad_interval_or_timeout_is_a_usage_error`, `test_latest_report_unknown_role_is_a_usage_error`, `test_extra_arguments_are_usage_errors` | #247 |
| 2026-11-02 | A crash mid-send/stage left `claims/.seq.lock` behind, so every later `handoff send`/`stage`/`report` failed for good ("could not take the sequence lock") | high | a lock older than 60 s is removed with a message; the error says how to clear it by hand | `test_stale_seq_lock_is_broken` (handoff and crew-notify-fallback), `test_fresh_seq_lock_is_not_broken` | #247 |
| 2026-11-02 | Build seats were refused `git show`, and seats joined commands with `;` (refused) | low | developer and tester may run `git show`; every seat prompt says one command per call | `test_build_policy.py` | #241 |
| 2026-11-02 | `handoff stage` rewrote `state.json` without the seq lock `send` holds: lost update, duplicate message seq | high | `Factory._state_lock()` taken by `state_set` and `next_seq` | `test_state_set_waits_for_seq_lock`, `test_concurrent_stage_and_send_do_not_lose_updates` | #240 |
| 2026-11-01 | A session stopped while paused stayed in `stopping`/`cancelling` and blocked the task | high | stop with no live runner ends the session (`user_stop_no_runner`) | `test_api_sessions.py` | #238 |
| 2026-11-01 | A paused session re-paused at once on Resume after two turns without a VERDICT | medium | a person's note gives the seat another attempt | `test_floor_pipeline.py` | #236 |
| 2026-10-30 | Atomic writes in `handoff_compat` and `crew_notify_fallback` did not fsync before rename | medium | flush + fsync before `os.replace` | `test_atomic_write_*_fsyncs_before_rename` | #233 |
| 2026-10-30 | Sandbox command failures hid the real cause (gRPC noise on stderr, synthetic error messages) | high | `failure_cause` ignores noise and reads the synthetic assistant text | `test_seat_cannot_run.py` | #229, #230 |
| 2026-10-30 | Services page: session Stop returned 422 (no body) | medium | panel sends `{"synthesize": false}` | `scripts/tests/test_control_start_all.py` | #232 |
| 2026-10-28 | Session start and resume returned 503 before 404 and 409 | medium | existence and state checks run before the login check | `test_login_check.py` | #224 |
| 2026-10-28 | A failed seat turn left the session `active` forever | high | two failures in a row pause the session with the reason | `test_seat_cannot_run.py` | #225 |

## Open

| Severity | Issue | Evidence | Suggested fix |
|---|---|---|---|

## Findings from research and design sessions

(Researcher, UX Designer, Security Reviewer, QA Tester and E2E Tester add dated notes here.)

- 2026-12-24, live check of #250 on `sbx` v0.45.0-rc2 with real agents: a two-seat debate, Continue as Build on the same task
  (sandbox rebuilt in about 6 s, clean inbox), Pause during the architect's turn, Resume to `build_complete`, then deleting
  the task and its sandbox. All passed in the second full run; in the first the architect reported `blocked` (see Open).
  Ending a turn inside the sandbox was checked with a stand-in for `claude`; the one-hour limit has not been reached live.
- 2026-12-24: every local sandbox shares one Claude login, stored by `sbx`. It is separate from the host's `claude` login and
  expires separately. `/login` in any one sandbox renews it for all, so a rebuilt sandbox does not need its own.
- 2026-12-24, live run of the discussion repository change with real agents: both debaters named the bug's file and line, the
  repository was left on `main` with no changes, and Continue as Build, Pause, Resume and delete passed again.
- 2026-12-24, live run of the discussion messaging change with real agents: both turns carry the full argument and the
  synthesis uses them. The debate was active 17 s after start (98 s in an earlier run that day, with the long-lived seats).
  Continue as Build, Pause, Resume and delete passed again. The retry of a failed turn was checked in tests only.
- 2026-12-24, live with real agents: an agent added to a running debate spoke in its turn, and End while paused wrote one
  synthesis (`user_stop`) in 9 s.
- 2026-12-24, live with real agents: paused a debate, restarted Bayto, sent a message, resumed; the next agent followed it.
- 2026-12-24, live: a one-turn session cost $0.116 in turns and $0.029 in moderator calls; the room now shows $0.15.
