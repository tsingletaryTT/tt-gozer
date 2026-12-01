# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Tenstorrent USA, Inc.
import contextlib
import json
import os
import pytest
from gozer.cli import main
from conftest import QUIETBOX


@pytest.fixture
def env(tmp_path, sysfs, monkeypatch):
    proc = tmp_path / "proc" / "1" / "fd"
    proc.mkdir(parents=True)
    (tmp_path / "proc" / "1" / "comm").write_text("python\n")
    monkeypatch.setenv("GOZER_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("GOZER_SYSFS_ROOT", sysfs(QUIETBOX))
    monkeypatch.setenv("GOZER_PROC_ROOT", str(tmp_path / "proc"))
    monkeypatch.setenv("GOZER_RESET_CMD", "/bin/true")
    return tmp_path


def run(argv, capsys):
    code = main(argv)
    return code, capsys.readouterr().out


def test_status_json_lists_every_chip_free(env, capsys):
    code, out = run(["status", "--json"], capsys)
    assert code == 0
    data = json.loads(out)
    assert len(data["chips"]) == 4
    assert {c["state"] for c in data["chips"]} == {"FREE"}


def test_status_human_output_names_boards_and_chips(env, capsys):
    code, out = run(["status"], capsys)
    assert code == 0
    assert "0000000000000001" in out
    assert "chip 0" in out and "FREE" in out


def test_topology_reports_grain(env, capsys):
    code, out = run(["topology", "--json"], capsys)
    assert json.loads(out)["grain"] == "board"


def test_acquire_prints_the_export_line_and_exits_zero(env, capsys):
    code, out = run(["acquire", "--chips", "1", "--who", "claude:test"], capsys)
    assert code == 0
    assert "export TT_VISIBLE_DEVICES=" in out
    assert "0000:" in out
    assert "export TT_LAB_DEVICES=" in out


def test_acquire_notes_the_board_expansion(env, capsys):
    code, out = run(["acquire", "--chips", "1", "--who", "claude:test"], capsys)
    assert "expand" in out.lower() or "whole" in out.lower()


def test_acquire_json_is_machine_readable(env, capsys):
    code, out = run(["acquire", "--chips", "1", "--who", "x", "--json"], capsys)
    data = json.loads(out)
    assert data["granted"] is True
    assert data["env"]["TT_VISIBLE_DEVICES"].count(",") == 1


def test_third_acquire_exits_10_with_a_ticket(env, capsys):
    run(["acquire", "--chips", "1", "--who", "a"], capsys)
    run(["acquire", "--chips", "1", "--who", "b"], capsys)
    code, out = run(["acquire", "--chips", "1", "--who", "c", "--json"], capsys)
    assert code == 10
    assert json.loads(out)["ticket"]


def test_summon_is_an_alias_for_acquire(env, capsys):
    code, out = run(["summon", "--chips", "1", "--who", "claude:test"], capsys)
    assert code == 0 and "export TT_VISIBLE_DEVICES=" in out


def test_release_frees_the_board(env, capsys):
    _, out = run(["acquire", "--chips", "1", "--who", "x", "--json"], capsys)
    lease = json.loads(out)["lease_id"]
    code, _ = run(["release", lease], capsys)
    assert code == 0
    _, status = run(["status", "--json"], capsys)
    assert {c["state"] for c in json.loads(status)["chips"]} == {"FREE"}


def test_banish_is_an_alias_for_release(env, capsys):
    _, out = run(["acquire", "--chips", "1", "--who", "x", "--json"], capsys)
    lease = json.loads(out)["lease_id"]
    assert run(["banish", lease], capsys)[0] == 0


def test_release_of_unknown_lease_exits_13(env, capsys):
    code, _ = run(["release", "nosuch"], capsys)
    assert code == 13


def test_env_prints_export_lines_for_a_lease(env, capsys):
    _, out = run(["acquire", "--chips", "1", "--who", "x", "--json"], capsys)
    lease = json.loads(out)["lease_id"]
    code, text = run(["env", lease], capsys)
    assert code == 0 and text.startswith("export TT_VISIBLE_DEVICES=")


def test_env_unsets_a_stale_numeric_id_list_the_lease_cannot_map(env, capsys, monkeypatch):
    """eval "$(gozer env L)" must not leave an old TT_LAB_DEVICES in the shell
    when the lease has no numeric ids to offer."""
    from gozer import keymaster
    _, out = run(["acquire", "--chips", "1", "--who", "x", "--json"], capsys)
    lease = json.loads(out)["lease_id"]
    real = keymaster.Keymaster.env_for
    monkeypatch.setattr(keymaster.Keymaster, "env_for",
                        lambda self, g: {k: v for k, v in real(self, g).items()
                                         if k != "TT_LAB_DEVICES"})
    code, text = run(["env", lease], capsys)
    assert code == 0
    assert "unset TT_LAB_DEVICES" in text.splitlines()
    assert "export TT_LAB_DEVICES" not in text


def test_queue_lists_waiting_requests(env, capsys):
    run(["acquire", "--chips", "all", "--who", "hog"], capsys)
    run(["acquire", "--chips", "1", "--who", "waiter"], capsys)
    code, out = run(["queue", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["queue"][0]["who"] == "waiter"


def test_cancel_removes_a_ticket(env, capsys):
    run(["acquire", "--chips", "all", "--who", "hog"], capsys)
    _, out = run(["acquire", "--chips", "1", "--who", "w", "--json"], capsys)
    ticket = json.loads(out)["ticket"]
    assert run(["cancel", ticket], capsys)[0] == 0
    _, q = run(["queue", "--json"], capsys)
    assert json.loads(q)["queue"] == []


def test_adopt_wraps_a_lease_around_untracked_work(env, capsys, tmp_path):
    # Simulate a manually started server holding chips 0 and 1.
    fd = tmp_path / "proc" / "1" / "fd"
    os.symlink("/dev/tenstorrent/0", fd / "3")
    os.symlink("/dev/tenstorrent/1", fd / "4")
    _, before = run(["status", "--json"], capsys)
    assert "BUSY-UNTRACKED" in before
    code, _ = run(["adopt", "0", "--who", "manual:vllm"], capsys)
    assert code == 0
    _, after = run(["status", "--json"], capsys)
    states = {c["dev_index"]: c["state"] for c in json.loads(after)["chips"]}
    assert states[0] == "HELD" and states[1] == "HELD"


def test_adopt_logs_an_adopted_event_to_history(env, capsys, tmp_path):
    from gozer import history
    from gozer.gatekeeper import Gatekeeper
    fd = tmp_path / "proc" / "1" / "fd"
    os.symlink("/dev/tenstorrent/0", fd / "3")
    os.symlink("/dev/tenstorrent/1", fd / "4")

    code, _ = run(["adopt", "0", "--who", "manual:vllm"], capsys)
    assert code == 0

    gk = Gatekeeper()
    records = [r for r in history.read(gk.root) if r["event"] == "adopted"]
    assert len(records) == 1
    assert records[0]["who"] == "manual:vllm"
    assert records[0]["pids"] == [1]
    assert sorted(records[0]["chips"]) == ["0000:01:00.0", "0000:02:00.0"]


def test_wait_times_out_and_exits_11(env, capsys):
    run(["acquire", "--chips", "all", "--who", "hog"], capsys)
    _, out = run(["acquire", "--chips", "1", "--who", "w", "--json"], capsys)
    ticket = json.loads(out)["ticket"]
    code, _ = run(["wait", ticket, "--timeout", "1s"], capsys)
    assert code == 11


def test_no_queue_exits_12_without_leaving_a_ticket_behind(env, capsys):
    """`--no-queue` used to enqueue anyway: acquire took a ticket, cmd_acquire
    then printed "unavailable" and returned 12, and the ticket stayed on disk.
    That orphan becomes the permanent head of the queue, and every `release`
    then opens a 90-second exclusive claim window for a caller who is not
    coming back -- stalling every real acquirer for 90 seconds per release."""
    run(["acquire", "--chips", "all", "--who", "hog"], capsys)
    code, out = run(["acquire", "--chips", "1", "--who", "x", "--no-queue"],
                    capsys)
    assert code == 12
    assert "unavailable" in out
    _, q = run(["queue", "--json"], capsys)
    assert json.loads(q)["queue"] == []


def test_wait_keeps_the_callers_ticket_and_leaves_no_orphan(env, capsys):
    """The queue was non-functional on a real box, and this is the proof.

    `gozer acquire` hands back a ticket whose pid is the CLI process that
    just exited. The first iteration of `gozer wait` called acquire, whose
    prune dropped that ticket as a dead waiter, and _ticket_for then minted a
    brand-new one the caller never learned about: `wait` reported the ticket
    gone, the caller's place in line was lost, and an orphan sat in the queue.
    """
    run(["acquire", "--chips", "all", "--who", "hog"], capsys)
    _, out = run(["acquire", "--chips", "1", "--who", "w", "--json"], capsys)
    ticket = json.loads(out)["ticket"]

    code, _ = run(["wait", ticket, "--timeout", "1s"], capsys)

    assert code == 11                       # still queued, not "gone" (13)
    _, q = run(["queue", "--json"], capsys)
    assert [e["ticket"] for e in json.loads(q)["queue"]] == [ticket]


def test_wait_replays_the_exact_request_that_was_queued(env, capsys):
    """A queued `--exact` must still mean that chip when the wait is granted.

    cmd_wait used to rebuild the request from min_chips/max_chips alone, so
    --exact, --fresh, --reason and --expect were silently dropped and the
    agent got whichever board freed first. The keymaster skill teaches
    --exact and --fresh explicitly, so this was a documented promise the
    tool did not keep.
    """
    _, out = run(["acquire", "--chips", "all", "--who", "hog", "--json"], capsys)
    hog = json.loads(out)["lease_id"]

    # Chip 2 lives on the *other* board from the one allocate would pick by
    # default (lowest device index wins), so this discriminates.
    _, out = run(["acquire", "--chips", "1", "--exact", "2", "--who", "w",
                  "--reason", "repro", "--json"], capsys)
    ticket = json.loads(out)["ticket"]
    _, q = run(["queue", "--json"], capsys)
    assert json.loads(q)["queue"][0]["exact"] == "2"

    run(["release", hog], capsys)
    code, out = run(["wait", ticket, "--timeout", "5s", "--json"], capsys)

    assert code == 0
    assert json.loads(out)["chips"] == ["0000:03:00.0", "0000:04:00.0"]


def test_acquire_with_an_unknown_ticket_exits_13(env, capsys):
    """A ticket that is not in the queue is an error, never a silent new
    ticket issued under the caller's nose."""
    run(["acquire", "--chips", "all", "--who", "hog"], capsys)
    code, _ = run(["acquire", "--chips", "1", "--who", "x",
                   "--ticket", "nosuch"], capsys)
    assert code == 13
    _, q = run(["queue", "--json"], capsys)
    assert json.loads(q)["queue"] == []


def test_status_survives_a_corrupt_since_timestamp(env, capsys):
    """A corrupt state file must not masquerade as "the box is busy".

    cli.main maps a stray ValueError to exit 12 ("unavailable and queueing
    disabled"), so an unparseable `since` used to tell every agent on the box
    to keep waiting for hardware that was in fact free.
    """
    from gozer.gatekeeper import Gatekeeper
    gk = Gatekeeper()
    lease = {"lease_id": "bad", "detached": True, "since": "not-a-timestamp",
             "chips": ["0000:01:00.0"], "dev_indices": [0],
             "units": ["0000000000000002"], "who": "claude:x", "pid": 1}
    gk.claim_unit("0000000000000002", lease)
    gk.write_lease(lease)

    code, out = run(["status", "--json"], capsys)
    assert code == 0
    assert "FREE" in out


def test_release_while_a_device_is_open_has_its_own_exit_code(env, capsys, tmp_path):
    """Refusing to release is not the same as "no chips are free".

    Both used to be exit 12, so an agent told to stop its own workload read
    it as "the box is busy, go wait" instead.
    """
    _, out = run(["acquire", "--chips", "1", "--who", "x", "--json"], capsys)
    grant = json.loads(out)
    os.symlink(f"/dev/tenstorrent/{grant['dev_indices'][0]}",
               tmp_path / "proc" / "1" / "fd" / "9")

    code, out = run(["release", grant["lease_id"]], capsys)

    assert code == 15
    assert "still open" in out


def test_a_stuck_mutex_reports_itself_instead_of_traceback(env, capsys, monkeypatch):
    """`reconcile` (the explicit reaper) must handle a stuck mutex cleanly.

    The reap inside reconcile takes the mutex (that is what stops it deleting
    a lock another process just created), which makes TimeoutError reachable
    from reconcile's reap. Unhandled it exits 1 with a traceback -- from the
    command the gatekeeper skill tells you to run when the gate looks wedged.

    This used to be exercised via `status`, back when status also reaped
    (reap=True) as a side effect of looking. Now that `status` is read-only
    (reap=False) and never reaches the mutex at all, `reconcile` is the one
    that must be proven safe against a stuck mutex.
    """
    from gozer import gatekeeper as gk_mod
    from gozer.gatekeeper import Gatekeeper

    # Give the reap something to do -- reconcile only reaches for the mutex
    # when it actually has a lock to delete.
    gk = Gatekeeper()
    stale = {"lease_id": "old", "detached": True, "since": "2000-01-01T00:00:00Z",
             "chips": ["0000:01:00.0"], "dev_indices": [0],
             "units": ["0000000000000002"], "who": "claude:crashed", "pid": 4242}
    gk.claim_unit("0000000000000002", stale)
    gk.write_lease(stale)

    # Stand in for a mutex held by another user that we cannot clear: waiting
    # it out for real would take the full 10-second timeout.
    monkeypatch.setattr(gk_mod.Gatekeeper, "critical_section",
                        lambda self, timeout=10.0: _stuck_mutex())

    code, _ = run(["reconcile"], capsys)
    assert code == 16


def test_status_no_longer_reaches_the_stuck_mutex(env, capsys, monkeypatch):
    """The flip side of the test above: since `status` is now reap=False, a
    stuck mutex must not affect it at all -- it never even tries to take the
    lock, so it must keep working (exit 0) rather than surfacing exit 16."""
    from gozer import gatekeeper as gk_mod
    from gozer.gatekeeper import Gatekeeper

    gk = Gatekeeper()
    stale = {"lease_id": "old", "detached": True, "since": "2000-01-01T00:00:00Z",
             "chips": ["0000:01:00.0"], "dev_indices": [0],
             "units": ["0000000000000002"], "who": "claude:crashed", "pid": 4242}
    gk.claim_unit("0000000000000002", stale)
    gk.write_lease(stale)

    monkeypatch.setattr(gk_mod.Gatekeeper, "critical_section",
                        lambda self, timeout=10.0: _stuck_mutex())

    code, out = run(["status"], capsys)
    assert code == 0
    assert "STALE" in out


@contextlib.contextmanager
def _stuck_mutex():
    """A critical_section that behaves exactly as a wedged one does: raises
    TimeoutError from __enter__, carrying the message the real implementation
    composes (it names the path and how to clear it)."""
    raise TimeoutError(
        "gatekeeper mutex is stuck; remove /tmp/tt-gozer/mutex/.gatekeeper.lock "
        "if no gozer is running")
    yield  # pragma: no cover - unreachable; keeps this a generator function


def test_topology_no_longer_accepts_a_refresh_flag(env, capsys):
    """There is no topology cache, so --refresh was a placebo -- accepted,
    never read. Argparse must now reject it rather than pretend."""
    with pytest.raises(SystemExit):
        main(["topology", "--refresh"])


def test_run_returns_130_when_interrupted_with_no_child(env, capsys, monkeypatch):
    """km.run's signal forwarder raises KeyboardInterrupt when a signal
    arrives with no live child to forward it to -- by design, so the lease is
    released on the way out. cmd_run must turn that into the conventional
    128+SIGINT exit code, not let a traceback out of a `-> int` contract."""
    from gozer import keymaster

    def interrupted_run(*a, **kw):
        raise KeyboardInterrupt("signal 15 received with no live child")

    monkeypatch.setattr(keymaster.Keymaster, "run", interrupted_run)
    code, _ = run(["run", "--chips", "1", "--", "/bin/true"], capsys)
    assert code == 130


def test_unreadable_topology_exits_14(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GOZER_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("GOZER_SYSFS_ROOT", str(tmp_path / "nothing"))
    # A fake proc root, so the status scan never reads this machine's /proc.
    monkeypatch.setenv("GOZER_PROC_ROOT", str(tmp_path / "proc"))
    code, _ = run(["status"], capsys)
    assert code == 14


def test_reconcile_sudo_flag_reaches_the_scan(env, capsys, monkeypatch):
    """--sudo must actually change behaviour, not just be accepted."""
    from gozer import procfd
    seen = {}
    real = procfd.holders

    def spy(proc_root="/proc", use_sudo=False, **kw):
        seen["use_sudo"] = use_sudo
        return real(proc_root)

    monkeypatch.setattr(procfd, "holders", spy)
    code, _ = run(["reconcile", "--sudo"], capsys)
    assert code == 0
    assert seen["use_sudo"] is True


def test_reconcile_without_sudo_does_not_elevate(env, capsys, monkeypatch):
    from gozer import procfd
    seen = {}
    real = procfd.holders

    def spy(proc_root="/proc", use_sudo=False, **kw):
        seen["use_sudo"] = use_sudo
        return real(proc_root)

    monkeypatch.setattr(procfd, "holders", spy)
    run(["reconcile"], capsys)
    assert seen["use_sudo"] is False


def test_status_never_opens_a_device_node(env, capsys, monkeypatch):
    """Hard guard on the core safety promise of this tool."""
    real_open = open
    opened = []

    def watching_open(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", watching_open)
    run(["status"], capsys)
    assert not any(p.startswith("/dev/tenstorrent") for p in opened)


def test_acquire_then_status_reports_the_lease_still_held(tmp_path, sysfs, monkeypatch, capsys):
    """The workflow that was actually broken: `acquire`, then some other
    command reconciles (here, `status`) before anything has opened the
    device. Deliberately does NOT reuse the `env` fixture above, whose fake
    /proc happens to register pid "1" as alive -- that would let a
    fixed-sentinel-pid "fix" pass this test by coincidence rather than by
    being structurally correct. This fixture's /proc is simply empty, the
    way a fresh box's `/proc` won't happen to contain whatever fixed pid a
    lease might be bound to.
    """
    monkeypatch.setenv("GOZER_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("GOZER_SYSFS_ROOT", sysfs(QUIETBOX))
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setenv("GOZER_PROC_ROOT", str(proc_root))
    monkeypatch.setenv("GOZER_RESET_CMD", "/bin/true")

    code, out = run(["acquire", "--chips", "1", "--who", "claude:test", "--json"], capsys)
    assert code == 0
    lease_id = json.loads(out)["lease_id"]

    code, out = run(["status", "--json"], capsys)
    assert code == 0
    chips = json.loads(out)["chips"]
    states = {c["dev_index"]: c["state"] for c in chips}
    assert states[0] == "CLAIMED" and states[1] == "CLAIMED"
    assert "STALE" not in states.values()

    # And the lease record itself must still be there -- not silently reaped.
    _, out = run(["env", lease_id], capsys)
    assert out.startswith("export TT_VISIBLE_DEVICES=")


def test_status_leaves_a_stale_lease_on_disk_and_reports_it_as_stale(env, capsys):
    """The bug found the hard way: `gozer status` used to call reconcile()
    with its reap=True default, so the mere act of looking at a two-hour-old
    lease deleted it -- destroying the evidence before a human could read it.
    `status` must report STALE and leave the lease record and gate lock alone;
    only `acquire` and `reconcile` may reap.
    """
    from gozer.gatekeeper import Gatekeeper
    gk = Gatekeeper()
    # pid 999999 is not registered in this fixture's fake /proc (only pid 1
    # is), so it reads as dead -- the ordinary non-detached STALE path.
    lease = {"lease_id": "deadpid", "detached": False, "since": "2000-01-01T00:00:00Z",
             "chips": ["0000:01:00.0", "0000:02:00.0"], "dev_indices": [0, 1],
             "units": ["0000000000000002"], "who": "claude:crashed", "pid": 999999}
    gk.claim_unit("0000000000000002", lease)
    gk.write_lease(lease)

    code, out = run(["status", "--json"], capsys)

    assert code == 0
    states = {c["dev_index"]: c["state"] for c in json.loads(out)["chips"]}
    assert states[0] == "STALE" and states[1] == "STALE"
    # Left on disk -- status must not have reaped it.
    assert gk.unit_lease("0000000000000002") is not None
    assert gk.read_lease("deadpid") is not None


def test_status_human_output_tells_you_to_reconcile_a_stale_chip(env, capsys):
    from gozer.gatekeeper import Gatekeeper
    gk = Gatekeeper()
    lease = {"lease_id": "deadpid", "detached": False, "since": "2000-01-01T00:00:00Z",
             "chips": ["0000:01:00.0", "0000:02:00.0"], "dev_indices": [0, 1],
             "units": ["0000000000000002"], "who": "claude:crashed", "pid": 999999}
    gk.claim_unit("0000000000000002", lease)
    gk.write_lease(lease)

    code, out = run(["status"], capsys)

    assert code == 0
    assert "STALE" in out
    assert "gozer reconcile" in out


def test_reconcile_then_removes_the_stale_lease_status_left_behind(env, capsys):
    """Companion to the test above: `reconcile` is the explicit, intentional
    reaper, so it must still clear what `status` now leaves in place."""
    from gozer.gatekeeper import Gatekeeper
    gk = Gatekeeper()
    lease = {"lease_id": "deadpid", "detached": False, "since": "2000-01-01T00:00:00Z",
             "chips": ["0000:01:00.0", "0000:02:00.0"], "dev_indices": [0, 1],
             "units": ["0000000000000002"], "who": "claude:crashed", "pid": 999999}
    gk.claim_unit("0000000000000002", lease)
    gk.write_lease(lease)

    run(["status", "--json"], capsys)  # confirmed above: leaves it in place

    code, out = run(["reconcile"], capsys)

    assert code == 0
    assert gk.unit_lease("0000000000000002") is None
    assert gk.read_lease("deadpid") is None


def test_history_command_defaults_to_the_last_20_events_human_readable(env, capsys):
    # Only 2 boards exist, so most of these queue rather than grant -- doesn't
    # matter here, every acquire logs *something* (granted or queued).
    for i in range(25):
        run(["acquire", "--chips", "1", "--who", f"claude:{i}", "--json"], capsys)

    code, out = run(["history"], capsys)
    assert code == 0
    lines = [l for l in out.splitlines() if l.strip()]
    # Capped at 20 -- exact framing (headers, blank lines) is not pinned here.
    assert len(lines) <= 20
    assert "queued" in out or "granted" in out


def test_history_json_emits_raw_records(env, capsys):
    run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)

    code, out = run(["history", "--json"], capsys)
    assert code == 0
    data = json.loads(out)
    assert "history" in data
    assert any(r["event"] == "granted" and r["who"] == "claude:x"
              for r in data["history"])


def test_history_dash_n_limits_the_count(env, capsys):
    run(["acquire", "--chips", "1", "--who", "claude:a", "--json"], capsys)
    run(["acquire", "--chips", "1", "--who", "claude:b", "--json"], capsys)

    code, out = run(["history", "-n", "1", "--json"], capsys)
    assert code == 0
    assert len(json.loads(out)["history"]) == 1


def test_history_is_newest_last(env, capsys):
    run(["acquire", "--chips", "1", "--who", "claude:a", "--json"], capsys)
    run(["acquire", "--chips", "1", "--who", "claude:b", "--json"], capsys)

    code, out = run(["history", "--json"], capsys)
    events = json.loads(out)["history"]
    assert events[-1]["who"] == "claude:b"


def test_gozer_history_root_env_var_redirects_the_log(env, capsys, tmp_path, monkeypatch):
    history_dir = tmp_path / "persistent-history"
    monkeypatch.setenv("GOZER_HISTORY_ROOT", str(history_dir))

    run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)

    assert (history_dir / "history.jsonl").exists()
    assert not (env / "state" / "history.jsonl").exists()

    code, out = run(["history", "--json"], capsys)
    assert code == 0
    assert any(r["event"] == "granted" and r["who"] == "claude:x"
              for r in json.loads(out)["history"])


def test_report_json_emits_computed_stats(env, capsys, tmp_path, monkeypatch):
    from gozer import report

    monkeypatch.setattr(report, "load_archive", lambda: [])
    _, acq_out = run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)
    lease_id = json.loads(acq_out)["lease_id"]
    run(["release", lease_id], capsys)

    code, out = run(["report", "--json"], capsys)
    assert code == 0
    data = json.loads(out)
    assert data["hero"]["entities"] == 1
    assert data["hero"]["grants"] == 1


def test_report_blends_the_checked_in_archive_with_live_history(env, capsys):
    _, acq_out = run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)
    lease_id = json.loads(acq_out)["lease_id"]
    run(["release", lease_id], capsys)

    code, out = run(["report", "--json"], capsys)
    assert code == 0
    data = json.loads(out)
    who = {r["who"] for r in data["roster"]}
    assert "claude:x" in who
    assert len(who) > 1  # the pre-migration archive's identities are blended in too


def test_report_writes_html_to_out_path(env, capsys, tmp_path):
    _, acq_out = run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)
    lease_id = json.loads(acq_out)["lease_id"]
    run(["release", lease_id], capsys)

    out_path = tmp_path / "report.html"
    code, _ = run(["report", "--out", str(out_path)], capsys)
    assert code == 0
    html = out_path.read_text()
    assert "claude:x" in html
    assert "{{" not in html


def test_report_default_output_is_docs_log_html(env, capsys, monkeypatch):
    """`gozer report` must not overwrite docs/index.html (the explainer site).

    Runs from a throwaway git repo so the real repo's docs/ is never touched.
    """
    import subprocess

    repo = env / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    (repo / "docs").mkdir()

    _, acq_out = run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)
    run(["release", json.loads(acq_out)["lease_id"]], capsys)

    code, _ = run(["report"], capsys)
    assert code == 0
    assert (repo / "docs" / "log.html").exists()
    assert not (repo / "docs" / "index.html").exists()


def test_report_refuses_when_archive_and_history_are_both_empty(env, capsys, monkeypatch):
    from gozer import report

    monkeypatch.setattr(report, "load_archive", lambda: [])
    code, out = run(["report", "--json"], capsys)
    assert code == 12  # EXIT_UNAVAILABLE


def test_report_does_not_refuse_on_empty_history_when_archive_has_events(env, capsys):
    code, out = run(["report", "--json"], capsys)
    assert code == 0  # the checked-in archive alone is enough to report on


def test_report_outside_a_git_checkout_asks_for_out(env, capsys, monkeypatch, tmp_path):
    _, acq_out = run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)
    run(["release", json.loads(acq_out)["lease_id"]], capsys)
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    monkeypatch.chdir(plain)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    code = main(["report"])
    err = capsys.readouterr().err
    assert code == 12  # EXIT_UNAVAILABLE
    assert "--out" in err and "git checkout" in err
    assert "Traceback" not in err
    assert not (plain / "docs").exists()


def test_report_out_creates_missing_parent_directories(env, capsys, tmp_path):
    _, acq_out = run(["acquire", "--chips", "1", "--who", "claude:x", "--json"], capsys)
    run(["release", json.loads(acq_out)["lease_id"]], capsys)
    target = tmp_path / "sub" / "dir" / "x.html"
    code, _ = run(["report", "--out", str(target)], capsys)
    assert code == 0
    assert target.exists()


def test_report_without_the_archive_shows_only_local_agents(env, capsys, monkeypatch):
    from gozer import report
    monkeypatch.setattr(report, "load_archive", lambda: [])
    _, acq_out = run(["acquire", "--chips", "1", "--who", "claude:only-me", "--json"], capsys)
    run(["release", json.loads(acq_out)["lease_id"]], capsys)
    code, out = run(["report", "--json"], capsys)
    assert code == 0
    assert {r["who"] for r in json.loads(out)["roster"]} == {"claude:only-me"}


def test_report_with_no_archive_file_on_disk_loads_nothing(monkeypatch, tmp_path):
    from gozer import report
    monkeypatch.setattr(report, "_ARCHIVE_PATH", str(tmp_path / "missing.jsonl"))
    assert report.load_archive() == []
