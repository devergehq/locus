//! A reminder to hand over to a fresh session once this one has grown large.
//!
//! Every call re-reads the whole conversation, so a session that carries one
//! finished task into the next pays for it on each call. At the configured size,
//! and again for every [`STEP`] beyond it, one short paragraph goes beside the
//! user's prompt. It never blocks and never asks to stop in the middle of work.
//!
//! Best effort throughout: when the size can't be read, nothing is said.

use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::Value;

/// Growth after a reminder before the next one.
const STEP: u64 = 50_000;

/// How much of the end of the transcript is read. A transcript can be tens of
/// megabytes, and the newest reply is near its end.
const TAIL: u64 = 2 * 1024 * 1024;

const STATE_TTL: Duration = Duration::from_secs(7 * 24 * 60 * 60);

/// The reminder to add beside this prompt, if one is due. `first` is the size
/// at which it first speaks, and 0 turns it off.
pub fn before_prompt(event: &Value, data_dir: &Path, first: u32) -> Option<String> {
    let first = u64::from(first);
    if first == 0 {
        return None;
    }
    let file = state_dir(data_dir).join(session(event)?);
    let size = context_size(Path::new(event.get("transcript_path")?.as_str()?));
    let Some(size) = size.filter(|size| *size >= first) else {
        // Compacted, cleared or unreadable: the next crossing speaks again.
        let _ = std::fs::remove_file(&file);
        return None;
    };
    let level = (size - first) / STEP + 1;
    let said = std::fs::read_to_string(&file)
        .ok()
        .and_then(|text| text.trim().parse::<u64>().ok())
        .unwrap_or(0);
    if level <= said {
        return None;
    }
    // Without a record it would repeat on every prompt, so it says nothing.
    std::fs::create_dir_all(file.parent()?).ok()?;
    std::fs::write(&file, level.to_string()).ok()?;
    Some(format!(
        "This session holds about {}k tokens, and every call re-reads them. Finish the \
         step you are on. At the next finished step, suggest to the user a handoff to a \
         fresh session, as the Algorithm's \"Session Boundaries\" section describes. Never \
         hand over in the middle of a step.",
        size / 1000
    ))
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

/// Tokens the newest reply had in front of it, or `None` when that is unknown
/// or the conversation was compacted after it.
fn context_size(transcript: &Path) -> Option<u64> {
    let mut file = std::fs::File::open(transcript).ok()?;
    let length = file.metadata().ok()?.len();
    file.seek(SeekFrom::Start(length.saturating_sub(TAIL)))
        .ok()?;
    let mut bytes = Vec::new();
    file.take(TAIL).read_to_end(&mut bytes).ok()?;
    // The first line may be cut. It then fails to parse and is passed over.
    for line in String::from_utf8_lossy(&bytes).lines().rev() {
        let Ok(row) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if row["subtype"] == "compact_boundary" {
            return None;
        }
        if row["type"] != "assistant" || row["isSidechain"] == true {
            continue;
        }
        let usage = &row["message"]["usage"];
        let size: u64 = [
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ]
        .iter()
        .filter_map(|key| usage[*key].as_u64())
        .sum();
        // An error message is written as a reply that used no tokens.
        if size > 0 {
            return Some(size);
        }
    }
    None
}

fn state_dir(data_dir: &Path) -> PathBuf {
    data_dir.join("memory").join("state").join("handoff")
}

/// The session id, reduced to what is safe in a file name.
fn session(event: &Value) -> Option<String> {
    let safe: String = event
        .get("session_id")?
        .as_str()?
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
        .take(100)
        .collect();
    (!safe.is_empty()).then_some(safe)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const FIRST: u32 = 250_000;

    struct Session(tempfile::TempDir);

    impl Session {
        fn new() -> Self {
            Self(tempfile::tempdir().unwrap())
        }

        fn write(&self, rows: &[Value]) {
            let text: String = rows.iter().map(|row| format!("{row}\n")).collect();
            std::fs::write(self.0.path().join("t.jsonl"), text).unwrap();
        }

        fn prompt(&self, first: u32) -> Option<String> {
            let event = json!({
                "session_id": "s1",
                "transcript_path": self.0.path().join("t.jsonl"),
            });
            before_prompt(&event, self.0.path(), first)
        }
    }

    fn reply(size: u64) -> Value {
        json!({"type": "assistant", "isSidechain": false, "message": {"usage": {
            "input_tokens": 2,
            "cache_read_input_tokens": size - 1_002,
            "cache_creation_input_tokens": 1_000,
        }}})
    }

    #[test]
    fn it_is_silent_below_the_limit_and_speaks_at_it() {
        let s = Session::new();
        s.write(&[reply(249_999)]);
        assert_eq!(s.prompt(FIRST), None);
        s.write(&[reply(249_999), reply(250_000)]);
        let said = s.prompt(FIRST).unwrap();
        assert!(said.contains("250k tokens"), "{said}");
        assert!(said.contains("Never hand over in the middle"), "{said}");
    }

    #[test]
    fn it_speaks_once_per_step_of_growth() {
        let s = Session::new();
        s.write(&[reply(255_000)]);
        assert!(s.prompt(FIRST).is_some());
        s.write(&[reply(299_999)]);
        assert_eq!(s.prompt(FIRST), None);
        s.write(&[reply(300_000)]);
        assert!(s.prompt(FIRST).is_some());
        assert_eq!(s.prompt(FIRST), None);
    }

    #[test]
    fn compaction_silences_it_and_lets_it_speak_again_later() {
        let s = Session::new();
        let compacted = json!({"type": "system", "subtype": "compact_boundary"});
        s.write(&[reply(360_000)]);
        assert!(s.prompt(FIRST).is_some());
        s.write(&[reply(360_000), compacted.clone()]);
        assert_eq!(s.prompt(FIRST), None);
        s.write(&[reply(360_000), compacted, reply(260_000)]);
        assert!(s.prompt(FIRST).is_some());
    }

    #[test]
    fn subagent_replies_and_errors_are_not_the_size_of_this_session() {
        let s = Session::new();
        let mut side = reply(300_000);
        side["isSidechain"] = json!(true);
        let error = json!({"type": "assistant", "message": {"usage": {"input_tokens": 0}}});
        s.write(&[reply(100_000), side, error]);
        assert_eq!(s.prompt(FIRST), None);
    }

    #[test]
    fn zero_turns_it_off_and_an_unreadable_transcript_says_nothing() {
        let s = Session::new();
        assert_eq!(s.prompt(FIRST), None);
        s.write(&[reply(900_000)]);
        assert_eq!(s.prompt(0), None);
    }

    #[test]
    fn only_the_end_of_a_long_transcript_is_needed() {
        let s = Session::new();
        let filler = json!({"type": "user", "text": "é".repeat(TAIL as usize)});
        s.write(&[filler, reply(260_000)]);
        assert!(s.prompt(FIRST).is_some());
    }
}
