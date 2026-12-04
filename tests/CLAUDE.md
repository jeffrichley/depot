# Tests

The rules every test is written and reviewed against. A breach is a review finding;
cite the rule by its bold name. They sit on the handbook's `testing.md`, whose two house
rules hold here: **never test third-party code**, and **every layer alone with its
neighbours mocked or faked, then integration on top**.

- **Drive the CLI or a whole poll.** A test runs `depot` through the `cli` fixture, or
  runs a whole daemon poll or command, with the two seams faked (`FakeForge`,
  `FakeRunner`), and observes what a user could: the exit code, the output, the files
  written, the state the Forge holds. Internal functions stay free to change. Pure units
  (the Selector, path classification, suppression detection, verdict to Tier, the PR
  title, config parsing) may be tested directly.
- **Assert on meaning, not prose.** Pin the fact a user relies on: an exit code, a
  refusal's kind, a value in a file or in `--json` output. When text is the fact, match
  the shortest fragment that identifies it, never a sentence.
- **The environment is pinned once.** `conftest.py` fixes colour, terminal width and CI
  detection for the whole suite. A test that needs a different environment sets it with
  `monkeypatch`, inside that test.
- **Fixtures first.** Look in `conftest.py` before writing setup. Setup a second test
  needs becomes a fixture there. Temp dirs come from `tmp_path`, env changes from
  `monkeypatch`.
- **Every spec line gets a test, the "unchanged" lines too.** A test covers what its
  name says, and its name is its docstring.
- **Report test gaming upstream.** A bad test or test gaming found here also gets a ticket on
  `jeffrichley/pytest-drill-sergeant` (handbook `testing.md`, "Report test gaming upstream").
