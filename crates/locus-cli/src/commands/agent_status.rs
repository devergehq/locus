//! Tells whoever shows this session what it is for and where it is.
//!
//! The frame is `agent.status/1`, described in `docs/agent-status-contract.md`.
//! It travels as an extra key in what a hook already prints, and Claude Code
//! keeps it in the transcript.
//!
//! A frame must never name another session's work. All sessions keep their work
//! records (`PRD.md`) in one folder and a record does not say whose it is, so
//! ownership is noted here, when a session writes one:
//!
//! - `Write` or `Edit` on a record makes it this session's.
//! - A shell command does too, if it names the record, the record changed while
//!   it ran, and no other session has it. Reading a record claims nothing.
//! - A subagent claims nothing.

use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

use serde_json::{json, Value};

use super::hook::{count_criteria, split_frontmatter};
use super::reply::{self, Ledger};

pub(crate) const KEY: &str = "agent.status";
const CONTRACT: &str = "agent.status/1";

/// The Algorithm's phases, in order. A phase that is not here is still sent,
/// without a number.
const PHASES: [&str; 7] = [
    "observe", "think", "plan", "build", "execute", "verify", "learn",
];

/// The longest text sent in one field, in characters.
const MAX_TEXT: usize = 200;

/// How long after its last use a note about a session or a record is kept.
const KEEP: Duration = Duration::from_secs(30 * 24 * 60 * 60);

/// Files are stamped more coarsely than the call is timed.
const SLACK: Duration = Duration::from_millis(1100);

/// After a tool ran: note a record it wrote, and return a frame if what it
/// would say has changed.
pub(crate) fn after_tool(event: &Value, data_dir: &Path, now: SystemTime) -> Option<Value> {
    let notes = Notes::of(event, data_dir)?;
    if event.get("agent_id").is_none() {
        if let Some((slug, takes_over)) = written_record(event, data_dir, now) {
            notes.claim(&slug, takes_over);
        }
    }
    notes.frame(false)
}

/// A frame whether or not it changed, for a session that starts again.
pub(crate) fn again(event: &Value, data_dir: &Path) -> Option<Value> {
    Notes::of(event, data_dir)?.frame(true)
}

/// A turn ended with `reply`: note what it leaves open, and return a frame that
/// says so, or one if anything else changed.
pub(crate) fn after_reply(event: &Value, data_dir: &Path, reply: &str) -> Option<Value> {
    let notes = Notes::of(event, data_dir)?;
    let had = notes.ledger();
    let mut ledger = had.clone().unwrap_or_default();
    let kind = reply::heard(reply, &mut ledger);
    let is_known = had.is_some() || ledger != Ledger::default();
    let says_nothing = kind == reply::Kind::NothingNew;
    if had.as_ref() != Some(&ledger) && is_known {
        notes.note("reply", &json!(ledger));
    }
    // An agent that never listed anything has said nothing about it, and
    // whoever shows the reply may have to guess.
    if !is_known && !says_nothing {
        return notes.frame(false);
    }
    let mut frame = notes.frame(true).unwrap_or_else(envelope);
    frame["reply"]["kind"] = json!(kind.name());
    Some(frame)
}

/// What the agent last said is open for the user.
pub(crate) fn open_questions(event: &Value, data_dir: &Path) -> Ledger {
    let ledger = Notes::of(event, data_dir).and_then(|notes| notes.ledger());
    ledger.unwrap_or_default()
}

/// Put `frame` next to what a hook already says, if either is there.
pub(crate) fn with(said: Option<Value>, frame: Option<Value>) -> Option<Value> {
    let Some(frame) = frame else { return said };
    let mut out = said.unwrap_or_else(|| json!({}));
    out[KEY] = frame;
    Some(out)
}

/// Remove notes nobody has used for a while.
pub(crate) fn prune(data_dir: &Path, now: SystemTime) {
    let Ok(entries) = std::fs::read_dir(notes_dir(data_dir)) else {
        return;
    };
    for entry in entries.flatten() {
        let used = entry.metadata().and_then(|m| m.modified());
        if used.is_ok_and(|t| now.duration_since(t).is_ok_and(|age| age > KEEP)) {
            let _ = std::fs::remove_file(entry.path());
        }
    }
}

// ---------- which record is whose ----------

fn notes_dir(data_dir: &Path) -> PathBuf {
    data_dir.join("memory").join("state").join("agent-status")
}

fn work_dir(data_dir: &Path) -> PathBuf {
    data_dir.join("memory").join("work")
}

fn text<'a>(event: &'a Value, key: &str) -> &'a str {
    event.get(key).and_then(Value::as_str).unwrap_or_default()
}

/// Whether `name` is one plain folder name.
fn is_plain(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 200
        && !name.starts_with('.')
        && name
            .chars()
            .all(|c| c.is_alphanumeric() || matches!(c, '-' | '_' | '.'))
}

/// What is noted about one session: `session-<id>.json` holds its record and
/// the last frame, and `record-<slug>` holds the session that has the record.
struct Notes<'a> {
    data_dir: &'a Path,
    session: &'a str,
}

impl<'a> Notes<'a> {
    fn of(event: &'a Value, data_dir: &'a Path) -> Option<Self> {
        let session = text(event, "session_id");
        is_plain(session).then_some(Self { data_dir, session })
    }

    fn session_file(&self) -> PathBuf {
        notes_dir(self.data_dir).join(format!("session-{}.json", self.session))
    }

    fn record_file(&self, slug: &str) -> PathBuf {
        notes_dir(self.data_dir).join(format!("record-{slug}"))
    }

    fn owner(&self, slug: &str) -> Option<String> {
        std::fs::read_to_string(self.record_file(slug)).ok()
    }

    fn write(&self, path: &Path, what: &str) {
        let written = std::fs::create_dir_all(notes_dir(self.data_dir))
            .and_then(|()| std::fs::write(path, what));
        if let Err(e) = written {
            eprintln!("locus: could not note this session's status: {e}");
        }
    }

    fn claim(&self, slug: &str, takes_over: bool) {
        match self.owner(slug) {
            Some(owner) if owner == self.session => {}
            Some(_) if !takes_over => return,
            _ => self.write(&self.record_file(slug), self.session),
        }
        let (current, sent) = self.current();
        if current.as_deref() != Some(slug) {
            self.remember(slug, &sent);
        }
    }

    fn remember(&self, slug: &str, sent: &Value) {
        self.note("record", &json!(slug));
        self.note("sent", sent);
    }

    fn noted(&self) -> Value {
        let note = std::fs::read_to_string(self.session_file()).ok();
        note.and_then(|s| serde_json::from_str(&s).ok())
            .filter(Value::is_object)
            .unwrap_or_else(|| json!({}))
    }

    fn note(&self, key: &str, what: &Value) {
        let mut note = self.noted();
        note[key] = what.clone();
        self.write(&self.session_file(), &note.to_string());
    }

    /// `None` when the agent never said what is open.
    fn ledger(&self) -> Option<Ledger> {
        serde_json::from_value(self.noted().get("reply")?.clone()).ok()
    }

    /// This session's record, and the last frame sent.
    fn current(&self) -> (Option<String>, Value) {
        let note = self.noted();
        let slug = Some(text(&note, "record")).filter(|s| is_plain(s));
        (slug.map(str::to_string), note["sent"].clone())
    }

    fn frame(&self, even_if_same: bool) -> Option<Value> {
        let mut said = self.record_says().unwrap_or_else(|| json!({}));
        if let Some(ledger) = self.ledger() {
            said["reply"]["open"] = json!(ledger.open);
        }
        if said == json!({}) {
            return None;
        }
        if said != self.current().1 {
            self.note("sent", &said);
        } else if !even_if_same {
            return None;
        }
        let mut frame = envelope();
        for (key, value) in said.as_object().into_iter().flatten() {
            frame[key] = value.clone();
        }
        Some(frame)
    }

    /// The part of a frame that comes from this session's record.
    fn record_says(&self) -> Option<Value> {
        let slug = self.current().0?;
        if self.owner(&slug).as_deref() != Some(self.session) {
            return None;
        }
        let path = work_dir(self.data_dir).join(&slug).join("PRD.md");
        let content = match std::fs::read_to_string(&path) {
            Ok(content) => content,
            Err(e) => {
                eprintln!(
                    "locus: no status sent, {} cannot be read: {e}",
                    path.display()
                );
                return None;
            }
        };
        match describe(&content) {
            Ok(said) => Some(said),
            Err(e) => {
                eprintln!("locus: no status sent, {}: {e}", path.display());
                None
            }
        }
    }
}

/// A frame that says nothing yet.
fn envelope() -> Value {
    json!({
        "contract": CONTRACT,
        "producer": {"name": "locus", "version": env!("CARGO_PKG_VERSION")},
        "emitted": chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
    })
}

/// The record the tool wrote, and whether writing it that way takes it over
/// from a session that had it.
fn written_record(event: &Value, data_dir: &Path, now: SystemTime) -> Option<(String, bool)> {
    let input = event.get("tool_input")?;
    match text(event, "tool_name") {
        "Write" | "Edit" => {
            let path = Path::new(text(input, "file_path"));
            let folder = path.parent()?;
            let slug = folder.file_name()?.to_str()?;
            let ours = path.file_name()? == "PRD.md"
                && is_same_folder(folder.parent()?, &work_dir(data_dir));
            (ours && is_plain(slug)).then(|| (slug.to_string(), true))
        }
        "Bash" => {
            let ran = Duration::from_millis(event.get("duration_ms")?.as_f64()? as u64);
            let began = now.checked_sub(ran)?.checked_sub(SLACK)?;
            let mut changed = named_records(text(input, "command"));
            changed.retain(|slug| {
                let record = work_dir(data_dir).join(slug).join("PRD.md");
                let at = std::fs::metadata(record).and_then(|m| m.modified());
                at.is_ok_and(|at| at >= began)
            });
            // Two at once does not say which one this session is working on.
            match changed.as_slice() {
                [slug] => Some((slug.clone(), false)),
                _ => None,
            }
        }
        _ => None,
    }
}

fn is_same_folder(a: &Path, b: &Path) -> bool {
    a == b || matches!((a.canonicalize(), b.canonicalize()), (Ok(a), Ok(b)) if a == b)
}

/// The records a command names in full. One behind a variable or a pattern is
/// not named.
fn named_records(command: &str) -> Vec<String> {
    let mut slugs: Vec<String> = Vec::new();
    for after in command.split("memory/work/").skip(1) {
        let ends = |c: char| c.is_whitespace() || "/\"';&|)<>".contains(c);
        let slug = after.split(ends).next().unwrap_or_default();
        if is_plain(slug) && !slugs.iter().any(|s| s == slug) {
            slugs.push(slug.to_string());
        }
    }
    slugs
}

// ---------- what a record says ----------

/// The part of a frame that comes from the record.
fn describe(content: &str) -> Result<Value, String> {
    let (frontmatter, body) = split_frontmatter(content);
    let fields: serde_yaml::Value =
        serde_yaml::from_str(frontmatter).map_err(|e| format!("its header is not valid: {e}"))?;
    let field = |name: &str| {
        fields
            .get(name)
            .and_then(|v| v.as_str())
            .unwrap_or_default()
    };

    let mut said = json!({});
    let phase = field("phase").trim().to_lowercase();
    let finished = phase == "complete";
    said["run"] = json!({"status": if finished { "done" } else { "running" }});
    if !finished && !phase.is_empty() {
        let phase = tidy(&phase);
        said["run"]["stage"] = json!({"id": phase, "label": phase.to_uppercase()});
        if let Some(ix) = PHASES.iter().position(|p| *p == phase) {
            said["run"]["stage"]["ordinal"] = json!(ix + 1);
            said["run"]["stage"]["total"] = json!(PHASES.len());
        }
    }
    let (done, total) = count_criteria(body);
    if total > 0 {
        said["run"]["progress"] = json!({"done": done, "total": total, "label": "criteria"});
    }
    let purpose = tidy(field("task"));
    if !purpose.is_empty() {
        said["brief"]["purpose"] = json!(purpose);
    }
    let next = body.lines().find_map(|line| {
        let open = line.trim_start().strip_prefix("- [ ] ISC-")?;
        Some(tidy(open.split_once(':')?.1)).filter(|next| !next.is_empty())
    });
    if let Some(next) = next.filter(|_| !finished) {
        said["brief"]["next"] = json!(next);
    }
    Ok(said)
}

/// One line of limited length, without the folders of any full path in it: a
/// frame is shown to people and may be recorded.
pub(crate) fn tidy(text: &str) -> String {
    let words = text.split_whitespace().map(|word| {
        let start = word.trim_start_matches(['(', '"', '\'', '`']);
        let full = start.starts_with("~/") || (start.starts_with('/') && start[1..].contains('/'));
        if full {
            word.trim_end_matches('/').rsplit('/').next().unwrap_or("")
        } else {
            word
        }
    });
    let line = words.collect::<Vec<_>>().join(" ");
    let line: String = line.chars().filter(|c| !c.is_control()).collect();
    if line.chars().count() <= MAX_TEXT {
        return line;
    }
    let cut: String = line.chars().take(MAX_TEXT - 1).collect();
    format!("{}…", cut.trim_end())
}

#[cfg(test)]
mod tests {
    use super::*;

    const RECORD: &str = "---\ntask: Build the panel (DEV-1)\nphase: execute\n---\n## Criteria\n\
        - [x] ISC-1: The tab opens\n- [ ] ISC-2: The panel hides\n- [ ] ISC-3: It stays hidden\n";

    struct Data(tempfile::TempDir);

    impl Data {
        fn new() -> Self {
            Self(tempfile::tempdir().unwrap())
        }

        fn path(&self, slug: &str) -> PathBuf {
            work_dir(self.0.path()).join(slug).join("PRD.md")
        }

        fn put(&self, slug: &str, content: &str) {
            std::fs::create_dir_all(self.path(slug).parent().unwrap()).unwrap();
            std::fs::write(self.path(slug), content).unwrap();
        }

        fn wrote(&self, session: &str, slug: &str) -> Option<Value> {
            let event = json!({"session_id": session, "tool_name": "Write",
                "tool_input": {"file_path": self.path(slug)}});
            after_tool(&event, self.0.path(), SystemTime::now())
        }

        /// A command that ran for `ms` and has just finished.
        fn ran(&self, session: &str, command: &str, ms: u64) -> Option<Value> {
            let event = json!({"session_id": session, "tool_name": "Bash",
                "duration_ms": ms, "tool_input": {"command": command}});
            after_tool(&event, self.0.path(), SystemTime::now())
        }

        fn age(&self, slug: &str, by: u64) {
            let file = std::fs::File::options().append(true).open(self.path(slug));
            let then = SystemTime::now() - Duration::from_secs(by);
            file.unwrap().set_modified(then).unwrap();
        }
    }

    #[test]
    fn a_frame_says_the_stage_the_progress_the_purpose_and_what_is_next() {
        let data = Data::new();
        data.put("a", RECORD);
        let frame = data.wrote("s1", "a").unwrap();
        assert_eq!(frame["contract"], "agent.status/1");
        assert_eq!(
            frame["run"],
            json!({"status": "running",
                "stage": {"id": "execute", "label": "EXECUTE", "ordinal": 5, "total": 7},
                "progress": {"done": 1, "total": 3, "label": "criteria"}})
        );
        assert_eq!(
            frame["brief"],
            json!({"purpose": "Build the panel (DEV-1)", "next": "The panel hides"})
        );
    }

    #[test]
    fn a_frame_is_sent_once_for_each_change() {
        let data = Data::new();
        data.put("a", RECORD);
        assert!(data.wrote("s1", "a").is_some());
        assert_eq!(data.wrote("s1", "a"), None);
        assert_eq!(data.ran("s1", "ls", 5), None);

        // Changed by a command that names it through a variable: seen at the
        // next call all the same, because the session already has the record.
        data.put("a", &RECORD.replace("[ ] ISC-2", "[x] ISC-2"));
        let frame = data.ran("s1", "sed -i '' s/a/b/ $P", 5).unwrap();
        assert_eq!(frame["run"]["progress"]["done"], 2);
        assert_eq!(frame["brief"]["next"], "It stays hidden");

        let start = json!({"session_id": "s1"});
        assert_eq!(after_reply(&start, data.0.path(), "Done."), None);
        assert!(again(&start, data.0.path()).is_some());
    }

    #[test]
    fn a_session_without_a_record_sends_nothing() {
        let data = Data::new();
        data.put("a", RECORD);
        assert_eq!(data.ran("s1", "ls", 5), None);
        let start = json!({"session_id": "s1"});
        assert_eq!(again(&start, data.0.path()), None);
        assert_eq!(again(&json!({}), data.0.path()), None);
        assert!(!notes_dir(data.0.path()).exists());
    }

    #[test]
    fn a_command_claims_only_the_one_record_it_changed() {
        let data = Data::new();
        for slug in ["a", "b"] {
            data.put(slug, RECORD);
            data.age(slug, 60);
        }
        let named = "cat ~/.locus/data/memory/work/a/PRD.md";
        assert_eq!(data.ran("s1", named, 5), None, "only read");
        // Commands that ran for 30 seconds, so that the record counts as theirs on a busy machine too.
        data.put("a", RECORD);
        assert_eq!(data.ran("s1", "cat x/memory/work/*/PRD.md", 30_000), None);
        assert_eq!(data.ran("s1", "cat x/memory/work/b/PRD.md", 30_000), None);
        assert!(data.ran("s1", named, 30_000).is_some());

        data.put("b", RECORD);
        let both = "cp x/memory/work/a/PRD.md x/memory/work/b/PRD.md";
        assert_eq!(data.ran("s2", both, 30_000), None, "which one is not clear");
    }

    #[test]
    fn a_session_never_speaks_for_a_record_another_one_has() {
        let data = Data::new();
        data.put("a", RECORD);
        data.wrote("s1", "a").unwrap();
        let named = "cat ~/.locus/data/memory/work/a/PRD.md";
        assert_eq!(data.ran("s2", named, 5), None);

        // Writing it with the tool hands it over, and then the first is quiet.
        assert!(data.wrote("s2", "a").is_some());
        assert_eq!(again(&json!({"session_id": "s1"}), data.0.path()), None);
    }

    #[test]
    fn a_subagent_claims_nothing() {
        let data = Data::new();
        data.put("a", RECORD);
        let event = json!({"session_id": "s1", "agent_id": "x", "tool_name": "Write",
            "tool_input": {"file_path": data.path("a")}});
        assert_eq!(after_tool(&event, data.0.path(), SystemTime::now()), None);
    }

    #[test]
    fn a_record_elsewhere_is_not_a_work_record() {
        let data = Data::new();
        // Another session's record, in a folder of the same name.
        data.put("project", RECORD);
        let other = data.0.path().join("project").join("PRD.md");
        std::fs::create_dir_all(other.parent().unwrap()).unwrap();
        std::fs::write(&other, RECORD).unwrap();
        let event = json!({"session_id": "s1", "tool_name": "Write",
            "tool_input": {"file_path": other}});
        assert_eq!(after_tool(&event, data.0.path(), SystemTime::now()), None);
    }

    #[test]
    fn a_record_that_cannot_be_read_leaves_the_answer_as_it_was() {
        let data = Data::new();
        data.put("a", RECORD);
        data.wrote("s1", "a").unwrap();
        let said = Some(json!({"hookSpecificOutput": {"additionalContext": "x"}}));

        data.put("a", "---\ntask: [broken\n---\n");
        assert_eq!(with(said.clone(), data.ran("s1", "ls", 5)), said);
        std::fs::remove_file(data.path("a")).unwrap();
        assert_eq!(with(said.clone(), data.ran("s1", "ls", 5)), said);
    }

    #[test]
    fn a_frame_goes_beside_what_the_hook_says() {
        let said = json!({"hookSpecificOutput": {"additionalContext": "x"}});
        let out = with(Some(said.clone()), Some(json!({"contract": CONTRACT}))).unwrap();
        assert_eq!(out["hookSpecificOutput"], said["hookSpecificOutput"]);
        assert_eq!(out["agent.status"]["contract"], CONTRACT);
        assert_eq!(with(None, None), None);
    }

    #[test]
    fn a_finished_record_is_done_and_has_nothing_next() {
        let said = describe(&RECORD.replace("execute", "complete")).unwrap();
        assert_eq!(said["run"]["status"], "done");
        assert!(said["run"].get("stage").is_none());
        assert!(said["brief"].get("next").is_none());
        let own = describe(&RECORD.replace("execute", "polish")).unwrap();
        assert_eq!(
            own["run"]["stage"],
            json!({"id": "polish", "label": "POLISH"})
        );
    }

    #[test]
    fn text_is_one_short_line_without_full_paths() {
        assert_eq!(
            tidy("Fix\n  /Users/me/app/main.rs and/or \u{1b}[1mit"),
            "Fix main.rs and/or [1mit"
        );
        assert_eq!(tidy("see (~/notes/today.md)"), "see today.md)");
        let long = tidy(&"é ".repeat(300));
        assert!(long.chars().count() <= MAX_TEXT && long.ends_with('…'));
    }

    /// The contract's example is a frame, and has every field Locus sends.
    #[test]
    fn the_contract_shows_what_is_sent() {
        let contract = include_str!("../../../../docs/agent-status-contract.md");
        let example = contract
            .split("```json\n")
            .find(|s| s.contains("\"emitted\""));
        let example = example.and_then(|s| s.split("```").next()).unwrap();
        let example: Value = serde_json::from_str(example).unwrap();
        let data = Data::new();
        data.put("a", RECORD);
        data.wrote("s1", "a").unwrap();
        let sent = replied(&data, "s1", ASKS).unwrap();
        same_shape(&sent, &example[KEY], KEY);

        // The reply it shows gives the questions of the example.
        let form = contract.split("```text\n").nth(1).unwrap();
        let form = form.split("```").next().unwrap();
        let sent = replied(&data, "s2", form).unwrap();
        assert_eq!(sent["reply"], example[KEY]["reply"]);
    }

    fn replied(data: &Data, session: &str, reply: &str) -> Option<Value> {
        after_reply(&json!({"session_id": session}), data.0.path(), reply)
    }

    const ASKS: &str = "Ready.\n\n**Needs you**\n- Q1: Bake tonight? (yes / no)";

    #[test]
    fn what_is_open_is_sent_until_the_agent_closes_it() {
        let data = Data::new();
        assert_eq!(replied(&data, "s1", "Hello."), None, "nothing was said");
        let q1 = json!([{"id": "Q1", "text": "Bake tonight?", "answers": ["yes", "no"]}]);
        let frame = replied(&data, "s1", ASKS).unwrap();
        assert_eq!(frame["reply"], json!({"kind": "asks", "open": q1}));
        assert!(frame.get("run").is_none(), "no record");

        // Also when a reply is silent about it, and after a restart.
        let frame = replied(&data, "s1", "The mill wrote.").unwrap();
        assert_eq!(frame["reply"], json!({"kind": "news", "open": q1}));
        let start = json!({"session_id": "s1"});
        let frame = again(&start, data.0.path()).unwrap();
        assert_eq!(frame["reply"], json!({"open": q1}));
        assert_eq!(open_questions(&start, data.0.path()).open.len(), 1);

        let frame = replied(&data, "s1", "Baked.\n\n**Needs you:** nothing").unwrap();
        assert_eq!(frame["reply"], json!({"kind": "news", "open": []}));
        assert_eq!(replied(&data, "s2", "Hello."), None, "another session");
    }

    #[test]
    fn a_reply_with_nothing_new_says_only_that() {
        let data = Data::new();
        let frame = replied(&data, "s1", "**Nothing new.** The mill wrote.").unwrap();
        assert_eq!(frame["contract"], CONTRACT);
        assert_eq!(frame["reply"], json!({"kind": "nothing_new"}));
    }

    #[test]
    fn the_record_and_what_is_open_go_in_one_frame() {
        let data = Data::new();
        data.put("a", RECORD);
        data.wrote("s1", "a").unwrap();
        let frame = replied(&data, "s1", ASKS).unwrap();
        assert_eq!(frame["run"]["progress"]["done"], 1);
        data.put("a", &RECORD.replace("[ ] ISC-2", "[x] ISC-2"));
        let frame = data.ran("s1", "ls", 5).unwrap();
        assert_eq!(frame["run"]["progress"]["done"], 2);
        assert_eq!(frame["reply"]["open"][0]["id"], "Q1");
        assert_eq!(data.ran("s1", "ls", 5), None, "nothing changed");
    }

    fn same_shape(sent: &Value, shown: &Value, at: &str) {
        match (sent, shown) {
            (Value::Object(sent), Value::Object(shown)) => {
                for (key, value) in sent {
                    let at = format!("{at}.{key}");
                    let shown = shown
                        .get(key)
                        .unwrap_or_else(|| panic!("{at} is not shown"));
                    same_shape(value, shown, &at);
                }
            }
            _ => assert_eq!(
                std::mem::discriminant(sent),
                std::mem::discriminant(shown),
                "{at}"
            ),
        }
    }

    #[test]
    fn old_notes_are_removed() {
        let data = Data::new();
        data.put("a", RECORD);
        data.wrote("s1", "a").unwrap();
        prune(data.0.path(), SystemTime::now());
        assert!(again(&json!({"session_id": "s1"}), data.0.path()).is_some());
        prune(data.0.path(), SystemTime::now() + KEEP + KEEP);
        assert!(again(&json!({"session_id": "s1"}), data.0.path()).is_none());
    }
}
