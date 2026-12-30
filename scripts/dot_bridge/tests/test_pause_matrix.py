"""A seeded matrix visits each selected file once per round under alternating masks."""

from pause_matrix import trials


def test_each_file_has_twenty_distinct_pause_schedules():
    files = ["tests/test_one.py", "tests/test_two.py"]
    jobs = list(trials(files, 20, 23))
    assert len(jobs) == len({job.seed for job in jobs}) == 40
    for file in files:
        own = [job for job in jobs if job.file == file]
        assert [job.round for job in own] == list(range(1, 21))
        assert [job.mask for job in own] == [0o022, 0o077] * 10
