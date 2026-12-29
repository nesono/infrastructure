#!/usr/bin/env bash
# Work in a temporary copy so the preview regression cannot alter the checkout.
set -euo pipefail

dest=$(mktemp -d)
trap 'rm -rf "$dest"' EXIT
mkdir -p "$dest/project/roles/compose/files"
cp -R green_nesono.yml sites "$dest/project/"
cp -R roles/common roles/docker "$dest/project/roles/"
cp -R roles/compose/{tasks,defaults,handlers} "$dest/project/roles/compose/"
cp -R roles/compose/files/{validate_site.py,the.issing.link,katja.issing.link,mail.nesono.com} "$dest/project/roles/compose/files/"
cd "$dest/project"
cp -R sites/www.nesono.com/public "$dest/committed"
site_tasks() {
  ansible-playbook -i green, green_nesono.yml --list-tasks --tags "$1" |
    sed -n '/^    tasks:/,$p'
}
site_tasks the_issing_link,katja_issing_link,mail_nesono_com,www_nesono_com > "$dest/individual"
site_tasks static_sites > "$dest/grouped"
diff -u "$dest/individual" "$dest/grouped"
test "$(grep -c 'Validate staged files' "$dest/grouped")" = 4

deploy() {
  ansible-playbook -i green, -c local green_nesono.yml -e "compose_sites_root=$dest/sites" "$@"
}
www=sites/www.nesono.com
echo 'localhost:1313' > "$www/public/index.html"
deploy --tags static_sites --check
diff -qr "$dest/committed" "$www/public"
test ! -e "$dest/sites"
echo 'localhost:1313' > "$www/public/index.html"
deploy --tags static_sites
for host in the.issing.link katja.issing.link mail.nesono.com; do
  diff -qr "roles/compose/files/$host" "$dest/sites/$host/html"
done
live="$dest/sites/www.nesono.com/html"
diff -qr "$dest/committed" "$live"
python3 - "$live" <<'PYTEST'
import sys
from pathlib import Path
live = Path(sys.argv[1])
assert (live / "blog").stat().st_mode & 0o777 == 0o755
assert (live / "index.html").stat().st_mode & 0o777 == 0o644
PYTEST
deploy --tags static_sites --check | grep 'changed=0'

# A preview written after the build must not change the active release.
before=$(readlink "$live")
echo 'echo localhost:1313 > public/index.html' >> "$www/build.sh"
if deploy --tags www_nesono_com > "$dest/preview.log" 2>&1; then
  exit 1
fi
grep -Fq 'incomplete index.html' "$dest/preview.log"
test "$before" = "$(readlink "$live")"
diff -qr "$dest/committed" "$live"

# Exercise the read-only parent mount without restarting the web server.
root="$dest/sites/the.issing.link"
container=$(docker run --rm -d -v "$root:/usr/share/nginx:ro" nginx:1.29-alpine)
trap 'docker stop "$container" >/dev/null; rm -rf "$dest"' EXIT
fetch_home() {
  docker exec "$container" curl -fsS --retry 5 --retry-connrefused http://127.0.0.1/
}
fetch_home | cmp - roles/compose/files/the.issing.link/index.html
stage=$(mktemp -d "$root/.stage-XXXXXXXX")
mkdir "$stage/site"
cp "$root/html/index.html" "$root/html/favicon.svg" "$stage/site/"
echo '<!-- next release -->' >> "$stage/site/index.html"
validator=roles/compose/files/validate_site.py
if python3 "$validator" publish "$stage" the.issing.link invalid > "$dest/invalid.log" 2>&1; then
  exit 1
fi
grep -Fq 'style.css' "$dest/invalid.log"
fetch_home | cmp - roles/compose/files/the.issing.link/index.html
cp "$root/html/style.css" "$stage/site/"
digest=$(python3 "$validator" validate "$stage/site" the.issing.link)
python3 "$validator" publish "$stage" the.issing.link "$digest"
fetch_home | cmp - "$root/html/index.html"
grep -q 'next release' "$root/html/index.html"
