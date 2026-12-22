---
skill: config-file-edit
agent: generalist
surface: shared
trigger: Edit JSON, TOML or YAML config with a backup, a parser validation and a semantic diff check. Load before changing any tracked config file or one a running process reads.
when-to-load: A task changes a JSON/TOML/YAML config value, or a config edit must not change unrelated keys.
---

Subject: Edit a tracked JSON config file

Body: Before changing a tracked JSON, TOML or YAML config file that a running process reads, take a backup, parser validation and semantic diff check.
