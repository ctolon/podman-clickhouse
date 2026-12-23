#!/usr/bin/env bash
# Creates the bucket and its retention rule. Safe to re-run.
# Signs the requests in Python: curl versions differ too much in their S3 signing (Debian 12, RHEL 9).
set -Eeuo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
set -a
# shellcheck disable=SC1091
. "$root/cluster.env"
# shellcheck disable=SC1091
. "$root/secrets.env"
set +a
exec python3 - <<'PY'
import base64, datetime, hashlib, hmac, os, sys, urllib.error, urllib.request

host, base = os.environ["S3_HOST"], "/" + os.environ["S3_BUCKET"]
access, secret = os.environ["S3_ACCESS_KEY"], os.environ["S3_SECRET_KEY"]
# 35 days covers a weekly full plus the incrementals that depend on it: the last 28 days are always restorable
RULE = (b"<LifecycleConfiguration><Rule><ID>expire-35d</ID><Status>Enabled</Status><Filter><Prefix></Prefix></Filter>"
        b"<Expiration><Days>35</Days></Expiration><AbortIncompleteMultipartUpload><DaysAfterInitiation>2</DaysAfterInitiation>"
        b"</AbortIncompleteMultipartUpload></Rule></LifecycleConfiguration>")


def sign(key, text):
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def s3(method, query="", body=b""):
    now = datetime.datetime.now(datetime.timezone.utc)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    headers = {"content-md5": base64.b64encode(hashlib.md5(body).digest()).decode(), "host": host,
               "x-amz-content-sha256": hashlib.sha256(body).hexdigest(), "x-amz-date": stamp}
    names = ";".join(sorted(headers))
    request = "\n".join([method, base, query, "".join("%s:%s\n" % (k, headers[k]) for k in sorted(headers)), names, headers["x-amz-content-sha256"]])
    scope = day + "/us-east-1/s3/aws4_request"
    key = ("AWS4" + secret).encode()
    for part in (day, "us-east-1", "s3", "aws4_request"):
        key = sign(key, part)
    text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode()).hexdigest()])
    headers["authorization"] = "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (access, scope, names, sign(key, text).hex())
    url = "%s://%s%s%s" % (os.environ["S3_SCHEME"], host, base, "?" + query if query else "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, body or None, headers, method=method), timeout=20) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except OSError as e:
        sys.exit("ERROR: %s: %s" % (url, e))


def need(result, what):
    if result[0] not in (200, 204):
        sys.exit("ERROR: %s failed, HTTP %d %s" % (what, *result))
    return result[1]


status = s3("HEAD")
if status[0] == 404:
    need(s3("PUT"), "creating the bucket")
    print("bucket created")
else:
    need(status, "reading the bucket")
    print("bucket exists")
need(s3("PUT", "lifecycle=", RULE), "setting the retention rule")
rule = need(s3("GET", "lifecycle="), "reading the retention rule")
if "<Days>35</Days>" not in rule:
    sys.exit("ERROR: unexpected retention rule: " + rule)
print("retention: 35 days")
PY
