#!/usr/bin/env bash
#
# Leak / sensitive-data scan for the tiberius repo.
#
# Run before every commit and before any publish; also wired into the CI
# tests workflow. Non-zero exit = sensitive data found OR the scan itself
# errored (fail closed: a broken scanner must never masquerade as "clean").
# Fix a real hit, do not bypass it.
#
# Discovery is `git ls-files` — the scan surface is exactly the files that
# would ship (tracked/staged). Host-local gitignored material (deployed agent
# skills under skills/pi/, the local memory *.db stores) is therefore never
# scanned and never trips the gate, even though it legitimately carries
# internal infra details. The scanner excludes itself + scripts/leak-patterns.local.
#
# Pattern sets:
#   GENERIC, INTERNAL_REFS, BOARD_NAMES  hardcoded below - private IP ranges,
#            secret shapes, transcript markers; board ticket keys + fact ids;
#            board names. Safe to commit/publish: contains no personal values.
#   PERSONAL scripts/leak-patterns.local (gitignored) - names, emails,
#            locations, host paths. One extended-regex per line, matched
#            case-insensitively. Personal values live ONLY in that local file,
#            never in this committed script.
#
# `--self-test` proves detection + exclusion against fixture git repos; CI
# runs it, so a broken scanner can never pass silently. `--staged` narrows
# discovery to the staged snapshot for the optional pre-commit hook (empty
# staging area = clean, not an error); CI keeps running the full-tree scan.
# `--commit-msg FILE` scans a commit-message file (commit-msg hook mode): a
# message is not a tracked file, so the metadata vector (ticket keys, board
# names, fact ids) is invisible to git ls-files and needs this separate pass.
#
# Fixture law: tests/eval fixtures that intentionally carry token/IP-shaped
# content use RFC 5737 documentation addresses (192.0.2.0/24 etc.) and
# Bearer-shaped fake tokens — values that exercise the same code paths
# without matching the GENERIC set below. Do not "fix" a hit by weakening a
# test; change the fixture value to an obviously-safe placeholder instead.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

# Private IP ranges (RFC1918), secret shapes, transcript markers. No personal values.
GENERIC='10\.[0-9]+\.[0-9]+\.[0-9]+|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]+\.[0-9]+|192\.168\.[0-9]+\.[0-9]+|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN[^-]*PRIVATE KEY-----|KEYWORD_REDACTED'

# Internal-reference classes (this is a PUBLIC repo): board ticket keys and
# memory-store fact ids must never ship in code, docs, or tests - board linkage
# lives board-side. Fact ids are matched only in QUALIFIED form ("tiberius fact
# 2190", "memory fact ...", "store fact ..."): a bare "fact 1001" in a test
# fixture or "in fact 123" in prose must not trip the gate.
INTERNAL_REFS='LIA-[0-9]+|(tiberius|memory|store) fact [0-9]+'
# Board names: internal board/project references. README.md is the sanctioned
# integration doc (it documents the available board integration), so the
# board-name scan excludes it - ticket keys and fact ids are still caught there.
BOARD_NAMES='liaisely|portcullis'

# The scan surface: tracked files (default) or the staged snapshot
# (--staged) — what would ship — minus the scanner itself + its local
# patterns file. git ls-files honors .gitignore, so host-local material never
# enters the surface.
EXCLUDED='^scripts/leak-scan\.sh$|^scripts/leak-patterns\.local$'
list_files() { # $1 = repo root, $2 = extra exclusion regex (optional, | -joined)
  local excl="$EXCLUDED"
  [ -n "${2:-}" ] && excl="$EXCLUDED|$2"
  if [ "$STAGED" = "1" ]; then
    git diff --cached --name-only --diff-filter=ACMRT | grep -v -E "$excl" || true
  else
    git -C "$1" ls-files | grep -v -E "$excl" || true
  fi
}

# Run one grep pass over the surface. $1 root, $2 flag string (-n or -ni),
# $3 pattern. Prints matches; returns grep's status: 0 = matches, 1 = clean,
# >=2 = the scan itself broke (caller must fail closed).
run_scan() {
  local root="$1" flags="$2" pattern="$3" extra_exclude="${4:-}"
  local files=() f
  while IFS= read -r f; do files+=("$root/$f"); done < <(list_files "$root" "$extra_exclude")
  if [ "${#files[@]}" -eq 0 ]; then
    echo "(no files to scan — discovery returned nothing)" >&2
    return 2
  fi
  # shellcheck disable=SC2086  # flags word-splits on purpose: -n / -ni
  grep $flags -E "$pattern" -- "${files[@]}"
}

# Grep-status handling shared by the live scans and the self-test: 0/1 are
# outcomes, anything else is a broken scan and fails closed.
classify_scan() { # $1 = grep exit status -> echoes clean|leak|error
  case "$1" in
    0) echo leak ;;
    1) echo clean ;;
    *) echo error ;;
  esac
}

scan_and_report() { # $1 root, $2 flags, $3 pattern, $4 label, $5 extra file exclusion (optional)
  local root="$1" flags="$2" pattern="$3" label="$4"
  local out rc verdict
  out="$(run_scan "$root" "$flags" "$pattern" "${5:-}")"
  rc=$?
  [ -n "$out" ] && printf '%s\n' "$out"
  verdict="$(classify_scan "$rc")"
  case "$verdict" in
    leak)
      echo ">> LEAK: $label pattern(s) found above" >&2
      return 1
      ;;
    error)
      echo ">> SCAN ERROR: $label scan broke (grep status $rc) - failing closed" >&2
      return 2
      ;;
    *)
      echo clean
      ;;
  esac
  return 0
}

# Scan a single file (bypassing git discovery) against a pattern. Backs
# --commit-msg: a commit message is not a tracked file, so git ls-files can
# never surface it. Same grep-status contract as run_scan: 0 = matches,
# 1 = clean, >=2 = broken scan (caller fails closed).
scan_file() { # $1 file, $2 flags, $3 pattern
  local file="$1" flags="$2" pattern="$3"
  # shellcheck disable=SC2086  # flags word-splits on purpose: -n / -ni
  grep $flags -E "$pattern" -- "$file"
}

scan_file_and_report() { # $1 file, $2 flags, $3 pattern, $4 label
  local file="$1" flags="$2" pattern="$3" label="$4"
  local out rc verdict
  out="$(scan_file "$file" "$flags" "$pattern")"
  rc=$?
  [ -n "$out" ] && printf '%s\n' "$out"
  verdict="$(classify_scan "$rc")"
  case "$verdict" in
    leak)
      echo ">> LEAK: $label pattern(s) found in the commit message" >&2
      return 1
      ;;
    error)
      echo ">> SCAN ERROR: $label scan broke (grep status $rc) - failing closed" >&2
      return 2
      ;;
    *)
      echo clean
      ;;
  esac
  return 0
}

self_test() {
  local d status=0
  d="$(mktemp -d "${TMPDIR:-/tmp}/leak-scan-selftest.XXXXXX")" || return 2
  trap "rm -rf '$d'" RETURN

  # Clean tree: a git repo with one innocuous tracked file.
  mkdir -p "$d/clean"
  echo "nothing sensitive here" > "$d/clean/ok.txt"
  git -C "$d/clean" init -q
  git -C "$d/clean" add -A

  # Dirty tree: a git repo. Tracked files carry leak-shaped content (caught);
  # the scanner itself + gitignored local-only material carry the same shapes
  # but must stay invisible (they never ship).
  mkdir -p "$d/dirty/scripts" "$d/dirty/local"
  printf 'addr 10.4.5.6\n' > "$d/dirty/leak-ip.txt"
  # Secret-shaped fixtures are assembled at runtime from fragments: the
  # contiguous shapes must never appear in this file (it is exempt from its
  # own scan, but tooling that logs agent input redacts them there).
  local sksuffix
  sksuffix="$(printf '%s' 'abcdefghijklmnopqrst')"
  printf 'tok sk-%s\n' "$sksuffix" > "$d/dirty/leak-sk.txt"
  printf -- '%s%s%s%s\n' '-----BEGIN' ' OPENSSH ' 'PRIVATE' ' KEY-----' > "$d/dirty/leak-key.txt"
  printf 'transcript KEYWORD_REDACTED here\n' > "$d/dirty/leak-marker.txt"
  printf 'a person <someone@example.invalid> wrote this\n' > "$d/dirty/leak-personal.txt"
  # Self-exclusion probe: the scanner never scans itself.
  printf 'addr 10.4.5.6\n' > "$d/dirty/scripts/leak-scan.sh"
  # Gitignored local-only probe: same shapes, must stay invisible.
  printf 'local/\n' > "$d/dirty/.gitignore"
  printf 'addr 10.4.5.6\n' > "$d/dirty/local/hidden.txt"
  echo 'ticket LIA-0000 and memory fact 0000' > "$d/dirty/internal-ref.txt"
  echo 'the liaisely board carries the row' > "$d/dirty/board-ref.txt"
  echo 'a board integration is available with Liaisely' > "$d/dirty/README.md"
  git -C "$d/dirty" init -q
  git -C "$d/dirty" add -A

  local out rc
  # 1. Clean tree passes the generic scan.
  out="$(run_scan "$d/clean" -n "$GENERIC")"; rc=$?
  [ "$(classify_scan "$rc")" = clean ] || { echo "self-test FAIL: clean tree generic scan rc=$rc" >&2; status=1; }
  # 2. Dirty tree is caught, file by file.
  out="$(run_scan "$d/dirty" -n "$GENERIC")"; rc=$?
  [ "$(classify_scan "$rc")" = leak ] || { echo "self-test FAIL: dirty tree generic scan rc=$rc" >&2; status=1; }
  local want
  for want in leak-ip.txt leak-sk.txt leak-key.txt leak-marker.txt; do
    case "$out" in
      *"$want"*) ;;
      *) echo "self-test FAIL: generic scan missed $want" >&2; status=1;
    esac
  done
  # 3. Exclusions hold: the scanner itself + gitignored local-only material.
  case "$out" in
    *leak-scan.sh*) echo "self-test FAIL: scan saw excluded scripts/leak-scan.sh" >&2; status=1 ;;
    *local/hidden.txt*) echo "self-test FAIL: scan saw gitignored local/hidden.txt" >&2; status=1 ;;
  esac
  # 4. Personal patterns fire on their fixture and stay silent on clean.
  out="$(run_scan "$d/dirty" -ni 'someone@example\.invalid')"; rc=$?
  { [ "$(classify_scan "$rc")" = leak ] && printf '%s' "$out" | grep -q leak-personal.txt; } \
    || { echo "self-test FAIL: personal scan did not catch its fixture" >&2; status=1; }
  out="$(run_scan "$d/clean" -ni 'someone@example\.invalid')"; rc=$?
  [ "$(classify_scan "$rc")" = clean ] || { echo "self-test FAIL: clean tree personal scan rc=$rc" >&2; status=1; }
  # 5. The status mapping is right: matches=leak, no-match=clean, else=error.
  { [ "$(classify_scan 2)" = error ] && [ "$(classify_scan 0)" = leak ] && [ "$(classify_scan 1)" = clean ]; } \
    || { echo "self-test FAIL: classify_scan mapping wrong" >&2; status=1; }

  # 6. Internal-reference scan: catches the ticket-key + fact-id fixture; the clean tree passes.
  out="$(run_scan "$d/dirty" -n "$INTERNAL_REFS")"; rc=$?
  { [ "$(classify_scan "$rc")" = leak ] && printf '%s' "$out" | grep -q internal-ref.txt; } || { echo "self-test FAIL: internal-reference scan missed its fixture" >&2; status=1; }
  out="$(run_scan "$d/clean" -n "$INTERNAL_REFS")"; rc=$?
  [ "$(classify_scan "$rc")" = clean ] || { echo "self-test FAIL: clean tree internal-reference scan rc=$rc" >&2; status=1; }
  # 7. Board-name scan: catches the fixture outside README and honors the README exclusion.
  out="$(run_scan "$d/dirty" -ni "$BOARD_NAMES" '^README[.]md$')"; rc=$?
  { [ "$(classify_scan "$rc")" = leak ] && printf '%s' "$out" | grep -q board-ref.txt; } || { echo "self-test FAIL: board-name scan missed its fixture" >&2; status=1; }
  case "$out" in
    *README.md*) echo "self-test FAIL: board-name scan saw excluded README.md" >&2; status=1 ;;
  esac

  # 8. Commit-message mode (the metadata vector git ls-files cannot see):
  #    scan_file_and_report catches a ticket-key leak in a message file and
  #    passes an ordinary one.
  printf 'close LIA-0000 today\n' > "$d/msg-leak.txt"
  printf 'an ordinary commit message\n' > "$d/msg-clean.txt"
  out="$(scan_file_and_report "$d/msg-leak.txt" -n "$INTERNAL_REFS" "internal-reference" 2>/dev/null)"; rc=$?
  { [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -q "LIA-0000"; } \
    || { echo "self-test FAIL: commit-msg internal-reference scan missed its fixture" >&2; status=1; }
  out="$(scan_file_and_report "$d/msg-clean.txt" -ni "$BOARD_NAMES" "board-name" 2>/dev/null)"; rc=$?
  [ "$rc" -eq 0 ] || { echo "self-test FAIL: commit-msg board-name scan flagged a clean message (rc=$rc)" >&2; status=1; }

  if [ "$status" -eq 0 ]; then
    echo ">> leak-scan self-test: ok"
  else
    echo ">> leak-scan self-test: FAILED" >&2
  fi
  return "$status"
}

STAGED=0
case "${1:-}" in
  --self-test)
    self_test
    exit $?
    ;;
  --staged)
    # Pre-commit mode: scan only the staged snapshot. An empty (or fully
    # exempt) staging area is a legitimate "nothing to scan" — clean, not an
    # error. Fail-closed semantics for the scans themselves are unchanged.
    STAGED=1
    if [ -z "$(list_files .)" ]; then
      echo ">> leak-scan --staged: no scannable staged files - nothing to scan"
      exit 0
    fi
    ;;
  --commit-msg)
    # Commit-message mode (commit-msg hook): scan the message file against
    # every pattern set and fail closed on a hit. This closes the metadata
    # vector locally - ticket keys, board names, and fact ids in a commit
    # message are invisible to the tracked-file scan (git ls-files).
    MSG_FILE="${2:-}"
    if [ -z "$MSG_FILE" ] || [ ! -f "$MSG_FILE" ]; then
      echo "usage: leak-scan.sh --commit-msg FILE  (commit-msg hook mode)" >&2
      exit 2
    fi
    status=0
    echo "== commit-message scan (generic) =="
    scan_file_and_report "$MSG_FILE" -n "$GENERIC" "generic" || status=1
    echo "== commit-message scan (internal-reference) =="
    scan_file_and_report "$MSG_FILE" -n "$INTERNAL_REFS" "internal-reference" || status=1
    echo "== commit-message scan (board-name) =="
    scan_file_and_report "$MSG_FILE" -ni "$BOARD_NAMES" "board-name" || status=1
    LOCAL="scripts/leak-patterns.local"
    echo "== commit-message scan (personal) =="
    if [ -f "$LOCAL" ]; then
      PATS="$(grep -vE '^[[:space:]]*(#|$)' "$LOCAL" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | paste -sd'|' -)"
      if [ -n "$PATS" ]; then
        scan_file_and_report "$MSG_FILE" -ni "$PATS" "personal" || status=1
      else
        echo "(no patterns defined)"
      fi
    else
      echo "SKIP: $LOCAL not found - personal-data checks disabled."
    fi
    exit "$status"
    ;;
  "")
    ;;
  *)
    echo "usage: leak-scan.sh [--self-test | --staged | --commit-msg FILE]" >&2
    exit 2
    ;;
esac

status=0

echo "== generic scan (private IPs, secret shapes, markers) =="
# leak (rc 1) and scan-error (rc >=2) both fail closed; clean (rc 0) does not.
scan_and_report "." -n "$GENERIC" "generic" || status=1

echo "== internal-reference scan (ticket keys, fact ids - never ship) =="
scan_and_report "." -n "$INTERNAL_REFS" "internal-reference" || status=1

echo "== board-name scan (liaisely/portcullis; README.md is the sanctioned integration doc) =="
scan_and_report "." -ni "$BOARD_NAMES" "board-name" '^README[.]md$' || status=1

LOCAL="scripts/leak-patterns.local"
echo "== personal scan ($LOCAL) =="
if [ -f "$LOCAL" ]; then
  PATS="$(grep -vE '^[[:space:]]*(#|$)' "$LOCAL" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | paste -sd'|' -)"
  if [ -n "$PATS" ]; then
    scan_and_report "." -ni "$PATS" "personal" || status=1
  else
    echo "(no patterns defined)"
  fi
else
  echo "SKIP: $LOCAL not found - personal-data checks disabled."
  echo "      Create it (gitignored), one regex per line: names, emails,"
  echo "      locations, host paths. One regex per line; use word boundaries."
fi

exit "$status"