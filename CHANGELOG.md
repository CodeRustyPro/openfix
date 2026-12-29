# Changelog

All notable changes to OpenFix will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0a1] - Unreleased

A rebuild around evidence a maintainer can check. It replaces the v0 pipeline and is not compatible with it. [The decision record](docs/openfix-v1-decision.md) explains why.

### Added
- Reproduction before repair, with a frozen test generated from the model's example
- Real repository tasks in gVisor, with an offline shell, a bounded agent loop, and independent grading
- A scripted repair of the Param debugging task in the `known-fix` workflow
- WebAssembly sandbox for the local demo
- Signed evidence bundles and `openfix verify` to replay them
- `openfix-replay`, a Go supervisor for replaying on another machine, with an optional gVisor container
- Approval tied to one exact bundle, and a signed history for every run
- GitHub App intake and draft publishing for one consenting repository, tested against mocked HTTP
- DeepSeek adapter with spending limits enforced before each call, tested against mocked HTTP
- Local demo, paired evaluation and refusal checks

### Removed
- Issue discovery, confidence scores, scheduled automation and the Gemini client
- The previous scripts, Docker harness and configuration files
- The historical run database from the repository

### Deferred
- Other languages, a web dashboard, chat integrations and automatic merging

## [0.1.0] - 2025-11-27

### Added
- **Core Pipeline** - End-to-end issue resolution automation
- **AI Patch Generation** - Using Google Gemini 2.0 Flash
- **Iterative Repair** - Self-improving patches via validation feedback
- **Confidence Scoring** - 0-100 risk assessment system
- **PR Creation** - Automatic draft GitHub Pull Requests
- **Interactive CLI** - Rich terminal UI with patch preview
- **GitHub Actions** - Full CI/CD workflow integration
- **Issue Discovery** - Automated scanning and triage
- **Chunk Selection** - Semantic code retrieval with FAISS
- **Sandbox Setup** - Test repository generator
- **Unit Tests** - 16 tests for core components
- **Logging System** - Production-grade error handling
- **Documentation** - Comprehensive README and guides

### Changed
- N/A (initial release)

### Deprecated
- N/A (initial release)

### Removed
- N/A (initial release)

### Fixed
- N/A (initial release)

### Security
- AI disclosure in all generated PRs
- Draft-only PR creation (no auto-merge)
- Token validation before operations
- No hardcoded secrets
