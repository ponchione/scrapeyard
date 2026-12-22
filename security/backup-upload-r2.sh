#!/bin/bash
# /etc/scrapeyard/backup-upload: send one backup archive and its checksum to R2.
# Called by scrapeyard-backup as root with the archive's path. Never replaces
# an object: If-None-Match makes the store refuse a name it holds, and the
# bucket's 35-day lock refuses deletion and overwrite whatever the client
# sends (R2 answers 409 for a locked name; a store without a lock, 412). A
# refused name whose object is this file counts as sent: an upload whose
# answer was lost is refused when curl repeats it.
# Retention is the bucket's lifecycle rule (36 days), not this hook's.
#
# Its store and key are in /etc/scrapeyard/backup-store.json (root, mode 600):
#   {"endpoint": "https://<account id>.r2.cloudflarestorage.com",
#    "bucket": "<bucket>", "access_key_id": "...", "secret_access_key": "..."}
# See docs/DEPLOYMENT.md, "The first production host's store".
set -euo pipefail
archive=$1
store=/etc/scrapeyard/backup-store.json
read_store() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$store" "$1"; }
endpoint=$(read_store endpoint)
bucket=$(read_store bucket)
# s3 NAME [curl options...]: the HTTP status of a signed request for NAME.
s3() {
  local name=$1
  shift
  # The credential goes to curl on standard input, never on its command line.
  printf 'user = "%s:%s"\n' "$(read_store access_key_id)" "$(read_store secret_access_key)" |
    curl --config - --silent --show-error --output /dev/null --write-out '%{http_code}' \
      --retry 3 --retry-all-errors --retry-delay 10 --aws-sigv4 "aws:amz:auto:s3" \
      "$@" "$endpoint/$bucket/$name"
}
# holds NAME FILE: whether the store's NAME has FILE's size and MD5, which is
# the ETag of an object sent in one PUT.
holds() {
  [[ $(s3 "$1" --head --max-time 60 --write-out '%{http_code} %header{content-length} %header{etag}') == \
    "200 $(stat -c %s "$2") \"$(md5sum < "$2" | cut -d' ' -f1)\"" ]]
}
for file in "$archive" "$archive.sha256"; do
  [[ -f "$file" ]] || { echo "missing $file" >&2; exit 1; }
  name=$(basename -- "$file")
  code=$(s3 "$name" --max-time 600 -H 'If-None-Match: *' --upload-file "$file")
  case $code in
    200) echo "uploaded $name" ;;
    409|412)
      holds "$name" "$file" ||
        { echo "the store already holds another $name (HTTP $code); it is not replaced" >&2; exit 1; }
      echo "$name is already in the store, with the same bytes"
      ;;
    *) echo "upload of $name failed: HTTP $code" >&2; exit 1 ;;
  esac
done
