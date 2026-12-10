"""Unit tests for the pure helpers of the guest measurement scripts.

The scripts under src/gcprofile/guest run inside a Linux Colab runtime; here
they are imported by file path (no package import, no Linux needed) and only
their side-effect-free parsing and formatting helpers are exercised.
"""

import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import struct
import sys

import pytest

GUEST_DIR = Path(__file__).resolve().parents[1] / "src" / "gcprofile" / "guest"


def _load(name):
    path = GUEST_DIR / "{}.py".format(name)
    spec = importlib.util.spec_from_file_location("gcp_guest_{}".format(name), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load("probe")
bench = _load("bench")
podutils = _load("podutils")


def _result_payload(line):
    assert line.startswith("GCP_RESULT ")
    assert "\n" not in line and "\r" not in line
    return json.loads(line[len("GCP_RESULT "):])


# --------------------------------------------------------------------------
# Import hygiene
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["probe", "bench", "podutils"])
def test_import_prints_nothing_and_does_not_run_main(name, capsys):
    module = _load(name)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert callable(module.main)


def test_microbench_source_is_bundled_next_to_bench():
    source = (GUEST_DIR / "microbench.c").read_text()
    for name in ("syscall_getppid", "fork_wait", "fork_exec", "page_fault", "pipe_roundtrip",
                 "cpu_xorshift", "memcpy_bandwidth", "mem_latency"):
        assert '"{}"'.format(name) in source
    assert "CLOCK_MONOTONIC" in source


# --------------------------------------------------------------------------
# GCP_RESULT formatting
# --------------------------------------------------------------------------


@pytest.mark.parametrize("module", [probe, bench, podutils])
def test_result_line_is_one_compact_ascii_json_line(module):
    payload = {"schema": 1, "kind": "x", "text": "multi\nline \u00e9", "nan": float("nan"),
               "inf": float("-inf"), "tuple": (1, 2), "set": {"b", "a"}, "bytes": b"ok", "nested": {"v": 1.5}}
    line = module.format_result_line(payload)
    assert line.isascii()
    assert ", " not in line and ": " not in line
    decoded = _result_payload(line)
    assert decoded["text"] == "multi\nline \u00e9"
    assert decoded["nan"] is None and decoded["inf"] is None
    assert decoded["tuple"] == [1, 2]
    assert decoded["set"] == ["a", "b"]
    assert decoded["bytes"] == "ok"
    assert decoded["nested"] == {"v": 1.5}


# --------------------------------------------------------------------------
# probe.py parsers
# --------------------------------------------------------------------------

LSCPU_TEXT = """\
Architecture:             x86_64
  CPU op-mode(s):         32-bit, 64-bit
  Address sizes:          46 bits physical, 48 bits virtual
  Byte Order:             Little Endian
CPU(s):                   2
  On-line CPU(s) list:    0,1
Vendor ID:                GenuineIntel
  Model name:             Intel(R) Xeon(R) CPU @ 2.20GHz
    CPU family:           6
    Model:                79
    Thread(s) per core:   2
    Core(s) per socket:   1
    Socket(s):            1
    Stepping:             0
    BogoMIPS:             4399.99
    Flags:                fpu vme de pse avx2
Virtualization features:
  Hypervisor vendor:      KVM
  Virtualization type:    full
Caches (sum of all):
  L1d:                    32 KiB (1 instance)
  L3:                     55 MiB (1 instance)
NUMA:
  NUMA node(s):           1
"""


def test_parse_lscpu_text_handles_indented_layout():
    fields = probe.parse_lscpu_text(LSCPU_TEXT)
    assert fields["Model name"] == "Intel(R) Xeon(R) CPU @ 2.20GHz"
    assert fields["CPU(s)"] == "2"
    assert fields["Hypervisor vendor"] == "KVM"
    assert fields["Virtualization features"] == ""
    summary = probe.summarize_lscpu(fields)
    assert summary["Thread(s) per core"] == "2"
    assert summary["L1d"] == "32 KiB (1 instance)"
    assert summary["L3"] == "55 MiB (1 instance)"
    assert "Flags" not in summary
    assert "Virtualization features" not in summary  # empty headings are dropped


def test_parse_lscpu_json_flattens_children():
    document = {"lscpu": [
        {"field": "Architecture:", "data": "x86_64", "children": [
            {"field": "CPU op-mode(s):", "data": "32-bit, 64-bit"}]},
        {"field": "Vendor ID:", "data": "AuthenticAMD", "children": [
            {"field": "Model name:", "data": "AMD EPYC 7B12", "children": [
                {"field": "Socket(s):", "data": "1"}]}]},
        {"field": "Caches (sum of all):", "data": None, "children": [
            {"field": "L2:", "data": "512 KiB (1 instance)"}]},
    ]}
    fields = probe.parse_lscpu_json(json.dumps(document))
    assert fields["Architecture"] == "x86_64"
    assert fields["CPU op-mode(s)"] == "32-bit, 64-bit"
    assert fields["Model name"] == "AMD EPYC 7B12"
    assert fields["Socket(s)"] == "1"
    assert fields["L2"] == "512 KiB (1 instance)"
    assert fields["Caches (sum of all)"] is None


CPUINFO = """\
processor\t: 0
vendor_id\t: GenuineIntel
cpu family\t: 6
model\t\t: 79
model name\t: Intel(R) Xeon(R) CPU @ 2.20GHz
stepping\t: 0
microcode\t: 0xffffffff
cpu MHz\t\t: 2199.998
cache size\t: 56320 KB
physical id\t: 0
siblings\t: 2
cpu cores\t: 1
flags\t\t: fpu sse2 aes avx2 sha_ni hypervisor
bugs\t\t: cpu_meltdown spectre_v1

processor\t: 1
vendor_id\t: GenuineIntel
cpu MHz\t\t: 2200.500
physical id\t: 0
flags\t\t: fpu sse2 aes avx2 sha_ni hypervisor
"""


def test_parse_cpuinfo_and_feature_flags():
    info = probe.parse_cpuinfo(CPUINFO)
    assert info["processors"] == 2
    assert info["modelName"] == "Intel(R) Xeon(R) CPU @ 2.20GHz"
    assert info["vendorId"] == "GenuineIntel"
    assert (info["cpuFamily"], info["model"], info["stepping"]) == ("6", "79", "0")
    assert info["microcode"] == "0xffffffff"
    assert info["cpuMHz"] == pytest.approx(2199.998)
    assert info["cpuMHzMax"] == pytest.approx(2200.5)
    assert info["cacheSize"] == "56320 KB"
    assert (info["siblings"], info["cpuCores"], info["physicalPackages"]) == (2, 1, 1)
    assert info["flags"] == ["fpu", "sse2", "aes", "avx2", "sha_ni", "hypervisor"]
    assert info["bugs"] == ["cpu_meltdown", "spectre_v1"]
    features = probe.cpu_feature_flags(info["flags"])
    assert features == {"avx2": True, "avx512f": False, "aes": True, "sha_ni": True,
                        "vmx": False, "svm": False, "hypervisor": True}


@pytest.mark.parametrize("text, expected", [
    ("max 100000", {"quotaUs": None, "periodUs": 100000, "cpus": None}),
    ("200000 100000\n", {"quotaUs": 200000, "periodUs": 100000, "cpus": 2.0}),
    ("50000 100000", {"quotaUs": 50000, "periodUs": 100000, "cpus": 0.5}),
    ("150000", {"quotaUs": 150000, "periodUs": 100000, "cpus": 1.5}),
])
def test_parse_cpu_max(text, expected):
    assert probe.parse_cpu_max(text) == expected


def test_parse_cpu_max_rejects_empty():
    with pytest.raises(ValueError):
        probe.parse_cpu_max("  ")


def test_parse_cpu_list_and_limits():
    assert probe.parse_cpu_list("0-3,6,8-9\n") == [0, 1, 2, 3, 6, 8, 9]
    assert probe.parse_cpu_list("") == []
    assert probe.parse_limit_value("max\n") is None
    assert probe.parse_limit_value("1073741824") == 1073741824


def test_parse_proc_cgroup_v1_and_v2_lines():
    entries = probe.parse_proc_cgroup("12:cpu,cpuacct:/docker/abc\n0::/user.slice/session-1.scope\nbad line\n")
    assert entries == [
        {"hierarchyId": 12, "controllers": ["cpu", "cpuacct"], "path": "/docker/abc"},
        {"hierarchyId": 0, "controllers": [], "path": "/user.slice/session-1.scope"},
    ]


def test_resolve_cgroup_dir_strips_mount_root_and_walks_to_root():
    leaf = probe.resolve_cgroup_dir("/sys/fs/cgroup", "/delegated", "/delegated/project/worker")
    assert leaf == "/sys/fs/cgroup/project/worker"
    assert probe.resolve_cgroup_dir("/sys/fs/cgroup", "/", "/") == "/sys/fs/cgroup"
    assert probe.cgroup_ancestry(leaf, "/sys/fs/cgroup") == [
        "/sys/fs/cgroup/project/worker", "/sys/fs/cgroup/project", "/sys/fs/cgroup"]


def test_effective_cgroup_v2_takes_tightest_limit_on_the_path():
    levels = [
        {"path": "/project/worker", "files": {"cpu.max": "max 100000", "cpu.weight": "200",
                                              "cpuset.cpus.effective": "0-1", "memory.max": "max",
                                              "memory.current": "4096", "pids.max": "max", "io.max": ""}},
        {"path": "/project", "files": {"cpu.max": "150000 100000", "memory.max": "1048576",
                                       "memory.high": "max", "pids.max": "512",
                                       "io.max": "8:0 rbps=1048576 wbps=max riops=max wiops=max"}},
        {"path": "/", "files": {"cpu.max": "400000 100000", "memory.max": "2097152"}},
    ]
    effective = probe.effective_cgroup_v2(levels)
    assert effective["cpuMaxCpus"] == 1.5
    assert effective["memoryMaxBytes"] == 1048576
    assert effective["memoryHighBytes"] is None
    assert effective["pidsMax"] == 512
    assert effective["cpuWeight"] == 200
    assert effective["memoryCurrentBytes"] == 4096
    assert (effective["cpusetCpus"], effective["cpusetCount"]) == ("0-1", 2)
    assert effective["ioMax"] == [{"path": "/project", "value": "8:0 rbps=1048576 wbps=max riops=max wiops=max"}]


def test_effective_cgroup_v1_ignores_unlimited_values():
    levels = [
        {"path": "0", "files": {"cpu.cfs_quota_us": "-1", "cpu.cfs_period_us": "100000",
                                "memory.limit_in_bytes": "9223372036854771712", "cpuset.cpus": "0-3",
                                "memory.usage_in_bytes": "1000"}},
        {"path": "1", "files": {"cpu.cfs_quota_us": "250000", "cpu.cfs_period_us": "100000",
                                "memory.limit_in_bytes": "8589934592"}},
    ]
    effective = probe.effective_cgroup_v1(levels)
    assert effective["cpuQuotaCpus"] == 2.5
    assert effective["memoryLimitBytes"] == 8589934592
    assert effective["memoryUsageBytes"] == 1000
    assert effective["cpusetCount"] == 4


def test_parse_meminfo_converts_kb_and_keeps_counts():
    info = probe.parse_meminfo(
        "MemTotal:       13290452 kB\nMemAvailable:   12000000 kB\nHugePages_Total:       0\n"
        "Hugepagesize:       2048 kB\nnonsense line\n")
    assert info == {"MemTotal": 13290452 * 1024, "MemAvailable": 12000000 * 1024,
                    "HugePages_Total": 0, "Hugepagesize": 2048 * 1024}


def test_parse_bracket_choice_and_os_release():
    assert probe.parse_bracket_choice("always [madvise] never") == "madvise"
    assert probe.parse_bracket_choice(None) is None
    release = probe.parse_os_release('NAME="Ubuntu"\nVERSION_ID="22.04"\nID=ubuntu\n# comment\nPRETTY_NAME=\'Ubuntu 22.04.4 LTS\'\n')
    assert release == {"NAME": "Ubuntu", "VERSION_ID": "22.04", "ID": "ubuntu", "PRETTY_NAME": "Ubuntu 22.04.4 LTS"}


def test_parse_df_with_spaces_in_mount_point():
    text = ("Filesystem     Type    1B-blocks        Used   Available Capacity Mounted on\n"
            "overlay        overlay 115658190848 34000000000 81658190848      30% /\n"
            "/dev/sdb1      ext4    1000         500         500              50% /mnt/my disk\n")
    rows = probe.parse_df(text)
    assert rows[0] == {"filesystem": "overlay", "fstype": "overlay", "sizeBytes": 115658190848,
                       "usedBytes": 34000000000, "availBytes": 81658190848, "usePercent": "30%", "mountPoint": "/"}
    assert rows[1]["mountPoint"] == "/mnt/my disk"


def test_find_mount_prefers_longest_prefix():
    mounts = probe.parse_proc_mounts("overlay / overlay rw 0 0\n/dev/sdb1 /content ext4 rw 0 0\n"
                                     "tmpfs /content2 tmpfs rw 0 0\n")
    assert probe.find_mount(mounts, "/content/sample_data")["source"] == "/dev/sdb1"
    assert probe.find_mount(mounts, "/contentx")["mountPoint"] == "/"
    mountinfo = probe.parse_mountinfo(
        "23 9 0:24 /delegated /sys/fs/cgroup\\040work rw - cgroup2 cgroup rw,nsdelegate\n")
    assert mountinfo[0]["mountPoint"] == "/sys/fs/cgroup work"
    assert mountinfo[0]["root"] == "/delegated" and mountinfo[0]["fstype"] == "cgroup2"


def test_decode_capabilities():
    assert probe.decode_capabilities("0000000000000000") == []
    assert probe.decode_capabilities("0000000000000001") == ["CAP_CHOWN"]
    assert probe.decode_capabilities("0000000000200000") == ["CAP_SYS_ADMIN"]
    full = probe.decode_capabilities("000001ffffffffff")
    assert len(full) == 41 and full[-1] == "CAP_CHECKPOINT_RESTORE"
    assert probe.decode_capabilities("0000020000000000") == ["CAP_41"]


def test_filter_env_redacts_secret_names_and_lists_all_names():
    environ = {
        "COLAB_GPU": "0", "COLAB_AUTH_TOKEN": "s3cr3t", "GCE_METADATA_KEY": "k", "CLOUDSDK_CONFIG": "/root/.config",
        "LANG": "en_US.UTF-8", "LC_ALL": "C", "PATH": "/usr/bin", "HOME": "/root", "SHELL": "/bin/bash",
        "TZ": "Etc/UTC", "PATHEXT": "x", "MY_PASSWORD": "pw", "TPU_name_secret": "x", "UNRELATED": "v",
    }
    filtered = probe.filter_env(environ)
    assert filtered["names"] == sorted(environ)
    values = filtered["values"]
    assert values["COLAB_GPU"] == "0"
    assert values["COLAB_AUTH_TOKEN"] == "<redacted>"
    assert values["GCE_METADATA_KEY"] == "<redacted>"
    assert values["TPU_name_secret"] == "<redacted>"
    assert values["CLOUDSDK_CONFIG"] == "/root/.config"
    assert values["LANG"] == "en_US.UTF-8" and values["LC_ALL"] == "C"
    assert values["PATH"] == "/usr/bin" and values["HOME"] == "/root" and values["TZ"] == "Etc/UTC"
    assert "PATHEXT" not in values and "MY_PASSWORD" not in values and "UNRELATED" not in values
    assert "s3cr3t" not in json.dumps(filtered) and "pw" not in json.dumps(values)


def test_parse_ss_listen_and_proc_net_tcp():
    ss = ('LISTEN 0      4096   127.0.0.1:8080  0.0.0.0:*  users:(("jupyter",pid=12,fd=5),("x",pid=13,fd=1))\n'
          "LISTEN 0      128         [::]:22     [::]:*\n")
    assert probe.parse_ss_listen(ss) == [
        {"address": "127.0.0.1", "port": 8080, "processes": [{"name": "jupyter", "pid": 12}, {"name": "x", "pid": 13}]},
        {"address": "[::]", "port": 22, "processes": []},
    ]
    tcp = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
           "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 4242 1\n"
           "   1: 0100007F:1F91 0200007F:0050 01 00000000:00000000 00:00000000 00000000     0        0 4243 1\n")
    assert probe.parse_proc_net_tcp(tcp) == [{"address": "127.0.0.1", "port": 8080, "inode": 4242}]
    tcp6 = ("  sl  local_address remote_address st\n"
            "   0: 0000000000000000" "0000000001000000:0016 0000000000000000" "0000000000000000:0000 0A "
            "00000000:00000000 00:00000000 00000000     0        0 77 1\n")
    assert probe.parse_proc_net_tcp(tcp6, ipv6=True) == [{"address": "::1", "port": 22, "inode": 77}]


def test_parse_proc_net_route_and_resolv_conf():
    route = ("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
             "eth0\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
             "eth0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n")
    assert probe.parse_proc_net_route(route) == [{"dev": "eth0", "gateway": "172.17.0.1", "metric": 0}]
    resolv = probe.parse_resolv_conf("# generated\nnameserver 8.8.8.8\nnameserver 8.8.4.4 # second\n"
                                     "search c.example.internal google.internal\noptions ndots:1\n")
    assert resolv == {"nameservers": ["8.8.8.8", "8.8.4.4"],
                      "search": ["c.example.internal", "google.internal"], "options": ["ndots:1"]}


def test_gvisor_signals_ignore_wsl_9p_shares():
    wsl = probe.parse_proc_mounts("/dev/sde / ext4 rw 0 0\ndrivers /usr/lib/wsl/drivers 9p ro,trans=fd,rfdno=8 0 0\n")
    signals = probe.gvisor_signals("[ 0.0] Linux version 6.6", "#1 SMP PREEMPT_DYNAMIC", wsl)
    assert signals["likely"] is False
    runsc = probe.parse_proc_mounts("none / 9p rw,trans=fd,rfdno=4,wfdno=4 0 0\n")
    assert probe.gvisor_signals("", "", runsc)["rootIsGoferMount"] is True
    assert probe.gvisor_signals("[   0.000000] Starting gVisor...", "", [])["likely"] is True
    assert probe.gvisor_signals("", "#1 SMP Sun Jan 10 15:06:54 PST 2016", [])["unameVersionIsGvisorDefault"] is True


def test_parse_kernel_cmdline_flags_values_quotes_and_duplicates():
    params = probe.parse_kernel_cmdline('BOOT_IMAGE=/vmlinuz ro quiet dm-mod.create="vroot,,,ro, 0 1 verity" '
                                        'console=ttyS0 console=tty1\n')
    assert params["ro"] is True and params["quiet"] is True
    assert params["BOOT_IMAGE"] == "/vmlinuz"
    assert params["dm-mod.create"] == "vroot,,,ro, 0 1 verity"
    assert params["console"] == "tty1"
    assert probe.parse_kernel_cmdline(None) == {} and probe.parse_kernel_cmdline("") == {}


def test_kernel_hardening_tells_cos_from_a_plain_kernel():
    cos = probe.kernel_hardening(
        "Linux version 6.1.100+ (builder@localhost) (Chromium OS 17.0_pre498229-r33 clang version 17.0.0) #1 SMP",
        probe.parse_kernel_cmdline('dm-mod.create="vroot,,,ro, 0 4077568 verity payload=PARTUUID=x" '
                                   'loadpin.enforce=1 module.sig_enforce=1 lsm=lockdown,loadpin,safesetid '
                                   'lockdown=integrity mitigations=auto,nosmt spectre_v2=on'))
    assert cos["cos"] and cos["dmVerity"] and cos["loadpin"] and cos["moduleSigEnforce"]
    assert cos["lockdown"] == "integrity"
    assert cos["mitigations"] == {"mitigations": "auto,nosmt", "spectre_v2": "on"}
    plain = probe.kernel_hardening("Linux version 6.8.0-45-generic (buildd@lcy02-amd64-075) (gcc 13.2.0) #45-Ubuntu",
                                   probe.parse_kernel_cmdline("BOOT_IMAGE=/boot/vmlinuz-6.8.0-45-generic "
                                                              "root=UUID=abc ro quiet splash"))
    assert plain == {"cos": False, "dmVerity": False, "loadpin": False, "moduleSigEnforce": False,
                     "lockdown": None, "mitigations": {}}


def test_build_perf_event_attr_layout():
    raw = probe.build_perf_event_attr(0, 1)  # PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS
    assert len(raw) == 128
    perf_type, size, config = struct.unpack_from("=IIQ", raw, 0)
    assert (perf_type, size, config) == (0, 128, 1)
    (flags,) = struct.unpack_from("=Q", raw, 40)
    assert flags & 1 == 0  # disabled = 0: counting starts at open
    assert flags & (1 << 5) and flags & (1 << 6)  # exclude_kernel, exclude_hv
    assert raw[16:40] == bytes(24) and raw[48:] == bytes(80)


def test_metadata_paths_never_include_tokens_or_identity():
    for path in probe.GCE_METADATA_PATHS:
        assert probe.metadata_path_allowed(path)
    for path in ("instance/service-accounts/default/token", "instance/service-accounts/default/identity?audience=x",
                 "instance/service-accounts/"):
        assert not probe.metadata_path_allowed(path)


# --------------------------------------------------------------------------
# bench.py parsers
# --------------------------------------------------------------------------

OPENSSL_SINGLE = """\
Doing sha256 ops for 3s on 16384 size blocks: 75123 sha256 ops in 2.99s
version: 3.0.2
built on: Wed Feb  1 12:34:56 2024 UTC
options: bn(64,64)
compiler: gcc -fPIC -pthread -m64
CPUINFO: OPENSSL_ia32cap=0x7ffef3f7ffebffff:0x9c2fbb
The 'numbers' are in 1000s of bytes per second processed.
type             16384 bytes
sha256          411650.18k
"""

OPENSSL_MULTI = """\
Forked child 0
Forked child 1
Got: +H:16384 from 0
Got: +F:6:sha256:1829557481.19 from 0
Got: +H:16384 from 1
Got: +F:6:sha256:1854881792.00 from 1
version: 3.6.5
options: bn(64,64)
CPUINFO: OPENSSL_ia32cap=0xfffa32235f8bffff:0x184007a4219c27ab
sha256         3684439.27k
"""

OPENSSL_TWO_COLUMNS = """\
type             16 bytes     16384 bytes
AES-256-GCM      512345.67k  4567890.12k
"""


def test_parse_openssl_speed_single_run():
    parsed = bench.parse_openssl_speed(OPENSSL_SINGLE)
    assert parsed == {"sizes": [16384], "rows": {"sha256": {16384: 411650.18}}}
    assert bench.openssl_mb_per_s(OPENSSL_SINGLE) == {"sha256": pytest.approx(411.65018)}


def test_parse_openssl_speed_multi_run_without_header():
    assert bench.openssl_mb_per_s(OPENSSL_MULTI) == {"sha256": pytest.approx(3684.43927)}


def test_parse_openssl_speed_picks_the_16k_column():
    assert bench.openssl_mb_per_s(OPENSSL_TWO_COLUMNS) == {"AES-256-GCM": pytest.approx(4567.89012)}
    assert bench.openssl_mb_per_s("no table here") == {}


def test_percentile_and_summarize():
    values = [5.0, 1.0, 3.0, 2.0, 4.0]
    assert bench.percentile(values, 50) == 3.0
    assert bench.percentile(values, 95) == pytest.approx(4.8)
    assert bench.percentile(values, 99) == pytest.approx(4.96)
    assert bench.percentile([7], 99) == 7.0
    assert bench.percentile([], 50) is None
    assert bench.summarize([3, None, 1, 2]) == {"values": [3.0, 1.0, 2.0], "n": 3, "median": 2.0, "min": 1.0, "max": 3.0}
    assert bench.summarize([]) == {"values": [], "n": 0, "median": None, "min": None, "max": None}
    assert bench.summarize([1, 2])["median"] == 1.5


def test_proc_stat_steal_and_iowait_split():
    before = bench.parse_proc_stat_cpu("cpu  100 0 50 800 10 0 0 40 0 0\ncpu0 1 2 3\nintr 1\n")
    after = bench.parse_proc_stat_cpu("cpu  200 0 100 1550 30 0 0 120 0 0\n")
    assert before["steal"] == 40 and after["idle"] == 1550
    split = bench.cpu_time_split(before, after)
    assert split["totalTicks"] == 1000
    assert split["stealPercent"] == 8.0
    assert split["iowaitPercent"] == 2.0
    assert split["idlePercent"] == 75.0
    assert split["userPercent"] == 10.0 and split["systemPercent"] == 5.0
    assert bench.cpu_time_split(before, before)["stealPercent"] is None
    assert bench.cpu_time_split(None, after) is None
    assert bench.parse_proc_stat_cpu("intr 1\n") is None


def test_parse_microbench_output():
    text = ("syscall_getppid 58.834 ns\nfork_wait 137.267 us\nmemcpy_bandwidth 22.572 GB/s\n"
            "garbage\nmem_latency nan ns\nmicrobench: scale 1.000\n")
    assert bench.parse_microbench(text) == {
        "syscall_getppid": {"value": 58.834, "unit": "ns"},
        "fork_wait": {"value": 137.267, "unit": "us"},
        "memcpy_bandwidth": {"value": 22.572, "unit": "GB/s"},
    }


def test_scaling_worker_counts():
    assert bench.scaling_worker_counts(1) == [1]
    assert bench.scaling_worker_counts(2) == [1, 2]
    assert bench.scaling_worker_counts(6) == [1, 2, 4, 6]
    assert bench.scaling_worker_counts(8) == [1, 2, 4, 8]


def test_generated_c_source_and_dd_and_mount_helpers():
    source = bench.generate_c_source(25)
    assert source.count("unsigned long gc_fn_") == 25
    assert source == bench.generate_c_source(25)  # deterministic
    assert bench.parse_dd_bytes("32+0 records in\n32+0 records out\n33554432 bytes (34 MB, 32 MiB) copied, 0.01 s\n") == 33554432
    assert bench.parse_dd_bytes("") is None
    mounts = "overlay / overlay rw 0 0\n/dev/sda1 /content ext4 rw 0 0\n"
    assert bench.find_mount_fstype(mounts, "/content/gc_bench/run-1")["fstype"] == "ext4"
    assert bench.find_mount_fstype(mounts, "/tmp/x")["fstype"] == "overlay"


def test_bench_parse_args_quick_defaults_and_validation():
    args = bench.parse_args(["--quick", "--only", "disk,network"])
    assert (args.disk_mib, args.net_bytes, args.repeats) == (128, 10_000_000, 3)
    assert args.only == ["disk", "network"] and args.scratch_is_default
    full = bench.parse_args(["--scratch", "/x", "--disk-mib", "32"])
    assert (full.disk_mib, full.net_bytes, full.scratch, full.scratch_is_default) == (32, 50_000_000, "/x", False)
    with pytest.raises(SystemExit):
        bench.parse_args(["--only", "bogus"])


def test_scratch_cleanup_removes_only_what_it_created(tmp_path):
    existing = tmp_path / "keep"
    existing.mkdir()
    (existing / "user-file.txt").write_text("keep me")
    scratch = bench.prepare_scratch(str(existing / "a" / "b"), allow_fallback=False)
    assert os.path.isdir(scratch["runDir"])
    Path(scratch["runDir"], "big.bin").write_bytes(b"x" * 1024)
    os.makedirs(os.path.join(scratch["runDir"], "nested", "deeper"))
    record = bench.cleanup_scratch(scratch)
    assert record["leftover"] == [] and record["runDirRemoved"]
    assert not (existing / "a").exists()
    assert (existing / "user-file.txt").read_text() == "keep me"

    reused = bench.prepare_scratch(str(existing), allow_fallback=False)
    assert reused["createdDirs"] == []
    bench.cleanup_scratch(reused)
    assert existing.is_dir() and (existing / "user-file.txt").exists()


# --------------------------------------------------------------------------
# podutils.py helpers
# --------------------------------------------------------------------------


def test_podvm_pin_is_consistent():
    assert len(podutils.PODVM_SHA256) == 64 and int(podutils.PODVM_SHA256, 16) >= 0
    assert podutils.PODVM_URL == "https://github.com/PodUtils/podvm/releases/download/{}/{}".format(
        podutils.PODVM_TAG, podutils.PODVM_ASSET)
    assert podutils.PODVM_SIZE > 1_000_000


def test_podutils_parsers():
    assert podutils.parse_json_output('{"rung": "namespace"}') == {"rung": "namespace"}
    assert podutils.parse_json_output('note: cached\n{"a": {"selected_rung": "chroot"}} trailing') == \
        {"a": {"selected_rung": "chroot"}}
    assert podutils.parse_json_output("not json") is None
    document = {"rung": "namespace", "host": {"tier": "machine", "kernel": "6.1"},
                "rows": [{"rung": "ignored-in-list"}], "selected": {"name": "x"}}
    assert podutils.find_rung_fields(document) == {"rung": "namespace", "host.tier": "machine"}
    info = podutils.parse_system_info("0.2.0-beta.43 namespace namespace linux/amd64 6.1.123+ #1 SMP\n")
    assert info["version"] == "0.2.0-beta.43" and info["rung"] == "namespace"
    assert info["enteredRung"] == "namespace" and info["platform"] == "linux/amd64"
    assert info["kernel"] == "6.1.123+ #1 SMP"
    assert podutils.parse_system_info("short") == {"raw": "short"}
    assert podutils.parse_tiers("machine, runsc") == ["machine", "runsc"]
    assert podutils.parse_tiers("none") == [] and podutils.parse_tiers("") == []
    with pytest.raises(ValueError):
        podutils.parse_tiers("machine,warp")


def test_download_verified_keeps_only_matching_files(tmp_path):
    payload = b"\x7fELF pretend binary" * 100
    source = tmp_path / "asset"
    source.write_bytes(payload)
    url = source.as_uri()
    good = podutils.download_verified(url, str(tmp_path / "podvm"), hashlib.sha256(payload).hexdigest(), len(payload))
    assert good["verified"] is True and good["bytes"] == len(payload)
    assert (tmp_path / "podvm").read_bytes() == payload

    bad = podutils.download_verified(url, str(tmp_path / "podvm-bad"), "0" * 64, len(payload))
    assert bad["verified"] is False and "mismatch" in bad["error"]
    assert not (tmp_path / "podvm-bad").exists() and not (tmp_path / "podvm-bad.part").exists()

    oversized = podutils.download_verified(url, str(tmp_path / "podvm-big"), hashlib.sha256(payload).hexdigest(), 10)
    assert oversized["verified"] is False
    assert not (tmp_path / "podvm-big").exists() and not (tmp_path / "podvm-big.part").exists()
