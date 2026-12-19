Upstream notices from astral-sh/python-build-standalone release 20260901.
Source and build recipes: https://github.com/astral-sh/python-build-standalone/tree/20260901
CPython source: https://github.com/python/cpython/tree/v3.13.15

These upstream notices cover the distribution family; some dependencies apply
only to other platforms or Python versions. NotesCTL retains the runtime
LICENSE.txt separately. NotesCTL does not modify the Python source. It omits
pip, ensurepip, tests, and bytecode caches, and packs the pure standard library
into a stored ZIP. Permission apps replace the general interpreter entry point
with a fixed NotesCTL entry point and keep Python libraries inside the app.
