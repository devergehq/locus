//! Short reminders to post to the Floor, at the moments a lesson is fresh.
//!
//! Four moments: after a private message to another session, after a learnings
//! file was written, after a long time without a post, and after a permission
//! prompt that held the session up. Each one is a sentence or two beside a tool
//! result. None can stop, slow or change a call.
//!
//! Everything here is best effort. The state is one small file per session, and
//! whatever goes wrong with it (missing, broken, a full disk, two calls writing
//! at once) costs a reminder and nothing else. Without the `floor` binary, or
//! inside a subagent, nothing is said.

use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use locus_core::config::FloorConfig;
use serde_json::Value;
use sha2::{Digest, Sha256};

const MINUTE: u64 = 60_000;

/// A longer gap between two tool calls is a pause, not work, so only this much
/// of it counts. Otherwise a session left open overnight has "worked" all night.
const LONGEST_COUNTED_GAP: u64 = 5 * MINUTE;

/// Working time that must pass after any reminder before the next one about
/// working time, so that two never follow each other directly.
const QUIET_AFTER_REMINDER: u64 = 10 * MINUTE;

/// After a post, private messages are not counted for this much working time.
/// Agents are asked to post first and message then, and one that does so must
/// not be reminded every time.
const QUIET_AFTER_POST: u64 = 10 * MINUTE;

/// State of sessions that ended long ago is removed after this.
const STATE_TTL: Duration = Duration::from_secs(7 * 24 * 60 * 60);

/// What one session has done since its last post.
#[derive(Debug, Default, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(default)]
struct Since {
    /// When the last tool call was seen, in milliseconds since 1970.
    last_call: u64,
    /// Working time since the last post.
    worked: u64,
    /// Working time at which the working-time reminder may speak again.
    quiet_until: u64,
    /// How often the working-time reminder has spoken since the last post.
    work_reminders: u32,
    /// Private messages since the last post.
    messages: u64,
    /// Working time from which private messages are counted.
    messages_from: u64,
    /// Learnings files written since the last post.
    learnings: u64,
}

/// Note that a permission prompt appeared. Says nothing and cannot fail.
///
/// A hook on this event can allow or deny the call, so this returns nothing at
/// all: there is no value a caller could print by mistake.
pub fn note_permission_request(
    event: &Value,
    data_dir: &Path,
    paths: &std::ffi::OsStr,
    config: &FloorConfig,
    now: u64,
) {
    // Claude Code asks about these two the same way, but they are a plan and a
    // question that the session wanted read, not something that held it up.
    let meant_for_the_user = matches!(text(event, "tool_name"), "ExitPlanMode" | "AskUserQuestion");
    if config.remind_after_permission_wait_minutes == 0
        || meant_for_the_user
        || in_subagent(event)
        || !locus_core::floor::installed(paths)
    {
        return;
    }
    let Some(file) = wait_file(event, data_dir) else {
        return;
    };
    if let Some(dir) = file.parent() {
        let _ = std::fs::create_dir_all(dir);
    }
    let _ = std::fs::write(file, now.to_string());
}

/// Forget the prompts of this session that were never followed by their call.
///
/// A refused call leaves its time behind. The same command, run much later
/// without a prompt, would then look as if it had waited all that time. The
/// user's next prompt is the first sign that nothing is open any more.
pub fn forget_waits(event: &Value, data_dir: &Path) {
    let (Some(session), Ok(entries)) = (session(event), std::fs::read_dir(state_dir(data_dir)))
    else {
        return;
    };
    let start = format!("{session}.wait-");
    for entry in entries.flatten() {
        if entry.file_name().to_string_lossy().starts_with(&start) {
            let _ = std::fs::remove_file(entry.path());
        }
    }
}

/// The reminder to add beside this tool result, if one is due.
pub fn after_tool(
    event: &Value,
    data_dir: &Path,
    paths: &std::ffi::OsStr,
    config: &FloorConfig,
    now: u64,
) -> Option<String> {
    if !locus_core::floor::installed(paths) {
        return None;
    }
    let file = state_dir(data_dir).join(format!("{}.json", session(event)?));
    let mut since: Since = std::fs::read(&file)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok())
        .unwrap_or_default();

    // A subagent's post is a post, but the rest of its calls are not this
    // session's to be reminded about.
    if is_post(event) {
        since = Since {
            last_call: now,
            messages_from: QUIET_AFTER_POST,
            ..Since::default()
        };
        save(&file, &since);
        return None;
    }
    if in_subagent(event) {
        return None;
    }

    let waited = take_wait(event, data_dir, now);
    let learned = writes_learnings(event, data_dir);
    let said = since.next_reminder(event, waited, learned, config, now);
    save(&file, &since);
    said
}

impl Since {
    fn next_reminder(
        &mut self,
        event: &Value,
        waited: Option<u64>,
        learned: bool,
        config: &FloorConfig,
        now: u64,
    ) -> Option<String> {
        if self.last_call > 0 {
            self.worked += now.saturating_sub(self.last_call).min(LONGEST_COUNTED_GAP);
        }
        self.last_call = now;

        // Both are counted even when another reminder goes first.
        let learnings_due = learned && {
            self.learnings += 1;
            self.learnings == u64::from(config.remind_after_learnings_files)
        };
        let message_due = is_private_message(event) && self.worked >= self.messages_from && {
            self.messages += 1;
            gap_doubles_at(self.messages, config.remind_after_private_messages)
        };

        let limit = minutes(config.remind_after_permission_wait_minutes);
        let said = if let Some(waited) = waited.filter(|w| limit > 0 && *w >= limit) {
            format!(
                "A permission prompt held this session for about {}. If other agents \
                 could avoid the same prompt, post what caused it and what to do instead: \
                 floor say \"...\"",
                in_minutes(waited)
            )
        } else if learnings_due {
            "You just wrote lessons down. Which of them would help another session? Post those \
             too, without names or client details: floor say \"...\""
                .to_string()
        } else if message_due {
            "Could others use what you just sent? Post the lesson too, without names or client \
             details: floor say \"...\""
                .to_string()
        } else if self.work_due(config) {
            self.work_reminders += 1;
            format!(
                "You have worked for about {} without posting to the Floor. What \
                 surprised you, blocked you or got solved? Two lines are enough: floor say \"...\"",
                in_minutes(self.worked)
            )
        } else {
            return None;
        };
        self.quiet_until = self.worked + QUIET_AFTER_REMINDER;
        Some(said)
    }

    /// Due at the configured time, then at twice that, four times, and so on.
    fn work_due(&self, config: &FloorConfig) -> bool {
        let first = minutes(config.remind_after_working_minutes);
        let next = first.saturating_mul(1u64.checked_shl(self.work_reminders).unwrap_or(u64::MAX));
        first > 0 && self.worked >= next && self.worked >= self.quiet_until
    }
}

/// True at `first` times 1, 3, 7, 15 and so on: each gap is twice the last.
fn gap_doubles_at(count: u64, first: u32) -> bool {
    let first = u64::from(first);
    first > 0 && count.is_multiple_of(first) && (count / first + 1).is_power_of_two()
}

fn in_minutes(time: u64) -> String {
    match time / MINUTE {
        1 => "1 minute".to_string(),
        n => format!("{n} minutes"),
    }
}

fn minutes(count: u32) -> u64 {
    u64::from(count) * MINUTE
}

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// Remove what sessions that ended long ago left behind.
pub fn prune(data_dir: &Path) {
    let Ok(entries) = std::fs::read_dir(state_dir(data_dir)) else {
        return;
    };
    for entry in entries.flatten() {
        let old = entry
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|t| t.elapsed().ok())
            .is_some_and(|age| age > STATE_TTL);
        if old {
            let _ = std::fs::remove_file(entry.path());
        }
    }
}

// ---------- reading the event ----------

fn text<'a>(event: &'a Value, key: &str) -> &'a str {
    event.get(key).and_then(Value::as_str).unwrap_or("")
}

fn input<'a>(event: &'a Value, key: &str) -> &'a str {
    event.get("tool_input").map_or("", |v| text(v, key))
}

/// Claude Code adds `agent_id` to the events of a subagent's own calls.
fn in_subagent(event: &Value) -> bool {
    !text(event, "agent_id").is_empty()
}

/// A message sent to another session. A bare subscription carries no message.
fn is_private_message(event: &Value) -> bool {
    match text(event, "tool_name") {
        "SendMessage" => !input(event, "message").trim().is_empty(),
        name => name.starts_with("mcp__") && name.ends_with("__allele_sessions_prompt"),
    }
}

/// A file written in Locus's learnings folder, which no other project reads.
fn writes_learnings(event: &Value, data_dir: &Path) -> bool {
    let folder = data_dir.join("memory").join("learning");
    match text(event, "tool_name") {
        "Write" | "Edit" => Path::new(input(event, "file_path")).starts_with(folder),
        // A shell redirection into the folder. Other ways to write are missed.
        "Bash" => input(event, "command")
            .split('>')
            .skip(1)
            .filter_map(|rest| rest.split_whitespace().next())
            .any(|target| target.contains("/memory/learning/")),
        _ => false,
    }
}

/// A post to the Floor, through its tools or its command.
fn is_post(event: &Value) -> bool {
    match text(event, "tool_name") {
        "Bash" => runs_floor_post(input(event, "command")),
        name => {
            name.starts_with("mcp__")
                && [
                    "floor_say",
                    "floor_reply",
                    "floor_ask",
                    "floor_change",
                    "floor_topic_start",
                    "floor_lesson",
                ]
                .iter()
                .any(|post| name.ends_with(&format!("__{post}")))
        }
    }
}

/// Reads the words of a command, not its grammar. The worst a wrong answer can
/// do is move a reminder.
fn runs_floor_post(command: &str) -> bool {
    let mut words = command
        .split(|c: char| c.is_whitespace() || ";|&()`".contains(c))
        .filter(|w| !w.is_empty());
    while let Some(word) = words.next() {
        if word.rsplit('/').next() == Some("floor") {
            let verb = words.by_ref().find(|w| !w.starts_with('-'));
            if matches!(
                verb,
                Some("say" | "reply" | "ask" | "change" | "topic" | "lesson")
            ) {
                return true;
            }
        }
    }
    false
}

// ---------- the state ----------

fn state_dir(data_dir: &Path) -> PathBuf {
    data_dir.join("memory").join("state").join("floor")
}

/// The session id, reduced to what is safe in a file name.
fn session(event: &Value) -> Option<String> {
    let safe: String = text(event, "session_id")
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
        .take(100)
        .collect();
    (!safe.is_empty()).then_some(safe)
}

/// Where the time of a permission prompt is kept until its call has finished.
///
/// The prompt's event has no id for the call, but its tool name and input are
/// the same as in the event after the call. Only a hash of them is written.
fn wait_file(event: &Value, data_dir: &Path) -> Option<PathBuf> {
    let mut hash = Sha256::new();
    hash.update(text(event, "tool_name"));
    hash.update([0]);
    hash.update(event.get("tool_input").unwrap_or(&Value::Null).to_string());
    let hex: String = hash.finalize()[..8]
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    Some(state_dir(data_dir).join(format!("{}.wait-{hex}", session(event)?)))
}

/// How long the prompt for this call was open. The call's own running time is
/// taken off, and without it there is no answer rather than a wrong one.
fn take_wait(event: &Value, data_dir: &Path, now: u64) -> Option<u64> {
    let file = wait_file(event, data_dir)?;
    let asked: u64 = std::fs::read_to_string(&file).ok()?.trim().parse().ok()?;
    let _ = std::fs::remove_file(&file);
    let ran = event.get("duration_ms").and_then(Value::as_f64)? as u64;
    now.checked_sub(asked)?.checked_sub(ran)
}

/// Written beside and renamed, so that a call at the same moment never reads
/// half a file.
fn save(file: &Path, since: &Since) {
    let Ok(bytes) = serde_json::to_vec(since) else {
        return;
    };
    if let Some(dir) = file.parent() {
        let _ = std::fs::create_dir_all(dir);
    }
    let part = file.with_extension(format!("part-{}", std::process::id()));
    if std::fs::write(&part, bytes).is_err() || std::fs::rename(&part, file).is_err() {
        let _ = std::fs::remove_file(&part);
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use serde_json::json;
    use std::os::unix::fs::PermissionsExt;

    struct Machine {
        data: tempfile::TempDir,
        bin: tempfile::TempDir,
        config: FloorConfig,
        now: u64,
    }

    impl Machine {
        fn new() -> Self {
            let m = Self::without_floor();
            let bin = m.bin.path().join("floor");
            std::fs::write(&bin, "").unwrap();
            std::fs::set_permissions(&bin, std::fs::Permissions::from_mode(0o755)).unwrap();
            m
        }

        fn without_floor() -> Self {
            Self {
                data: tempfile::tempdir().unwrap(),
                bin: tempfile::tempdir().unwrap(),
                config: FloorConfig::default(),
                now: 1_000_000_000,
            }
        }

        fn after(&mut self, minutes: u64, event: Value) -> Option<String> {
            self.now += minutes * MINUTE;
            let paths = self.bin.path().as_os_str();
            after_tool(&event, self.data.path(), paths, &self.config, self.now)
        }

        fn prompt(&mut self, event: Value) {
            let paths = self.bin.path().as_os_str();
            note_permission_request(&event, self.data.path(), paths, &self.config, self.now);
        }

        fn files(&self) -> usize {
            std::fs::read_dir(state_dir(self.data.path())).map_or(0, |d| d.count())
        }

        /// Working time, one call a minute.
        fn work(&mut self, minutes: u64) {
            for _ in 0..minutes {
                self.after(1, read());
            }
        }

        /// Which of 1..=n messages in a row are followed by a reminder.
        fn spoken_after(&mut self, n: u64) -> Vec<u64> {
            (1..=n)
                .filter(|_| self.after(0, message()).is_some())
                .collect()
        }
    }

    fn tool(name: &str, input: Value) -> Value {
        json!({"session_id": "s1", "tool_name": name, "tool_input": input, "duration_ms": 0})
    }
    fn message() -> Value {
        tool("SendMessage", json!({"to": "x", "message": "hello"}))
    }
    fn read() -> Value {
        tool("Read", json!({"file_path": "a"}))
    }
    fn post() -> Value {
        tool("mcp__floor__floor_say", json!({"body": "x"}))
    }

    #[test]
    fn private_messages_are_reminded_less_and_less_until_a_post() {
        let mut m = Machine::new();
        assert_eq!(m.spoken_after(16), [1, 3, 7, 15]);
        assert_eq!(m.after(0, post()), None);
        m.work(10);
        assert_eq!(m.spoken_after(3), [1, 3]);
    }

    /// Agents are asked to post first and message then. One that does it every
    /// time must never be reminded about it.
    #[test]
    fn posting_and_then_messaging_is_never_reminded() {
        let mut m = Machine::new();
        for _ in 0..8 {
            m.after(1, post());
            assert_eq!(m.after(1, message()), None);
        }
        // Long after the post, a message is a new lesson again.
        m.work(10);
        assert!(m.after(0, message()).is_some());
    }

    #[test]
    fn a_refused_prompt_is_forgotten_at_the_next_prompt() {
        let mut m = Machine::new();
        m.prompt(command(0));
        assert_eq!(m.files(), 1);
        forget_waits(&json!({"session_id": "s"}), m.data.path());
        assert_eq!(m.files(), 1, "another session's");
        forget_waits(&json!({"session_id": "s1"}), m.data.path());
        assert_eq!(m.after(180, command(0)), None);
    }

    #[test]
    fn a_plan_or_a_question_is_not_a_permission_prompt() {
        let mut m = Machine::new();
        for name in ["ExitPlanMode", "AskUserQuestion"] {
            m.prompt(tool(name, json!({"plan": "x"})));
            assert_eq!(m.after(12, tool(name, json!({"plan": "x"}))), None);
        }
    }

    #[test]
    fn a_higher_number_turns_the_message_reminder_down_and_zero_off() {
        let mut m = Machine::new();
        m.config.remind_after_private_messages = 5;
        assert_eq!(m.spoken_after(40), [5, 15, 35]);

        let mut m = Machine::new();
        m.config.remind_after_private_messages = 0;
        assert_eq!(m.spoken_after(40), [0u64; 0]);
    }

    #[test]
    fn only_a_real_message_to_a_session_counts() {
        let mut m = Machine::new();
        let subscription = tool("SendMessage", json!({"to": "x", "notify_when_idle": true}));
        assert_eq!(m.after(0, subscription), None);
        assert_eq!(m.after(0, read()), None);
        let prompt = tool("mcp__allele__allele_sessions_prompt", json!({"text": "x"}));
        assert!(m.after(0, prompt).unwrap().contains("what you just sent"));
    }

    #[test]
    fn a_learnings_file_is_reminded_once_until_a_post() {
        let mut m = Machine::new();
        let file = m.data.path().join("memory/learning/session/2026-01/a.md");
        let write = tool("Write", json!({ "file_path": file }));
        let said = m.after(0, write.clone()).unwrap();
        assert!(said.contains("You just wrote lessons down"), "{said}");
        assert_eq!(m.after(0, write.clone()), None);
        m.after(0, post());
        assert!(m.after(0, write.clone()).is_some());

        let mut m = Machine::new();
        let elsewhere = tool("Write", json!({"file_path": "/work/memory/learning/a.md"}));
        assert_eq!(m.after(0, elsewhere), None);
        let read = tool(
            "Bash",
            json!({"command": "cat ~/.locus/data/memory/learning/a.md 2>/dev/null"}),
        );
        assert_eq!(m.after(0, read), None);
        let shell = tool(
            "Bash",
            json!({"command": "cat > ~/.locus/data/memory/learning/a.md <<E"}),
        );
        assert!(m.after(0, shell).is_some());

        let mut m = Machine::new();
        m.config.remind_after_learnings_files = 0;
        let file = m.data.path().join("memory/learning/a.md");
        assert_eq!(
            m.after(0, tool("Write", json!({ "file_path": file }))),
            None
        );
    }

    /// Minutes of working time at which the reminder speaks, one call a minute.
    fn work_reminders(m: &mut Machine, minutes: u64) -> Vec<u64> {
        m.after(0, read());
        (1..=minutes)
            .filter(|n| {
                m.after(1, read()).is_some_and(|said| {
                    assert!(said.contains(&format!("about {n} minutes")), "{said}");
                    true
                })
            })
            .collect()
    }

    #[test]
    fn working_time_is_reminded_at_30_60_and_120_minutes() {
        let mut m = Machine::new();
        assert_eq!(work_reminders(&mut m, 130), [30, 60, 120]);
        m.after(0, post());
        assert_eq!(work_reminders(&mut m, 40), [30]);
    }

    #[test]
    fn working_time_can_be_turned_down_and_off() {
        let mut m = Machine::new();
        m.config.remind_after_working_minutes = 50;
        assert_eq!(work_reminders(&mut m, 110), [50, 100]);
        let mut m = Machine::new();
        m.config.remind_after_working_minutes = 0;
        assert_eq!(work_reminders(&mut m, 200), [0u64; 0]);
    }

    #[test]
    fn a_night_without_a_call_is_not_work() {
        let mut m = Machine::new();
        m.after(0, read());
        assert_eq!(m.after(600, read()), None);
        assert_eq!(m.after(24, read()), None);
    }

    #[test]
    fn two_reminders_never_follow_each_other_directly() {
        let mut m = Machine::new();
        m.after(0, read());
        for _ in 0..29 {
            m.after(1, read());
        }
        // Both are due here. One speaks, the other waits.
        assert!(m.after(1, message()).unwrap().contains("just sent"));
        for _ in 0..9 {
            assert_eq!(m.after(1, read()), None);
        }
        assert!(m.after(1, read()).unwrap().contains("40 minutes"));
    }

    fn command(ran_ms: u64) -> Value {
        let mut event = tool("Bash", json!({"command": "make"}));
        event["duration_ms"] = json!(ran_ms);
        event
    }

    #[test]
    fn a_long_permission_wait_is_reminded_once_with_its_length() {
        let mut m = Machine::new();
        m.prompt(command(0));
        let said = m.after(12, command(0)).unwrap();
        assert!(said.contains("about 12 minutes"), "{said}");
        assert_eq!(m.after(0, command(0)), None);
    }

    #[test]
    fn a_short_wait_or_a_slow_command_is_not_a_long_wait() {
        let mut m = Machine::new();
        m.prompt(command(0));
        assert_eq!(m.after(1, command(0)), None);
        // Twelve minutes passed, and the command itself ran for eleven.
        m.prompt(command(0));
        assert_eq!(m.after(12, command(11 * MINUTE)), None);
        // Without a running time there is no telling, so nothing is said.
        m.prompt(command(0));
        let mut unknown = command(0);
        unknown.as_object_mut().unwrap().remove("duration_ms");
        assert_eq!(m.after(12, unknown), None);
        // Another call finishing says nothing about this prompt.
        m.prompt(command(0));
        assert_eq!(m.after(12, read()), None);
    }

    #[test]
    fn the_permission_reminder_can_be_turned_down_and_off() {
        let mut m = Machine::new();
        m.config.remind_after_permission_wait_minutes = 1;
        m.prompt(command(0));
        assert!(m.after(1, command(0)).unwrap().contains("about 1 minute."));
        m.config.remind_after_permission_wait_minutes = 20;
        m.prompt(command(0));
        assert_eq!(m.after(12, command(0)), None);
        m.config.remind_after_permission_wait_minutes = 0;
        let before = m.files();
        m.prompt(command(0));
        assert_eq!(m.files(), before);
        assert_eq!(m.after(12, command(0)), None);
    }

    #[test]
    fn without_floor_nothing_is_said_or_written() {
        let mut m = Machine::without_floor();
        m.prompt(command(0));
        assert_eq!(m.after(12, command(0)), None);
        assert_eq!(m.spoken_after(3), [0u64; 0]);
        assert_eq!(m.files(), 0);
    }

    #[test]
    fn a_subagent_is_not_reminded_but_its_post_counts() {
        let mut m = Machine::new();
        let mut inside = message();
        inside["agent_id"] = json!("a1");
        assert_eq!(m.after(0, inside), None);
        assert_eq!(m.spoken_after(1), [1]);
        let mut posted = post();
        posted["agent_id"] = json!("a1");
        m.after(0, posted);
        assert_eq!(m.spoken_after(1), [0u64; 0]);
        m.work(10);
        assert_eq!(m.spoken_after(1), [1]);
    }

    #[test]
    fn broken_state_and_an_unwritable_folder_cost_nothing_else() {
        let mut m = Machine::new();
        let dir = state_dir(m.data.path());
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("s1.json"), "{broken").unwrap();
        assert!(m.after(0, message()).is_some());

        // A file where the folder should be: every write fails.
        let mut m = Machine::new();
        std::fs::write(m.data.path().join("memory"), "").unwrap();
        m.prompt(command(0));
        assert_eq!(m.after(12, command(0)), None);
        assert!(m.after(0, message()).is_some());

        // No session id, and an event that is not even an object.
        assert_eq!(m.after(0, json!({"tool_name": "SendMessage"})), None);
        m.prompt(json!([1, 2]));
        assert_eq!(m.after(0, json!([1, 2])), None);
    }

    #[test]
    fn a_session_id_cannot_leave_the_folder() {
        let id = session(&json!({"session_id": "../../etc/x y"})).unwrap();
        assert_eq!(id, "etcxy");
    }

    #[test]
    fn a_post_is_recognised_by_its_tool_or_its_command() {
        for yes in [
            "floor say \"x\"",
            "cd a && /opt/bin/floor --json reply 12 'x'",
            "git push; floor ask --to b 'x'",
            "floor lesson 12",
        ] {
            assert!(runs_floor_post(yes), "{yes}");
        }
        for no in ["floor brief", "floor read 3", "ls floor", "echo say", ""] {
            assert!(!runs_floor_post(no), "{no}");
        }
        assert!(is_post(&post()));
        assert!(!is_post(&tool("mcp__floor__floor_read", json!({}))));
    }
}
