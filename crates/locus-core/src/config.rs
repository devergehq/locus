//! Locus configuration types.
//!
//! The [`LocusConfig`] struct represents the canonical `locus.yaml` file —
//! the single source of truth for all Locus settings. Platform-specific
//! config files are generated from this.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::{Path, PathBuf};

use crate::error::LocusError;
use crate::platform::Platform;

/// Top-level Locus configuration, representing `locus.yaml`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LocusConfig {
    /// Active platform(s). First entry is the primary.
    pub platforms: Vec<Platform>,

    /// Algorithm configuration.
    #[serde(default)]
    pub algorithm: AlgorithmConfig,

    /// Skill configuration.
    #[serde(default)]
    pub skills: SkillConfig,

    /// Notification settings.
    #[serde(default)]
    pub notifications: NotificationConfig,

    /// Inference provider settings.
    #[serde(default)]
    pub inference: InferenceConfig,

    /// Path overrides (optional — defaults to XDG-compliant paths).
    #[serde(default)]
    pub paths: PathConfig,

    /// Per-platform overrides for adapter-specific settings.
    #[serde(default)]
    pub platform_overrides: HashMap<Platform, serde_yaml::Value>,

    /// Routing defaults for `locus delegate run`.
    #[serde(default)]
    pub delegation: DelegationConfig,

    /// Reminders about the Floor, the message board agents share.
    #[serde(default)]
    pub floor: FloorConfig,

    /// When to suggest moving on to a fresh session.
    #[serde(default)]
    pub context: ContextConfig,
}

/// How large a session may grow before Locus suggests a handoff.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ContextConfig {
    /// Tokens in context at the first reminder. 0 turns it off.
    pub handoff_reminder_tokens: u32,
}

impl Default for ContextConfig {
    fn default() -> Self {
        Self {
            handoff_reminder_tokens: 250_000,
        }
    }
}

impl ContextConfig {
    /// Read the `context` block of a settings file on its own, whatever state
    /// the rest of the file is in. Without one, the default applies.
    pub fn from_file(path: &Path) -> Self {
        std::fs::read_to_string(path)
            .ok()
            .and_then(|content| serde_yaml::from_str::<serde_yaml::Value>(&content).ok())
            .and_then(|file| file.get("context").map(|block| Self::read(block).0))
            .unwrap_or_default()
    }

    /// The setting in a `context` block, and what is wrong with it if it can't
    /// be used. `off`, `false` and `no` mean 0, as in the `floor` block.
    pub fn read(block: &serde_yaml::Value) -> (Self, Option<String>) {
        let config = Self::default();
        let Some(value) = block.get("handoff_reminder_tokens") else {
            return (config, None);
        };
        let read = match value {
            serde_yaml::Value::Bool(false) => Some(0),
            serde_yaml::Value::String(word)
                if ["off", "no", "false"].contains(&word.to_lowercase().as_str()) =>
            {
                Some(0)
            }
            number => number.as_u64().and_then(|n| u32::try_from(n).ok()),
        };
        match read {
            Some(handoff_reminder_tokens) => (
                Self {
                    handoff_reminder_tokens,
                },
                None,
            ),
            None => {
                let problem = format!(
                    "context.handoff_reminder_tokens: must be a whole number, or `off`. \
                     The default of {} is used",
                    config.handoff_reminder_tokens
                );
                (config, Some(problem))
            }
        }
    }
}

/// Never fails: a wrong value here must not cost the rest of `locus.yaml`.
impl<'de> Deserialize<'de> for ContextConfig {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let block = serde_yaml::Value::deserialize(deserializer)?;
        Ok(Self::read(&block).0)
    }
}

/// How often Locus reminds a session to post to the Floor.
///
/// A higher number turns a reminder down and 0 turns it off. None of this has
/// any effect where the `floor` binary is not installed.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct FloorConfig {
    /// Private messages before the first reminder. Later gaps double.
    pub remind_after_private_messages: u32,
    /// Learnings files written before the one reminder. A post starts it again.
    pub remind_after_learnings_files: u32,
    /// Working minutes without a post before the first reminder. Later gaps
    /// double.
    pub remind_after_working_minutes: u32,
    /// Minutes a permission prompt must have been open to be worth a reminder.
    pub remind_after_permission_wait_minutes: u32,
    /// How many of the newest lessons a new session is shown, 20 at most.
    pub lessons_at_start: u32,
}

impl Default for FloorConfig {
    fn default() -> Self {
        Self {
            remind_after_private_messages: 1,
            remind_after_learnings_files: 1,
            remind_after_working_minutes: 30,
            remind_after_permission_wait_minutes: 2,
            lessons_at_start: 5,
        }
    }
}

impl FloorConfig {
    /// Read the `floor` block of a settings file on its own.
    ///
    /// The rest of the file does not have to be there or be valid: somebody who
    /// writes only this block to turn a reminder off must get what they asked
    /// for. No file, or one that is not YAML, gives the defaults.
    pub fn from_file(path: &Path) -> Self {
        std::fs::read_to_string(path)
            .ok()
            .and_then(|content| serde_yaml::from_str::<serde_yaml::Value>(&content).ok())
            .and_then(|file| file.get("floor").map(|block| Self::read(block).0))
            .unwrap_or_default()
    }

    /// The settings in a `floor` block, and what in it could not be used.
    ///
    /// `off`, `false` and `no` mean 0. Anything else that is not a whole number
    /// keeps its default and is named, so that `locus doctor` can say so.
    pub fn read(block: &serde_yaml::Value) -> (Self, Vec<String>) {
        let mut config = Self::default();
        let mut problems = Vec::new();
        let entries = match block {
            serde_yaml::Value::Null => return (config, problems),
            serde_yaml::Value::Mapping(entries) => entries,
            _ => {
                problems.push("floor: must be a list of settings, so it is ignored".to_string());
                return (config, problems);
            }
        };
        for (key, value) in entries {
            let key = key.as_str().unwrap_or("?");
            let setting = match key {
                "remind_after_private_messages" => &mut config.remind_after_private_messages,
                "remind_after_learnings_files" => &mut config.remind_after_learnings_files,
                "remind_after_working_minutes" => &mut config.remind_after_working_minutes,
                "remind_after_permission_wait_minutes" => {
                    &mut config.remind_after_permission_wait_minutes
                }
                "lessons_at_start" => &mut config.lessons_at_start,
                _ => {
                    problems.push(format!("floor.{key}: there is no such setting"));
                    continue;
                }
            };
            let read = match value {
                serde_yaml::Value::Bool(false) => Some(0),
                serde_yaml::Value::String(word)
                    if ["off", "no", "false"].contains(&word.to_lowercase().as_str()) =>
                {
                    Some(0)
                }
                number => number.as_u64().and_then(|n| u32::try_from(n).ok()),
            };
            match read {
                Some(number) => *setting = number,
                None => problems.push(format!(
                    "floor.{key}: must be a whole number, or `off`. The default of {setting} is used"
                )),
            }
        }
        (config, problems)
    }
}

/// Never fails: a wrong value here must not cost the rest of `locus.yaml`.
impl<'de> Deserialize<'de> for FloorConfig {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let block = serde_yaml::Value::deserialize(deserializer)?;
        Ok(Self::read(&block).0)
    }
}

/// Routing defaults for delegated execution.
///
/// Lets `locus delegate run` resolve `--model` (and optionally `--variant`,
/// `--agent`) from configuration rather than requiring them on every call.
/// Outer key is the backend's snake_case name (e.g. `opencode`); inner key
/// is the task kind's snake_case name (e.g. `research`).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DelegationConfig {
    /// Master switch. When false, native platform delegation (Agent/Task tools)
    /// is allowed through and `locus delegate run` redirection is skipped.
    #[serde(default)]
    pub enabled: bool,

    /// Per-backend, per-task-kind defaults.
    #[serde(default)]
    pub defaults: HashMap<String, HashMap<String, DelegationDefaults>>,
}

/// Default invocation settings for a (backend, task_kind) route.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DelegationDefaults {
    /// Provider/model identifier, e.g. `openai/gpt-5.5`.
    pub model: String,
    /// Optional provider-specific reasoning variant.
    #[serde(default)]
    pub variant: Option<String>,
    /// Optional backend agent/profile name.
    #[serde(default)]
    pub agent: Option<String>,
}

impl DelegationConfig {
    /// Look up defaults for the given backend/task-kind pair.
    ///
    /// Both keys are the snake_case stable names exposed by
    /// `DelegationBackend::as_str` and `DelegationTaskKind::as_str`.
    pub fn lookup(&self, backend: &str, task_kind: &str) -> Option<&DelegationDefaults> {
        self.defaults.get(backend).and_then(|m| m.get(task_kind))
    }
}

/// Algorithm behaviour settings.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AlgorithmConfig {
    /// Default effort level for Algorithm mode.
    #[serde(default = "AlgorithmConfig::default_effort")]
    pub default_effort: EffortLevel,

    /// Whether to automatically checkpoint state between phases.
    #[serde(default = "AlgorithmConfig::default_checkpoint")]
    pub auto_checkpoint: bool,
}

impl Default for AlgorithmConfig {
    fn default() -> Self {
        Self {
            default_effort: Self::default_effort(),
            auto_checkpoint: Self::default_checkpoint(),
        }
    }
}

impl AlgorithmConfig {
    fn default_effort() -> EffortLevel {
        EffortLevel::Standard
    }

    fn default_checkpoint() -> bool {
        true
    }
}

/// Effort levels for the Algorithm's phased decomposition.
///
/// Higher effort means more thorough analysis at each phase,
/// more context gathering, and more verification steps.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EffortLevel {
    /// Quick execution — minimal analysis, fast results.
    /// Good for simple, well-understood tasks.
    Minimal,

    /// Standard execution — balanced analysis and speed.
    /// The default for most tasks.
    Standard,

    /// Thorough execution — deeper analysis, more context gathering.
    /// For complex tasks touching multiple systems.
    Extended,

    /// Maximum execution — comprehensive analysis at every phase.
    /// For critical architectural decisions and complex refactors.
    Comprehensive,
}

/// Skill system configuration.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct SkillConfig {
    /// Skills to always surface (by slug). These appear in the system prompt.
    #[serde(default)]
    pub pinned: Vec<String>,

    /// Skills to never surface, even if contextually relevant.
    #[serde(default)]
    pub disabled: Vec<String>,
}

/// Notification settings.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NotificationConfig {
    /// Whether notifications are enabled.
    #[serde(default = "NotificationConfig::default_enabled")]
    pub enabled: bool,

    /// Notification methods to use.
    #[serde(default)]
    pub methods: Vec<NotificationMethod>,
}

impl Default for NotificationConfig {
    fn default() -> Self {
        Self {
            enabled: Self::default_enabled(),
            methods: Vec::new(),
        }
    }
}

impl NotificationConfig {
    fn default_enabled() -> bool {
        false
    }
}

/// Available notification methods.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "type")]
pub enum NotificationMethod {
    /// Desktop notifications via the OS notification centre.
    Desktop,

    /// Voice notifications via a TTS provider.
    Voice {
        /// TTS provider (e.g., "elevenlabs").
        provider: String,
        /// Voice ID for the TTS provider.
        voice_id: Option<String>,
    },

    /// Webhook notifications (POST to a URL).
    Webhook {
        /// The URL to POST to.
        url: String,
    },
}

/// Inference provider configuration.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct InferenceConfig {
    /// Default provider for tool inference calls.
    #[serde(default = "InferenceConfig::default_provider")]
    pub default_provider: String,

    /// Model to use for inference.
    #[serde(default)]
    pub model: Option<String>,

    /// API keys, keyed by provider name.
    /// These can also be set via environment variables (LOCUS_API_KEY_{PROVIDER}).
    #[serde(default)]
    pub api_keys: HashMap<String, String>,
}

impl Default for InferenceConfig {
    fn default() -> Self {
        Self {
            default_provider: Self::default_provider(),
            model: None,
            api_keys: HashMap::new(),
        }
    }
}

impl InferenceConfig {
    fn default_provider() -> String {
        "anthropic".into()
    }
}

/// Path overrides for non-standard installations.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct PathConfig {
    /// Override the Locus home directory (default: ~/.locus/).
    pub home: Option<PathBuf>,

    /// Override the user data directory (default: ~/.locus/data/).
    pub data: Option<PathBuf>,
}

impl LocusConfig {
    /// Load config from a YAML file.
    pub fn from_file(path: &Path) -> Result<Self, LocusError> {
        let content = std::fs::read_to_string(path).map_err(|e| LocusError::Config {
            message: format!("Failed to read config file: {}", e),
            path: Some(path.to_path_buf()),
        })?;

        serde_yaml::from_str(&content).map_err(|e| LocusError::Config {
            message: format!("Failed to parse config: {}", e),
            path: Some(path.to_path_buf()),
        })
    }

    /// Serialize config to YAML string.
    pub fn to_yaml(&self) -> Result<String, LocusError> {
        serde_yaml::to_string(self).map_err(|e| LocusError::Config {
            message: format!("Failed to serialize config: {}", e),
            path: None,
        })
    }

    /// Returns the primary platform (first in the list).
    pub fn primary_platform(&self) -> Option<Platform> {
        self.platforms.first().copied()
    }

    /// Returns the resolved Locus home directory.
    ///
    /// Resolution order:
    /// 1. `LOCUS_HOME` environment variable
    /// 2. `paths.home` in config
    /// 3. `~/.locus/`
    pub fn resolve_home(&self) -> Result<PathBuf, LocusError> {
        if let Ok(env_home) = std::env::var("LOCUS_HOME") {
            return Ok(PathBuf::from(env_home));
        }

        if let Some(ref home) = self.paths.home {
            return Ok(home.clone());
        }

        dirs::home_dir()
            .map(|h| h.join(".locus"))
            .ok_or_else(|| LocusError::Config {
                message: "Could not determine home directory".into(),
                path: None,
            })
    }

    /// Returns the resolved user data directory.
    ///
    /// Resolution order:
    /// 1. `LOCUS_DATA_HOME` environment variable
    /// 2. `paths.data` in config
    /// 3. `{locus_home}/data/`
    pub fn resolve_data_dir(&self) -> Result<PathBuf, LocusError> {
        if let Ok(env_data) = std::env::var("LOCUS_DATA_HOME") {
            return Ok(PathBuf::from(env_data));
        }

        if let Some(ref data) = self.paths.data {
            return Ok(data.clone());
        }

        self.resolve_home().map(|h| h.join("data"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn minimal_config_parses() {
        let yaml = r#"
platforms:
  - open-code
"#;
        let config: LocusConfig = serde_yaml::from_str(yaml).unwrap();
        assert_eq!(config.platforms, vec![Platform::OpenCode]);
        assert_eq!(config.algorithm.default_effort, EffortLevel::Standard);
        assert!(config.algorithm.auto_checkpoint);
    }

    #[test]
    fn full_config_parses() {
        let yaml = r#"
platforms:
  - open-code
  - claude-code

algorithm:
  default_effort: extended
  auto_checkpoint: false

skills:
  pinned:
    - research
    - thinking
  disabled:
    - security

notifications:
  enabled: true
  methods:
    - type: desktop
    - type: voice
      provider: elevenlabs
      voice_id: abc123

inference:
  default_provider: anthropic
  model: claude-sonnet-4-20250514

paths:
  data: /custom/data/path

delegation:
  enabled: true
  defaults:
    opencode:
      research:
        model: openai/gpt-5.5
        variant: high
      code_exploration:
        model: openai/gpt-5.4-mini
"#;
        let config: LocusConfig = serde_yaml::from_str(yaml).unwrap();
        assert!(config.delegation.enabled);
        assert_eq!(config.platforms.len(), 2);
        assert_eq!(config.algorithm.default_effort, EffortLevel::Extended);
        assert!(!config.algorithm.auto_checkpoint);
        assert_eq!(config.skills.pinned.len(), 2);
        assert!(config.notifications.enabled);
        assert_eq!(
            config.inference.model,
            Some("claude-sonnet-4-20250514".into())
        );
        let research = config
            .delegation
            .lookup("opencode", "research")
            .expect("research default present");
        assert_eq!(research.model, "openai/gpt-5.5");
        assert_eq!(research.variant.as_deref(), Some("high"));
        assert!(research.agent.is_none());
        assert_eq!(
            config
                .delegation
                .lookup("opencode", "code_exploration")
                .map(|d| d.model.as_str()),
            Some("openai/gpt-5.4-mini")
        );
    }

    #[test]
    fn delegation_section_defaults_when_absent() {
        let yaml = "platforms: [open-code]";
        let config: LocusConfig = serde_yaml::from_str(yaml).unwrap();
        assert!(!config.delegation.enabled);
        assert!(config.delegation.defaults.is_empty());
        assert!(config.delegation.lookup("opencode", "research").is_none());
    }

    #[test]
    fn primary_platform() {
        let yaml = "platforms: [open-code, claude-code]";
        let config: LocusConfig = serde_yaml::from_str(yaml).unwrap();
        assert_eq!(config.primary_platform(), Some(Platform::OpenCode));
    }

    #[test]
    fn effort_level_serde() {
        let json = serde_json::to_string(&EffortLevel::Comprehensive).unwrap();
        assert_eq!(json, "\"comprehensive\"");
    }

    #[test]
    fn the_handoff_reminder_can_be_moved_and_turned_off() {
        for (block, tokens, wrong) in [
            ("handoff_reminder_tokens: 300000", 300_000, false),
            ("handoff_reminder_tokens: off", 0, false),
            ("handoff_reminder_tokens: 0", 0, false),
            ("handoff_reminder_tokens: lots", 250_000, true),
            ("{}", 250_000, false),
        ] {
            let (config, problem) = ContextConfig::read(&serde_yaml::from_str(block).unwrap());
            assert_eq!(config.handoff_reminder_tokens, tokens, "{block}");
            assert_eq!(problem.is_some(), wrong, "{block}");
        }
        let nowhere = ContextConfig::from_file(Path::new("/locus/does/not/exist"));
        assert_eq!(nowhere, ContextConfig::default());
    }

    fn floor_file(content: &str) -> FloorConfig {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("locus.yaml");
        std::fs::write(&path, content).unwrap();
        FloorConfig::from_file(&path)
    }

    #[test]
    fn the_floor_block_works_without_the_rest_of_the_file() {
        let only = floor_file("floor:\n  remind_after_private_messages: 0\n");
        assert_eq!(only.remind_after_private_messages, 0);
        assert_eq!(only.remind_after_working_minutes, 30);
        for content in [
            "",
            "platforms: [claude-code]",
            "floor:",
            "floor: 3",
            "a: [",
            "- 1",
        ] {
            assert_eq!(floor_file(content), FloorConfig::default(), "{content}");
        }
        let nowhere = FloorConfig::from_file(Path::new("/locus/does/not/exist"));
        assert_eq!(nowhere, FloorConfig::default());
    }

    #[test]
    fn off_means_zero_and_a_bad_value_is_named() {
        for off in ["off", "Off", "false", "no", "0", "'off'"] {
            let read = floor_file(&format!("floor:\n  remind_after_private_messages: {off}\n"));
            assert_eq!(read.remind_after_private_messages, 0, "{off}");
        }
        let block = "remind_after_private_messages: -1\nlessons_at_start: 0.5\ntypo: 1\n\
                     remind_after_working_minutes: 60";
        let (read, problems) = FloorConfig::read(&serde_yaml::from_str(block).unwrap());
        assert_eq!(read.remind_after_private_messages, 1);
        assert_eq!(read.lessons_at_start, 5);
        assert_eq!(read.remind_after_working_minutes, 60);
        assert_eq!(problems.len(), 3, "{problems:?}");
        assert!(problems[0].contains("floor.remind_after_private_messages"));
        assert!(problems[0].contains("default of 1"), "{problems:?}");
    }

    /// Delegation is read from the same file, so a slip here must not switch
    /// it off.
    #[test]
    fn a_bad_floor_value_does_not_cost_the_rest_of_the_file() {
        let config: LocusConfig = serde_yaml::from_str(
            "platforms: [claude-code]\ndelegation: {enabled: true}\nfloor: {lessons_at_start: -1}",
        )
        .unwrap();
        assert!(config.delegation.enabled);
        assert_eq!(config.floor, FloorConfig::default());
        let again: LocusConfig = serde_yaml::from_str(&config.to_yaml().unwrap()).unwrap();
        assert_eq!(again.floor, config.floor);
    }
}
