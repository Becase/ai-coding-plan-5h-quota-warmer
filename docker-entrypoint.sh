#!/bin/sh
set -eu

initialize_directory() {
  # Never traverse symlinks; only initialize the two dedicated writable mounts.
  warmer_directory="$1"
  [ ! -L "$warmer_directory" ] &&
    mkdir -p "$warmer_directory" &&
    find "$warmer_directory" -type d -exec chown warmer:warmer {} + -exec chmod u+rwx {} + &&
    find "$warmer_directory" -type f -exec chown warmer:warmer {} + -exec chmod u+rw {} +
}

if [ "$(id -u)" = "0" ]; then
  for warmer_directory in /app/data /app/config; do
    if ! initialize_directory "$warmer_directory"; then
      echo "Cannot initialize $warmer_directory permissions for UID 10001. Check that the directory mount is writable and permits ownership changes." >&2
      exit 1
    fi
  done
  exec su-exec warmer:warmer coding-plan-5h-quota-warmer "$@"
fi

exec coding-plan-5h-quota-warmer "$@"
