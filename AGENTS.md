# Working in inference

- Inspect and preserve existing work before edits. "Built" means tested on a real machine
  with a real model; say what was not tried.
- No inference engine of our own: we orchestrate llama.cpp and keep our code to
  configuration, checked downloads, sealing, keys and measuring.
- Every download is pinned: a fixed release or revision, its size and its SHA-256.
- llama.cpp options reach the server only through the allowlist in `inference/config.py`;
  never its built-in agent tools, file access or anything about where it listens.
- Keys and certificates live only on the machine; never in Git, logs or images.
- Before every push: `python3 -m unittest discover -s tests` (with
  `tests/requirements.txt` installed) and `ruff check .`. CI also runs
  `mypy --strict inference gateway scripts/smoke.py`, `shellcheck scripts/*.sh`, CodeQL,
  the host installer, the images and the gateway for real (`scripts/ci-host.sh`,
  `scripts/ci-container.sh`, `scripts/ci-podman.sh`, `scripts/ci-gateway.sh`).
- The stable interface is pinned in `tests/contract.json` ([docs/interfaces.md](docs/interfaces.md)).
  Removing or renaming something there needs a new major version, after a deprecation;
  an addition is documented in `docs/interfaces.md` and written with
  `python3 tests/test_contract.py --write`.
- Host and container share their code; a change to one is a change to both. The model
  table holds only entries whose download was checked; say per entry what was run.
- Every GitHub action is pinned by commit; no `pull_request_target`.
- Keep `README.md`, `docs/` (architecture, container, gateway, interfaces, measured,
  model files, operations, releasing), `SECURITY.md`, `integration/opstend/README.md` and
  `docs/releases/X.Y.Z.md` (only for **Deprecated** and **Removed**) in step; the pull
  request title is a Conventional Commit and decides the release (docs/releasing.md).
  State what is built and tried; announce nothing.
