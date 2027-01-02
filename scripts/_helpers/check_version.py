"""Say whether this Python is in the range that the Windows setup supports.

Usage: python check_version.py MIN MAX, for example 3.11 3.14.
Prints "ok 3.13", or "version 3.15" when the version is outside MIN to MAX. The caller,
scripts/init_repo.bat, reads the output with `for /f`, which does not see an exit code. Old
Pythons run this file too, so it keeps to syntax that they can read.
"""
import sys

low, high = [tuple(int(part) for part in limit.split(".")) for limit in sys.argv[1:3]]
state = "ok" if low <= sys.version_info[:2] <= high else "version"
print("%s %d.%d" % ((state,) + sys.version_info[:2]))
