//! What a reply asks the user, in a form that both sides agree on (DEV-2050).
//!
//! The form is in `docs/agent-status-contract.md`, under "How a reply says it".
//! It is plain text that reads well anywhere:
//!
//! ```text
//! **Needs you**
//! - Q1: May I heat oven 2 from 3:30? (yes / no)
//! - Q2: Which flour goes in the buns?
//! ```
//!
//! The block lists all that is still open, so a question it leaves out is
//! closed. A reply without a block changes nothing.

use serde::{Deserialize, Serialize};

use super::agent_status::tidy;

/// How many questions one reply may leave open.
const MOST: usize = 20;
/// The longest answer offered, in characters.
const LONGEST_ANSWER: usize = 60;

const HOW: &str = "End the reply with the line `**Needs you**`, and below it one line for each \
     question that is still open: `- Q1: May I merge it? (yes / no)`. The answers in brackets are \
     optional. When nothing is open any more, end with `**Needs you:** nothing`.";

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct Question {
    /// `Q1`. It stays the same for as long as the question is open.
    pub id: String,
    pub text: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub answers: Vec<String>,
}

/// What this session has open, as far as its agent has said.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct Ledger {
    pub open: Vec<Question>,
    /// The highest number used so far.
    pub last: u32,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Kind {
    Asks,
    News,
    NothingNew,
}

impl Kind {
    pub(crate) fn name(&self) -> &'static str {
        match self {
            Self::Asks => "asks",
            Self::News => "news",
            Self::NothingNew => "nothing_new",
        }
    }
}

/// The block, or `None` when the reply has none.
fn block(reply: &str) -> Result<Option<Vec<Question>>, String> {
    let mut in_code = false;
    let mut found: Option<Vec<Question>> = None;
    let mut closed = false;
    for line in reply.lines() {
        let text = line.trim();
        if text.starts_with("```") {
            in_code = !in_code;
        }
        if text.is_empty() {
            continue;
        }
        if let Some(rest) = heading(text).filter(|_| !in_code) {
            if found.is_some() {
                return Err("it has two `Needs you` blocks".into());
            }
            closed = match rest.trim_end_matches('.').to_lowercase().as_str() {
                "" => false,
                "nothing" => true,
                _ => return Err("the questions go below the line `**Needs you**`".into()),
            };
            found = Some(Vec::new());
            continue;
        }
        let Some(questions) = found.as_mut() else {
            continue;
        };
        if closed {
            return Err("text follows `**Needs you:** nothing`".into());
        }
        let is_continued = line.starts_with([' ', '\t']) && !text.starts_with("- ");
        match (question(text), questions.last_mut()) {
            (Some(question), _) => {
                if questions.iter().any(|q| q.id == question.id) {
                    return Err(format!("{} is there twice", question.id));
                }
                questions.push(question);
            }
            (None, Some(last)) if is_continued => {
                last.text = format!("{} {text}", last.text);
            }
            _ => {
                let begins: String = text.chars().take(40).collect();
                return Err(format!("this line is not a question: \"{begins}\""));
            }
        }
    }
    let Some(mut questions) = found else {
        return Ok(None);
    };
    if questions.is_empty() && !closed {
        return Err("the `Needs you` block is empty".into());
    }
    if questions.len() > MOST {
        return Err(format!("more than {MOST} questions are open"));
    }
    for question in &mut questions {
        let (text, answers) = answers(&question.text);
        question.text = tidy(&text.replace("**", "").replace('`', ""));
        question.answers = answers;
        if question.text.is_empty() {
            return Err(format!("{} has no text", question.id));
        }
    }
    Ok(Some(questions))
}

/// What follows "Needs you" on its line, when the line is that heading.
fn heading(line: &str) -> Option<&str> {
    let marked = line.starts_with("**") || line.starts_with('#');
    let line = line.trim_start_matches(['#', '*', ' ']);
    let rest = line.strip_prefix("Needs you")?;
    let rest = rest.trim_start_matches([':', '*', ' ']);
    marked.then_some(rest.trim_end_matches('*').trim())
}

/// `- Q1: text`. The number may be bold.
fn question(line: &str) -> Option<Question> {
    let item = line
        .strip_prefix("- ")
        .or_else(|| line.strip_prefix("* "))?;
    let (id, text) = item.split_once(':')?;
    let number: u32 = id
        .trim_matches(['*', ' '])
        .strip_prefix('Q')?
        .parse()
        .ok()?;
    Some(Question {
        id: format!("Q{number}"),
        text: text.trim_start_matches('*').trim().to_string(),
        answers: Vec::new(),
    })
}

/// A question without the answers in brackets at its end, and those answers.
fn answers(text: &str) -> (String, Vec<String>) {
    let split = || {
        let (question, given) = text.trim().strip_suffix(')')?.rsplit_once('(')?;
        let given: Vec<String> = given.split(" / ").map(|a| tidy(a.trim())).collect();
        let fits = |a: &String| !a.is_empty() && a.chars().count() <= LONGEST_ANSWER;
        let is_choice = (2..=6).contains(&given.len()) && given.iter().all(fits);
        is_choice.then(|| (question.trim().to_string(), given))
    };
    split().unwrap_or_else(|| (text.trim().to_string(), Vec::new()))
}

/// The first line that says something, without the classification line.
fn opening(reply: &str) -> &str {
    let mut lines = reply.lines().map(str::trim).filter(|l| !l.is_empty());
    let first = lines.next().unwrap_or_default();
    match first.starts_with("**Classification:") {
        true => lines.next().unwrap_or_default(),
        false => first,
    }
}

/// Take in a reply that ended a turn. What kind it is, and what is open now.
///
/// A block that can't be read counts as none: it was refused once already.
pub(crate) fn heard(reply: &str, ledger: &mut Ledger) -> Kind {
    let mut asks = false;
    if let Ok(Some(open)) = block(reply) {
        asks = open
            .iter()
            .any(|q| ledger.open.iter().all(|had| had.id != q.id));
        ledger.last = open.iter().map(number).fold(ledger.last, u32::max);
        ledger.open = open;
    }
    if asks {
        Kind::Asks
    } else if opening(reply).starts_with("**Nothing new.**") {
        Kind::NothingNew
    } else {
        Kind::News
    }
}

fn number(question: &Question) -> u32 {
    question.id[1..].parse().unwrap_or_default()
}

/// Why a reply can't be taken as it is, said to the agent once.
///
/// `user_wrote` is whether the user wrote anything this turn: then a question
/// may have been answered. It is asked only when it matters, because finding
/// out means reading the transcript.
pub(crate) fn refusal(
    reply: &str,
    ledger: &Ledger,
    user_wrote: impl FnOnce() -> bool,
) -> Option<String> {
    let say = |why: String| Some(format!("Locus: {why} {HOW}"));
    let open = match block(reply) {
        Err(why) => {
            return say(format!(
                "your reply's list of open questions can't be read: {why}."
            ))
        }
        Ok(None) => {
            let last = reply.lines().rev().map(str::trim).find(|l| !l.is_empty());
            let asks =
                last.is_some_and(|l| l.trim_end_matches(['*', '_', ')', '"', '”']).ends_with('?'));
            return asks
                .then(|| say("your reply ends with a question that is not in a `Needs you` block, so the user may miss it. Repeat the reply with the block.".into()))
                .flatten();
        }
        Ok(Some(open)) => open,
    };
    let gone: Vec<&str> = ledger.open.iter().map(|q| q.id.as_str()).collect();
    let gone: Vec<&str> = gone
        .into_iter()
        .filter(|id| open.iter().all(|q| q.id != *id))
        .collect();
    if !gone.is_empty() && !user_wrote() {
        return say(format!(
            "{} was open, the user has not written since, and your list leaves it out. Put it \
             back, or send the reply again as it is if it no longer matters.",
            gone.join(", ")
        ));
    }
    None
}

/// What the agent is told beside each prompt while something is open. It is how
/// the list survives a compaction.
pub(crate) fn reminder(ledger: &Ledger) -> Option<String> {
    if ledger.open.is_empty() {
        return None;
    }
    let mut said = String::from(
        "Still open for the user, as you last listed it. Leave out what they have answered, and \
         keep the rest in the block:\n",
    );
    for question in &ledger.open {
        said.push_str(&format!("- {}: {}", question.id, question.text));
        if !question.answers.is_empty() {
            said.push_str(&format!(" ({})", question.answers.join(" / ")));
        }
        said.push('\n');
    }
    said.push_str(&format!("A new question is Q{}.", ledger.last + 1));
    Some(said)
}

#[cfg(test)]
mod tests {
    use super::*;

    const TWO: &str = "The plan is ready.\n\n**Needs you**\n\
        - Q1: May I heat **oven 2** from 3:30? (yes / no)\n- Q2: Which flour goes in the buns?\n";

    fn ledger(reply: &str) -> Ledger {
        let mut ledger = Ledger::default();
        heard(reply, &mut ledger);
        ledger
    }

    fn ids(ledger: &Ledger) -> Vec<&str> {
        ledger.open.iter().map(|q| q.id.as_str()).collect()
    }

    #[test]
    fn a_block_gives_the_questions_and_their_answers() {
        let open = ledger(TWO).open;
        assert_eq!(open[0].text, "May I heat oven 2 from 3:30?");
        assert_eq!(open[0].answers, ["yes", "no"]);
        assert_eq!(open[1].text, "Which flour goes in the buns?");
        assert!(open[1].answers.is_empty());

        for heading in ["**Needs you:**", "## Needs you", "**Needs you**:"] {
            let same = TWO.replace("**Needs you**", heading);
            assert_eq!(ledger(&same).open, open, "{heading}");
        }
        let long = "**Needs you**\n- **Q3:** Bake\n  tonight (or at four)?";
        assert_eq!(ledger(long).open[0].text, "Bake tonight (or at four)?");
        assert_eq!(ledger(long).last, 3);
    }

    #[test]
    fn a_question_stays_open_until_a_block_leaves_it_out() {
        let mut ledger = ledger(TWO);
        assert_eq!(heard("The flour is here.", &mut ledger), Kind::News);
        assert_eq!(ids(&ledger), ["Q1", "Q2"]);
        let one = "**Needs you**\n- Q2: Which flour goes in the buns?";
        assert_eq!(heard(one, &mut ledger), Kind::News, "nothing new is asked");
        assert_eq!(ids(&ledger), ["Q2"]);
        heard("Rye it is.\n\n**Needs you:** nothing", &mut ledger);
        assert!(ledger.open.is_empty());
        assert_eq!(ledger.last, 2, "a number is not used again");
    }

    #[test]
    fn a_reply_says_what_kind_it_is() {
        let kind = |reply: &str| heard(reply, &mut ledger(TWO));
        assert_eq!(kind("**Needs you**\n- Q3: Bake tonight?"), Kind::Asks);
        let nothing = "**Classification: Trivial**\n\n**Nothing new.** The mill wrote.";
        assert_eq!(kind(nothing), Kind::NothingNew);
        let with_list = format!("**Nothing new.**\n{TWO}");
        assert_eq!(kind(&with_list), Kind::NothingNew);
        assert_eq!(
            kind("Nothing new about the oven, but the mill closed."),
            Kind::News
        );
    }

    #[test]
    fn a_block_that_cannot_be_read_is_refused_with_the_reason() {
        for (reply, why) in [
            ("**Needs you**", "is empty"),
            (
                "**Needs you**\n- Bake tonight?",
                "not a question: \"- Bake tonight?\"",
            ),
            (
                "**Needs you**\n- Q1: Bake?\n- Q1: Rest?",
                "Q1 is there twice",
            ),
            (
                "**Needs you**\n- Q1: Bake?\nThanks!",
                "not a question: \"Thanks!\"",
            ),
            ("**Needs you:** your yes", "go below"),
            ("**Needs you:** nothing\nBye", "text follows"),
            ("**Needs you**\n- Q1:", "Q1 has no text"),
        ] {
            let said = refusal(reply, &Ledger::default(), || true).expect(reply);
            assert!(said.contains(why), "{reply}: {said}");
            assert!(said.contains("- Q1: May I merge it? (yes / no)"));
        }
        for fine in [
            TWO,
            "All done.",
            "**Needs you:** nothing",
            "It needs you to rest.",
        ] {
            assert_eq!(refusal(fine, &Ledger::default(), || true), None, "{fine}");
        }
        let in_code = "Write it like this:\n```\n**Needs you**\n```\nThat is all.";
        assert_eq!(refusal(in_code, &Ledger::default(), || true), None);
    }

    #[test]
    fn a_question_at_the_end_belongs_in_the_block() {
        for reply in ["Done. Shall I bake?", "**Shall I bake?**"] {
            assert!(refusal(reply, &Ledger::default(), || true).is_some());
        }
        let answered = "Shall I bake? I did.";
        assert_eq!(refusal(answered, &Ledger::default(), || true), None);
    }

    #[test]
    fn a_question_is_not_dropped_before_the_user_wrote() {
        let had = ledger(TWO);
        let one = "**Needs you**\n- Q1: May I heat oven 2?";
        let said = refusal(one, &had, || false).unwrap();
        assert!(said.contains("Q2 was open"), "{said}");
        assert_eq!(refusal(one, &had, || true), None);
        assert_eq!(refusal(TWO, &had, || panic!("no need to ask")), None);
    }

    #[test]
    fn the_agent_is_reminded_of_what_is_open() {
        assert_eq!(reminder(&Ledger::default()), None);
        let said = reminder(&ledger(TWO)).unwrap();
        assert!(said.contains("- Q1: May I heat oven 2 from 3:30? (yes / no)\n"));
        assert!(said.ends_with("A new question is Q3."));
    }
}
