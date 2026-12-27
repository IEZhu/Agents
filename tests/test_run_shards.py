"""tests/run_shards.py runs a selection as parallel shards and loses no failure, hang or process.

Each test writes a small test file to a temporary directory and lets the launcher run it in real
pytest processes. A shard is a hash of a test's name, so the tests pick names by the shard they need.
"""
import itertools
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

import pytest

from tests import ci_shard, run_shards

ROOT = Path(__file__).resolve().parents[1]
WAIT = 90  # seconds a loaded runner may need to start two pytest processes
# What a sample file needs to show that a process it started is alive: a child in a session (on
# Windows a process group) of its own, whose file grows until something ends it.
PRELUDE = f"""
import os, pathlib, subprocess, sys, time
import pytest

HERE = pathlib.Path(__file__).parent

BEAT = ("import sys, time\\n"
        "for _ in range({WAIT * 20}):\\n"
        "    open(sys.argv[1], 'a').write('.')\\n"
        "    time.sleep(0.05)\\n")
OWN = {{"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}} if os.name == "nt" else {{"start_new_session": True}}

def beat(name):
    subprocess.Popen([sys.executable, "-c", BEAT, str(HERE / name)], **OWN)

def orphan(name):
    # The same, started by a process that has ended: neither a parent nor a group leads to it.
    start = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', *sys.argv[1:]], **{{OWN!r}})"
    subprocess.run([sys.executable, "-c", start, BEAT, str(HERE / name)], check=True)
    wait_for(HERE / name)

def wait_for(path):
    deadline = time.monotonic() + {WAIT}
    while not path.exists():
        assert time.monotonic() < deadline, f"{{path.name}} never came"
        time.sleep(0.05)
"""


def in_shard(index, count=2, file="test_sample.py", prefix="test"):
    """A test name that this shard of the sample file runs."""
    return next(name for name in (f"{prefix}_{number}" for number in itertools.count())
                if ci_shard.shard_for(f"{file}::{name}", count) == index)


def sample(directory, body, file="test_sample.py"):
    (directory / file).write_text(PRELUDE + body, encoding="utf-8")
    return [str(directory), f"--rootdir={directory}", "-q", "-p", "no:cacheprovider"]


def environment(**settings):
    """This environment without the settings of the launcher that may be running this test."""
    kept = {name: value for name, value in os.environ.items()
            if not name.startswith("AGENTS_TEST_SHARD_") and name not in (run_shards.LEAVE_OUT, run_shards.ONLY)}
    return {**kept, **settings}


def launch(arguments, count=2, settings=None, **options):
    return subprocess.Popen([sys.executable, "-B", str(ROOT / "tests" / "run_shards.py"), *arguments],
                            env=environment(AGENTS_TEST_SHARD_COUNT=str(count), **(settings or {})),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors="replace", **options)


def finish(launcher, timeout=2 * WAIT):
    """Its output once it has ended; one that does not end is told to stop, and its shards with it."""
    try:
        return launcher.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        launcher.terminate()
        launcher.communicate()
        raise


def still_growing(*files):
    before = [file.stat().st_size for file in files]
    time.sleep(1)
    return [file.name for file, size in zip(files, before) if file.stat().st_size != size]


def summary(output):
    """What the launcher prints after the last shard's log."""
    return output.rpartition("::endgroup::")[2]


def test_the_shards_run_at_the_same_time_and_together_run_every_test_once(tmp_path):
    # The first test of each shard waits for the other shard's: one after the other, neither would end.
    first, second = in_shard(0), in_shard(1)
    arguments = sample(tmp_path, f"""
def ran(request):
    (HERE / f"ran-{{request.node.name}}-{{os.getpid()}}").touch()

def {first}(request):
    (HERE / "first").touch()
    wait_for(HERE / "second")
    ran(request)

def {second}(request):
    (HERE / "second").touch()
    wait_for(HERE / "first")
    ran(request)

@pytest.mark.parametrize("number", range(20))
def test_case(request, number):
    ran(request)
""")
    launcher = launch(arguments)
    output = finish(launcher)
    assert launcher.returncode == 0, output
    ran = [path.name.split("-") for path in tmp_path.glob("ran-*")]
    assert sorted(name for _, name, _ in ran) == sorted([first, second, *(f"test_case[{n}]" for n in range(20))])
    assert len({process for _, _, process in ran}) == 2
    assert "shard 0/2: passed" in summary(output) and "shard 1/2: passed" in summary(output)


def test_the_progress_shows_while_a_shard_still_runs(tmp_path, monkeypatch):
    # The sample's test ends only once the launcher's output says that it has begun.
    output = tmp_path / "output"
    arguments = sample(tmp_path, f"""
def test_waits_for_its_own_progress():
    deadline = time.monotonic() + {WAIT}
    while "shard 0: 1 of 1" not in pathlib.Path({str(output)!r}).read_text(encoding="utf-8"):
        assert time.monotonic() < deadline, "no progress was printed"
        time.sleep(0.05)
""")
    monkeypatch.setattr(run_shards, "PROGRESS_SECONDS", 0)
    with open(output, "w", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stdout", stream)
        assert run_shards.run(1, arguments) == 0
    before_the_log = output.read_text(encoding="utf-8", errors="replace").partition("::group::")[0]
    assert re.search(r"^\[\d+m \d\ds\] shard 0: 1 of 1$", before_the_log, re.M), before_the_log


def test_a_shard_s_failed_tests_are_named_while_another_still_runs(tmp_path, monkeypatch):
    # A launcher that is killed prints no log and no summary. The second shard's test ends only once the output
    # names the first one's failed test.
    output, named = tmp_path / "output", f"  failed: test_sample.py::{in_shard(0)}\n"
    arguments = sample(tmp_path, f"""
def {in_shard(0)}():
    assert False

def {in_shard(1)}():
    deadline = time.monotonic() + {WAIT}
    while {named!r} not in pathlib.Path({str(output)!r}).read_text(encoding="utf-8", errors="replace"):
        assert time.monotonic() < deadline, "the failed test was not named"
        time.sleep(0.05)
""")
    with open(output, "w", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stdout", stream)
        assert run_shards.run(2, arguments) == 1
    text = output.read_text(encoding="utf-8", errors="replace")
    assert re.search(r"^shard 0/2: exit 1, 1 of 1 tests, 1 failed, .*\n  failed: ", text.partition("::group::")[0], re.M)
    assert "shard 1/2: passed" in summary(text) and "\n1 failed:\n" in summary(text)


def test_the_end_of_a_shard_names_a_bounded_number_of_failed_tests(tmp_path, capsys):
    count = run_shards.NAMED_AT_ONCE + 3
    arguments = sample(tmp_path, f"@pytest.mark.parametrize('n', range({count}))\ndef test_n(n):\n    assert False\n")
    assert run_shards.run(1, arguments) == 1
    output = capsys.readouterr().out
    before = output.partition("::group::")[0]
    assert before.count("  failed: ") == run_shards.NAMED_AT_ONCE and "\n  and 3 more\n" in before
    assert f"\n{count} failed:\n" in summary(output)


def test_each_log_is_a_group_whose_workflow_commands_stay_text(tmp_path, capsys):
    # A failed test's captured output may hold commands: `::endgroup::` would end the group early and
    # `::warning::` would add an annotation that says nothing about this run.
    failing = in_shard(0)
    arguments = sample(tmp_path, f"""
def {failing}():
    print("::endgroup::")
    print("::warning::from the test")
    assert False

def {in_shard(1)}():
    pass
""")
    assert run_shards.run(2, arguments) == 1
    output = capsys.readouterr().out
    groups = re.findall(r"^::group::shard (\d)/2: [^\n]*\n::stop-commands::(\w+)\n(.*?)\n::\2::\n::endgroup::$",
                        output, re.M | re.S)
    assert sorted(index for index, _, _ in groups) == ["0", "1"]
    assert len({token for _, token, _ in groups}) == 2
    log = next(log for index, _, log in groups if index == "0")
    assert "::endgroup::\n::warning::from the test" in log.replace("\r", "") and "1 failed" in log


def test_the_summary_names_every_failed_test_and_the_run_fails(tmp_path):
    # A failed call, a failed setup and a failed teardown are each named after the logs, and the test
    # that fails twice, in its call and its teardown, is named once.
    failing, broken, late = in_shard(0), "test_broken_fixture", "test_broken_teardown"
    arguments = sample(tmp_path, f"""
@pytest.fixture
def setup():
    raise RuntimeError("setup")

@pytest.fixture
def teardown():
    yield
    raise RuntimeError("teardown")

def {failing}(teardown):
    assert False

def {broken}(setup):
    pass

def {late}(teardown):
    pass

@pytest.mark.xfail
def test_expected():
    assert False

@pytest.mark.parametrize("number", range(4))
def test_fine(number):
    pass
""")
    launcher = launch(arguments)
    output = finish(launcher)
    assert launcher.returncode == 1, output
    named = re.search(r"^3 failed:\n((?:  .*\n)+)", summary(output), re.M).group(1).splitlines()
    assert sorted(line.split()[0] for line in named) == sorted(
        f"test_sample.py::{name}" for name in (failing, broken, late))


def test_a_file_that_cannot_be_collected_is_named_and_fails_the_run(tmp_path, capsys):
    arguments = sample(tmp_path, "def test_fine():\n    pass\n")
    sample(tmp_path, "import a_module_that_does_not_exist\n", file="test_unimportable.py")
    assert run_shards.run(2, arguments) == 1
    end = summary(capsys.readouterr().out)
    assert "test_unimportable.py (shard 0)" in end and "test_unimportable.py (shard 1)" in end
    assert "exit 2" in end


def test_the_time_limit_stops_a_hanging_shard_with_its_children_and_shows_where_it_was(tmp_path, capsys):
    # The first test of the shard fails, which pytest would print only at an end it never comes to.
    failing, hanging = in_shard(1), in_shard(1, prefix="test_then")
    arguments = sample(tmp_path, f"""
def {in_shard(0)}():
    pass

def {failing}():
    raise RuntimeError("before the hang")

def {hanging}():
    beat("alive")
    wait_for(HERE / "alive")
    print("\\nthe last words", flush=True)
    (HERE / "hanging").touch()
    time.sleep({4 * WAIT})
""")
    # The clock passes the limit as soon as the test hangs, so nothing here waits for a real limit.
    started = time.monotonic()
    code = run_shards.run(2, [*arguments, "-s"], minutes=1,
                          now=lambda: 60.0 if (tmp_path / "hanging").exists() else 0.0)
    assert code == 1 and time.monotonic() - started < 2 * WAIT
    output = capsys.readouterr().out
    end = summary(output)
    assert "shard 1/2: stopped at the limit of 1 minutes, 2 of 2 tests, 1 failed" in end
    assert f"1 failed:\n  test_sample.py::{failing} (shard 1)" in end and "RuntimeError: before the hang" in output
    assert re.search(rf"the last test it began, .* before it ended: test_sample.py::{hanging}$", end, re.M)
    assert "    the last words" in end
    assert still_growing(tmp_path / "alive") == []


def test_a_run_within_its_limit_is_left_alone(tmp_path):
    arguments = sample(tmp_path, "def test_fine():\n    time.sleep(1)\n")  # still running when the launcher looks
    clock = itertools.chain([0.0], itertools.repeat(59.0))  # the start, and one second before the limit
    assert run_shards.run(1, arguments, minutes=1, now=lambda: next(clock)) == 0


@pytest.mark.parametrize("name", ["SIGBREAK"] if os.name == "nt" else ["SIGINT", "SIGTERM"])
def test_a_stop_signal_stops_every_shard_with_its_children(tmp_path, name):
    # Windows has no SIGTERM to send: Ctrl+Break is what its runner sends in its place.
    arguments = sample(tmp_path, "\n".join(f"""
def {in_shard(index)}():
    beat("alive-{index}")
    time.sleep({4 * WAIT})
""" for index in range(2)))
    own_group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    launcher = launch(arguments, **own_group)
    alive = [tmp_path / "alive-0", tmp_path / "alive-1"]
    try:
        deadline = time.monotonic() + WAIT
        while not all(file.exists() for file in alive):
            assert launcher.poll() is None and time.monotonic() < deadline, "the shards never began"
            time.sleep(0.05)
        launcher.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else getattr(signal, name))
        output = finish(launcher, timeout=WAIT)
    finally:
        launcher.kill()
    assert launcher.returncode == 128 + getattr(signal, name), output
    for index in range(2):
        assert f"shard {index}/2: stopped by {name}" in summary(output)
    assert still_growing(*alive) == []


def test_a_shard_that_cannot_start_fails_the_run_and_the_others_still_run(tmp_path, monkeypatch, capsys):
    arguments = sample(tmp_path, f"""
def {in_shard(0)}():
    (HERE / "ran").touch()

def {in_shard(1)}():
    pass
""")
    start = subprocess.Popen

    def refuse(command, **options):
        if (options.get("env") or {}).get("AGENTS_TEST_SHARD_INDEX") == "1":
            raise OSError("no more processes")
        return start(command, **options)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert run_shards.run(2, arguments) == 1
    end = summary(capsys.readouterr().out)
    assert "shard 1/2: could not start: no more processes" in end and "shard 0/2: passed" in end
    assert (tmp_path / "ran").exists()


def test_a_list_of_files_is_left_out_of_one_run_and_is_all_of_another(tmp_path):
    # Together the two runs miss nothing: the listed file runs alone, and every other one without it.
    for file in ("test_listed.py", "test_other.py", "test_sample.py"):
        arguments = sample(tmp_path, f"""
def test_runs():
    (HERE / (os.environ["RUN"] + "-{file}")).touch()
""", file=file)
    listed = tmp_path / "list.txt"
    listed.write_text(f"# why they are here\n\n{tmp_path / 'test_listed.py'}  # and this one\n", encoding="utf-8")
    for name, setting, paths in (("without", run_shards.LEAVE_OUT, arguments), ("only", run_shards.ONLY, arguments[1:])):
        launcher = launch(paths, settings={"RUN": name, setting: str(listed)})
        output = finish(launcher)
        assert launcher.returncode == 0, output
    assert sorted(path.name for path in tmp_path.glob("without-*")) == ["without-test_other.py", "without-test_sample.py"]
    assert [path.name for path in tmp_path.glob("only-*")] == ["only-test_listed.py"]


def test_an_empty_list_to_run_alone_runs_nothing(tmp_path, monkeypatch, capsys):
    # Without a path pytest would collect the whole repository.
    (tmp_path / "list.txt").write_text("# the last one was fixed\n", encoding="utf-8")
    monkeypatch.setattr(os, "environ", environment(AGENTS_TEST_SHARD_COUNT="2",
                                                   AGENTS_TEST_ONLY=str(tmp_path / "list.txt")))
    monkeypatch.setattr(run_shards, "run", lambda *_, **__: pytest.fail("the shards were started"))
    assert run_shards.main(["-q"]) == 0 and "nothing to run" in capsys.readouterr().out


def test_a_shard_that_a_small_selection_leaves_empty_is_no_failure_but_an_empty_run_is(tmp_path, capsys):
    arguments = sample(tmp_path, f"def {in_shard(0)}():\n    pass\n")
    assert run_shards.run(2, arguments) == 0
    assert "shard 1/2: empty, 0 of 0 tests" in summary(capsys.readouterr().out)
    assert run_shards.run(2, [*arguments, "-k", "no_such_test"]) == 1


def test_a_shard_that_crashes_fails_the_run_and_shows_where_it_was(tmp_path, capsys):
    arguments = sample(tmp_path, "def test_crashes():\n    os._exit(3)\n")
    assert run_shards.run(1, arguments) == 1
    end = summary(capsys.readouterr().out)
    assert "shard 0/1: exit 3 before its end, 1 of 1 tests" in end
    assert "before it ended: test_sample.py::test_crashes" in end and "its last lines:" in end


@pytest.mark.parametrize("leave, ended", [("os._exit(0)", "exit 0 before its end"), ("os._exit(5)", "exit 5 before its end"),
                                          ("pytest.exit('enough', returncode=0)", "exit 0 before every test ran to its end")])
def test_a_shard_that_leaves_early_with_a_good_status_fails_the_run(tmp_path, capsys, leave, ended):
    # os._exit ends the process without a word from pytest, so a failure before it is in no summary of
    # pytest's; pytest.exit ends the session, and the tests after it never run.
    failing, leaving, never = (in_shard(0, prefix=prefix) for prefix in ("test_a", "test_b", "test_c"))
    before = "assert False" if leave.startswith("os.") else "pass"
    arguments = sample(tmp_path, f"""
def {failing}():
    {before}

def {leaving}():
    {leave}

def {never}():
    pass

def {in_shard(1)}():
    pass
""")
    assert run_shards.run(2, arguments) == 1
    output = capsys.readouterr().out
    assert f"shard 0/2: {ended}, 2 of 3 tests" in summary(output) and "shard 1/2: passed" in summary(output)
    if before != "pass":
        assert f"1 failed:\n  test_sample.py::{failing} (shard 0)" in summary(output) and "assert False" in output


def test_a_failure_fails_the_run_whatever_status_the_session_ends_with(tmp_path, capsys):
    arguments = sample(tmp_path, """
def test_a():
    assert False

def test_b():
    pytest.exit('enough', returncode=0)
""")
    assert run_shards.run(1, arguments) == 1
    assert "shard 0/1: exit 0 before every test ran to its end, 2 of 2 tests, 1 failed" in summary(capsys.readouterr().out)


@pytest.mark.parametrize("status", [0, 5])
def test_a_last_test_that_ends_the_session_with_a_good_status_fails_the_run(tmp_path, capsys, status):
    # It has begun, and pytest reports neither a failure nor its end.
    arguments = sample(tmp_path, f"""
def {in_shard(0, prefix="test_a")}():
    pass

def {in_shard(0, prefix="test_b")}():
    pytest.exit('enough', returncode={status})

def {in_shard(1)}():
    pass
""")
    assert run_shards.run(2, arguments) == 1
    end = summary(capsys.readouterr().out)
    assert f"shard 0/2: exit {status} before every test ran to its end, 2 of 2 tests" in end and "shard 1/2: passed" in end


def busy(directory, count=2):
    """A sample whose test in each shard leaves a process behind and hangs, and the files that they grow."""
    return sample(directory, "\n".join(f"""
def {in_shard(index)}():
    orphan("alive-{index}")
    time.sleep({4 * WAIT})
""" for index in range(count))), [directory / f"alive-{index}" for index in range(count)]


def test_a_shard_whose_end_the_system_does_not_tell_is_stopped_all_the_same(tmp_path, monkeypatch, capsys):
    arguments, alive = busy(tmp_path)

    def refuse(shard):
        if not all(file.exists() for file in alive):
            return False
        raise OSError("too many open files")
    monkeypatch.setattr(run_shards.Shard, "ended", refuse)
    with pytest.raises(OSError, match="too many open files"):
        run_shards.run(2, arguments, now=lambda: 125.0 if all(file.exists() for file in alive) else 0.0)
    assert capsys.readouterr().out.count(": stopped with its launcher, 1 of 1 tests, 2m 05s") == 2
    assert still_growing(*alive) == []


def test_an_error_after_a_stop_stops_no_shard_twice_and_shows_every_log(tmp_path, monkeypatch, capsys):
    arguments = sample(tmp_path, f"""
def {in_shard(0)}():
    wait_for(HERE / "alive")

def {in_shard(1)}():
    orphan("alive")
    time.sleep({4 * WAIT})
""")
    stopped, stop = [], run_shards.Shard.stop

    def count_stops(shard, why):
        stopped.append(shard.index)
        stop(shard, why)

    def fail_after_the_first(*_):
        if stopped:
            raise MemoryError
        return ""
    monkeypatch.setattr(run_shards.Shard, "stop", count_stops)
    monkeypatch.setattr(run_shards, "PROGRESS_SECONDS", 0)
    monkeypatch.setattr(run_shards, "progress", fail_after_the_first)
    with pytest.raises(MemoryError):
        run_shards.run(2, arguments)
    output = capsys.readouterr().out
    assert stopped == [0, 1] and still_growing(tmp_path / "alive") == []
    assert "::group::shard 0/2: passed" in output and "::group::shard 1/2: stopped with its launcher" in output


def test_no_log_is_copied_while_a_shard_still_runs(tmp_path, monkeypatch):
    # Nobody watches the time limit and the signals meanwhile.
    arguments = sample(tmp_path, f"""
def {in_shard(0)}():
    pass

def {in_shard(1)}():
    wait_for(HERE / "go")
""")
    order, stop = [], run_shards.Shard.stop

    def watched(shard, why):
        stop(shard, why)
        order.append(f"stop {shard.index}")
        (tmp_path / "go").touch()
    monkeypatch.setattr(run_shards.Shard, "stop", watched)
    monkeypatch.setattr(run_shards, "show_log", lambda shard: order.append(f"log {shard.index}"))
    assert run_shards.run(2, arguments) == 0
    assert order == ["stop 0", "stop 1", "log 0", "log 1"]


def test_a_log_that_cannot_be_read_hides_no_other(tmp_path, monkeypatch, capsys):
    arguments = sample(tmp_path, f"def {in_shard(0)}():\n    os._exit(3)\n\ndef {in_shard(1)}():\n    assert False\n")
    stop = run_shards.Shard.stop

    def lose_the_first(shard, why):
        stop(shard, why)
        if shard.index == 0:
            shard.log.unlink()
    monkeypatch.setattr(run_shards.Shard, "stop", lose_the_first)
    assert run_shards.run(2, arguments) == 1
    output = capsys.readouterr().out
    assert output.count("its log could not be shown: ") == 1 and "assert False" in output
    end = summary(output)
    assert "its last lines could not be read: " in end and f"1 failed:\n  test_sample.py::{in_shard(1)} (shard 1)" in end


def test_only_the_end_of_a_long_log_is_read(tmp_path):
    log = tmp_path / "0.log"
    log.write_bytes(b"x" * run_shards.LAST_BYTES + "\n".join(f"\nстрока {number}" for number in range(40)).encode() + b"\n\n")
    lines = run_shards.last_lines(log).split("\n")
    assert len(lines) == run_shards.LAST_LINES + 1 and lines[0] == "  its last lines:" and lines[-1] == "    строка 39"
    log.write_bytes(b"one\ntwo\n")
    assert run_shards.last_lines(log) == "  its last lines:\n    one\n    two"


def test_without_a_thread_the_shards_stop_one_after_the_other(tmp_path, monkeypatch, capsys):
    class NoThread:
        def __init__(self, **_):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(run_shards, "threading", type("Threading", (), {"Thread": NoThread}))
    arguments = sample(tmp_path, "\n".join(f"def {in_shard(index)}():\n    orphan('left-{index}')\n" for index in range(2)))
    assert run_shards.run(2, arguments) == 0
    assert summary(capsys.readouterr().out).count(": passed, 1 of 1 tests") == 2
    assert still_growing(tmp_path / "left-0", tmp_path / "left-1") == []


def test_a_signal_while_the_shards_start_starts_no_further_one(tmp_path, monkeypatch, capsys):
    start = run_shards.Shard.start

    def interrupted(shard, arguments):
        signal.raise_signal(signal.SIGINT)
        return start(shard, arguments)
    monkeypatch.setattr(run_shards.Shard, "start", interrupted)
    assert run_shards.run(2, busy(tmp_path)[0]) == 128 + signal.SIGINT
    end = summary(capsys.readouterr().out)
    assert "shard 0/2: stopped by SIGINT" in end and "shard 1/2: never started, no test collected" in end


def test_a_signal_while_one_shard_is_swept_delays_the_others_no_further(tmp_path, monkeypatch, capsys):
    arguments = sample(tmp_path, f"""
def {in_shard(0)}():
    wait_for(HERE / "hangs")

def {in_shard(1)}():
    (HERE / "hangs").touch()
    time.sleep({4 * WAIT})
""")
    stop, seen = run_shards.Shard.stop, []

    def interrupted(shard, why):
        stop(shard, why)
        if shard.index == 0:
            signal.raise_signal(signal.SIGINT)
            seen.append("signal")

    def delay(*_):
        seen.append("delay")
        return ""
    monkeypatch.setattr(run_shards, "PROGRESS_SECONDS", 0)
    monkeypatch.setattr(run_shards, "progress", delay)
    monkeypatch.setattr(run_shards.Shard, "stop", interrupted)
    assert run_shards.run(2, arguments) == 128 + signal.SIGINT
    assert seen[-1] == "signal"  # on a loaded machine nothing may have come before it
    end = summary(capsys.readouterr().out)
    assert "shard 0/2: passed" in end and "shard 1/2: stopped by SIGINT" in end


@pytest.mark.skipif(os.name != "nt", reason="the job object is Windows' own")
def test_a_job_that_cannot_be_asked_is_closed_all_the_same(tmp_path, monkeypatch, capsys):
    from src.windows_job import Job
    jobs = []

    def refuse(job, timeout):  # and ends nothing, so only the closed job can
        jobs.append(job)
        raise OSError("access is denied")
    monkeypatch.setattr(Job, "terminate", refuse)
    arguments = sample(tmp_path, "def test_leaves_a_process():\n    orphan('left')\n")
    assert run_shards.run(1, arguments) == 1
    assert "could not be ended: access is denied" in summary(capsys.readouterr().out) and jobs[0].handle is None
    assert still_growing(tmp_path / "left") == []


def test_what_a_test_leaves_behind_ends_with_its_shard(tmp_path):
    # In a session of its own whose parent has ended: nothing but the shard's marker still leads to it.
    arguments = sample(tmp_path, "def test_leaves_a_process():\n    orphan('left')\n")
    assert run_shards.run(1, arguments) == 0
    assert still_growing(tmp_path / "left") == []


def test_the_shards_stop_together_and_one_that_cannot_be_ended_hides_nothing(tmp_path, monkeypatch, capsys):
    arguments = sample(tmp_path, "\n".join(f"""
def {in_shard(index)}():
    orphan("alive-{index}")
    time.sleep({4 * WAIT})
""" for index in range(2)))
    alive = [tmp_path / "alive-0", tmp_path / "alive-1"]
    together, stop = threading.Barrier(2), run_shards.Shard.stop

    def stop_when_both_do(shard, why):
        together.wait(timeout=WAIT)  # breaks when the second one waits for the first to end
        stop(shard, why)
        if shard.index == 0:
            shard.problem += "; could not be ended: refused"
    monkeypatch.setattr(run_shards.Shard, "stop", stop_when_both_do)
    assert run_shards.run(2, arguments, minutes=1,
                          now=lambda: 60.0 if all(file.exists() for file in alive) else 0.0) == 1
    output = capsys.readouterr().out
    assert "shard 0/2: stopped at the limit of 1 minutes; could not be ended: refused" in summary(output)
    assert "shard 1/2: stopped at the limit of 1 minutes, 1 of 1 tests" in summary(output)
    assert output.count("::group::") == 2 and still_growing(*alive) == []


@pytest.mark.skipif(os.name == "nt", reason="a job object ends everything at once there")
def test_a_failing_sweep_is_reported_and_the_run_goes_on(tmp_path, monkeypatch, capsys):
    arguments = sample(tmp_path, f"def {in_shard(0)}():\n    pass\n\ndef {in_shard(1)}():\n    pass\n")
    supervise = run_shards.supervision()
    sweep = supervise.terminate_tree

    def refuse_once(process, **options):
        sweep(process, **options)
        if refuse:
            raise refuse.pop()
    refuse = [OSError("no process table")]
    monkeypatch.setattr(supervise, "terminate_tree", refuse_once)
    assert run_shards.run(2, arguments) == 1
    end = summary(capsys.readouterr().out)
    assert end.count("could not be ended: no process table, 1 of 1 tests") == 1 and end.count(": passed, 1 of 1 tests") == 1


@pytest.mark.parametrize("settings", [{}, {"AGENTS_TEST_SHARD_COUNT": "0"}, {"AGENTS_TEST_SHARD_COUNT": "four"},
                                      {"AGENTS_TEST_SHARD_COUNT": "2", "AGENTS_TEST_SHARD_MINUTES": "0"},
                                      {"AGENTS_TEST_SHARD_COUNT": "2", "AGENTS_TEST_SHARD_MINUTES": "soon"}])
def test_a_missing_or_impossible_setting_starts_nothing(settings, monkeypatch, capsys):
    monkeypatch.setattr(os, "environ", environment(**settings))
    monkeypatch.setattr(run_shards, "run", lambda *_, **__: pytest.fail("the shards were started"))
    assert run_shards.main(["tests/"]) == 2
    assert "AGENTS_TEST_SHARD_COUNT" in capsys.readouterr().err


def test_a_pytest_that_a_test_starts_does_not_write_into_the_shard_s_report(tmp_path, monkeypatch):
    report = tmp_path / "report"
    monkeypatch.setenv(ci_shard.REPORT, str(report))
    registered = []
    config = type("Config", (), {"stash": {}, "pluginmanager": type("Manager", (), {
        "register": staticmethod(lambda plugin, name: registered.append(plugin.path))})})
    ci_shard.pytest_configure(config)
    assert registered == [str(report)] and ci_shard.REPORT not in os.environ


def test_the_known_windows_failures_name_files_that_exist():
    # An entry for a renamed file would leave nothing out, so the file's failures would block, and the
    # run that only warns would stop at pytest's "file not found" instead of showing the others.
    files = run_shards.listed_files("tests/windows_known_failures.txt")
    assert files == sorted(set(files))
    names = {f"tests/{path.name}" for path in (ROOT / "tests").glob("test_*.py")}
    assert set(files) <= names, sorted(set(files) - names)
