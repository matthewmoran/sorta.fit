# Board Adapters

Sorta.Fit works with three issue boards: **Jira Cloud**, **Linear** and **GitHub Issues**. You pick one with `BOARD_ADAPTER` in `.env`. Every runner behaves the same on all three; what differs is how you connect and how the board's lanes are identified.

This page covers setup. For the adapter interface and how to add support for another board, see [Adapters](../adapters.md).

## Settings at a glance

| | Jira | Linear | GitHub Issues |
|---|---|---|---|
| `BOARD_ADAPTER` | `jira` | `linear` | `github-issues` |
| `BOARD_DOMAIN` | your site, e.g. `mycompany.atlassian.net` | `api.linear.app` | `github.com`, or your GitHub Enterprise host |
| `BOARD_PROJECT_KEY` | project key, e.g. `PROJ` | team key, e.g. `ENG` | repository as `owner/repo` |
| `BOARD_API_TOKEN` | Atlassian API token (required) | Linear API key (required) | personal access token (optional when `gh` is logged in) |
| `BOARD_EMAIL` | your Atlassian account email (required) | not used | not used |
| A lane is | a workflow status | a workflow state | a `status:` label |
| Lane ID looks like | `10070` | `f2b1c3d4-5678-9abc-def0-1234567890ab` | `status:refined` |
| Card keys look like | `PROJ-42` | `ENG-42` | `GH-42` |

`BOARD_DOMAIN` is a bare host name: no `https://`, no path, no trailing slash.

## How lanes map to your board

Each runner reads cards from the lane in `RUNNER_<NAME>_FROM` and, when it is done, moves them to the lane in `RUNNER_<NAME>_TO`. Both settings hold your board's **status IDs**, not the names you see in the board UI. See [Runners](../runners.md) for which runner uses which lanes.

Moving a card needs one more piece of information per target lane, stored in the adapter config file `adapters/<BOARD_ADAPTER>.config.sh`:

```bash
# Status ID -> display name
STATUS_10070="Refined"

# How to move a card INTO status 10070
TRANSITION_TO_10070=5
```

- `STATUS_<id>="Name"` gives a status a readable name (used by the setup wizard and dashboard).
- `TRANSITION_TO_<id>=<value>` tells the adapter how to move a card into that status. On Jira the value is a transition ID; on Linear and GitHub Issues it is the target status ID itself.
- In the key, every character other than letters, digits and `_` is replaced with `_` (so `status:in-progress` becomes `status_in_progress`). The value always keeps the real ID.
- In `.env`, always use the real IDs (`RUNNER_REFINE_FROM=status:todo`, not `status_todo`).
- The file accepts the same syntax as `.env`: an optional `export ` prefix, quoted values, and ` # comments`.
- It is read at startup. Restart Sorta.Fit after editing it.

If `RUNNER_<NAME>_TO` is empty, or the target lane has no `TRANSITION_TO_` line, cards are processed but stay where they are (a warning is logged in the second case).

## Finding your IDs

**Setup wizard (recommended).** Run `python setup_wizard.py` (or `setup.bat` / `./setup.sh`) and open the **Connect Board** step. Pick the adapter, fill in the fields, click **Test Connection**, then **Discover Board**. The wizard lists your statuses, lets you assign lanes to runners, and when you save writes `.env` and, from the discovered statuses, `adapters/<BOARD_ADAPTER>.config.sh` (replacing any existing file).

**Terminal.** Once `.env` has your board settings:

```bash
python -c "from sortafit.config import load_config; from sortafit.loop import create_adapter; print(create_adapter(load_config()).discover())"
```

It prints the statuses with their IDs and the `STATUS_` / `TRANSITION_TO_` lines to paste into the config file. You can also start from the examples: copy `adapters/<board>.config.sh.example` to `adapters/<board>.config.sh` and fill in your IDs.

`python -m sortafit --validate` reports a missing adapter config file and warns about enabled runners without a `RUNNER_<NAME>_FROM` lane.

---

## Jira

### Configuration

```bash
BOARD_ADAPTER=jira
BOARD_DOMAIN=mycompany.atlassian.net
BOARD_EMAIL=you@example.com
BOARD_API_TOKEN=your-api-token-here
BOARD_PROJECT_KEY=PROJ
```

Create the API token at https://id.atlassian.com/manage-profile/security/api-tokens. Sorta.Fit signs in with your email and the token. The adapter uses the Jira Cloud REST API (v3); Jira Server and Data Center are not supported.

### Statuses and transitions

Jira status IDs are numbers (`10000`, `10070`). Moving a card uses a separate transition ID from your workflow:

```bash
STATUS_10070="Refined"
TRANSITION_TO_10070=5
```

Transition IDs depend on the workflow and on the status a card is coming from. When the configured ID does not lead to the target status for a particular card, Sorta.Fit picks the card's own transition that does, so one `TRANSITION_TO_` line per target status is enough. If no transition can reach the target from where the card is, the move fails and the error lists the transitions that are available.

Discovery finds transitions by looking at one existing issue in each status. A status that no current issue can move into is missed (the wizard warns about it). Put an issue somewhere that leads to that status and run discovery again.

### Notes

- Descriptions and comments are converted between Jira's rich text and markdown. Headings, lists, tables, code blocks, links, mentions and task items survive; attachments appear as `![name](attachment:<id>)` and are kept when the description is written back.
- Comments longer than Jira's 32,767-character limit are shortened, with a note saying how much was cut.
- Issue types are Jira's own (Bug, Story, Task, ...), so type filters such as `RUNNER_TRIAGE_FILTER_TYPE` match them directly.
- Priority is Jira's priority field, used by the [priority queue](parallel-queue.md).
- [Dependency detection](dependency-detection.md) reads issue links whose type mentions "block" or "depend", the parent issue, subtasks, `depends-on:<KEY>` labels and a `blocked` label.

---

## Linear

### Configuration

```bash
BOARD_ADAPTER=linear
BOARD_DOMAIN=api.linear.app
BOARD_API_TOKEN=your-linear-api-key
BOARD_PROJECT_KEY=ENG
```

Create an API key in Linear under Settings > API and paste it as shown (it starts with `lin_api_`). `BOARD_PROJECT_KEY` is the team key, the prefix of your issue identifiers.

### Statuses and transitions

Linear workflow state IDs are UUIDs. A card can move to any state directly, so the `TRANSITION_TO_` value is the target state's UUID:

```bash
# Key: hyphens replaced with underscores. Value: the real UUID.
STATUS_f2b1c3d4_5678_9abc_def0_1234567890ab="Todo"
TRANSITION_TO_f2b1c3d4_5678_9abc_def0_1234567890ab=f2b1c3d4-5678-9abc-def0-1234567890ab
```

In `.env`, use the UUIDs with hyphens:

```bash
RUNNER_REFINE_FROM=f2b1c3d4-5678-9abc-def0-1234567890ab
RUNNER_REFINE_TO=a1b2c3d4-5678-9abc-def0-1234567890ab
```

### Notes

- Descriptions and comments are markdown already; nothing is converted.
- Linear has no issue types, so Sorta.Fit reads the type from labels, in this order: a label inside a label group named "Type"; a label that names a type (`bug`, `defect`, `feature`, `enhancement`, `improvement`, `task`, `chore`, `story`, `epic`, `docs`, `spike`, normalized to `Bug`, `Feature`, `Task`, ...); otherwise the first plain label. Labels such as `repo:web`, `priority:high` or `status:x` never count. A card with none of these is type `Issue`. If you use a type filter (for example the triage runner's default `RUNNER_TRIAGE_FILTER_TYPE=Bug`), give your Linear issues a matching label.
- Priority is Linear's priority (Urgent, High, ...).
- Dependency detection reads "blocked by" / "blocks" relations, the parent issue and sub-issues. Put the UUIDs of your done states in `DEPS_DONE_STATUSES`.

---

## GitHub Issues

### Configuration

```bash
BOARD_ADAPTER=github-issues
BOARD_DOMAIN=github.com
BOARD_PROJECT_KEY=myorg/myproject
# Optional when the GitHub CLI is logged in:
BOARD_API_TOKEN=
```

Sorta.Fit checks `gh auth status` when it starts. If the GitHub CLI is logged in (`gh auth login`), all board calls go through `gh` and no token is needed. Otherwise set `BOARD_API_TOKEN` to a personal access token with `repo` scope. Without either, Sorta.Fit can read a public repository but cannot comment, edit or move issues.

### Lanes are labels

Lanes are labels that start with `status:`. Create one per lane before you start, for example:

- `status:todo`
- `status:refined`
- `status:architected`
- `status:agent`
- `status:qa`
- `status:done`

A label's description, if it has one, becomes its display name in discovery. In the adapter config the key uses underscores and the value is the real label:

```bash
STATUS_status_in_progress="In Progress"
TRANSITION_TO_status_in_progress=status:in-progress
```

In `.env`, use the label names:

```bash
RUNNER_REFINE_FROM=status:todo
RUNNER_REFINE_TO=status:refined
```

Moving a card adds the target `status:` label and removes the issue's other `status:` labels. Any other labels on the issue, including ones a teammate adds while Claude is working, are left alone. A card can move from any lane to any other.

### Notes

- Only **open** issues are picked up from a lane. Pull requests are ignored.
- Card keys are `GH-<issue number>`.
- Issue type: the issue's GitHub issue type if it has one, otherwise a type label (`bug`, `enhancement`, `feature`, `task`, `chore`, ..., matched without regard to case and normalized to `Bug`, `Feature`, `Task`, ...), otherwise `Issue`.
- Priority: a `priority:<value>` label, for example `priority:high`.
- Dependencies are declared in the issue body with lines such as `Depends on #12` or `Blocked by #12, #15` (references may also be `owner/repo#12` or issue URLs). Only issues in the same repository count, and closed issues count as resolved.
- The wizard's **Test Connection** and **Discover Board** call the GitHub API directly and do not use `gh`. For a private repository, enter a token in the wizard, or run discovery from the terminal, which does use `gh`.

### GitHub Enterprise

Set `BOARD_DOMAIN` to your Enterprise host, for example `github.mycompany.com`. Sorta.Fit then uses `https://github.mycompany.com/api/v3` and runs `gh` with `--hostname github.mycompany.com`, so log `gh` in to that host. Issue URLs in `Depends on` lines must point at that host.

The board side works on Enterprise, but Sorta.Fit currently recognizes pull request links only on `github.com` (`extract_pr_url()` in `sortafit/utils.py`). If your target repository is hosted on GitHub Enterprise, the review, bounce and merge runners will not find its pull requests.

---

## Example setups

### Linear

```bash
BOARD_ADAPTER=linear
BOARD_DOMAIN=api.linear.app
BOARD_API_TOKEN=your-linear-api-key
BOARD_PROJECT_KEY=ENG

RUNNERS_ENABLED=refine,architect,code,review,bounce,merge

# Workflow state UUIDs from discovery
RUNNER_REFINE_FROM=abc12345-1111-2222-3333-444444444444
RUNNER_REFINE_TO=abc12345-1111-2222-3333-555555555555
RUNNER_CODE_FROM=abc12345-1111-2222-3333-666666666666
RUNNER_CODE_TO=abc12345-1111-2222-3333-777777777777
```

### GitHub Issues

```bash
BOARD_ADAPTER=github-issues
BOARD_DOMAIN=github.com
BOARD_PROJECT_KEY=myorg/myproject

RUNNERS_ENABLED=refine,architect,code,review,bounce,merge

# Label names from discovery
RUNNER_REFINE_FROM=status:todo
RUNNER_REFINE_TO=status:refined
RUNNER_CODE_FROM=status:agent
RUNNER_CODE_TO=status:qa
RUNNER_REVIEW_FROM=status:qa
```

Each example also needs the matching `adapters/<board>.config.sh`, which the wizard writes for you.
