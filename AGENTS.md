# Fleet architecture

1. Give each outside system one owner. Store owns SQLite, tracking owns GitHub reads, HTTP, page streaming and loop supervision, GitHub owns writes, Orca owns its CLI, and accounts owns usage reads and seat choice. Loop owns decisions and CLI owns verbs.
2. Use one database per project and one for accounts. Keep operational state in those databases and keep the ticket progress and handoff files under the project's ignored roadmap directory.
3. Write decisions as plain functions of data. Execute actions separately.
4. Make every action safe to repeat.
5. Isolate each ticket's failure and keep slow work off the loop.
6. Each role writes only its own lease row and card.
7. Limit every file to 400 lines.
8. Give every open issue a card and a milestone.
9. Keep project names out of framework code.
10. Keep account names, emails, local paths, terminal handles and secrets out of public material. Keep account data in machine configuration.

Run the same commands that CI runs.

```sh
python3 -m ruff check .
python3 -m unittest discover
status=$(bin/fleet status) && test "$status" = "fleet $(cat VERSION)"
version=$(bin/fleet --version) && test "$version" = "$status"
git ls-files -z | python3 -m tests.test_architecture
```

The suite gives itself a temporary home and a resolved temporary directory in `tests/__init__.py`, so it shares no host locks with a running Fleet or another test run. A test waits on an event, not for an interval, and a wait that never ends fails by name.

The architecture check inspects tracked filenames and contents, Python imports and process APIs, and file lengths. Review enforces the remaining rules.
