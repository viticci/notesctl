#!/bin/sh
# Sourced by scripts/build_payload.sh. Fetch a pinned runtime without needing Python first.

notesctl_bootstrap_python() {
  runtime_lock="$SOURCE_DIR/scripts/python-runtime.json"
  if [ ! -f "$runtime_lock" ]; then
    printf 'ERROR: incomplete notesctl source distribution (missing scripts/python-runtime.json).\n' >&2
    return 1
  fi
  runtime_version=$(/usr/bin/plutil -extract version raw -o - "$runtime_lock")
  runtime_series=$(/usr/bin/plutil -extract series raw -o - "$runtime_lock")
  runtime_url=$(/usr/bin/plutil -extract "architectures.$NATIVE_ARCH.url" raw -o - "$runtime_lock")
  runtime_sha256=$(/usr/bin/plutil -extract "architectures.$NATIVE_ARCH.sha256" raw -o - "$runtime_lock")

  NOTESCTL_BOOTSTRAP_DIR=$(/usr/bin/mktemp -d /private/tmp/notesctl-python.XXXXXX)
  runtime_archive="$NOTESCTL_BOOTSTRAP_DIR/python.tar.gz"
  runtime_cache="$HOME/Library/Caches/NotesCTL"
  runtime_cached_archive="$runtime_cache/python-$runtime_version-$NATIVE_ARCH.tar.gz"

  # Check a private copy, then extract that same copy. Never execute a runtime
  # from the user's cache or depend on a Homebrew path surviving an upgrade.
  if [ -f "$runtime_cached_archive" ] && [ ! -L "$runtime_cached_archive" ]; then
    /bin/cp "$runtime_cached_archive" "$runtime_archive" 2>/dev/null || /bin/rm -f "$runtime_archive"
  fi
  if [ ! -f "$runtime_archive" ] || \
      [ "$(/usr/bin/shasum -a 256 "$runtime_archive" | /usr/bin/awk '{print $1}')" != "$runtime_sha256" ]; then
    printf 'Downloading NotesCTL private Python %s for %s (about 25 MB)…\n' "$runtime_version" "$NATIVE_ARCH" >&2
    # Abort a stalled transfer (under 10 KB/s for a minute), never a slow one:
    # a total time limit would fail on every link slower than its budget.
    if ! /usr/bin/curl --fail --location --silent --show-error \
        --proto '=https' --proto-redir '=https' --connect-timeout 20 \
        --speed-limit 10240 --speed-time 60 --retry 2 \
        --output "$runtime_archive" "$runtime_url"; then
      printf 'ERROR: could not download NotesCTL’s private runtime. Check your internet connection and run the installer again.\n' >&2
      return 1
    fi
  fi
  if [ "$(/usr/bin/shasum -a 256 "$runtime_archive" | /usr/bin/awk '{print $1}')" != "$runtime_sha256" ]; then
    printf 'ERROR: NotesCTL private runtime checksum did not match. Nothing was installed.\n' >&2
    return 1
  fi
  # The exact archive contents are pinned by the source-controlled checksum.
  /usr/bin/tar -xzf "$runtime_archive" -C "$NOTESCTL_BOOTSTRAP_DIR"
  PYTHON_PATH="$NOTESCTL_BOOTSTRAP_DIR/python/bin/python$runtime_series"
  if ! "$PYTHON_PATH" -I -S -c '
import ctypes, platform, sqlite3, ssl, sys
expected_arch = "aarch64" if sys.argv[2] == "arm64" else sys.argv[2]
actual_arch = "aarch64" if platform.machine() == "arm64" else platform.machine()
assert sys.implementation.name == "cpython"
assert platform.python_version() == sys.argv[1]
assert actual_arch == expected_arch
assert len(ssl.create_default_context().get_ca_certs()) > 0
' "$runtime_version" "$NATIVE_ARCH"; then
    printf 'ERROR: NotesCTL’s private runtime could not start on this Mac. Nothing was installed.\n' >&2
    return 1
  fi
  # A cache failure must not invalidate a verified runtime already in hand.
  if (umask 077 && /bin/mkdir -p "$runtime_cache") && [ ! -L "$runtime_cache" ]; then
    runtime_cache_stage=$(/usr/bin/mktemp "$runtime_cache/.python-download.XXXXXX") || runtime_cache_stage=
    if [ -n "$runtime_cache_stage" ]; then
      if /bin/cp "$runtime_archive" "$runtime_cache_stage"; then
        /bin/mv -f "$runtime_cache_stage" "$runtime_cached_archive" || /bin/rm -f "$runtime_cache_stage"
      else
        /bin/rm -f "$runtime_cache_stage"
      fi
    fi
  fi
  NOTESCTL_RUNTIME_SOURCE="$NOTESCTL_BOOTSTRAP_DIR/python"
  NOTESCTL_RUNTIME_SERIES=$runtime_series
  NOTESCTL_RUNTIME_VERSION=$runtime_version
  printf 'Using NotesCTL private Python %s; your other Python installations are unchanged.\n' "$runtime_version"
}

notesctl_cleanup_bootstrap() {
  if [ -n "${NOTESCTL_BOOTSTRAP_DIR:-}" ]; then
    /bin/rm -rf "$NOTESCTL_BOOTSTRAP_DIR"
  fi
}
