#!/bin/sh
set -eu

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
cd "$TMP"

git init -q repo
cd repo
git config user.name "MovieHub CI"
git config user.email "moviehub-ci@example.invalid"

cat > docker-compose.yml <<'YAML'
services:
  moviehub:
    environment:
      MOVIEHUB_API_KEY: ${MOVIEHUB_API_KEY:-}
  moviehub-web:
    networks:
      npm_proxy:
        ipv4_address: 172.20.0.4
YAML
printf 'base\n' > backend.txt
git add docker-compose.yml backend.txt
git commit -qm base
BASE=$(git rev-parse HEAD)
git branch -M main

git checkout -qb remote-main
cat > docker-compose.yml <<'YAML'
services:
  moviehub:
    environment:
      MOVIEHUB_API_KEY: ${MOVIEHUB_API_KEY:-}
      TMDB_API_READ_TOKEN: ${TMDB_API_READ_TOKEN:-}
  moviehub-web:
    networks:
      npm_proxy:
        ipv4_address: 172.20.0.4
YAML
printf 'new backend\n' > backend.txt
git add docker-compose.yml backend.txt
git commit -qm 'remote main update'
TARGET=$(git rev-parse HEAD)
git update-ref refs/remotes/origin/main "$TARGET"

git checkout -q main
# Simulate the NAS's local fixed-IP override while upstream adds an unrelated
# updater environment variable to the Compose file.
cat > docker-compose.yml <<'YAML'
services:
  moviehub:
    environment:
      MOVIEHUB_API_KEY: ${MOVIEHUB_API_KEY:-}
  moviehub-web:
    networks:
      npm_proxy:
        ipv4_address: 172.20.0.44
YAML
mkdir -p backup/keep-me
printf 'preserve\n' > backup/keep-me/manifest.txt

git diff --cached --quiet HEAD -- .
git diff --quiet HEAD -- . ':(exclude)docker-compose.yml'
git merge-base --is-ancestor HEAD origin/main

git show HEAD:docker-compose.yml > base.yml
git show origin/main:docker-compose.yml > upstream.yml
git merge-file -p docker-compose.yml base.yml upstream.yml > merged.yml
grep -q 'TMDB_API_READ_TOKEN' merged.yml
grep -q '172.20.0.44' merged.yml

# Apply the same safe fast-forward procedure as the rollout script.
cp docker-compose.yml local-before-merge.yml
git checkout -- docker-compose.yml
git merge --ff-only origin/main >/dev/null
cp merged.yml docker-compose.yml
grep -q 'TMDB_API_READ_TOKEN' docker-compose.yml
grep -q '172.20.0.44' docker-compose.yml
[ "$(git rev-parse HEAD)" = "$TARGET" ]
[ -f backup/keep-me/manifest.txt ]
grep -q 'preserve' backup/keep-me/manifest.txt

# A true same-line conflict must fail closed before deployment.
printf 'same-line base\n' > conflict-base
printf 'same-line local\n' > conflict-local
printf 'same-line upstream\n' > conflict-upstream
if git merge-file -p conflict-local conflict-base conflict-upstream >/dev/null 2>&1; then
  echo "FAIL: conflicting Compose edits were accepted" >&2
  exit 1
fi

# Discard only the synthetic local override before switching to the divergent
# history fixture; the merge result has already been asserted above.
git checkout -- docker-compose.yml

# A genuinely divergent local commit must still be rejected by the ancestry guard.
git checkout -qb divergent "$BASE"
printf 'local divergent change\n' > divergent.txt
git add divergent.txt
git commit -qm divergent
if git merge-base --is-ancestor HEAD origin/main; then
  echo "FAIL: divergent history passed the fast-forward guard" >&2
  exit 1
fi
if git merge --ff-only origin/main >/dev/null 2>&1; then
  echo "FAIL: divergent history passed git merge --ff-only" >&2
  exit 1
fi

echo "PASS: non-conflicting NAS Compose overrides merge with upstream; conflicts and divergent history fail closed; backup files are preserved."
