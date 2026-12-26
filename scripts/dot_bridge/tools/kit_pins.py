"""Move one pin of the guest kit or of the cloud installer to a published release. One command for each program:

    python tools/kit_pins.py podos vm-20261225-8e8451e
    python tools/kit_pins.py engines podos-20261225-8e8451e
    python tools/kit_pins.py podnet v0.4.0-beta.30
    python tools/kit_pins.py podportal v0.98.0
    python tools/kit_pins.py settle

The digests come from the SHA256SUMS of the release. The pin before stays known where a running guest or an older
snapshot needs it. `settle` only brings pins.env and compute_guest.py in line after an edit of a kit file; the others
do it too. A dash in place of a digest is an open pin: the program has no release yet, the one before is moved already,
and nothing can be built. The command of that program fills it in.
It writes files of this tree and nothing else. A new disk also needs a new stock-tools.json, and the tests say so."""

import hashlib
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "src/dot_bridge/guest_kit"
PINS, KIT_PIN, ALT_PIN, TOOLS = KIT / "pins.env", KIT / "vm/kit.pin", KIT / "vm/alt.pin", ROOT / "cloud_worker/pins.tsv"
GUEST = ROOT / "src/dot_bridge/compute_guest.py"  # It names the whole kit that it was built with.
GITHUB, MARK, DIGEST = "https://github.com/PodUtils", " PinnedSha256", "=([0-9a-f]{64})"
DISK = {
    "linux": "uml-inproc-linux",
    "passt": "passt-linux-amd64",
    "root.ext4.zst": "ubuntu-vm-amd64.ext4.zst",
    "linux.modules.builtin": "uml-inproc-modules.builtin",
    "linux.modules.builtin.modinfo": "uml-inproc-modules.builtin.modinfo",
}
ENGINES = {"smp": "uml-smp-linux", "one": "uml-linux"}  # For a host that refuses the usual kernel.
ROUTER, RELAY = "podnet-x86_64-unknown-linux-musl", "podportal-x86_64-unknown-linux-musl"


def fetch(url):
    with urllib.request.urlopen(url, timeout=60) as answer:
        return answer.read().decode()


def sums(project, tag):
    """{file: digest} of one release."""
    rows = (line.split() for line in fetch(f"{GITHUB}/{project}/releases/download/{tag}/SHA256SUMS").splitlines())
    return {row[1].lstrip("*"): row[0] for row in rows if len(row) == 2 and re.fullmatch("[0-9a-f]{64}", row[0])}


def of(found, asset):
    if asset not in found:
        raise SystemExit(f"The release has no {asset}. It has: {', '.join(sorted(found))}")
    return found[asset]


def write(path, text):
    path.write_text(text, encoding="utf-8", newline="\n")


def put(text, pattern, line):
    """Replace exactly one line."""
    new, count = re.subn(rf"(?m)^{pattern}.*$", lambda _: line, text)
    if count != 1:
        raise SystemExit(f"{pattern!r} is there {count} times")
    return new


def pin(text, name):
    found = re.search(f"(?m)^PIN_{name}{DIGEST}", text)
    return found and found[1]


def move(name, digest):
    """PIN_NAME, with the one before as PIN_NAME_PREVIOUS and that one's as PIN_NAME_PACKAGED_VN. False: no change."""
    text = PINS.read_text(encoding="utf-8")
    old = pin(text, name)
    if old == digest:
        return False
    text = put(text, f"PIN_{name}=", f"PIN_{name}={digest}{MARK}")
    if old is None:  # An open pin.
        write(PINS, text)
        return True
    before = f"PIN_{name}_PREVIOUS={old}{MARK}"
    if older := pin(text, name + "_PREVIOUS"):
        count = len(re.findall(rf"(?m)^PIN_{name}_PACKAGED_V", text))
        text = put(text, f"PIN_{name}_PREVIOUS=", f"{before}\nPIN_{name}_PACKAGED_V{count + 1}={older}{MARK}")
    else:
        text = text.replace(f"PIN_{name}={digest}{MARK}\n", f"PIN_{name}={digest}{MARK}\n{before}\n")
    write(PINS, text)
    return True


def settle():
    """The digests of the installer and of the manifest. What the last commit had stays accepted, once for a commit."""
    last = committed(PINS)
    text = PINS.read_text(encoding="utf-8")
    for name, file in (("SETUP_SH", KIT / "vm/setup.bash"), ("KIT_PIN", KIT_PIN)):
        digest, before = hashlib.sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest(), pin(last, name)
        text = put(text, f"PIN_{name}=", f"PIN_{name}={digest}{MARK}")
        known = re.findall(rf"(?m)^PIN_{name}_PACKAGED_V(\d+){DIGEST}", text)
        if digest != before and before not in [value for _, value in known]:
            line = f"PIN_{name}_PACKAGED_V{max(int(number) for number, _ in known) + 1}={before}{MARK}"
            text = text.replace(f"PIN_{name}={digest}{MARK}\n", f"PIN_{name}={digest}{MARK}\n{line}\n")
    write(PINS, text)
    settle_kit()


def committed(path):
    name = path.relative_to(ROOT).as_posix()
    return subprocess.run(["git", "show", f"HEAD:./{name}"], cwd=ROOT, capture_output=True, check=True).stdout.decode()


def settle_kit():
    """compute_guest.py: the present kit, and the one of the last commit among the previous ones, once for a commit."""
    text = GUEST.read_text(encoding="utf-8")
    listed = re.findall('"([^"]+)"', re.search(r"(?ms)^FILES = \((.*?)^\)", text)[1])
    digest = lambda name: hashlib.sha256((KIT / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()  # noqa: E731
    whole = hashlib.sha256(json.dumps({name: digest(name) for name in listed}, sort_keys=True).encode()).hexdigest()
    before = re.search('(?m)^KIT_DIGEST = "([0-9a-f]{64})"', committed(GUEST))[1]
    text = put(text, "KIT_DIGEST = ", f'KIT_DIGEST = "{whole}"  #{MARK}')
    text = put(text, "STAGE_DIGEST = ", f'STAGE_DIGEST = "{digest("stage.py")}"  #{MARK}')
    if whole != before and f'    "{before}",' not in text:
        commit = subprocess.run(
            ["git", "rev-parse", "--short=8", "HEAD"], cwd=ROOT, capture_output=True, text=True
        ).stdout
        text = text.replace(
            "PREVIOUS_KITS = (\n", f'PREVIOUS_KITS = (\n    "{before}",  #{MARK}, {commit.strip()}\n', 1
        )
    write(GUEST, text)


def podos(tag):
    found, text = sums("podos", tag), KIT_PIN.read_text(encoding="utf-8")
    text = put(text, "url=", f"url={GITHUB}/podos/releases/download/{tag}")
    for name, asset in DISK.items():
        text = put(text, f"file={re.escape(name)} ", f"file={name} {of(found, asset)} {asset}{MARK}")
    write(KIT_PIN, text)
    move("LINUX", of(found, DISK["linux"]))
    move("PASST", of(found, DISK["passt"]))


def engines(tag):
    """The kernels for a host that refuses the usual one. QEMU and its kernel are moved by hand."""
    found = sums("podos", tag)
    for path in (ALT_PIN, KIT_PIN):
        text = path.read_text(encoding="utf-8")
        for name, asset in ENGINES.items():
            source = f"{GITHUB}/podos/releases/download/{tag}/{asset}"
            text = put(text, f"alt={name} linux ", f"alt={name} linux {of(found, asset)} {source}{MARK}")
        write(path, text)


def podnet(tag):
    """The router of a guest, which a group of leases uses too. The build before becomes the fallback of the bake."""
    digest = of(sums("podnet", tag), ROUTER)
    release = json.loads(fetch(f"https://api.github.com/repos/PodUtils/podnet/releases/tags/{tag}"))
    asset = next(one["id"] for one in release["assets"] if one["name"] == ROUTER)
    lines = dict(re.findall(r"(?m)^(podnet(?:-alt)?)=(.*)$", ALT_PIN.read_text(encoding="utf-8")))
    if not move("PODNET", digest):
        return
    rows = {
        "podnet": f"{digest} {GITHUB}/podnet/releases/download/{tag}/{ROUTER}{MARK}",
        "podnet-alt": f"https://api.github.com/repos/PodUtils/podnet/releases/assets/{asset}",
    }
    if not lines["podnet"].startswith("-"):
        rows |= {"podnet-previous": lines["podnet"], "podnet-previous-alt": lines["podnet-alt"]}
    for path in (ALT_PIN, KIT_PIN):
        text = path.read_text(encoding="utf-8")
        for name, value in rows.items():
            text = put(text, f"{name}=", f"{name}={value}")
        write(path, text)
    write(PINS, put(PINS.read_text(encoding="utf-8"), "# PodUtils/podnet ", f"# PodUtils/podnet {tag}, {ROUTER[7:]}."))


def podportal(tag):
    digest = of(sums("podcrates", tag), RELAY)
    url = f"{GITHUB}/podcrates/releases/download/{tag}/{RELAY}"
    row = "\t".join(("podportal", tag.removeprefix("v"), url, f"PINNED_SHA256={digest}", "bin", "-", "always"))
    write(TOOLS, put(TOOLS.read_text(encoding="utf-8"), "podportal\t", row))


if __name__ == "__main__":
    verbs = {"podos": podos, "engines": engines, "podnet": podnet, "podportal": podportal, "settle": None}
    if len(sys.argv) < 2 or sys.argv[1] not in verbs or len(sys.argv) != 2 + (sys.argv[1] != "settle"):
        raise SystemExit(__doc__)
    if sys.argv[1] != "settle":
        verbs[sys.argv[1]](sys.argv[2])
    settle()
    print(subprocess.run(["git", "diff", "--stat", "--", "."], cwd=ROOT, capture_output=True, text=True).stdout)
