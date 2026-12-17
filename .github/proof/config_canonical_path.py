"""Proof harness for rezconfig.py files that call rez.utils.filesystem.canonical_path.

Reported against rez 3.5.0 (after #2104): a studio rezconfig.py that builds
default_cachable_per_repository keys with canonical_path() recurses forever on
Windows, because canonical_path reads config.resolve_links_on_windows while the
config is still being evaluated.

Usage: python config_canonical_path.py <scenario>

Scenarios:
  reporter    The reporter's config: keys built with canonical_path().
  raw         Keys written as plain paths (other case, forward slashes).
  links_true  Same file also sets resolve_links_on_windows = True.

Each scenario loads the config in a fresh interpreter state, then checks that
a package in the configured repository is reported cachable (the setting
actually matched the repository), and exits non-zero on any failure.
"""
import os
import sys
import tempfile
import traceback

scenario = sys.argv[1]
tmp = tempfile.mkdtemp()  # on GitHub Windows runners this is an 8.3 short path
repo = os.path.join(tmp, "StudioPkgs")
os.makedirs(os.path.join(repo, "foo", "1.0"))
with open(os.path.join(repo, "foo", "1.0", "package.py"), "w") as f:
    f.write("name = 'foo'\nversion = '1.0'\n")

if scenario == "raw":
    key_expr = repr(repo.upper().replace("\\", "/") if sys.platform == "win32" else repo)
else:
    key_expr = "canonical_path(%r)" % repo

lines = ["from rez.utils.filesystem import canonical_path"]
if scenario == "links_true":
    lines.append("resolve_links_on_windows = True")
lines += [
    "default_cachable = False",
    "default_cachable_per_repository = {%s: True}" % key_expr,
]
cfg = os.path.join(tmp, "rezconfig.py")
with open(cfg, "w") as f:
    f.write("\n".join(lines) + "\n")

os.environ["REZ_CONFIG_FILE"] = cfg
os.environ["REZ_DISABLE_HOME_CONFIG"] = "1"
os.environ["REZ_PACKAGES_PATH"] = repo

print("platform:", sys.platform, "python:", sys.version.split()[0])
print("rezconfig.py:\n  " + "\n  ".join(lines))

try:
    from rez.config import config
    keys = config.default_cachable_per_repository
    print("default_cachable_per_repository =", dict(keys))
    print("resolve_links_on_windows =", config.resolve_links_on_windows)

    from rez.packages import get_latest_package
    pkg = get_latest_package("foo")
    print("repository.location =", pkg.repository.location)
    print("is_cachable =", pkg.is_cachable)
    assert pkg.is_cachable is True, "per-repository setting did not match the repository"
except BaseException:
    tb = traceback.format_exc()
    if len(tb) > 3000:  # a recursion traceback is huge; keep both ends
        tb = tb[:1500] + "\n[... %d chars elided ...]\n" % (len(tb) - 3000) + tb[-1500:]
    print(tb)
    print("RESULT: FAIL (%s)" % scenario)
    sys.exit(1)

print("RESULT: PASS (%s)" % scenario)
