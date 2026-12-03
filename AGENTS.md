# Working in inference

- Inspect and preserve existing work before edits. "Built" means tested on a real machine
  with a real model; say what was not tried.
- No inference engine of our own: we orchestrate llama.cpp and keep our code to
  configuration, checked downloads, sealing, keys and measuring.
- Every download is pinned: a fixed release or revision, its size and its SHA-256.
- llama.cpp options reach the server only through the allowlist in `inference/config.py`;
  never its built-in agent tools, file access or anything about where it listens.
- Keys and certificates live only on the machine; never in Git, logs or images.
- Before every push: `python3 -m unittest discover -s tests` and `ruff check .`. CI also
  runs `mypy --strict inference`, `shellcheck scripts/*.sh`, the host installer and the
  image for real (`scripts/ci-host.sh`, `scripts/ci-container.sh`).
- Host and container share their code; a change to one is a change to both. The model
  table holds only entries whose download was checked; say per entry what was run.
- Every GitHub action is pinned by commit; no `pull_request_target`.
- Keep `README.md`, `docs/` (architecture, container, operations, releasing),
  `integration/opstend/README.md` and `CHANGELOG.md` in step. State what is built and
  tried; announce nothing.
