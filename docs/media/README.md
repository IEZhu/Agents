# README recording

`worker-review.gif` is the recording at the top of the [README](../../README.md), and `worker-review.png` is one still frame of it. This page says what the recording shows and how to replace it.

## What it shows

One real run, recorded on 2026-12-28 with Agents-Core `26.12.06.2124` and Claude Code `2.1.352`. The project, `ticket-shop`, was written for the recording: `group_total` in `shop/pricing.py` promises a discount for groups of 10 or more, tests `count > 10`, and its tests skip the boundary. The user's request on the left is the exact prompt.

- **Left**: the events of the run, condensed. The refusal is the server's own message for the error code `completed_incomplete`: the worker marked its report completed and still wrote "none" under `remaining_work`, a section that a completed report leaves out. So this refusal was about the form of the report, not about missing work. Later the same day [#1153](https://github.com/IEZhu/Agents/pull/1153) made the server read a section whose only item is `none` as empty ([compact exchange](../subagent-contract.md#compact-exchange)), so a newer version accepts such a report and a new recording would not show this refusal. Calls that do not matter for the story, such as persona loading and the repository description, are left out.
- **Right**: screenshots of the [work map page](../workmap-plan.md#web-view-and-footer-link) taken while the run was going on, in its narrow layout.
- **Time**: the run took 93 seconds and the recording takes 30. "Run time" at the top right is the moment of the last event shown.

The work map page belongs to the [shared service](../shared-mcp-daemon.md), which the installer sets up on macOS and Windows. With a standalone server, `workmap_view` returns the same map as text.

## Record it again

Record again when the work map page or the delegation steps change enough to make the recording wrong.

1. Create a throwaway project with a small planted bug. Use no real names, paths or projects.
2. Start a separate daemon with its own state directory and port, as `scripts/daemon_smoke.py` does, so that the recording never reads or changes your own maps, history or client settings.
3. Run the prompt with `claude -p --output-format stream-json --verbose`, connected only to that daemon, and save each event with its time.
4. Take screenshots of `/ui#workmap` in **Present** mode during the run.
5. Join both in one page, export 10 frames a second and keep the GIF under 1 MB, because every installation clones this repository.
6. Look at every changed frame for personal data before committing.
