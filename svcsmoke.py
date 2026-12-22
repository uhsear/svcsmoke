#!/usr/bin/env python
"""Sample each ArcGIS Server service instance repeatedly and pass it only on features or image bytes.

A service can read STARTED while every exportImage call fails. A single sweep
asks one instance, so a fault that sits on 2 of 8 instances is missed on the
sweep, and eight rounds of the same sweep still miss it 10 percent of the time.
This tool states that miss probability, refuses to call a run healthy when the
rounds are too few to support the claim, and counts a probe as passed only when
the body holds a feature or the bytes of an image. An HTTP status of 200 never
passes a probe by itself, and a status other than 200 fails a probe whose body
is good. A map service whose capabilities leave out Data cannot be
queried, so its export is probed for image bytes and each layer is asked to
describe itself. A map service that lists Map and Data is queried and exported. A layer that fails to load fails the service, whichever probe
finds it.

    python svcsmoke.py --self-test
    python svcsmoke.py URL [URL ...]
    python svcsmoke.py URL --faulty 2/8 --max-miss 0.01
    python svcsmoke.py URL --rounds 8
    python svcsmoke.py URL --layers 0,3
    python svcsmoke.py URL --layer-resources
    python svcsmoke.py URL --also count,identify --blank --max-seconds 10
    python svcsmoke.py URL --out report.csv --apply
    python svcsmoke.py --walk SITE/rest/services --baseline site.json
    python svcsmoke.py --tiers tiers.txt --before app --wait 600

URL is a MapServer, FeatureServer or ImageServer URL, or a GeocodeServer URL
with --geocode. --walk reads every folder of a services directory instead. With
--baseline a layer or service that the saved file has and the server does not
fails the run, because the layers that are left all pass. Give one URL per machine
(or per address) that you want sampled. The token, if the service needs one, is
read from the environment variable SVCSMOKE_TOKEN and is sent in the
X-Esri-Authorization header, never in a URL. Redirects are never followed.

The ordered-restart gate: --tiers names a file with one tier per line, in
dependency order, and --before names the tier you are about to restart. The
gate opens (exit 0) only when every earlier tier passes. --wait polls until it
does. This tool restarts nothing and writes nothing without --apply.

Exit codes: 0 every probe passed and the rounds support the miss probability,
1 at least one probe failed, 2 a file could not be read or written, 3 nothing
failed but too few rounds ran to call the service healthy, 4 nothing was
probed, 5 the gate was still closed when --wait ran out, 64 usage error, 70 an
unexpected crash, which is never a finding.
"""

from __future__ import print_function

import argparse
import contextlib
import csv
import gzip
import http.client
import http.server
import importlib.util
import io
import json
import math
import os
import random
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zlib

# =============================================================================
# CONFIGURATION. Deliberately not flags. Change here, not at the call site.
# =============================================================================

# The smallest fraction of instances carrying a fault that the sampling must be
# able to catch, as K/M. 1/4 is the 2-of-8 case this tool exists for. A smaller
# fraction needs more rounds: the number is printed, not hidden.
DEFAULT_FAULTY = "1/4"

# The largest probability of a clean run when that fraction of instances is
# faulty. 0.01 means one run in a hundred would miss it.
DEFAULT_MAX_MISS = 0.01

# Seconds to wait for one response before the probe counts as failed.
DEFAULT_TIMEOUT = 30.0

# An image service export smaller than this is treated as blank. This is a
# heuristic and a guess, not a rule: measure an export of your own imagery
# before trusting it, and lower it with --min-image-bytes if a real tile is
# smaller. A map export is not held to it: a sparse view draws a valid blank.
DEFAULT_MIN_IMAGE_BYTES = 1000

# One exportImage request is square and this many pixels on a side. 400 is the
# documented default size.
IMAGE_SIDE = 400

# The detail view covers 1/DETAIL_DIVISOR of the service extent's width, around
# its centre, so a fault that appears only at a fine scale is sampled too.
DETAIL_DIVISOR = 100

# A response body larger than this fails the probe, so that a layer which
# ignores resultRecordCount cannot fill memory.
MAX_BODY = 16 * 1024 * 1024

# The most requests one run may send. A plan above it is refused before any
# sampling starts, so the tool cannot flood a production server by accident.
DEFAULT_MAX_REQUESTS = 2000

# Seconds between polls when --wait is given.
DEFAULT_INTERVAL = 10.0

# The largest value --timeout, --wait and --interval accept, in seconds. A
# larger or non-finite number overflows a socket timeout or never ends.
MAX_SECONDS = 86400.0

# The environment variable the token is read from. Never a flag, because a
# flag shows in the process list and in shell history.
TOKEN_ENV = "SVCSMOKE_TOKEN"

# =============================================================================
# End of CONFIGURATION.
# =============================================================================

MAP_SERVER = "MapServer"
FEATURE_SERVER = "FeatureServer"
IMAGE_SERVER = "ImageServer"
GEOCODE_SERVER = "GeocodeServer"
SERVICE_KINDS = (MAP_SERVER, FEATURE_SERVER, IMAGE_SERVER)

# What one probe can come to. OK is the only pass.
OK = "OK"
TRANSPORT = "TRANSPORT"        # no HTTP response, or a body cut short
REDIRECT = "REDIRECT"          # a 3xx. Never followed: it would carry the token
TOO_LARGE = "TOO_LARGE"        # body over MAX_BODY
NOT_JSON = "NOT_JSON"          # an HTML page, a login form, a cut-off body
SERVER_ERROR = "SERVER_ERROR"  # a JSON body with an error property
NO_FEATURES = "NO_FEATURES"    # JSON, no error, and no feature in it
BAD_LAYER = "BAD_LAYER"        # a layer resource that names no layer, or another
NOT_IMAGE = "NOT_IMAGE"        # not an image content type or not image bytes
SMALL_IMAGE = "SMALL_IMAGE"    # image bytes, fewer than the minimum
HTTP_STATUS = "HTTP_STATUS"    # evidence in the body, but the status is not 200
SLOW = "SLOW"                  # the whole reply took longer than --max-seconds
BLANK = "BLANK"                # an export whose pixels are all the same
NO_COUNT = "NO_COUNT"          # a count query with no count above zero in it
NO_RESULTS = "NO_RESULTS"      # an identify reply with no results array
NO_CANDIDATE = "NO_CANDIDATE"  # a geocode reply with no candidate
NOT_A_SITE = "NOT_A_SITE"      # --walk read JSON that lists no services
LOST = "LOST"                  # the baseline has it and the server does not
NO_BASELINE = "NO_BASELINE"    # the baseline does not name this service

# A target's verdict, and the order in which one run reports them.
PASS = "PASS"
FAIL = "FAIL"
UNDERSAMPLED = "UNDERSAMPLED"
NOTHING = "NOTHING"

# The first bytes of the formats exportImage can return as an image.
IMAGE_SIGNATURES = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"BM",
    b"II*\x00",
    b"MM\x00*",
)

LOOPBACK = ("localhost", "127.0.0.1", "::1")

_TITLE = re.compile(r"<title[^>]*>\s*(.*?)\s*</title>", re.I | re.S)
_URL_START = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_FAULTY = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")
_TOKEN_PARAM = re.compile(r"(?i)(token=)[^&\s\"']+")
_TOKEN_PARAM_BYTES = re.compile(rb"(?i)(token=)[^&\s\"']+")

# The columns --out writes: one row per probe, or one row for a target that
# could not be probed.
OUT_COLUMNS = ("tier", "target", "verdict", "probe", "requests", "failed",
               "kinds", "first_failure")


# ----------------------------------------------------------------- pure core

def check_fraction(fraction):
    """The share of instances that carry a fault. Above 0 and at most 1."""
    if not 0.0 < fraction <= 1.0:
        raise ValueError("the faulty fraction must be above 0 and at most 1, "
                         "not %r" % (fraction,))


def parse_faulty(text):
    """'2/8' -> 0.25. The smallest faulty share of instances to be caught."""
    match = _FAULTY.match(text or "")
    if not match:
        raise ValueError("--faulty must look like 2/8 (faulty instances over "
                         "all instances)")
    faulty, total = int(match.group(1)), int(match.group(2))
    if total < 1 or total > 10000 or faulty < 1 or faulty > total:
        raise ValueError("--faulty needs 1 <= K <= M <= 10000")
    return faulty / float(total)


def miss_probability(fraction, rounds):
    """The chance that `rounds` requests all land on a healthy instance.

    Each request is taken to land on a uniformly random instance, independent
    of the one before. Under that model a fraction f of faulty instances is
    missed by n requests with probability (1 - f) ** n. Esri documents no rule
    for how a request is assigned to an instance, so the model is an
    assumption. A round-robin dispatcher would do better, a sticky one worse.
    """
    check_fraction(fraction)
    if rounds < 0:
        raise ValueError("rounds cannot be negative")
    return (1.0 - fraction) ** rounds


def rounds_needed(fraction, max_miss):
    """The fewest rounds whose miss probability is at most max_miss."""
    check_fraction(fraction)
    if not 0.0 < max_miss < 1.0:
        raise ValueError("the miss limit must be above 0 and below 1, not %r"
                         % (max_miss,))
    if fraction == 1.0:
        return 1
    estimate = math.log(max_miss) / math.log(1.0 - fraction)
    # Start one below the estimate and walk up, so float error at an exact
    # boundary (0.5 ** 3 == 0.125) can neither add a round nor drop one.
    rounds = max(1, int(math.ceil(estimate)) - 1)
    while miss_probability(fraction, rounds) > max_miss:
        rounds += 1
    return rounds


def tidy(text, limit=100):
    """One printable ASCII line: server text may hold anything."""
    text = re.sub(r"\s+", " ", text or "").strip()
    text = "".join(c if 32 <= ord(c) < 127 else "?" for c in text)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def scrub(text, token):
    """Text safe to print: no token value and no token= parameter."""
    # The value goes first: a token that holds a quote or an ampersand would
    # otherwise be cut at that character by the token= pattern.
    if token:
        text = text.replace(token, "[token]")
    return _TOKEN_PARAM.sub(r"\1[token]", text)


def token_forms(token):
    """The token as typed, then as a JSON string writes it, with and without
    an escaped slash, or with every character as a unicode escape. A body
    that is cut off or is not JSON is scrubbed as
    bytes, so every form a server may echo is listed here, longest first."""
    if not token:
        return []
    escaped = json.dumps(token)[1:-1]
    forms = set([token, escaped, token.replace("/", "\\/"),
                 escaped.replace("/", "\\/")])
    for digits in ("%04x", "%04X"):
        forms.add("".join("\\u" + digits % ord(c) for c in token))
    return sorted(forms, key=len, reverse=True)


def scrub_body(body, token):
    """A reply body safe to quote: no token value and no token= parameter.

    This runs on the whole body before any text is cut to a length. A token
    longer than the cut would otherwise survive as a prefix.
    """
    for form in token_forms(token):
        body = body.replace(form.encode("ascii"), b"[token]")
    return _TOKEN_PARAM_BYTES.sub(rb"\1[token]", body)


def describe_body(body):
    """What a body that is not the expected thing looks like, in a line."""
    text = body[:4096].decode("utf-8", "replace")
    title = _TITLE.search(text)
    if title:
        return "page titled '%s'" % tidy(title.group(1), 80)
    return "body starts '%s'" % tidy(text, 60)


def parse_json(body):
    """(document, None) for a JSON object, else (None, (kind, detail))."""
    try:
        doc = json.loads(body.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return None, (NOT_JSON, "not JSON, " + describe_body(body))
    if not isinstance(doc, dict):
        return None, (NOT_JSON, "JSON that is not an object")
    return doc, None


def error_text(doc, token=None):
    """The message of a REST error property, or a stand-in.

    The token is scrubbed from the decoded text before the text is cut. A
    body that writes the token with JSON escapes passes the scrub of the raw
    bytes, and a cut made first would leave a prefix of it.
    """
    error = doc.get("error")
    if isinstance(error, dict) and error.get("message"):
        return "error property: %s (code %s)" % (
            tidy(scrub(str(error["message"]), token), 80),
            tidy(scrub(str(error.get("code")), token), 12))
    return "error property: %s" % tidy(scrub(str(error), token), 80)


def classify_features(body, token=None):
    """A feature query body -> (kind, detail). OK only when it holds a feature."""
    doc, failure = parse_json(body)
    if failure:
        return failure
    if "error" in doc:
        return SERVER_ERROR, error_text(doc, token)
    features = doc.get("features")
    if not isinstance(features, list):
        return NO_FEATURES, "JSON with no features array"
    if not features:
        return NO_FEATURES, ("features array is empty (leave a layer that is "
                              "meant to be empty out with --layers)")
    return OK, ""


def classify_layer(body, layer_id, token=None):
    """A layer resource body -> (kind, detail). OK only when it names the layer.

    A layer that cannot load answers with an error property or with a page, or
    describes no layer at all. Esri documents the id property of the layer
    resource and says nothing about what an invalid layer returns, so any
    answer that is not this layer's own description fails.
    """
    doc, failure = parse_json(body)
    if failure:
        return failure
    if "error" in doc:
        return SERVER_ERROR, error_text(doc, token)
    if not _is_int(doc.get("id")) or doc["id"] != layer_id:
        return BAD_LAYER, "resource of layer %d has id %s" % (
            layer_id, tidy(scrub(str(doc.get("id")), token), 20))
    return OK, ""


def classify_image(ctype, body, min_bytes):
    """An export body -> (kind, detail). OK only for image bytes of some size."""
    if not (ctype or "").lower().startswith("image/"):
        return NOT_IMAGE, "content type '%s', %s" % (tidy(ctype, 40),
                                                      describe_body(body))
    if not any(body.startswith(sig) for sig in IMAGE_SIGNATURES):
        return NOT_IMAGE, "image content type, %s" % describe_body(body)
    if len(body) < min_bytes:
        return SMALL_IMAGE, "%d bytes, under the %d byte minimum" % (
            len(body), min_bytes)
    return OK, ""


def classify_also(body, wanted, token=None):
    """A count, identify or geocode body -> (kind, detail).

    A count and a candidate must be there. Identify at one point can hit
    nothing on a healthy service, so an empty results array passes it.
    """
    doc, failure = parse_json(body)
    if failure:
        return failure
    if "error" in doc:
        return SERVER_ERROR, error_text(doc, token)
    if wanted == "count":
        if _is_int(doc.get("count")) and doc["count"] > 0:
            return OK, ""
        return NO_COUNT, "no count above zero"
    key, kind = (("results", NO_RESULTS) if wanted == "identify"
                 else ("candidates", NO_CANDIDATE))
    if not isinstance(doc.get(key), list):
        return kind, "JSON with no %s array" % key
    if wanted == "geocode" and not doc[key]:
        return kind, "no candidate for the --geocode address"
    return OK, ""


def png_is_blank(body):
    """True when every pixel of a PNG is the same or fully transparent.

    ValueError when the image cannot be decoded here: it is not a PNG, it is
    interlaced, or its pixel data is damaged. It stops at the first pixel that
    differs, so a drawn image costs one row or a few.
    """
    if not body.startswith(IMAGE_SIGNATURES[0]):
        raise ValueError("it is not a PNG")
    at, head, data, clear = 8, None, [], b""
    while at + 8 <= len(body):
        size, name = struct.unpack(">I4s", body[at:at + 8])
        chunk = body[at + 8:at + 8 + size]
        if name == b"IHDR" and len(chunk) == 13:
            head = struct.unpack(">IIBBBBB", chunk)
        elif name == b"tRNS":
            clear = chunk
        elif name == b"IDAT":
            data.append(chunk)
        at += size + 12
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(head[3]) if head else None
    if not channels or head[6] or head[2] not in (1, 2, 4, 8, 16) \
            or not head[0] or not head[1]:
        raise ValueError("its header is damaged or it is interlaced")
    width, height, depth, colour = head[:4]
    stride = (width * channels * depth + 7) // 8
    size = (stride + 1) * height
    if size > MAX_BODY:
        raise ValueError("it is too large to decode")
    try:
        raw = zlib.decompressobj().decompress(b"".join(data), size)
    except zlib.error:
        raise ValueError("its pixel data is damaged")
    if len(raw) != size:
        raise ValueError("its pixel data is cut short")
    step = max(1, channels * depth // 8)
    above, seen = bytearray(stride), set()
    for start in range(0, size, stride + 1):
        row = _unfilter(raw[start], bytearray(raw[start + 1:start + 1 + stride]),
                        above, step)
        if depth < 8:
            pixels = [(row[i * depth // 8] >> (8 - depth - i * depth % 8))
                      & ((1 << depth) - 1) for i in range(width)]
            pixels = set(bytes([p]) for p in pixels)
        else:
            pixels = set(bytes(row[i:i + step])
                         for i in range(0, stride, step))
        seen.update(_shown(p, colour, depth, clear) for p in pixels)
        if len(seen) > 1:
            return False
        above = row
    return True


def _shown(pixel, colour, depth, clear):
    """A pixel as the eye sees it: None for any fully transparent one."""
    if colour in (4, 6):
        alpha = pixel[-(depth // 8):]
        return pixel if any(alpha) else None
    if colour == 3:
        return None if clear[pixel[0]:pixel[0] + 1] == b"\0" else pixel
    # Grey and RGB name one transparent colour, in two bytes for each channel.
    wide = pixel if depth == 16 else b"".join(b"\0" + bytes([b])
                                              for b in pixel)
    return None if clear and wide == clear else pixel


def _unfilter(method, row, above, step):
    """Undo one PNG row filter in place, as the PNG specification defines it."""
    if method > 4:
        raise ValueError("its pixel data is damaged")
    for i in range(len(row)) if method else ():
        left = row[i - step] if i >= step else 0
        up = above[i]
        if method == 1:
            guess = left
        elif method == 2:
            guess = up
        elif method == 3:
            guess = (left + up) // 2
        else:
            corner = above[i - step] if i >= step else 0
            near = left + up - corner
            guess = min((left, up, corner), key=lambda v: abs(near - v))
        row[i] = (row[i] + guess) & 255
    return row


def layers_in(doc):
    """[(id, name)] of the layers and tables a service root lists."""
    found = []
    for key in ("layers", "tables"):
        entries = doc.get(key)
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict) and _is_int(entry.get("id")):
                found.append([entry["id"], str(entry.get("name"))])
    return found


def lost_layers(saved, doc, token=None):
    """None, or a root failure that names each saved layer the root lacks.

    A layer whose id now carries another name is lost too: every request that
    was written for that id reads the wrong data.
    """
    now = dict(layers_in(doc))
    lost = []
    for number, name in saved:
        if number not in now:
            lost.append("layer %d '%s' is gone" % (number, name))
        elif now[number] != name:
            lost.append("layer %d was '%s' and is '%s'"
                        % (number, name, now[number]))
    if not lost:
        return None
    text = "%d of %d saved layer(s): %s" % (len(lost), len(saved),
                                            "; ".join(lost))
    return LOST, tidy(scrub(text, token), 300), None


class Reply(object):
    """One HTTP exchange, or the reason there was none."""

    def __init__(self, status, ctype, body, error=None, detail=""):
        self.status = status
        self.ctype = ctype
        self.body = body
        self.error = error
        self.detail = detail


def judge(service_kind, reply, min_bytes, token, resource_of=None, also=None,
          blank=False):
    """A reply -> (kind, detail, status).

    The body must hold the evidence: a feature, or image bytes. Esri says a
    status of 200 means the request was processed and any other status is a
    problem, so a good body under another status fails too. The status alone
    never passes a probe. With resource_of, the reply is a layer resource and
    must describe that layer. With also, it answers that operation. With blank,
    an export must also show more than one colour.
    """
    body = scrub_body(reply.body, token)
    if reply.error:
        kind, detail = reply.error, reply.detail
    elif resource_of is not None:
        kind, detail = classify_layer(body, resource_of, token)
    elif also:
        kind, detail = classify_also(body, also, token)
    elif service_kind == IMAGE_SERVER:
        # The content type is quoted in the detail, so scrub it before the cut.
        kind, detail = classify_image(scrub(reply.ctype or "", token), body,
                                      min_bytes)
        if kind == OK and blank:
            try:
                if png_is_blank(reply.body):
                    kind, detail = BLANK, "every pixel is the same"
            except ValueError as exc:
                kind, detail = NOT_IMAGE, "cannot look for a blank: %s" % exc
    else:
        kind, detail = classify_features(body, token)
    if kind == OK and reply.status != 200:
        kind, detail = HTTP_STATUS, "HTTP %d with a good body" % reply.status
    return kind, tidy(scrub(detail, token), 120), reply.status


def judge_root(reply, token):
    """A service root reply -> (document, None) or (None, (kind, detail, status))."""
    if reply.error:
        return None, (reply.error, tidy(scrub(reply.detail, token), 120),
                      reply.status)
    doc, failure = parse_json(scrub_body(reply.body, token))
    if failure:
        return None, (failure[0], scrub(failure[1], token), reply.status)
    if "error" in doc:
        return None, (SERVER_ERROR, error_text(doc, token),
                      reply.status)
    if reply.status != 200:
        return None, (HTTP_STATUS, "HTTP %d with a good body" % reply.status,
                      reply.status)
    return doc, None


class Target(object):
    """One service URL to sample, and the tier it belongs to if any."""

    def __init__(self, url, kind, tier=None):
        self.url = url
        self.kind = kind
        self.tier = tier


def check_target(url, token, kinds=SERVICE_KINDS):
    """A service URL -> (url without a trailing slash, kind). ValueError if unusable.

    With no kinds it is the services directory that --walk reads.

    Refuses anything that would put a credential where it can leak: a user
    name or password in the URL, a query string, or a token sent over plain
    HTTP to a host that is not this machine.
    """
    url = url.strip()
    # No message below quotes a URL that holds a password. A URL typed without
    # a scheme (user:pass@host/...) has no user name for urlsplit to find, so
    # any "@" keeps the URL out of the message. A value with no scheme is not
    # quoted either: it may be a secret typed in the wrong place.
    shown = tidy(scrub(url, token), 60) if (
        "@" not in url and _URL_START.match(url)) else "the value"
    if not all(33 <= ord(c) < 127 for c in url):
        raise ValueError("a URL may hold only printable ASCII characters and "
                         "no spaces. Percent-encode anything else")
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password:
        raise ValueError("a URL may not carry a user name or password; put "
                         "the token in %s" % TOKEN_ENV)
    if parts.query or parts.fragment or "?" in url or "#" in url:
        raise ValueError("a URL may not carry a query string or fragment, so "
                         "a token cannot ride in one. Put it in %s"
                         % TOKEN_ENV)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("%s is not an http or https URL" % shown)
    try:
        parts.port
    except ValueError:
        # urllib quotes the port text, which may be a secret typed here.
        raise ValueError("the port in a URL must be a number from 0 to 65535")
    kind = parts.path.rstrip("/").rsplit("/", 1)[-1]
    if kinds and kind not in kinds:
        raise ValueError("%s does not end in %s" % (shown, ", ".join(kinds)))
    if token and parts.scheme == "http" and parts.hostname not in LOOPBACK:
        raise ValueError("%s is plain http and %s is set. The token would "
                         "cross the network in the clear" % (shown, TOKEN_ENV))
    return url.rstrip("/"), kind


class Probe(object):
    """One request shape: a layer query, a layer resource, or an export view.

    A view is asked of `endpoint`: exportImage on an image service, export on
    a map service that cannot be queried.
    """

    def __init__(self, name, layer=None, bbox=None, wkid=None,
                 endpoint="exportImage", resource=False, also=None,
                 text=None, blank=False):
        self.name = name
        self.layer = layer
        self.resource = resource
        self.bbox = bbox
        self.wkid = wkid
        self.endpoint = endpoint
        self.also = also    # count, identify or geocode
        self.text = text    # (parameter name, address) for geocode
        self.blank = blank  # ask for a PNG and fail one flat colour


def pick_layers(doc, wanted):
    """The layer ids to query. Group layers hold no rows and are left out."""
    if wanted:
        return list(wanted)
    entries = doc.get("layers")
    if not isinstance(entries, list):
        return []
    ids = []
    for entry in entries:
        if not isinstance(entry, dict) or not _is_int(entry.get("id")):
            continue
        # A repeated id would be probed twice and double its requests.
        if entry.get("subLayerIds") or entry["id"] in ids:
            continue
        ids.append(entry["id"])
    return ids


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def views_from_root(doc, endpoint="exportImage"):
    """(views, reason) from a service root: the whole extent, then a detail."""
    extent = doc.get("extent")
    if not isinstance(extent, dict):
        extent = doc.get("fullExtent")
    if not isinstance(extent, dict):
        return [], "the service root has no extent"
    ref = extent.get("spatialReference")
    if not isinstance(ref, dict):
        ref = doc.get("spatialReference")
    wkid = None
    if isinstance(ref, dict):
        wkid = ref.get("wkid") or ref.get("latestWkid")
    if not _is_int(wkid):
        return [], "the extent has no well-known spatial reference id"
    corners = [extent.get(k) for k in ("xmin", "ymin", "xmax", "ymax")]
    if not all(_number(c) for c in corners):
        return [], "the extent has no usable corners"
    xmin, ymin, xmax, ymax = corners
    if xmax <= xmin or ymax <= ymin:
        return [], "the extent is empty"
    cx, cy = (xmin + xmax) / 2.0, (ymin + ymax) / 2.0
    half = max(xmax - xmin, ymax - ymin) / 2.0
    views = []
    for name, reach in (("overview", half), ("detail", half / DETAIL_DIVISOR)):
        views.append(Probe("view " + name, bbox=(cx - reach, cy - reach,
                                                 cx + reach, cy + reach),
                           wkid=wkid, endpoint=endpoint))
    return views, ""


def can_query(doc):
    """False for a map service whose capabilities leave out Data.

    Esri lists Data as the capability a layer query requires and Map as the
    one a map export requires. With no capabilities string the layers are
    queried, as before. Other servers list a map service as "Map,Query", so
    a missing Data only moves the probe to an export when the root also gives
    an extent to draw.
    """
    capabilities = doc.get("capabilities")
    if not isinstance(capabilities, str):
        return True
    return "data" in [c.strip().lower() for c in capabilities.split(",")]


def can_export(doc):
    """True for a map service whose capabilities string lists Map.

    Esri names Map as the capability Export Map requires. A service that
    lists Data and Map is queried and exported. With no capabilities string
    nothing says export works, so the layers alone are probed.
    """
    capabilities = doc.get("capabilities")
    if not isinstance(capabilities, str):
        return False
    return "map" in [c.strip().lower() for c in capabilities.split(",")]


def resource_probes(ids):
    return [Probe("layer %d resource" % i, layer=i, resource=True)
            for i in ids]


def described_only(doc):
    """The ids of root layers that name a type other than Feature Layer.

    Esri's Map Service page shows type and geometryType on each root layers
    entry, with the value Feature Layer. Other types are not shown there. A
    layer that does not say it is a feature layer is not known to answer a
    query, such as a raster layer, so it is read through its own resource.
    """
    entries = doc.get("layers")
    if not isinstance(entries, list):
        return set()
    return set(e["id"] for e in entries
               if isinstance(e, dict) and _is_int(e.get("id"))
               and isinstance(e.get("type"), str)
               and e["type"].strip().lower() != "feature layer")


def geocode_plan(doc, address):
    """(probes, reason) for a locator: one address, in its single-line field."""
    field = doc.get("singleLineAddressField")
    name = field.get("name") if isinstance(field, dict) else None
    if not isinstance(name, str) or not name:
        return [], "the locator root names no singleLineAddressField"
    return [Probe("geocode", also="geocode", text=(name, address))], ""


def add_operations(plan, doc, also, blank):
    """Add the --also probes to a plan, and mark the view --blank looks at.

    A count goes to each layer the plan queries. Identify is one request at
    the centre of the map. Only the overview is held to --blank, because the
    detail view of a healthy service can fall where nothing is drawn.
    """
    plan = list(plan)
    if "count" in also:
        plan += [Probe(p.name + " count", layer=p.layer, also="count")
                 for p in plan if p.layer is not None and not p.resource]
    if "identify" in also:
        views = views_from_root(doc, "identify")[0]
        if views:
            views[0].name, views[0].also = "identify", "identify"
            plan.append(views[0])
    for probe in plan:
        probe.blank = blank and probe.name == "view overview"
    return plan


def build_plan(service_kind, doc, wanted, resources=False, skipped=()):
    """(probes, reason). An empty plan carries the reason nothing can be probed.

    A layer resource probe asks for the layer's own description. A map
    service that cannot be queried gets one for each layer next to its two
    export views, because an export alone cannot see a layer that failed to
    load. With `resources`, every other layer is read before it is queried. A
    map service that lists Map and Data is queried and exported.
    """
    if service_kind == IMAGE_SERVER:
        return views_from_root(doc)
    ids = [i for i in pick_layers(doc, wanted) if i not in skipped]
    by_resource = described_only(doc)
    # A map service whose layers cannot all be queried is also exported, or a
    # description alone would pass it. With no extent to draw there is nothing
    # to export, and the layers are queried as for any other map service.
    if service_kind == MAP_SERVER and (not can_query(doc) or (
            ids and all(i in by_resource for i in ids))):
        views, _ = views_from_root(doc, "export")
        if views:
            return views + resource_probes(ids), ""
    if not ids:
        return [], "the service lists no layer to query"
    probes = []
    for i in ids:
        if resources or i in by_resource:
            probes += resource_probes([i])
        if i not in by_resource:
            probes.append(Probe("layer %d" % i, layer=i))
    if all(p.resource for p in probes):
        return [], ("no layer is known to return a feature and the service "
                    "root has no extent to export, so a layer description "
                    "alone would pass it")
    # A queried map service that can also draw is exported too, because a
    # layer query passes on an instance whose export fails.
    if service_kind == MAP_SERVER and can_export(doc):
        probes += views_from_root(doc, "export")[0]
    return probes, ""


def probe_url(base, probe, nonce=None):
    """The request for one probe. `nonce` varies the URL for each round."""
    if probe.resource:
        url = "%s/%d" % (base, probe.layer)
        params = [("f", "json")]
    elif probe.also == "count":
        url = "%s/%d/query" % (base, probe.layer)
        params = [("where", "1=1"), ("returnCountOnly", "true"), ("f", "json")]
    elif probe.also == "geocode":
        url = base + "/findAddressCandidates"
        params = [probe.text, ("maxLocations", "1"), ("f", "json")]
    elif probe.also == "identify":
        url = base + "/identify"
        box = probe.bbox
        params = [("geometry", "%.6f,%.6f" % ((box[0] + box[2]) / 2.0,
                                              (box[1] + box[3]) / 2.0)),
                  ("geometryType", "esriGeometryPoint"),
                  ("sr", str(probe.wkid)), ("layers", "all"),
                  ("tolerance", "5"), ("mapExtent", "%.6f,%.6f,%.6f,%.6f" % box),
                  ("imageDisplay", "%d,%d,96" % (IMAGE_SIDE, IMAGE_SIDE)),
                  ("returnGeometry", "false"), ("f", "json")]
    elif probe.layer is not None:
        url = "%s/%d/query" % (base, probe.layer)
        params = [("where", "1=1"), ("outFields", "*"),
                  ("returnGeometry", "false"), ("resultRecordCount", "1"),
                  ("f", "json")]
    else:
        url = base + "/" + probe.endpoint
        # jpgpng is an exportImage format. Export Map has png.
        fmt = "jpgpng" if (probe.endpoint == "exportImage"
                           and not probe.blank) else "png"
        params = [("bbox", "%.6f,%.6f,%.6f,%.6f" % probe.bbox),
                  ("bboxSR", str(probe.wkid)), ("imageSR", str(probe.wkid)),
                  ("size", "%d,%d" % (IMAGE_SIDE, IMAGE_SIDE)),
                  ("format", fmt), ("f", "image")]
    if nonce is not None:
        params.append(("_svcsmoke", str(nonce)))
    return url + "?" + urllib.parse.urlencode(params)


class ProbeStat(object):
    """How one probe fared over the rounds."""

    def __init__(self, name):
        self.name = name
        self.requests = 0
        self.failed = 0
        self.kinds = {}
        self.first = None

    def add(self, outcome):
        self.requests += 1
        if outcome[0] != OK:
            self.failed += 1
            self.kinds[outcome[0]] = self.kinds.get(outcome[0], 0) + 1
            if self.first is None:
                self.first = outcome


class TargetResult(object):
    """What sampling one target found."""

    def __init__(self, target):
        self.target = target
        self.unmet = []       # what --also or --blank asked for and got no probe
        self.layers = []      # what --save-baseline writes for this service
        self.root = None      # (kind, detail, status) when the root failed
        self.reason = ""      # why nothing could be probed
        self.plan = []
        self.stats = []
        self.requests = 0
        self.verdict = None


def target_verdict(result, rounds, needed):
    """FAIL, NOTHING, UNDERSAMPLED or PASS, in that order of precedence."""
    if result.root or any(s.failed for s in result.stats):
        return FAIL
    if not result.plan:
        return NOTHING
    if rounds < needed:
        return UNDERSAMPLED
    return PASS


def exit_code(results):
    """The worst verdict decides: FAIL 1, NOTHING 4, UNDERSAMPLED 3, else 0."""
    verdicts = [r.verdict for r in results]
    if not verdicts:
        return 4
    if FAIL in verdicts:
        return 1
    if NOTHING in verdicts:
        return 4
    if UNDERSAMPLED in verdicts:
        return 3
    return 0


def parse_tiers(text):
    """Tier file text -> [(name, [urls])], in the order written.

    One tier per line as 'name: url url'. Blank lines and lines starting with
    '#' are skipped. Earlier lines are the tiers that later lines depend on.
    """
    tiers = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, rest = line.partition(":")
        name, urls = name.strip(), rest.split()
        # Splitting on the first colon is safe: a name has none, a URL does.
        if not sep or not name or not urls or re.search(r"\s", name):
            raise ValueError("tiers line %d must look like 'name: url url'"
                             % number)
        if name in [t[0] for t in tiers]:
            raise ValueError("tiers line %d repeats the tier name '%s'"
                             % (number, name))
        tiers.append((name, urls))
    if not tiers:
        raise ValueError("the tiers file names no tier")
    return tiers


def tiers_before(tiers, name):
    """The tiers that must be healthy before `name` may restart."""
    names = [t[0] for t in tiers]
    if name not in names:
        raise ValueError("no tier has that name. The file has: %s"
                         % ", ".join(names))
    index = names.index(name)
    if index == 0:
        raise ValueError("tier '%s' is the first, so no tier comes before "
                         "it and the gate would open without checking "
                         "anything" % name)
    return tiers[:index]


def run_gate(survey, wait, interval, clock, sleep, say):
    """Call survey() until it passes or `wait` seconds run out.

    Returns (results, code). With wait 0 there is one look and the code is the
    survey's own. With a wait that ran out the code is 5.
    """
    deadline = clock() + wait
    attempt = 0
    while True:
        attempt += 1
        results = survey()
        code = exit_code(results)
        if code == 0:
            return results, 0
        if wait <= 0 or clock() + interval > deadline:
            return results, (code if wait <= 0 else 5)
        say("gate closed on attempt %d (exit %d). Trying again in %g s."
            % (attempt, code, interval))
        sleep(interval)


def describe(results, context):
    """The report as lines. `context` carries the rounds and the miss maths."""
    rounds, fraction = context["rounds"], context["fraction"]
    limit, needed = context["max_miss"], context["needed"]
    miss = miss_probability(fraction, rounds)
    lines = ["svcsmoke: %d target(s), %d round(s) per probe%s"
             % (len(results), rounds, context["rounds_note"])]
    lines.append("sampling: %d round(s) miss a fault on %s of the instances "
                 "with probability %.4f (limit %.4f), if each request lands "
                 "on a random instance" % (rounds, context["faulty"], miss,
                                           limit))
    for number, result in enumerate(results, 1):
        tier = "" if result.target.tier is None else (
            "[%s] " % result.target.tier)
        lines.append("%d. %-12s %s%s  %d probe(s), %d request(s)" % (
            number, result.verdict, tier, result.target.url,
            len(result.plan), result.requests))
        if result.root:
            lines.append("     root: %s, %s%s" % (
                result.root[0], result.root[1], status_note(result.root[2], result.root[0])))
        elif not result.plan:
            lines.append("     nothing probed: %s" % result.reason)
        if result.unmet:
            lines.append("     NOT PROBED: %s. This service lists no layer to "
                         "query, no Map capability or no extent for it."
                         % ", ".join(result.unmet))
        for stat in result.stats:
            if stat.failed:
                kinds = ", ".join("%s x%d" % (k, v)
                                  for k, v in sorted(stat.kinds.items()))
                lines.append("     %s: %d of %d failed (%.1f%%): %s. First: "
                             "%s%s" % (stat.name, stat.failed, stat.requests,
                                       100.0 * stat.failed / stat.requests,
                                       kinds, stat.first[1],
                                       status_note(stat.first[2], stat.first[0])))
    lines.append("")
    verdicts = [r.verdict for r in results]
    if FAIL in verdicts:
        lines.append("VERDICT: FAILED. %d target(s) returned no feature, no "
                     "image or an invalid layer on at least one request, or "
                     "lost a layer. They are not healthy, whatever their state says." % verdicts.count(FAIL))
    elif NOTHING in verdicts or not results:
        lines.append("VERDICT: NOTHING PROBED. At least one target had no "
                     "layer or view to ask, so a clean exit would mean "
                     "nothing.")
    elif UNDERSAMPLED in verdicts:
        lines.append("VERDICT: UNDERSAMPLED. Every request passed, but %d "
                     "round(s) leave a %.4f chance of missing a fault on %s "
                     "of the instances, over the limit of %.4f. Run at least "
                     "%d." % (rounds, miss, context["faulty"], limit, needed))
    else:
        lines.append("VERDICT: PASS. Every probe returned a feature, image "
                     "bytes or a valid layer description on all %d round(s). "
                     "That bounds the chance of "
                     "missing a fault on %s of the instances at %.4f. It says "
                     "nothing about a smaller share." % (rounds,
                                                         context["faulty"],
                                                         miss))
        if not context["bust"]:
            lines[-1] += (" Cache busting was off, so a cache in front of the "
                          "server could have answered repeated requests.")
    return lines


def status_note(status, kind):
    """', HTTP 200' for a reply that had a status, else nothing.

    An HTTP_STATUS failure is decided by the status, and its detail names it.
    """
    if status is None or kind == HTTP_STATUS:
        return ""
    return " (HTTP %d, recorded only)" % status


def report_rows(results):
    """The --out rows: one per probe, or one for a target with no probe."""
    rows = []
    for result in results:
        base = {"tier": result.target.tier or "", "target": result.target.url,
                "verdict": result.verdict}
        if not result.stats:
            row = dict(base, probe="", requests=result.requests, failed=0,
                       kinds="", first_failure="")
            if result.root:
                row.update(failed=1, kinds=result.root[0],
                           first_failure=result.root[1])
            else:
                row["first_failure"] = result.reason
            rows.append(row)
        elif result.root:
            rows.append(dict(base, probe="root", requests=result.requests,
                             failed=1, kinds=result.root[0],
                             first_failure=result.root[1]))
        for stat in result.stats:
            rows.append(dict(
                base, probe=stat.name, requests=stat.requests,
                failed=stat.failed,
                kinds=" ".join("%s:%d" % kv
                               for kv in sorted(stat.kinds.items())),
                first_failure=stat.first[1] if stat.first else ""))
    return rows


# ------------------------------------------------------------------------ i/o

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect. urllib would send the token header on to
    wherever the Location says, which may be another host. A redirect is
    reported as a failed probe instead.

    The handlers below stand in for the stock ones, which read the Location
    header before they decide, and raise ValueError on a malformed one."""

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_302
    http_error_308 = http_error_302


def _read_body(resp, limit, deadline):
    """Up to `limit` bytes, or None when the deadline passes first. The socket
    timeout covers one read only, so a server that trickles outlasts it."""
    if deadline is None:
        return resp.read(limit)
    pieces, size = [], 0
    while size < limit:
        # read1 returns what has arrived, so the clock is checked each time.
        piece = resp.read1(min(65536, limit - size))
        if time.monotonic() > deadline:
            return None
        if not piece:
            break
        pieces.append(piece)
        size += len(piece)
    return b"".join(pieces)


def _reply(resp, max_body, deadline=None, max_seconds=None):
    """Read one response into a Reply. Never follows, never trusts the status."""
    status = resp.getcode()
    ctype = resp.headers.get("Content-Type", "")
    if 300 <= status < 400:
        try:
            where = urllib.parse.urlsplit(resp.headers.get("Location", ""))
            # Drop any user:password@ so a credential in Location is not shown.
            place = where.netloc.rpartition("@")[2] + where.path
        except ValueError:
            place = "an unreadable address"
        return Reply(status, ctype, b"", REDIRECT, "redirected to " + place)
    body = _read_body(resp, max_body + 1, deadline)
    if body is None:
        return Reply(status, ctype, b"", SLOW,
                     "over %g second(s) for the whole reply" % max_seconds)
    if len(body) > max_body:
        return Reply(status, ctype, b"", TOO_LARGE,
                     "body over %d bytes" % max_body)
    declared = resp.headers.get("Content-Length", "")
    # isdigit() is true for a superscript two, which int() then refuses.
    if declared.isascii() and declared.isdigit() and int(declared) != len(body):
        return Reply(status, ctype, b"", TRANSPORT,
                     "body cut short: %d of %s bytes" % (len(body), declared))
    return Reply(status, ctype, body)


def make_fetcher(token, timeout, max_body=MAX_BODY, max_seconds=None):
    """fetch(url) -> Reply. One GET; any failure becomes a Reply, not a raise.

    No proxy is used, so the token header goes only to the host named. The
    token goes in X-Esri-Authorization, which Esri recommends over a query
    parameter because proxies, gateways and load balancers can read the latter.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         _NoRedirect)
    headers = {"User-Agent": "svcsmoke"}
    if token:
        headers["X-Esri-Authorization"] = "Bearer " + token

    def exchange(url):
        request = urllib.request.Request(url, headers=headers)
        deadline = time.monotonic() + max_seconds if max_seconds else None
        try:
            resp = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            resp = exc
        with contextlib.closing(resp):
            return _reply(resp, max_body, deadline, max_seconds)

    def fetch(url):
        try:
            return exchange(url)
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            name = ("timed out" if isinstance(reason, socket.timeout)
                    else type(reason).__name__)
            number = getattr(reason, "errno", None)
            if isinstance(number, int) and name != "timed out":
                name += " (errno %d)" % number
            return Reply(None, "", b"", TRANSPORT, "no response: " + name)

    return fetch


def make_nonce(run, label):
    """The throwaway value that makes a request URL new. `run` names one
    survey, so a cache that kept the answers of an earlier run cannot serve
    them again."""
    return "%s-%s" % (run, label) if run else str(label)


def new_run_id():
    """A value that differs for every survey, and so for every --wait poll."""
    return "%x%04x" % (int(time.time() * 1000), random.getrandbits(16))


def root_url_for(base, bust, run, label):
    """The service root request. `label` makes it new when bust is on."""
    url = base + "?f=json"
    if bust:
        url += "&_svcsmoke=" + make_nonce(run, label)
    return url


def sample_target(result, rounds, fetch, bust, min_bytes, token, stop_on_fail,
                  run="", saved=None):
    """Ask every probe once per round. The service root is asked again at the
    start of every round after the first, because a pool instance can serve a
    bad root and good layers, or a root that lacks a layer `saved` has. With stop_on_fail, end the round a failure
    appears in, because a gate that is already closed gains nothing from
    hammering a tier that is coming back up."""
    base = result.target.url
    result.stats = [ProbeStat(p.name) for p in result.plan]
    for number in range(rounds):
        if number:
            reply = fetch(root_url_for(base, bust, run, "root%d" % number))
            result.requests += 1
            doc, failure = judge_root(reply, token)
            if not failure and saved:
                failure = lost_layers(saved, doc, token)
            if failure and result.root is None:
                result.root = failure
        for probe, stat in zip(result.plan, result.stats):
            reply = fetch(probe_url(base, probe,
                                  make_nonce(run, number) if bust else None))
            result.requests += 1
            # A view is judged on image bytes, whatever the service kind.
            kind = (IMAGE_SERVER if probe.layer is None and not probe.also
                    else result.target.kind)
            # A map export of a sparse view is a valid blank image, so only an
            # image service is held to the byte minimum.
            floor = min_bytes if result.target.kind == IMAGE_SERVER else 0
            stat.add(judge(kind, reply, floor, token,
                           probe.layer if probe.resource else None,
                           probe.also, probe.blank))
        if stop_on_fail and (result.root or any(s.failed for s in result.stats)):
            break


def survey(targets, options, fetch, stop_on_fail=False):
    """Discover every target, check the request budget, then sample each.

    Raises ValueError when the plan is over the budget, before any sampling.
    """
    results = []
    baseline = options.get("baseline")
    skips = options.get("skip", ())
    run = options.get("run", "")
    for target in targets:
        result = TargetResult(target)
        reply = fetch(root_url_for(target.url, options["bust"], run, "root"))
        result.requests += 1
        doc, failure = judge_root(reply, options["token"])
        if failure:
            result.root = failure
        elif target.kind == GEOCODE_SERVER:
            result.plan, result.reason = geocode_plan(doc, options["geocode"])
        else:
            result.plan, result.reason = build_plan(
                target.kind, doc, options["layers"],
                options.get("resources", False),
                [i for i, _ in layers_in(doc)
                 if names_one("%s/%d" % (target.url, i), skips)])
            if result.plan:
                also = options.get("also", ())
                result.plan = add_operations(
                    result.plan, doc,
                    also if target.kind == MAP_SERVER else
                    [a for a in also if a != "identify"],
                    options.get("blank", False))
                if target.kind == MAP_SERVER:
                    have = [p.also for p in result.plan]
                    result.unmet = [a for a in also if a not in have]
                    if options.get("blank") and not any(p.blank for p in
                                                        result.plan):
                        result.unmet.append("blank")
        if not failure:
            result.layers = layers_in(doc)
            if baseline is not None:
                if target.url not in baseline:
                    result.root = (NO_BASELINE, "the baseline does not name "
                                   "this service. Save it again to add it", None)
                else:
                    result.root = lost_layers(baseline[target.url], doc,
                                              options["token"])
        results.append(result)
    planned = sum(len(r.plan) * options["rounds"] for r in results)
    sent = options.get("walked", 0) + sum(
        r.requests + (options["rounds"] - 1 if r.plan else 0) for r in results)
    if planned + sent > options["max_requests"]:
        raise ValueError(
            "the plan is %d request(s) (%d probe(s) over %d round(s), plus "
            "%d to read the service roots), over --max-requests %d. Nothing "
            "was sampled. Name fewer layers with --layers, or raise the limit."
            % (planned + sent, sum(len(r.plan) for r in results),
               options["rounds"], sent, options["max_requests"]))
    for result in results:
        if result.plan:
            sample_target(result, options["rounds"], fetch, options["bust"],
                          options["min_bytes"], options["token"], stop_on_fail,
                          run, (baseline or {}).get(result.target.url))
        result.verdict = target_verdict(result, options["rounds"],
                                        options["needed"])
    return results


def names_one(url, skips):
    """True when a --skip value is the end of this service or layer URL."""
    return any(url.lower().endswith("/" + s.strip("/").lower()) for s in skips)


def walk(base, fetch, bust, token, run=""):
    """Read a services directory and its folders.

    Returns (services, failures, requests). services is [(url, kind)] for every
    service listed, of any kind. A folder that cannot be read is a failure and
    not a folder with nothing in it. ArcGIS Server has one level of folders.
    """
    services, failures, sent = [], [], 0
    pending = [base]
    while pending:
        url = pending.pop(0)
        reply = fetch(root_url_for(url, bust, run, "walk%d" % sent))
        sent += 1
        doc, failure = judge_root(reply, token)
        if not failure and not isinstance(doc.get("services"), list):
            failure = (NOT_A_SITE, "JSON with no services array", reply.status)
        if failure:
            result = TargetResult(Target(url, None))
            result.root, result.requests, result.verdict = failure, 1, FAIL
            failures.append(result)
            continue
        if url == base:
            folders = doc.get("folders")
            pending += [base + "/" + urllib.parse.quote(f) for f in
                        (folders if isinstance(folders, list) else ())
                        if isinstance(f, str) and f]
        for entry in doc["services"]:
            name = entry.get("name") if isinstance(entry, dict) else None
            kind = entry.get("type") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not isinstance(kind, str):
                continue
            # A service in a folder is listed as Folder/Name.
            found = "%s/%s/%s" % (url, urllib.parse.quote(name.split("/")[-1]),
                                  urllib.parse.quote(kind))
            if (found, kind) not in services:
                services.append((found, kind))
    return services, failures, sent


def lost_services(baseline, base, services):
    """A failed result for each saved service under `base` that is not listed."""
    listed = set(url for url, _ in services)
    lost = []
    for url in sorted(baseline):
        if url.startswith(base + "/") and url not in listed:
            result = TargetResult(Target(url, None))
            result.root = (LOST, "the baseline has this service and the site "
                           "does not list it", None)
            result.verdict = FAIL
            lost.append(result)
    return lost


def read_baseline(path):
    """The saved {service url: [[layer id, name]]}. ValueError if it is not one."""
    try:
        doc = json.loads(read_text(path))
        services = doc["services"]
        for layers in services.values():
            for number, name in layers:
                if not _is_int(number) or not isinstance(name, str):
                    raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("%s is not a baseline that --save-baseline wrote"
                         % path)
    return services


def write_baseline(path, results):
    """Save the layers of every service, whole or not at all."""
    text = json.dumps({"services": dict((r.target.url, r.layers)
                                        for r in results)},
                      indent=1, sort_keys=True)
    staged = path + ".new"
    try:
        with open(staged, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
        os.replace(staged, path)
    finally:
        if os.path.exists(staged):
            os.remove(staged)


def read_text(path):
    """A small text file as str. UTF-8, with or without a byte order mark."""
    with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
        return handle.read()


def write_report(path, results):
    """Write the --out CSV. Only --apply calls this."""
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(OUT_COLUMNS))
        writer.writeheader()
        for row in report_rows(results):
            writer.writerow(row)


# ------------------------------------------------------------------ self-test

class Stub(object):
    """A local HTTP server whose answers a script decides, on 127.0.0.1.

    script(path, params, headers) returns a dict: body, status, ctype,
    headers, length (a Content-Length that lies), delay (seconds), close (send
    nothing at all). Every request is kept in .requests.
    """

    def __init__(self, script, port=0):
        self.requests = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parts = urllib.parse.urlsplit(self.path)
                params = dict(urllib.parse.parse_qsl(parts.query))
                stub.requests.append((parts.path, params, dict(self.headers)))
                answer = script(parts.path, params, self.headers)
                if answer.get("delay"):
                    time.sleep(answer["delay"])
                if answer.get("close"):
                    self.close_connection = True
                    return
                body = answer.get("body", b"")
                self.send_response(answer.get("status", 200))
                self.send_header("Content-Type",
                                 answer.get("ctype", "application/json"))
                self.send_header("Content-Length",
                                 str(answer.get("length", len(body))))
                for name, value in answer.get("headers", {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port),
                                                      Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02})
        self.thread.daemon = True
        self.thread.start()

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def self_test():
    """Run the assertions in a temp directory that is removed even when one
    of them raises, so a crash never leaves svcsmoke-selftest-* behind."""
    tmp = tempfile.mkdtemp(prefix="svcsmoke-selftest-")
    try:
        return _self_test(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _self_test(tmp):
    """Assertions over the decision core, then over the network paths against
    a local stub. No credentials, no host but 127.0.0.1."""
    passed = [0]
    failed = []
    stubs = []
    saved_token = os.environ.pop(TOKEN_ENV, None)
    try:
        return _assertions(tmp, passed, failed, stubs)
    finally:
        for stub in stubs:
            stub.stop()
        _restore_env(TOKEN_ENV, saved_token)


def _restore_env(name, saved):
    """Put an environment variable back as it was, or remove it."""
    if saved is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = saved


def _assertions(tmp, passed, failed, stubs):
    def check(cond, label):
        if cond:
            passed[0] += 1
            print("PASS  %s" % label)
        else:
            failed.append(label)
            print("FAIL  %s" % label)

    def raises(fn, label):
        try:
            fn()
        except ValueError:
            check(True, label)
        except Exception as exc:
            check(False, "%s (wrong exception %r)" % (label, exc))
        else:
            check(False, "%s (no error raised)" % label)

    def serve(script):
        stub = Stub(script)
        stubs.append(stub)
        return stub

    def run(argv, token=None):
        """main() with its streams captured. Returns (code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        if token is None:
            os.environ.pop(TOKEN_ENV, None)
        else:
            os.environ[TOKEN_ENV] = token
        try:
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = main(argv)
        finally:
            os.environ.pop(TOKEN_ENV, None)
        return code, out.getvalue(), err.getvalue()

    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 2000
    JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 2000
    GOOD = json.dumps({"features": [{"attributes": {"OBJECTID": 1}}]}).encode()
    ERR = json.dumps({"error": {"code": 500, "details": [],
                                "message": "Unable to complete operation."}}
                     ).encode()
    HTML = b"<html><head><title>Sign In</title></head><body>x</body></html>"
    EXTENT = {"xmin": -1000.0, "ymin": -1000.0, "xmax": 1000.0,
              "ymax": 1000.0, "spatialReference": {"wkid": 3857}}
    IMAGE_ROOT = json.dumps({"extent": EXTENT}).encode()

    def map_root(layers=((0, None),)):
        return json.dumps({"layers": [
            {"id": i, "name": "L%d" % i, "parentLayerId": -1,
             "subLayerIds": subs} for i, subs in layers]}).encode()

    def pool(m, bad, rng, layers=((0, None),), bad_layers=(0,)):
        """A MapServer whose requests land on a random one of m instances, of
        which the first `bad` fail the layers in bad_layers."""
        root = map_root(layers)

        def script(path, params, headers):
            if path.endswith("/MapServer"):
                return {"body": root}
            layer = int(path.split("/")[-2])
            if int(rng.random() * m) < bad and layer in bad_layers:
                return {"body": ERR}
            return {"body": GOOD}
        return script

    def image_pool(m, bad, rng, image=PNG):
        def script(path, params, headers):
            if path.endswith("/ImageServer"):
                return {"body": IMAGE_ROOT}
            if int(rng.random() * m) < bad:
                return {"body": HTML, "ctype": "text/html"}
            return {"body": image, "ctype": "image/png"}
        return script

    def opts(rounds=3, needed=1, layers=(), bust=False, min_bytes=1000,
             max_requests=100000, token=None, resources=False):
        return {"rounds": rounds, "needed": needed, "layers": list(layers),
                "bust": bust, "min_bytes": min_bytes,
                "max_requests": max_requests, "token": token,
                "resources": resources}

    def target(stub, path, kind=MAP_SERVER, tier=None):
        return Target(stub.url(path), kind, tier)

    # A request that fails in transport leaves no stats, no root and no first
    # failure. These read as empty, so such a run shows as failed checks and
    # not as an IndexError that ends the self-test.
    def stat(res, i=0):
        return (res.stats + [ProbeStat("missing")] * (i + 1))[i]

    def first(res, i=0):
        return stat(res, i).first or (None, "", None)

    def root_of(res):
        return res.root or (None, "", None)

    print("svcsmoke self-test: loopback stub only, no network, no credentials")
    print("-" * 68)

    # ---- how likely a sweep is to miss a fault on some of the instances
    check(parse_faulty("2/8") == 0.25 and parse_faulty(" 1 / 4 ") == 0.25,
          "2/8 and 1/4 are the same quarter of the instances")
    for text in ("0/8", "9/8", "1/0", "abc", "0.25", "", "1/10001", "-1/4"):
        raises(lambda t=text: parse_faulty(t),
               "--faulty %r is refused" % text)
    raises(lambda: parse_faulty(None), "--faulty with no value is refused")
    check(round(miss_probability(0.25, 8), 4) == 0.1001,
          "eight rounds against a fault on 2 of 8 instances miss it 10 "
          "percent of the time  <-- pinned defect")
    check(miss_probability(0.25, 0) == 1.0, "no rounds always miss")
    check(miss_probability(1.0, 3) == 0.0,
          "a fault on every instance is never missed")
    check(miss_probability(0.5, 3) == 0.125, "(1 - 0.5) ** 3 is 0.125")
    for fraction, rounds in ((0.0, 1), (1.5, 1), (0.5, -1),
                             (float("nan"), 1)):
        raises(lambda f=fraction, r=rounds: miss_probability(f, r),
               "miss_probability(%r, %r) is refused" % (fraction, rounds))
    check(rounds_needed(0.25, 0.01) == 17
          and miss_probability(0.25, 17) < 0.01 <= miss_probability(0.25, 16),
          "17 rounds is the fewest that put the miss chance under 1 percent")
    check(rounds_needed(0.25, 0.10) == 9,
          "eight rounds do not meet a 10 percent limit, nine do"
          "  <-- pinned defect")
    check(rounds_needed(0.25, 0.75 ** 3) == 3
          and math.ceil(math.log(0.75 ** 3) / math.log(0.75)) == 4,
          "an exact boundary (0.75 ** 3) needs 3 rounds although the "
          "logarithm rounds up to 4  <-- pinned defect")
    edge = miss_probability(0.25, 16) * (1.0 - 1e-10)
    check(rounds_needed(0.25, edge) == 17,
          "a limit a hair under the 16 round chance needs 17"
          "  <-- pinned defect")
    check(rounds_needed(1.0, 0.5) == 1 and rounds_needed(0.9999, 0.5) == 1,
          "a fault on every instance needs one round, never zero")
    grid = [(f, m) for f in (0.01, 0.05, 0.125, 0.25, 1 / 3.0, 0.5, 0.9)
            for m in (0.5, 0.1, 0.05, 0.01, 0.001)]
    check(all(miss_probability(f, rounds_needed(f, m)) <= m
              and (rounds_needed(f, m) == 1
                   or miss_probability(f, rounds_needed(f, m) - 1) > m)
              for f, m in grid),
          "for %d shares and limits the answer is the fewest rounds that meet "
          "the limit" % len(grid))
    for limit in (0.0, 1.0, 1.5):
        raises(lambda m=limit: rounds_needed(0.25, m),
               "a miss limit of %r is refused" % limit)
    raises(lambda: rounds_needed(0.0, 0.5), "a faulty share of 0 is refused")

    rng = random.Random(7)
    misses = {8: 0, 17: 0}
    trials = 20000
    for _ in range(trials):
        draws = [int(rng.random() * 8) >= 2 for _ in range(17)]
        misses[8] += all(draws[:8])
        misses[17] += all(draws)
    check(abs(misses[8] / float(trials) - 0.1001) < 0.01,
          "a simulated pool of 8 with 2 bad, sampled 8 rounds, goes unseen "
          "within a point of 10.01 percent")
    check(misses[17] / float(trials) < 0.012,
          "and sampled 17 rounds it goes unseen under 1.2 percent of the time")

    # ---- what counts as a pass
    check(classify_features(GOOD)[0] == OK, "a feature in the body is a pass")
    kind, detail = classify_features(ERR)
    check(kind == SERVER_ERROR and detail.startswith(
        "error property: Unable to complete operation. (code 500)"),
        "an error property in a 200 body is a failure, with the message"
        "  <-- pinned defect")
    check(classify_features(b'{"features": []}')[0] == NO_FEATURES,
          "an empty features array is not a pass")
    check("--layers" in classify_features(b'{"features": []}')[1],
          "an empty layer failure names the way to leave it out  <-- pinned defect")
    check(classify_features(b'{"count": 48}')[0] == NO_FEATURES,
          "a count with no feature is not a pass  <-- pinned defect")
    kind, detail = classify_features(HTML)
    check(kind == NOT_JSON and "page titled 'Sign In'" in detail,
          "a login page is NOT_JSON and says what it was titled")
    check(classify_features(b"[1, 2]")[0] == NOT_JSON
          and classify_features(b'{"features": [')[0] == NOT_JSON
          and classify_features(b"\xff\xfe")[0] == NOT_JSON
          and classify_features(b"[" * 100000)[0] == NOT_JSON,
          "a list, a cut-off body, bad UTF-8 and a deep nest are all NOT_JSON")
    check(classify_features(b'{"error": "boom"}')[1] == "error property: boom"
          and classify_features(b'{"error": {"code": 500}}')[1]
          == "error property: {'code': 500}",
          "an error that is not the documented shape is still quoted")
    check(classify_features(b'{"features": "x"}')[0] == NO_FEATURES,
          "features that is not a list is not a pass")
    check(classify_features(
        json.dumps({"error": {"message": "=cmd|' /C calc'!A0"}}).encode()
    )[1].startswith("error property:"),
        "a report cell never starts with text the server chose"
        "  <-- pinned defect")
    check(classify_image("image/png", PNG, 1000)[0] == OK
          and classify_image("IMAGE/JPEG", JPG, 1000)[0] == OK,
          "PNG and JPEG bytes under an image content type are a pass")
    check(all(classify_image("image/x", sig + b"\x00" * 1200, 1000)[0] == OK
              for sig in IMAGE_SIGNATURES),
          "all %d image signatures are accepted" % len(IMAGE_SIGNATURES))
    kind, detail = classify_image("text/html", HTML, 1000)
    check(kind == NOT_IMAGE and "content type 'text/html'" in detail
          and "Sign In" in detail,
          "an HTML page where an image was asked for fails and is named"
          "  <-- pinned defect")
    check(classify_image("image/png", HTML, 1000)[0] == NOT_IMAGE
          and classify_image(None, PNG, 1000)[0] == NOT_IMAGE
          and classify_image("", PNG, 1000)[0] == NOT_IMAGE,
          "an image content type over HTML bytes, and no content type, fail")
    kind, detail = classify_image("image/png", PNG[:100], 1000)
    check(kind == SMALL_IMAGE and "100 bytes" in detail
          and classify_image("image/png", PNG[:100], 0)[0] == OK,
          "an image under the minimum is SMALL_IMAGE, and 0 switches it off")
    check(describe_body(b"plain words") == "body starts 'plain words'",
          "a body with no title is quoted from its start")
    check(tidy("a\n\t b\u00e9" + "x" * 200, 20) == "a b?xxxxxxxxxxxxx..."
          and tidy(None) == "" and len(tidy("y" * 500)) == 100,
          "tidy keeps one ASCII line of a bounded length")
    check(scrub("see token=abc123&x=1 and SECRET here", "SECRET")
          == "see token=[token]&x=1 and [token] here"
          and scrub("plain", None) == "plain",
          "scrub removes the token value and any token= parameter")

    reply = Reply(200, "application/json", GOOD)
    check(judge(MAP_SERVER, reply, 1000, None) == (OK, "", 200),
          "a good feature reply under 200 is OK")
    check(judge(MAP_SERVER, Reply(503, "application/json", GOOD), 1000, None)
          [0] == HTTP_STATUS,
          "a feature body under HTTP 503 still fails, Esri calls it a problem")
    kind, detail, status = judge(MAP_SERVER, Reply(200, "", ERR), 1000, None)
    check(kind == SERVER_ERROR and status == 200,
          "HTTP 200 with an error body fails, and the 200 is recorded"
          "  <-- pinned defect")
    check(judge(IMAGE_SERVER, Reply(200, "image/png", PNG), 1000, None)
          == (OK, "", 200)
          and judge(IMAGE_SERVER, Reply(200, "text/html", HTML), 1000, None)
          [0] == NOT_IMAGE,
          "an image service is judged on image bytes")
    check(judge(MAP_SERVER, Reply(None, "", b"", TRANSPORT, "gone T0K"), 1,
                "T0K") == (TRANSPORT, "gone [token]", None),
          "a transport failure carries its detail, scrubbed, with no status")
    doc, failure = judge_root(Reply(200, "", map_root()), None)
    check(failure is None and "layers" in doc, "a good root reply is a document")
    check(judge_root(Reply(None, "", b"", TRANSPORT, "x T0K"), "T0K")[1]
          == (TRANSPORT, "x [token]", None)
          and judge_root(Reply(200, "", HTML), None)[1][0] == NOT_JSON
          and judge_root(Reply(200, "", ERR), None)[1][0] == SERVER_ERROR
          and judge_root(Reply(500, "", map_root()), None)[1][0]
          == HTTP_STATUS,
          "a root that fails, is not JSON, is an error or is not 200 is a "
          "failure")

    # ---- which URLs are accepted
    check(check_target(" http://127.0.0.1:6080/a/b/MapServer/ ", None)
          == ("http://127.0.0.1:6080/a/b/MapServer", MAP_SERVER)
          and check_target("https://h.example/x/ImageServer", "t")[1]
          == IMAGE_SERVER
          and check_target("http://127.0.0.1/x/FeatureServer", "t")[1]
          == FEATURE_SERVER,
          "service kind comes from the last path segment, a slash is dropped")
    check(check_target("http://h.example/x/MapServer", None)[1] == MAP_SERVER
          and check_target("http://localhost/x/MapServer", "t")[1]
          == MAP_SERVER and check_target("http://[::1]:80/x/MapServer",
                                         "t")[1] == MAP_SERVER,
          "plain http is allowed with no token, and to loopback with one")
    raises(lambda: check_target("http://h.example/x/MapServer", "t"),
           "a token is never sent over plain http to another host"
           "  <-- pinned defect")
    for bad in ("https://u:p@h.example/x/MapServer",
                "ftp://u:hunter2@h.example/x/MapServer",
                "https://h.example/x/MapServer?token=abc",
                "https://h.example/x/MapServer#frag",
                "file:///x/MapServer", "https:///x/MapServer",
                "https://h.example/x/Other", "https://h.example:99999/x/"
                "MapServer", "http://[::1/MapServer", ""):
        raises(lambda b=bad: check_target(b, None),
               "the URL %r is refused" % bad)
    try:
        check_target("ftp://u:hunter2@h.example/x/MapServer?token=abc", None)
    except ValueError as exc:
        check("hunter2" not in str(exc) and "abc" not in str(exc),
              "a refusal never repeats a password or token from the URL"
              "  <-- pinned defect")

    # ---- which layers and views are probed
    doc = {"layers": [{"id": 0, "subLayerIds": None},
                      {"id": 1, "subLayerIds": [2, 3]},
                      {"id": 2, "subLayerIds": []}, {"id": 3},
                      "junk", {"id": "4"}, {"id": True}]}
    check(pick_layers(doc, []) == [0, 2, 3]
          and pick_layers(doc, [7, 1]) == [7, 1]
          and pick_layers({"layers": "x"}, []) == []
          and pick_layers({}, []) == [],
          "group layers and junk entries are left out, --layers overrides")
    views, why = views_from_root({"extent": EXTENT})
    check([v.name for v in views] == ["view overview", "view detail"]
          and views[0].bbox == (-1000.0, -1000.0, 1000.0, 1000.0)
          and views[1].bbox == (-10.0, -10.0, 10.0, 10.0)
          and views[0].wkid == 3857 and why == "",
          "an image service gets the whole extent and a 1/100 detail view")
    wide = {"extent": {"xmin": 0, "ymin": 0, "xmax": 400, "ymax": 100,
                       "spatialReference": {"latestWkid": 4326}}}
    views, why = views_from_root(wide)
    check(views[0].bbox == (0.0, -150.0, 400.0, 250.0)
          and views[0].wkid == 4326,
          "a wide extent becomes a square view, and latestWkid is used")
    views, why = views_from_root({"fullExtent": {
        "xmin": 0, "ymin": 0, "xmax": 10, "ymax": 10},
        "spatialReference": {"wkid": 26917}})
    check(len(views) == 2 and views[0].wkid == 26917,
          "fullExtent and a top-level spatial reference are the fallbacks")

    def broken(**change):
        ext = dict(EXTENT)
        ext.update(change)
        return {"extent": ext}
    reasons = [views_from_root(d)[1] for d in (
        {}, {"extent": {"xmin": 0}}, broken(spatialReference=None),
        broken(spatialReference={"wkid": "x"}),
        broken(xmin="a"), broken(xmax=True), broken(ymin=float("nan")),
        broken(xmax=-1000.0), broken(ymax=-1000.0))]
    check(reasons[0] == "the service root has no extent"
          and reasons[1] == "the extent has no well-known spatial reference "
          "id" and reasons[2] == reasons[1] and reasons[3] == reasons[1]
          and set(reasons[4:7]) == {"the extent has no usable corners"}
          and set(reasons[7:]) == {"the extent is empty"},
          "an extent that cannot be probed says why")
    check(build_plan(IMAGE_SERVER, {"extent": EXTENT}, [])[0][0].name
          == "view overview"
          and build_plan(MAP_SERVER, doc, [])[0][1].name == "layer 2"
          and build_plan(MAP_SERVER, {"layers": []}, [])
          == ([], "the service lists no layer to query"),
          "the plan is views for images and layers otherwise")

    layer_url = probe_url("http://h/x/MapServer", Probe("layer 3", layer=3))
    query = dict(urllib.parse.parse_qsl(layer_url.split("?", 1)[1]))
    check(layer_url.startswith("http://h/x/MapServer/3/query?")
          and query == {"where": "1=1", "outFields": "*",
                        "returnGeometry": "false", "resultRecordCount": "1",
                        "f": "json"},
          "a layer probe asks for one feature, no geometry, as JSON")
    image_url = probe_url("http://h/x/ImageServer", Probe(
        "view overview", bbox=(1.0, 2.0, 3.0, 4.0), wkid=3857), 0)
    query = dict(urllib.parse.parse_qsl(image_url.split("?", 1)[1]))
    check(image_url.startswith("http://h/x/ImageServer/exportImage?")
          and query["f"] == "image" and query["size"] == "400,400"
          and query["bbox"] == "1.000000,2.000000,3.000000,4.000000"
          and query["bboxSR"] == "3857" and query["imageSR"] == "3857"
          and query["_svcsmoke"] == "0",
          "an image probe asks for image bytes, and round 0 still gets a "
          "nonce  <-- pinned defect")

    # ---- verdicts and exit codes
    def result(plan=1, root=None, failed=0):
        res = TargetResult(Target("http://h/x/MapServer", MAP_SERVER))
        res.plan = [Probe("layer %d" % i, layer=i) for i in range(plan)]
        res.root = root
        res.stats = [ProbeStat(p.name) for p in res.plan]
        if failed:
            res.stats[0].add((NOT_JSON, "d", 200))
        return res
    check(target_verdict(result(), 17, 17) == PASS
          and target_verdict(result(), 16, 17) == UNDERSAMPLED
          and target_verdict(result(0), 17, 17) == NOTHING
          and target_verdict(result(failed=1), 1, 17) == FAIL
          and target_verdict(result(0, root=(NOT_JSON, "d", 200)), 17, 17)
          == FAIL,
          "FAIL beats UNDERSAMPLED, and a root that fails is a FAIL")

    def coded(*verdicts):
        out = []
        for verdict in verdicts:
            res = result()
            res.verdict = verdict
            out.append(res)
        return exit_code(out)
    check(coded(PASS) == 0 and coded(PASS, UNDERSAMPLED) == 3
          and coded(UNDERSAMPLED, NOTHING) == 4
          and coded(NOTHING, FAIL) == 1 and exit_code([]) == 4,
          "exit codes: pass 0, fail 1, undersampled 3, nothing probed 4")

    # ---- the tier file and the gate
    tiers = parse_tiers("# order\n\ndb: http://h:1/a/MapServer http://h:2/a/"
                        "MapServer\napp : http://h:3/b/ImageServer\nweb: u\n")
    check(tiers == [("db", ["http://h:1/a/MapServer", "http://h:2/a/MapServer"
                            ]), ("app", ["http://h:3/b/ImageServer"]),
                    ("web", ["u"])],
          "a tier line is a name, a colon and its URLs, in file order")
    for text in ("db http://h/MapServer", ": u", "db:", "a b: u",
                 "a: u\na: v", "# only a comment\n", ""):
        raises(lambda t=text: parse_tiers(t),
               "the tier text %r is refused" % text)
    check([t[0] for t in tiers_before(tiers, "web")] == ["db", "app"]
          and [t[0] for t in tiers_before(tiers, "app")] == ["db"],
          "the gate for a tier covers the tiers above it, not itself")
    raises(lambda: tiers_before(tiers, "db"),
           "the first tier has nothing above it, so its gate is refused"
           "  <-- pinned defect")
    raises(lambda: tiers_before(tiers, "nope"), "an unknown tier is refused")

    def gate_of(codes, wait, interval=1.0):
        """run_gate over canned survey codes and a fake clock."""
        clock = [0.0]
        calls, said = [], []
        sequence = list(codes)

        def fake_survey():
            calls.append(clock[0])
            res = result()
            res.verdict = {0: PASS, 1: FAIL, 3: UNDERSAMPLED}[sequence.pop(0)]
            return [res]

        def sleep(seconds):
            clock[0] += seconds
        code = run_gate(fake_survey, wait, interval, lambda: clock[0], sleep,
                        said.append)[1]
        return code, calls, said
    code, calls, said = gate_of([0], 0)
    check(code == 0 and calls == [0.0] and said == [],
          "an open gate answers at once")
    code, calls, said = gate_of([1], 0)
    check(code == 1 and len(calls) == 1,
          "with no wait a closed gate is one look and the survey's own code")
    code, calls, said = gate_of([1, 3, 0], 10)
    check(code == 0 and calls == [0.0, 1.0, 2.0] and len(said) == 2
          and "attempt 1 (exit 1)" in said[0],
          "a gate polls until it opens and says why it is closed")
    code, calls, said = gate_of([1] * 20, 3)
    check(code == 5 and calls == [0.0, 1.0, 2.0, 3.0],
          "a gate still closed when the wait runs out exits 5, not the "
          "survey's code  <-- pinned defect")
    code, calls, said = gate_of([3, 3], 1.5, 1.0)
    check(code == 5 and len(calls) == 2,
          "a wait that ends before the next poll stops there")

    # ---- the report
    ctx = {"rounds": 17, "needed": 17, "fraction": 0.25, "faulty": "1/4",
           "max_miss": 0.01, "bust": False, "rounds_note": " (the fewest that "
           "meet --max-miss)"}
    good, bad, none, down = result(), result(failed=1), result(0), result(
        0, root=(TRANSPORT, "no response: timed out", None))
    for res, word in ((good, PASS), (bad, FAIL), (none, NOTHING),
                      (down, FAIL)):
        res.verdict = word
    none.reason = "the service lists no layer to query"
    bad.stats[0].requests = 17
    bad.target.tier = "db"
    text = "\n".join(describe([good, bad, none, down], ctx))
    check("layer 0: 1 of 17 failed (5.9%): NOT_JSON x1. First: d (HTTP 200, "
          "recorded only)" in text
          and "nothing probed: the service lists no layer" in text
          and "root: TRANSPORT, no response: timed out" in text
          and "[db] http://h/x/MapServer" in text
          and "probability 0.0075 (limit 0.0100)" in text
          and text.rstrip().endswith("whatever their state says."),
          "the report names each failure, its kind, its rate and the status")
    for results, word in (([good], "VERDICT: PASS. Every probe returned"),
                          ([none], "VERDICT: NOTHING PROBED"), ([], "NOTHING"),
                          ([good, bad], "VERDICT: FAILED. 1 target(s)")):
        check(word in "\n".join(describe(results, ctx)),
              "the verdict line for %s reads %r" % (
                  "/".join(r.verdict for r in results) or "no targets", word))
    under = result()
    under.verdict = UNDERSAMPLED
    ctx_short = dict(ctx, rounds=8)
    check("0.1001 chance of missing a fault on 1/4 of the instances, over the "
          "limit of 0.0100. Run at least 17." in "\n".join(
              describe([under], ctx_short)),
          "an undersampled run says the miss chance and the rounds to run")
    rows = report_rows([good, bad, none, down])
    check([(r["probe"], r["failed"]) for r in rows]
          == [("layer 0", 0), ("layer 0", 1), ("", 0), ("", 1)]
          and rows[1]["kinds"] == "NOT_JSON:1" and rows[1]["tier"] == "db"
          and rows[2]["first_failure"].startswith("the service lists")
          and rows[3]["kinds"] == TRANSPORT,
          "the report CSV has one row per probe, and one per unprobed target")

    # ---- the real fetcher, against a stub
    rng = random.Random(11)
    stub = serve(pool(1, 0, rng, layers=((0, None), (1, [2]), (2, None))))
    res = survey([target(stub, "/svc/MapServer")], opts(rounds=3), make_fetcher(
        None, 5))[0]
    queried = [r[0] for r in stub.requests]
    check(res.verdict == PASS and res.requests == 9
          and sorted(set(queried)) == ["/svc/MapServer", "/svc/MapServer/0/"
                                       "query", "/svc/MapServer/2/query"]
          and queried.count("/svc/MapServer") == 3
          and queried.count("/svc/MapServer/0/query") == 3,
          "a healthy service passes: the root and each leaf layer every "
          "round, and the group layer is never queried")
    check(all("token" not in p and not any("T0K3N" in v for v in p.values())
              for _, p, _ in stub.requests), "no request carried a token")
    secret = "T0K3N-abc123"
    survey([target(stub, "/svc/MapServer")], opts(rounds=1, token=secret),
           make_fetcher(secret, 5))
    # Slice, not index: a request that never arrived must read as a failed
    # check and not as an IndexError that ends the run.
    last = stub.requests[-1:]
    check(len(last) == 1
          and last[0][2].get("X-Esri-Authorization") == "Bearer " + secret
          and all(secret not in str(r[0]) + str(r[1])
                  for r in stub.requests),
          "the token goes in X-Esri-Authorization and never in a URL"
          "  <-- pinned defect")

    stub = serve(lambda path, params, headers: {
        "body": map_root() if path.endswith("/MapServer") else ERR})
    res = survey([target(stub, "/svc/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and stat(res).failed == 2
          and first(res)[2] == 200
          and stat(res).kinds == {SERVER_ERROR: 2},
          "a service that answers 200 with an error every time is a FAIL "
          "with the 200 recorded  <-- pinned defect")

    stub = serve(lambda path, params, headers: {
        "body": map_root() if path.endswith("/MapServer") else HTML,
        "ctype": "text/html"} if path.endswith("query") else {
        "body": map_root()})
    res = survey([target(stub, "/svc/MapServer")], opts(rounds=1),
                 make_fetcher(None, 5))[0]
    check(first(res)[0] == NOT_JSON and "Sign In" in first(res)[1],
          "a login page where JSON was expected is a failed probe")

    landing = serve(lambda path, params, headers: {"body": GOOD})
    stub = serve(lambda path, params, headers: {
        "status": 302, "body": b"", "headers": {
            "Location": landing.url("/login?token=SECRETTOKEN")}})
    reply = make_fetcher("SECRETTOKEN", 5)(stub.url("/svc/MapServer"))
    check(reply.error == REDIRECT and landing.requests == []
          and "SECRETTOKEN" not in reply.detail and "?" not in reply.detail
          and reply.status == 302,
          "a redirect is a failed probe, is not followed, and its query is "
          "dropped  <-- pinned defect")

    probe_sock = socket.socket()
    probe_sock.bind(("127.0.0.1", 0))
    dead = probe_sock.getsockname()[1]
    probe_sock.close()
    reply = make_fetcher(None, 5)("http://127.0.0.1:%d/x/MapServer" % dead)
    check(reply.error == TRANSPORT and reply.status is None
          and reply.detail.startswith("no response: ConnectionRefusedError "
                                      "(errno "),
          "a refused connection is a TRANSPORT failure with no status and "
          "the operating system's error number  <-- pinned defect")
    reply = make_fetcher(None, 5)("https://127.0.0.1:%d/x/MapServer"
                                  % stubs[0].port)
    check(reply.error == TRANSPORT and reply.status is None
          and reply.detail.startswith("no response: "),
          "a failed TLS handshake is a TRANSPORT failure, never a pass")
    proxy_before = os.environ.get("http_proxy")
    os.environ["http_proxy"] = "http://127.0.0.1:%d" % dead
    try:
        reply = make_fetcher(None, 5)(stubs[0].url("/svc/MapServer"))
    finally:
        _restore_env("http_proxy", proxy_before)
    check(reply.error is None and reply.status == 200,
          "a proxy named in the environment is ignored, so it never sees the "
          "token header  <-- pinned defect")
    slow = serve(lambda path, params, headers: {"close": True,
                                                         "delay": 0.6})
    reply = make_fetcher(None, 0.15)(slow.url("/x"))
    check(reply.error == TRANSPORT and reply.detail == "no response: timed out",
          "a response slower than --timeout is a TRANSPORT failure")
    mute = serve(lambda path, params, headers: {"close": True})
    reply = make_fetcher(None, 5)(mute.url("/x"))
    check(reply.error == TRANSPORT and "RemoteDisconnected" in reply.detail,
          "a server that hangs up without answering is a TRANSPORT failure")
    cut = serve(lambda path, params, headers: {
        "body": b"0123456789", "length": 500, "ctype": "image/png"})
    reply = make_fetcher(None, 5)(cut.url("/x"))
    check(reply.error == TRANSPORT
          and reply.detail == "body cut short: 10 of 500 bytes",
          "a body shorter than its Content-Length fails, so a half-sent "
          "image cannot pass  <-- pinned defect")
    big = serve(lambda path, params, headers: {"body": b"x" * 100})
    reply = make_fetcher(None, 5, max_body=50)(big.url("/x"))
    check(reply.error == TOO_LARGE and reply.body == b"",
          "a body over the cap fails and is not kept")
    reply = make_fetcher(None, 5)(big.url("/x"))
    check(reply.error is None and reply.status == 200
          and len(reply.body) == 100,
          "a body under the cap is read whole")

    stub = serve(image_pool(1, 0, random.Random(1)))
    res = survey([target(stub, "/img/ImageServer", IMAGE_SERVER)],
                 opts(rounds=2), make_fetcher(None, 5))[0]
    shots = [r[1] for r in stub.requests if r[0].endswith("exportImage")]
    check(res.verdict == PASS and res.requests == 6
          and [s["bbox"] for s in shots[:2]] == [
              "-1000.000000,-1000.000000,1000.000000,1000.000000",
              "-10.000000,-10.000000,10.000000,10.000000"]
          and all(s["f"] == "image" and s["bboxSR"] == "3857" for s in shots),
          "an image service is asked for two views per round, as image bytes")
    stub = serve(image_pool(1, 1, random.Random(1)))
    res = survey([target(stub, "/img/ImageServer", IMAGE_SERVER)],
                 opts(rounds=2), make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and stat(res).kinds == {NOT_IMAGE: 2}
          and stat(res, 1).kinds == {NOT_IMAGE: 2},
          "an image service that answers 200 with a page fails both views"
          "  <-- pinned defect")
    stub = serve(image_pool(1, 0, random.Random(1), image=PNG[:300]))
    res = survey([target(stub, "/img/ImageServer", IMAGE_SERVER)],
                 opts(rounds=1), make_fetcher(None, 5))[0]
    check(stat(res).kinds == {SMALL_IMAGE: 1},
          "a tiny image is a failed probe")

    stub = serve(pool(1, 0, random.Random(1)))
    survey([target(stub, "/svc/MapServer")], opts(rounds=4, bust=True),
           make_fetcher(None, 5))
    nonces = [r[1].get("_svcsmoke") for r in stub.requests
              if r[0].endswith("query")]
    check(nonces == ["0", "1", "2", "3"],
          "cache busting sends a different nonce each round, starting at 0")
    stub = serve(pool(1, 0, random.Random(1)))
    survey([target(stub, "/svc/MapServer")], opts(rounds=2),
           make_fetcher(None, 5))
    check(all("_svcsmoke" not in r[1] for r in stub.requests),
          "with cache busting off no extra parameter is sent")
    stub = serve(pool(1, 0, random.Random(1)))
    survey([target(stub, "/svc/MapServer")], dict(opts(rounds=2, bust=True),
                                                  run="r1"),
           make_fetcher(None, 5))
    survey([target(stub, "/svc/MapServer")], dict(opts(rounds=2, bust=True),
                                                  run="r2"),
           make_fetcher(None, 5))
    seen = [r[1].get("_svcsmoke") for r in stub.requests]
    check(seen == ["r1-root", "r1-0", "r1-root1", "r1-1", "r2-root",
                    "r2-0", "r2-root1", "r2-1"],
          "the nonce names the run and the service root is busted too, so a "
          "cache that kept an earlier run cannot answer  <-- pinned defect")
    check(make_nonce("", 3) == "3" and make_nonce("ab", "root") == "ab-root"
          and new_run_id() != new_run_id(),
          "a run id differs on every call, and no run id leaves the nonce "
          "as the bare round number  <-- pinned defect")
    stub = serve(pool(1, 0, random.Random(1)))
    survey([target(stub, "/svc/MapServer")], opts(rounds=1),
           make_fetcher(None, 5))
    check(stub.requests[0][1] == {"f": "json"},
          "with cache busting off the root request carries only f=json")

    stub = serve(lambda path, params, headers: {
        "status": 503, "body": HTML, "ctype": "text/html"})
    res = survey([target(stub, "/svc/MapServer")], opts(),
                 make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and root_of(res)[0] == NOT_JSON
          and root_of(res)[2] == 503 and res.requests == 1
          and res.stats == [],
          "a root that fails is a FAIL with one request spent")
    stub = serve(lambda path, params, headers: {
        "body": json.dumps({"layers": [{"id": 0, "subLayerIds": [1]}]}
                           ).encode()})
    res = survey([target(stub, "/svc/MapServer")], opts(),
                 make_fetcher(None, 5))[0]
    check(res.verdict == NOTHING and exit_code([res]) == 4
          and res.reason == "the service lists no layer to query",
          "a service whose only layer is a group probed nothing, exit 4"
          "  <-- pinned defect")
    stub = serve(pool(1, 0, random.Random(1)))
    res = survey([target(stub, "/svc/MapServer")], opts(rounds=2, needed=17),
                 make_fetcher(None, 5))[0]
    check(res.verdict == UNDERSAMPLED and exit_code([res]) == 3,
          "a clean run with too few rounds is UNDERSAMPLED, not a pass"
          "  <-- pinned defect")
    stub = serve(pool(1, 1, random.Random(1)))
    res = survey([target(stub, "/svc/MapServer")], opts(rounds=5),
                 make_fetcher(None, 5), stop_on_fail=True)[0]
    full = survey([target(stub, "/svc/MapServer")], opts(rounds=5),
                  make_fetcher(None, 5))[0]
    check(res.requests == 2 and full.requests == 10,
          "a gate stops at the round a failure shows in, a plain run does not")
    stub = serve(pool(1, 0, random.Random(1)))
    raises(lambda: survey([target(stub, "/svc/MapServer")],
                          opts(rounds=50, max_requests=20),
                          make_fetcher(None, 5)),
           "a plan over --max-requests is refused")
    check([r[0] for r in stub.requests] == ["/svc/MapServer"],
          "and nothing but the root was requested before it was refused")
    stub = serve(pool(1, 0, random.Random(1)))
    survey([target(stub, "/svc/MapServer")], opts(rounds=1, layers=[5]),
           make_fetcher(None, 5))
    check([r[0] for r in stub.requests] == ["/svc/MapServer",
                                            "/svc/MapServer/5/query"],
          "--layers names the layers to query whatever the root lists")

    # ---- a pool where only some instances are bad
    # The real survey() runs 100 times over the pool's script with an
    # in-process fetch. 900 loopback requests would use 900 ephemeral ports,
    # and Windows keeps each one in TIME_WAIT for minutes. The network path is
    # exercised by the other cases.
    script = pool(8, 2, random.Random(5))

    def in_process(url):
        path = urllib.parse.urlsplit(url).path
        answer = script(path, {}, {})
        return Reply(200, answer.get("ctype", "application/json"),
                     answer["body"])
    seen = 0
    runs = 100
    for _ in range(runs):
        res = survey([Target("http://pool.invalid/svc/MapServer", MAP_SERVER)],
                     opts(rounds=8), in_process)[0]
        seen += res.verdict == FAIL
    check(60 <= seen <= 98,
          "a pool with 2 of 8 instances bad is caught by 8 rounds in most "
          "runs, and missed in the rest (caught %d of %d)" % (seen, runs))
    stub = serve(pool(8, 2, random.Random(5)))
    one = survey([target(stub, "/svc/MapServer")], opts(rounds=1),
                 make_fetcher(None, 5))[0]
    check(one.requests == 2, "a single pass is one root and one query")

    # ---- the command line
    stub = serve(pool(1, 0, random.Random(3)))
    code, out, err = run([stub.url("/svc/MapServer")])
    check(code == 0 and "VERDICT: PASS" in out
          and "17 round(s) per probe (the fewest that meet --max-miss)" in out
          and len(stub.requests) == 34 and err == "",
          "a healthy service passes at the 17 rounds the miss limit demands")
    code, out, err = run([stub.url("/svc/MapServer"), "--rounds", "8"])
    check(code == 3 and "VERDICT: UNDERSAMPLED" in out
          and "0.1001 chance" in out and "Run at least 17." in out
          and "(set by --rounds)" in out,
          "eight rounds exit 3 and say how many are needed  <-- pinned defect")
    code, out, err = run([stub.url("/svc/MapServer"), "--faulty", "1/2",
                          "--max-miss", "0.1"])
    check(code == 0 and "4 round(s) per probe" in out,
          "a bigger faulty share needs fewer rounds")
    bad_stub = serve(pool(1, 1, random.Random(3)))
    code, out, err = run([stub.url("/svc/MapServer"),
                          bad_stub.url("/svc/MapServer")])
    check(code == 1 and "VERDICT: FAILED. 1 target(s)" in out
          and "layer 0: 17 of 17 failed (100.0%): SERVER_ERROR x17" in out
          and "error property: Unable to complete operation." in out,
          "one failing target among two fails the run with its rate")
    code, out, err = run(["--layers", "4", stub.url("/svc/MapServer"),
                          "--rounds", "1"])
    check(code == 3 and [r[0] for r in stub.requests[-1:]]
          == ["/svc/MapServer/4/query"],
          "--layers 4 queries layer 4")
    for argv, why in (
            ([], "no URL and no tiers"),
            ([stub.url("/svc/MapServer"), "--apply"], "--apply without --out"),
            ([stub.url("/svc/MapServer"), "--wait", "5"],
             "--wait without a gate"),
            ([stub.url("/svc/MapServer"), "--tiers", "t"],
             "--tiers without --before"),
            ([stub.url("/svc/MapServer"), "--before", "t"],
             "--before without --tiers"),
            ([stub.url("/svc/MapServer"), "--tiers", "t", "--before", "b"],
             "URLs together with --tiers"),
            ([stub.url("/svc/MapServer"), "--rounds", "0"], "--rounds 0"),
            ([stub.url("/svc/MapServer"), "--timeout", "0"], "--timeout 0"),
            ([stub.url("/svc/MapServer"), "--interval", "0"], "--interval 0"),
            ([stub.url("/svc/MapServer"), "--max-requests", "0"],
             "--max-requests 0"),
            ([stub.url("/svc/MapServer"), "--min-image-bytes", "-1"],
             "--min-image-bytes -1"),
            ([stub.url("/svc/MapServer"), "--max-miss", "2"], "--max-miss 2"),
            ([stub.url("/svc/MapServer"), "--timeout", "nan"],
             "--timeout nan"),
            ([stub.url("/svc/MapServer"), "--timeout", "inf"],
             "--timeout inf"),
            ([stub.url("/svc/MapServer"), "--timeout", "1e30"],
             "--timeout 1e30"),
            ([stub.url("/svc/MapServer"), "--timeout", "86400.5"],
             "--timeout 86400.5"),
            ([stub.url("/svc/MapServer"), "--interval", "inf"],
             "--interval inf"),
            (["--tiers", "t", "--before", "b", "--wait", "nan"],
             "--wait nan"),
            ([stub.url("/svc/MapServer"), "--layers", ""],
             "--layers with no ids"),
            ([stub.url("/svc/MapServer"), "--faulty", "x"], "--faulty x"),
            ([stub.url("/svc/MapServer"), "--layers", "a,1"], "--layers a,1"),
            (["http://127.0.0.1:1/x/Nope"], "a URL that is not a service")):
        code, out, err = run(argv)
        check(code == 64 and out == "" and err != "",
              "a usage error exits 64 and prints nothing to stdout: " + why)
    # Every prefix case is otherwise a valid run, so a parser that accepted
    # the prefix would run, write or exit 0 instead of exiting 64.
    prefixed = os.path.join(tmp, "prefixed.csv")
    base = [stub.url("/svc/MapServer")]
    for argv, why in (
            (base + ["--out", prefixed, "--ap"], "--ap"),
            (base + ["--out", prefixed, "--app"], "--app"),
            (base + ["--ou", prefixed, "--apply"], "--ou"),
            (base + ["--fault", "1/2"], "--fault"),
            (base + ["--round", "3"], "--round"),
            (base + ["--no-bust", "--rounds", "1"], "--no-bust")):
        code, out, err = run(argv)
        check(code == 64 and out == "" and not os.path.exists(prefixed),
              "a prefix of a flag is refused, not read as the flag: " + why
              + ("  <-- pinned defect" if why == "--ap" else ""))
    code, out, err = run([stub.url("/svc/MapServer"), "--max-requests", "5"])
    check(code == 64 and "Nothing was sampled" in err and out == "",
          "a plan over --max-requests exits 64 before sampling")
    code, out, err = run(["--tiers", "t", "--before", "b", "--wait", "-1"])
    check(code == 64 and "--wait cannot be negative" in err,
          "a negative wait is refused")
    code, out, err = run(["http://203.0.113.9/x/MapServer"], token="abc")
    check(code == 64 and "clear" in err and "abc" not in err,
          "a token with a plain http URL to another host exits 64 before any "
          "request  <-- pinned defect")
    check(_layer_ids("3,3, 4") == [3, 4], "--layers drops a repeated id")

    # ---- --apply is the only thing that writes
    out_path = os.path.join(tmp, "report.csv")
    stub = serve(pool(1, 0, random.Random(3)))
    argv = [stub.url("/svc/MapServer"), "--out", out_path, "--rounds", "17"]
    code, out, err = run(argv)
    check(code == 0 and not os.path.exists(out_path)
          and "Check only" in out and os.listdir(tmp) == [],
          "without --apply nothing is written  <-- pinned defect")
    code, out, err = run(argv + ["--apply"])
    with open(out_path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    check(code == 0 and "wrote " + out_path in out and len(rows) == 1
          and rows[0]["probe"] == "layer 0" and rows[0]["requests"] == "17"
          and rows[0]["verdict"] == PASS,
          "--apply writes the report, one row per probe")
    code, out, err = run([stub.url("/svc/MapServer"), "--out",
                          os.path.join(tmp, "no", "dir", "r.csv"),
                          "--apply", "--rounds", "17"])
    check(code == 2 and "could not write" in err,
          "a report that cannot be written exits 2  <-- pinned defect")

    # ---- the token reaches nobody but the server
    secret = "TOKEN-9f3a77c1"
    leaky = serve(lambda path, params, headers: {
        "body": map_root()} if path.endswith("/MapServer") else {
        "body": json.dumps({"error": {"code": 498, "message":
                                      "invalid %s for 'token=%s'"
                                      % (secret, secret)}}).encode()})
    leak_csv = os.path.join(tmp, "leak.csv")
    code, out, err = run([leaky.url("/svc/MapServer"), "--out", leak_csv,
                          "--apply", "--rounds", "2"], token=secret)
    with open(leak_csv, encoding="utf-8") as handle:
        written = handle.read()
    check(code == 1 and secret not in out + err + written
          and "[token]" in out and "[token]" in written,
          "a token the server echoes back is removed from the screen and "
          "from the report  <-- pinned defect")

    # ---- the ordered-restart gate
    db1 = serve(pool(1, 0, random.Random(2)))
    db2 = serve(pool(1, 0, random.Random(2)))
    app = serve(pool(1, 0, random.Random(2)))
    web = serve(pool(1, 0, random.Random(2)))
    tier_path = os.path.join(tmp, "tiers.txt")
    with open(tier_path, "w", encoding="utf-8") as handle:
        handle.write("# dependency order\ndb: %s %s\napp: %s\nweb: %s\n" % (
            db1.url("/a/MapServer"), db2.url("/a/MapServer"),
            app.url("/a/MapServer"), web.url("/a/MapServer")))
    code, out, err = run(["--tiers", tier_path, "--before", "app"])
    check(code == 0 and "GATE: OPEN. Tier 'app' may restart." in out
          and "[db] " in out and len(db1.requests) > 0
          and len(db2.requests) > 0,
          "the gate for app opens when both db targets pass")
    check(app.requests == [] and web.requests == [],
          "and it never probes the tier being restarted or any tier after it"
          "  <-- pinned defect")
    code, out, err = run(["--tiers", tier_path, "--before", "db"])
    check(code == 64 and "no tier comes before it" in err,
          "the gate for the first tier is a usage error, not a quiet open")
    code, out, err = run(["--tiers", tier_path, "--before", "web",
                          "--rounds", "2"])
    check(code == 3 and "GATE: CLOSED" in out and "not proven healthy" in out,
          "a gate does not open on an undersampled pass  <-- pinned defect")
    down_stub = serve(pool(1, 1, random.Random(2)))
    down_path = os.path.join(tmp, "down.txt")
    with open(down_path, "w", encoding="utf-8") as handle:
        handle.write("db: %s\napp: u\n" % down_stub.url("/a/MapServer"))
    code, out, err = run(["--tiers", down_path, "--before", "app"])
    check(code == 1 and "GATE: CLOSED. Do not restart 'app'" in out
          and len(down_stub.requests) == 2,
          "a failing earlier tier closes the gate after one failed round")
    code, out, err = run(["--tiers", down_path, "--before", "app", "--wait",
                          "0.3", "--interval", "0.05"])
    check(code == 5 and "not proven healthy when --wait ran out" in out
          and "gate closed on attempt 1 (exit 1)" in err
          and "gate closed" not in out,
          "a gate that stays closed through --wait exits 5")
    recovering = {"n": 0}

    def flaky(path, params, headers):
        if path.endswith("/MapServer"):
            recovering["n"] += 1
            if recovering["n"] < 3:
                return {"status": 503, "body": HTML, "ctype": "text/html"}
            return {"body": map_root()}
        return {"body": GOOD}
    flaky_stub = serve(flaky)
    flaky_path = os.path.join(tmp, "flaky.txt")
    with open(flaky_path, "w", encoding="utf-8") as handle:
        handle.write("db: %s\napp: u\n" % flaky_stub.url("/a/MapServer"))
    code, out, err = run(["--tiers", flaky_path, "--before", "app", "--wait",
                          "30", "--interval", "0.05"])
    check(code == 0 and err.count("gate closed on attempt") == 2
          and "GATE: OPEN" in out and "gate closed" not in out,
          "a tier that comes back during --wait opens the gate")
    code, out, err = run(["--tiers", os.path.join(tmp, "absent.txt"),
                          "--before", "app"])
    check(code == 2 and out == "", "an unreadable tiers file exits 2")
    bad_tiers = os.path.join(tmp, "bad.txt")
    with open(bad_tiers, "w", encoding="utf-8") as handle:
        handle.write("no colon here\n")
    code, out, err = run(["--tiers", bad_tiers, "--before", "app"])
    check(code == 64 and "line 1" in err, "a malformed tiers file exits 64")
    code, out, err = run(["--tiers", tier_path, "--before", "app", "--out",
                          tier_path, "--apply"])
    check(code == 64 and "also the --tiers file" in err,
          "--out may not be the tiers file  <-- pinned defect")
    with open(tier_path, encoding="utf-8") as handle:
        check(handle.read().startswith("# dependency order"),
              "and the tiers file was left as it was")

    # ---- audit round 1: each case below was a reproduced defect
    check("GATE:" not in run([stub.url("/svc/MapServer"), "--rounds", "17"])[1],
          "a plain run never prints a GATE line, so a script that greps for "
          "GATE: OPEN cannot read one as an open gate")
    dflt = _parse([])
    check(dflt.timeout == 30.0 and dflt.min_image_bytes == 1000
          and dflt.max_requests == 2000 and dflt.interval == 10.0
          and dflt.faulty == "1/4" and dflt.max_miss == 0.01
          and dflt.wait == 0.0 and not dflt.no_bust_cache,
          "the defaults in the README flag table are the defaults in the code")
    nl_stub = serve(pool(1, 0, random.Random(3)))
    for tail in ("\n", "\r\n"):
        code, out, err = run([nl_stub.url("/svc/MapServer"), "--rounds",
                              "17"], token="NLTOKEN123" + tail)
        seen = nl_stub.requests[-1:]
        check(code == 0 and err == "" and len(seen) == 1
              and seen[0][2].get("X-Esri-Authorization")
              == "Bearer NLTOKEN123",
              "a token with %r on its end is stripped, sent, and not echoed"
              "  <-- pinned defect" % tail)
    for bad_token in ("SECRETab cd", "SECRET\u00e9x", "SECRET\x07x",
                      "SECRET\nx"):
        code, out, err = run([nl_stub.url("/svc/MapServer")],
                             token=bad_token)
        check(code == 64 and out == "" and "SECRET" not in err
              and "SVCSMOKE_TOKEN may hold only" in err,
              "a token with a space, control or non-ASCII character is "
              "refused without being quoted: %s  <-- pinned defect"
              % ascii(bad_token[6:]))
    long_token = "eyJ0b2tlbiI" + "A1b2C3d4E5f6G7h8I9j0" * 12
    long_csv = os.path.join(tmp, "long.csv")
    echoes = (
        ("an error message", {"body": json.dumps({"error": {
            "code": 498, "message": "Invalid token %s supplied" % long_token
        }}).encode()}),
        ("an html page", {"body": ("<html><body>" + "x" * 30 + long_token
                                   + "</body></html>").encode(),
                          "ctype": "text/html"}))
    for what, answer in echoes:
        echo_stub = serve(lambda path, params, headers, a=answer: {
            "body": map_root()} if path.endswith("/MapServer") else a)
        code, out, err = run([echo_stub.url("/svc/MapServer"), "--rounds",
                              "1", "--out", long_csv, "--apply"],
                             token=long_token)
        with open(long_csv, encoding="utf-8") as handle:
            written = handle.read()
        check(code == 1 and long_token[:8] not in out + err + written
              and "[token]" in out + written,
              "a %d character token echoed in %s is removed whole, not cut "
              "to a prefix first  <-- pinned defect"
              % (len(long_token), what))
    # The raw-byte scrub misses a token that the body writes with JSON
    # escapes. The decoded message must be scrubbed before it is cut.
    slash_token = long_token + "/" + "ZZ" * 60
    esc_bodies = (
        ("a slash sent as a JSON escape", json.dumps({"error": {
            "code": 498, "message": "Invalid token %s supplied"
            % slash_token}}).replace("/", "\\/").encode()),
        ("every character sent as a unicode escape", ('{"error": {"code": 498, '
         '"message": "Invalid token %s"}}' % "".join(
             "\\u%04x" % ord(c) for c in long_token)).encode()))
    for what, body in esc_bodies:
        esc_stub = serve(lambda path, params, headers, b=body: {
            "body": map_root()} if path.endswith("/MapServer")
            else {"body": b})
        esc_csv = os.path.join(tmp, "esc.csv")
        code, out, err = run([esc_stub.url("/svc/MapServer"), "--rounds",
                              "1", "--out", esc_csv, "--apply"],
                             token=slash_token if "slash" in what
                             else long_token)
        with open(esc_csv, encoding="utf-8") as handle:
            written = handle.read()
        check(code == 1 and long_token[11:30] not in out + err + written
              and "[token]" in out + written,
              "a token written with %s is removed before the message is cut"
              "  <-- pinned defect" % what)
    # error_text cut the code to 12 characters without scrubbing it.
    code_token = "SECRETtok" + "Z" * 20
    code_body = ('{"error": {"code": "%s", "message": "bad"}}' % "".join(
        "\\u%04x" % ord(c) for c in code_token)).encode()
    code_stub = serve(lambda path, params, headers: {
        "body": map_root()} if path.endswith("/MapServer")
        else {"body": code_body})
    code, out, err = run([code_stub.url("/svc/MapServer"), "--rounds", "1"],
                         token=code_token)
    check(code == 1 and "SECRETtok" not in out + err,
          "a token echoed in the error code with JSON escapes is removed "
          "before the code is cut  <-- pinned defect")
    # argparse echoes the argument it refuses, and a token typed after the
    # wrong flag or into a numeric flag is that argument. The environment may
    # hold no token, so the value is dropped whether or not it is known.
    for argv in (["--token", "SECRETtok123"], ["--rounds=SECRETtok123"],
                 ["--rounds", "SECRETtok123"], ["--apply=SECRETtok123"],
                 ["--token=SECRETtok123"]):
        for known in ("SECRETtok123", None):
            code, out, err = run([stub.url("/svc/MapServer")] + argv,
                                 token=known)
            check(code == 64 and out == "" and "SECRETtok123" not in err
                  and argv[0].split("=")[0] in err,
                  "a secret typed after the wrong flag is not echoed in the "
                  "usage error, %s token set: %s  <-- pinned defect"
                  % ("with a" if known else "with no",
                     argv[0].split("=")[0]))
    # Every other line main() prints from typed text goes through scrub too.
    tok = "SECRETtok9876543210" + "Q" * 50
    tiers_file = os.path.join(tmp, "leak_tiers.txt")
    with open(tiers_file, "w") as handle:
        handle.write("db: http://127.0.0.1:1/a/MapServer\n")
    for label, argv in (
            ("the URL", [tok]),
            ("--layers", ["http://127.0.0.1:1/a/MapServer", "--layers", tok]),
            ("--before", ["--tiers", tiers_file, "--before", tok]),
            ("--tiers", ["--tiers", tok, "--before", "x"]),
            ("--out", ["http://127.0.0.1:1/a/MapServer", "--rounds", "1",
                       "--out", os.path.join(tmp, tok, "x.csv"), "--apply"]),
            ("the port", ["http://127.0.0.1:" + tok + "/a/MapServer"])):
        code, out, err = run(argv, token=tok)
        # A path is echoed, as the user typed it, so only the scrub hides it.
        shows_path = label in ("--tiers", "--out")
        check(code in (2, 64) and tok[:12] not in out + err
              and tok[-12:] not in out + err
              and ("[token]" in err) == shows_path,
              "a token typed into %s is not echoed in the error line  "
              "<-- pinned defect" % label)
        if not shows_path:
            code, out, err = run(argv)
            check(code == 64 and tok[:12] not in out + err
                  and tok[-12:] not in out + err,
                  "a secret typed into %s is not echoed with no token set  "
                  "<-- pinned defect" % label)
    check(scrub_body(b"a SECRET b token=xyz&q=1", "SECRET")
          == b"a [token] b token=[token]&q=1"
          and scrub_body(b"plain", None) == b"plain",
          "scrub_body removes the token value and any token= parameter")
    quoted = "Ab\"cd'ef&gh+ij"
    check(scrub('<a href="?token=%s">' % quoted, quoted)
          == '<a href="?token=[token]">'
          and scrub_body(('x token=%s y' % quoted).encode(), quoted)
          == b"x token=[token] y",
          "a token that holds a quote or an ampersand is removed whole, "
          "not cut at that character  <-- pinned defect")
    kind, detail, status = judge(MAP_SERVER, Reply(
        302, "", b"", REDIRECT, "redirected to /x/" + "T" * 300), 1, "T" * 300)
    check(kind == REDIRECT and "TTTTTTTT" not in detail
          and "[token]" in detail,
          "a token in a redirect address is removed before it is cut"
          "  <-- pinned defect")
    for bad_url in ("alice:hunter2pw@gis.example.com/arcgis/rest/services/A/"
                    "MapServer", "alice:hunter2pw@gis.example.com:6443/arcgis"
                    "/rest/services/A/MapServer", "alice:hunter2pw@h/x/Other"):
        raises(lambda b=bad_url: check_target(b, None),
               "a URL typed without a scheme but with a password is refused")
        try:
            check_target(bad_url, None)
        except ValueError as exc:
            check("hunter2pw" not in str(exc),
                  "and the refusal never repeats the password"
                  "  <-- pinned defect")
    for bad_url in ("https://ho st/x/MapServer", "https://h.example/\u00e9/"
                    "MapServer", "https://h.example/x/Map\tServer"):
        raises(lambda b=bad_url: check_target(b, None),
               "a URL with a space, a control or a non-ASCII character is a "
               "usage error, not a failed service: %r  <-- pinned defect"
               % ascii(bad_url[8:20]))
    reply = make_fetcher(None, 5)(serve(lambda path, params, headers: {
        "status": 302, "headers": {"Location": "http://[::1/x"}}).url("/x"))
    check(reply.error == REDIRECT
          and reply.detail == "redirected to an unreadable address",
          "a malformed Location header is a REDIRECT finding, not a crash"
          "  <-- pinned defect")
    check(classify_features(b"\xef\xbb\xbf" + GOOD)[0] == OK,
          "a JSON body that starts with a byte order mark is read"
          "  <-- pinned defect")
    check("(HTTP 200, recorded only)" in "\n".join(describe(
        [result(0, root=(SERVER_ERROR, "d", 200))], ctx))
          and "(HTTP" not in "\n".join(describe([down], ctx)),
          "a failed root line carries the status when there was one"
          "  <-- pinned defect")
    check("Cache busting was off" in "\n".join(describe([good], ctx))
          and "Cache busting" not in "\n".join(
              describe([good], dict(ctx, bust=True))),
          "a PASS says when the repeated requests were not cache-busted"
          "  <-- pinned defect")
    code, out, err = run([stub.url("/svc/MapServer"), "--rounds", "17"])
    check(code == 0 and "VERDICT: PASS" in out
          and "Cache busting" not in out
          and any("_svcsmoke" in r[1] for r in stub.requests),
          "a run busts the cache by default and carries no cache note"
          "  <-- pinned defect")
    code, out, err = run([stub.url("/svc/MapServer"), "--rounds", "17",
                          "--no-bust-cache"])
    check(code == 0 and "Cache busting was off" in out,
          "--no-bust-cache turns the busting off and a PASS says so")
    # A cache keyed on the URL answers every round of a probe from one stored
    # reply, so 17 rounds are one draw. Busting makes them 17 draws.
    for flags, expect in (([], 1), (["--no-bust-cache"], 0)):
        stored = {}
        inner = pool(8, 2, random.Random(33))

        def cached(path, params, headers, stored=stored, inner=inner):
            key = (path, tuple(sorted(params.items())))
            if key not in stored:
                stored[key] = inner(path, params, headers)
            return stored[key]
        cache_stub = serve(cached)
        code, out, err = run([cache_stub.url("/svc/MapServer"), "--faulty",
                              "2/8"] + flags)
        check(code == expect,
              "a cache in front of a pool with 2 of 8 bad is %s %s"
              % ("caught" if expect else "passed with", "by default"
                 if not flags else "when busting is off")
              + ("  <-- pinned defect" if not flags else ""))
    check(status_note(503, HTTP_STATUS) == "" and status_note(None, OK) == ""
          and status_note(503, NOT_JSON) == " (HTTP 503, recorded only)",
          "only a failure that the body decides is labelled 'recorded only'"
          "  <-- pinned defect")
    status_stub = serve(lambda path, params, headers: {"body": map_root()}
                        if path.endswith("/MapServer")
                        else {"body": GOOD, "status": 503})
    code, out, err = run([status_stub.url("/svc/MapServer"), "--rounds", "2"])
    check(code == 1 and "HTTP_STATUS x2" in out
          and "HTTP 503 with a good body" in out
          and "recorded only" not in out,
          "a good body under HTTP 503 fails, and the line does not say the "
          "status was only recorded  <-- pinned defect")
    code, calls, said = gate_of([1], 0.5, 1.0)
    check(code == 5 and len(calls) == 1,
          "a --wait shorter than --interval is one look, then exit 5")

    # A map service published without the Data capability draws maps and
    # refuses every layer query. It is probed through its export instead.
    check(can_query({"capabilities": "Map,Query,Data"})
          and can_query({"capabilities": " map , DATA "})
          and can_query({}) and can_query({"capabilities": 5})
          and not can_query({"capabilities": "Map"})
          and not can_query({"capabilities": "Map,Query"}),
          "only a capabilities string without Data stops the layer queries")

    def drawn_only(path, params, headers):
        if path.endswith("/MapServer"):
            return {"body": json.dumps({
                "capabilities": "Map", "fullExtent": EXTENT,
                "layers": [{"id": 0, "subLayerIds": None}]}).encode()}
        if path.endswith("/MapServer/0"):
            return {"body": json.dumps({"id": 0, "name": "L0"}).encode()}
        return {"body": PNG, "ctype": "image/png"}
    stub = serve(drawn_only)
    res = survey([target(stub, "/draw/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    asked = [r for r in stub.requests if r[0].endswith("/export")]
    check(res.verdict == PASS and res.requests == 8 and len(asked) == 4
          and not any(r[0].endswith("query") for r in stub.requests)
          and all(r[1]["format"] == "png" and r[1]["f"] == "image"
                  and r[1]["size"] == "400,400" for r in asked),
          "a map service without Data is probed through export as image bytes"
          ", never through a layer query  <-- pinned defect")
    check([p.name for p in build_plan(MAP_SERVER, {
        "capabilities": "Map,Query", "layers": [{"id": 4}]}, [])[0]]
          == ["layer 4"],
          "a map service without Data and without an extent is still queried"
          ", as before  <-- pinned defect")

    # ---- invalid layers. A layer that the root lists can still fail to load.
    # An export cannot see it, so a service that is not queried reads the
    # layer's own resource, and any service does with --layer-resources.
    layer_doc = json.dumps({"id": 1, "name": "L1", "type": "Feature Layer",
                            "capabilities": "Map,Query,Data"}).encode()
    check(classify_layer(layer_doc, 1)[0] == OK
          and classify_layer(layer_doc, 0)[0] == BAD_LAYER
          and classify_layer(b'{"name": "x"}', 1)[0] == BAD_LAYER
          and classify_layer(b'{"id": true}', 1)[0] == BAD_LAYER
          and classify_layer(b'{"id": "1"}', 1)[0] == BAD_LAYER,
          "a layer resource passes only when its id is the layer asked for  "
          "<-- pinned defect")
    check(classify_layer(ERR, 1)[0] == SERVER_ERROR
          and classify_layer(HTML, 1)[0] == NOT_JSON
          and classify_layer(b"[]", 1)[0] == NOT_JSON,
          "a layer resource that is an error, a page or not an object fails")
    check(judge(MAP_SERVER, Reply(503, "application/json", layer_doc), 1000,
                None, 1)[0] == HTTP_STATUS
          and judge(MAP_SERVER, Reply(200, "application/json", layer_doc),
                    1000, None, 1)[0] == OK,
          "a good layer resource under HTTP 503 fails, and the status never "
          "passes it")
    echoed = json.dumps({"error": {"code": 498, "message":
                                   "bad token SECRET123"}}).encode()
    check("SECRET123" not in judge(MAP_SERVER, Reply(200, "application/json",
                                                    echoed), 1000,
                                   "SECRET123", 1)[1],
          "a token echoed by a failing layer resource is removed from the "
          "detail")

    # ---- layer types. Esri's Map Service page shows type on each root layer
    # entry. A layer that names a type other than Feature Layer is read
    # through its resource, because it is not known to answer a query.
    typed = {"layers": [{"id": 0, "type": "Feature Layer"},
                        {"id": 1, "type": "Raster Layer"},
                        {"id": 2, "type": " feature layer "},
                        {"id": 3, "type": None}, {"id": 4, "type": 7},
                        {"id": 5, "type": "Annotation Layer",
                         "subLayerIds": [6]}, {"id": True, "type": "x"},
                        "x"]}
    check(described_only(typed) == set([1, 5])
          and described_only({"layers": "x"}) == set()
          and described_only({}) == set(),
          "only a string type other than Feature Layer is read by resource")
    check([p.name for p in build_plan(MAP_SERVER, typed, [])[0]]
          == ["layer 0", "layer 1 resource", "layer 2", "layer 3", "layer 4"]
          and [p.name for p in build_plan(FEATURE_SERVER, typed, [1, 0],
                                          True)[0]]
          == ["layer 1 resource", "layer 0 resource", "layer 0"],
          "a layer of another type gets a resource probe and no query, "
          "with or without --layer-resources")

    def raster_script(raster_ok):
        def script(path, params, headers):
            if path.endswith("/MapServer"):
                return {"body": json.dumps({"capabilities": "Map,Query,Data",
                                            "layers": [
                    {"id": 0, "subLayerIds": None, "type": "Feature Layer"},
                    {"id": 1, "subLayerIds": None, "type": "Raster Layer"}]
                    }).encode()}
            if path.endswith("/MapServer/1"):
                return {"body": json.dumps({"id": 1}).encode() if raster_ok
                        else ERR}
            return {"body": GOOD}
        return script
    stub = serve(raster_script(True))
    res = survey([target(stub, "/ras/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    check(res.verdict == PASS and res.requests == 6
          and not any(r[0].endswith("/1/query") for r in stub.requests),
          "a healthy map service with a raster layer in its root passes, and "
          "the raster layer is not queried  <-- pinned defect")
    stub = serve(raster_script(False))
    res = survey([target(stub, "/ras/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and "layer 1 resource" in [
        s_.name for s_ in res.stats if s_.failed],
          "a raster layer whose resource is an error still fails the service")
    group_doc = {"capabilities": "Map,Query,Data", "layers": [
        {"id": 0, "subLayerIds": None, "type": "Feature Layer"},
        {"id": 1, "subLayerIds": [], "type": "Group Layer"}]}
    check([(p.name, p.resource) for p in build_plan(MAP_SERVER, group_doc,
                                                    [])[0]]
          == [("layer 0", False), ("layer 1 resource", True)],
          "a childless entry typed Group Layer is described and never "
          "queried  <-- pinned defect")

    # A map service whose only layers are not feature layers returns no feature
    # to query, so a layer description alone must not pass it.
    raster_only = {"capabilities": "Map,Query,Data", "fullExtent": EXTENT,
                   "layers": [{"id": 0, "subLayerIds": None,
                               "type": "Raster Layer"}]}
    check([p.name for p in build_plan(MAP_SERVER, raster_only, [])[0]]
          == ["view overview", "view detail", "layer 0 resource"]
          and build_plan(MAP_SERVER, dict(raster_only, fullExtent=None),
                         [])[0] == []
          and "description alone" in build_plan(
              MAP_SERVER, dict(raster_only, fullExtent=None), [])[1]
          and build_plan(FEATURE_SERVER, raster_only, [])[0] == [],
          "a service of only non-feature layers is exported, or probes "
          "nothing, never passed on a description alone  <-- pinned defect")

    def raster_only_script(path, params, headers):
        if path.endswith("/MapServer"):
            return {"body": json.dumps(raster_only).encode()}
        if path.endswith("/MapServer/0"):
            return {"body": json.dumps({"id": 0}).encode()}
        return {"body": HTML, "ctype": "text/html"}
    stub = serve(raster_only_script)
    res = survey([target(stub, "/ras/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and "view overview" in [
        s_.name for s_ in res.stats if s_.failed],
          "a raster-only map service whose export returns an HTML page fails "
          "though its layer description is valid  <-- pinned defect")

    doc3 = {"layers": [{"id": 0}, {"id": 1}, {"id": 2, "subLayerIds": [3]},
                       {"id": 3}]}
    names = [p.name for p in build_plan(MAP_SERVER, doc3, [], True)[0]]
    check(names == ["layer 0 resource", "layer 0", "layer 1 resource",
                    "layer 1", "layer 3 resource", "layer 3"]
          and [p.name for p in build_plan(MAP_SERVER, doc3, [])[0]]
          == ["layer 0", "layer 1", "layer 3"]
          and [p.name for p in build_plan(FEATURE_SERVER, doc3, [1],
                                          True)[0]]
          == ["layer 1 resource", "layer 1"],
          "the layer resources are planned only on request, and --layers "
          "narrows them")
    check([p.name for p in build_plan(IMAGE_SERVER, {"extent": EXTENT}, [],
                                      True)[0]]
          == ["view overview", "view detail"],
          "an ImageServer has no layer, so --layer-resources adds nothing")
    check(probe_url("http://h/s/MapServer", build_plan(
        MAP_SERVER, doc3, [], True)[0][0], 4)
          == "http://h/s/MapServer/0?f=json&_svcsmoke=4",
          "a layer resource request is the layer URL with f=json and no "
          "query")

    export_doc = json.dumps({
        "capabilities": "Map", "fullExtent": EXTENT,
        "layers": [{"id": 0}, {"id": 1}, {"id": 2}]}).encode()

    def drawn_pool(m, bad, rng, wrong_id=False):
        """A Map-only service on m instances whose first `bad` fail layer 1's
        resource while every export still draws."""
        def script(path, params, headers):
            if path.endswith("/MapServer"):
                return {"body": export_doc}
            if path.endswith("/export"):
                return {"body": PNG, "ctype": "image/png"}
            layer = int(path.rsplit("/", 1)[1])
            if layer == 1 and int(rng.random() * m) < bad:
                return {"body": json.dumps({"id": 9}).encode() if wrong_id
                        else ERR}
            return {"body": json.dumps({"id": layer}).encode()}
        return script
    stub = serve(drawn_pool(8, 2, random.Random(5)))
    res = survey([target(stub, "/dp/MapServer")], opts(rounds=17, needed=17),
                 make_fetcher(None, 5))[0]
    by_name = dict((s.name, s) for s in res.stats)
    check(res.verdict == FAIL and exit_code([res]) == 1
          and by_name["layer 1 resource"].failed > 0
          and by_name["layer 1 resource"].kinds == {SERVER_ERROR:
                                                    by_name["layer 1 "
                                                            "resource"].failed}
          and by_name["layer 0 resource"].failed == 0
          and by_name["view overview"].failed == 0
          and by_name["view detail"].failed == 0
          and res.requests == 17 + 17 * 5,
          "a layer that fails to load on 2 of 8 instances fails a map service "
          "whose export still draws  <-- pinned defect")
    lines = describe([res], {"rounds": 17, "needed": 17, "fraction": 0.25,
                             "faulty": "2/8", "max_miss": 0.01, "bust": True,
                             "rounds_note": ""})
    check(any(line.startswith("     layer 1 resource: ") and "SERVER_ERROR"
              in line for line in lines),
          "the report names the layer whose resource failed")
    stub = serve(drawn_pool(8, 8, random.Random(5), wrong_id=True))
    res = survey([target(stub, "/dw/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and stat(res, 3).name == "layer 1 resource"
          and stat(res, 3).kinds == {BAD_LAYER: 2}
          and "has id 9" in first(res, 3)[1],
          "a resource that describes another layer fails as BAD_LAYER")
    stub = serve(drawn_pool(8, 8, random.Random(5)))
    res = survey([target(stub, "/dl/MapServer")], opts(rounds=2, layers=[0]),
                 make_fetcher(None, 5))[0]
    check(res.verdict == PASS
          and [s.name for s in res.stats] == ["view overview", "view detail",
                                              "layer 0 resource"],
          "--layers leaves a failing layer resource out of a map service "
          "probed through its export")

    def broken_layer(path, params, headers):
        if path.endswith("/MapServer"):
            return {"body": map_root(((0, None), (1, None)))}
        if path.endswith("/MapServer/1"):
            return {"body": ERR}
        if path.endswith("/query"):
            return {"body": GOOD}
        return {"body": json.dumps({"id": int(path.rsplit("/", 1)[1])}
                                   ).encode()}
    stub = serve(broken_layer)
    res = survey([target(stub, "/bl/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    plain = [r[0] for r in stub.requests]
    check(res.verdict == PASS and res.requests == 6
          and not any(p.endswith("/MapServer/0") or p.endswith("/MapServer/1")
                      for p in plain),
          "without --layer-resources a queried map service reads no layer "
          "resource")
    stub = serve(broken_layer)
    res = survey([target(stub, "/bl/MapServer")],
                 opts(rounds=2, resources=True), make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and res.requests == 10
          and [s.failed for s in res.stats] == [0, 0, 2, 0]
          and stat(res, 2).name == "layer 1 resource",
          "with --layer-resources a layer whose resource fails while its "
          "query still reads is FAILED  <-- pinned defect")
    raises(lambda: survey([target(stub, "/bl/MapServer")],
                          opts(rounds=2, resources=True, max_requests=8),
                          make_fetcher(None, 5)),
           "the layer resource requests count against --max-requests")

    code, out, err = run([stub.url("/bl/MapServer"), "--layer-resources",
                          "--rounds", "2"])
    check(code == 1 and "layer 1 resource: 2 of 2 failed" in out,
          "--layer-resources on the command line fails the broken layer")
    code, out, err = run([stub.url("/bl/MapServer"), "--rounds", "2",
                          "--layers", "0"])
    check(code == 3 and "resource" not in out,
          "a run without the flag reads no layer resource")
    csv_path = os.path.join(tmp, "layers.csv")
    code, out, err = run([stub.url("/bl/MapServer"), "--layer-resources",
                          "--rounds", "2", "--out", csv_path, "--apply"])
    with open(csv_path, encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    check(code == 1 and [r["probe"] for r in rows] == [
        "layer 0 resource", "layer 0", "layer 1 resource", "layer 1"]
          and rows[2]["kinds"] == "SERVER_ERROR:2",
          "the report file has one row for each layer resource probe")

    # A gate that has polled must still print nothing to stdout before a
    # usage error.
    shrink = {"n": 0}

    def shrinking(path, params, headers):
        shrink["n"] += 1
        if shrink["n"] == 1:
            return {"status": 503, "body": HTML, "ctype": "text/html"}
        return {"body": map_root(tuple((i, None) for i in range(50)))}
    shrink_stub = serve(shrinking)
    shrink_path = os.path.join(tmp, "shrink.txt")
    with open(shrink_path, "w", encoding="utf-8") as handle:
        handle.write("db: %s\napp: u\n" % shrink_stub.url("/a/MapServer"))
    code, out, err = run(["--tiers", shrink_path, "--before", "app",
                          "--wait", "30", "--interval", "0.05",
                          "--max-requests", "100"])
    check(code == 64 and out == "" and "gate closed on attempt 1" in err
          and "--max-requests" in err,
          "a usage error after a gate has polled still prints nothing to "
          "stdout  <-- pinned defect")

    link_path = os.path.join(tmp, "tiers-link.txt")
    with contextlib.suppress(OSError):
        os.link(tier_path, link_path)
    # Where the file system cannot link, link_path is a new file and the run
    # is an ordinary one, so the check holds on any host.
    code, out, err = run(["--tiers", tier_path, "--before", "app",
                          "--out", link_path, "--apply"])
    check(not _same_file(tier_path, link_path)
          or (code == 64 and "also the --tiers file" in err),
          "--out may not be a hard link to the tiers file"
          "  <-- pinned defect")
    code, out, err = run(["--tiers", tier_path, "--before", "app", "--out",
                          os.path.join(tmp, "no", "dir", "r.csv"), "--apply"])
    check(code == 2 and "GATE: OPEN" not in out
          and "GATE: CLOSED. Do not restart 'app': the report could not be "
          "written." in out and "could not write" in err,
          "a gate whose report cannot be written is closed, never OPEN, and "
          "exits 2  <-- pinned defect")

    # ---- cases the README Limits section states, so each one is exercised
    check(classify_features(gzip.compress(GOOD))[0] == NOT_JSON,
          "a body gzip-compressed by a proxy is NOT_JSON, so the service "
          "reads as failed")
    check(classify_features(b'{"features": [null]}')[0] == OK
          and classify_features(b'{"features": [{}]}')[0] == OK,
          "a features list passes whatever its entries hold")
    check(build_plan(MAP_SERVER, {"tables": [{"id": 0, "name": "t"}]}, [])
          == ([], "the service lists no layer to query"),
          "a service whose root lists only stand-alone tables probes nothing")

    class Canned(object):
        """A response object for _reply: a status, headers and a body."""

        def __init__(self, status, headers, body=b""):
            self.status, self.headers, self.body = status, headers, body

        def getcode(self):
            return self.status

        def read(self, size):
            return self.body[:size]
    short = _reply(Canned(200, {"Content-Type": "image/png"}, PNG[:100]),
                   MAX_BODY)
    check(short.error is None and classify_image(
        short.ctype, short.body, 0)[0] == OK,
          "without a Content-Length a cut-short image cannot be told from a "
          "whole one")

    def blank_png():
        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))
        rows = (b"\x00" + b"\x00" * (4 * IMAGE_SIDE)) * IMAGE_SIDE
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(
            ">IIBBBBB", IMAGE_SIDE, IMAGE_SIDE, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    blank = blank_png()
    check(len(blank) < DEFAULT_MIN_IMAGE_BYTES
          and classify_image("image/png", blank, DEFAULT_MIN_IMAGE_BYTES)[0]
          == SMALL_IMAGE,
          "a transparent blank 400 by 400 PNG is under the default minimum, "
          "so an empty image service view fails")

    # ---- audit round 2: each case below was a reproduced defect
    for what, bad_url in (
            ("user name", "https://sekret-user@h.example/x/MapServer"),
            ("password", "https://:sekretpw@h.example/x/MapServer")):
        raises(lambda b=bad_url: check_target(b, None),
               "a URL that holds only a %s is refused  <-- pinned defect"
               % what)

    # A FeatureServer is a supported kind. Its capabilities list has no Data,
    # and it still has to be queried, never exported.
    def feature_root(path, params, headers):
        if path.endswith("/FeatureServer"):
            return {"body": json.dumps({
                "capabilities": "Query,Create,Update,Delete",
                "fullExtent": EXTENT,
                "layers": [{"id": 0, "subLayerIds": None}]}).encode()}
        return {"body": GOOD}
    feature_stub = serve(feature_root)
    res = survey([target(feature_stub, "/f/FeatureServer", FEATURE_SERVER)],
                 opts(rounds=2), make_fetcher(None, 5))[0]
    check(res.verdict == PASS and res.requests == 4
          and [r[0] for r in feature_stub.requests]
          == ["/f/FeatureServer", "/f/FeatureServer/0/query",
              "/f/FeatureServer", "/f/FeatureServer/0/query"],
          "a FeatureServer is queried layer by layer and never exported  "
          "<-- pinned defect")
    code, out, err = run([feature_stub.url("/f/FeatureServer")])
    check(code == 0 and "VERDICT: PASS" in out
          and not any(r[0].endswith("/export") for r in feature_stub.requests),
          "a FeatureServer URL on the command line passes on a feature")
    FULL = {"fullExtent": EXTENT, "layers": [{"id": 4}]}
    check([p.name for p in build_plan(FEATURE_SERVER, dict(
        FULL, capabilities="Query"), [])[0]] == ["layer 4"]
          and [p.name for p in build_plan(MAP_SERVER, dict(
              FULL, capabilities="Query,Data"), [])[0]] == ["layer 4"]
          and [p.name for p in build_plan(MAP_SERVER, FULL, [])[0]]
          == ["layer 4"]
          and [p.name for p in build_plan(MAP_SERVER, dict(
              FULL, capabilities="Map,Query,Data"), [])[0]]
          == ["layer 4", "view overview", "view detail"]
          and [p.name for p in build_plan(MAP_SERVER, dict(
              {"layers": FULL["layers"]}, capabilities="Map,Data"), [])[0]]
          == ["layer 4"],
          "a feature service is never exported, and a map service that lists "
          "Map and Data is queried and exported  <-- pinned defect")

    # The service root is read every round, because a pool instance can serve
    # a bad root and good layers. A root read once let such an instance pass.
    def root_pool(m, bad, rng, nth=None):
        seen = {"roots": 0}

        def script(path, params, headers):
            if path.endswith("/MapServer"):
                seen["roots"] += 1
                failing = (seen["roots"] == nth if nth
                           else int(rng.random() * m) < bad)
                return {"body": ERR if failing else map_root()}
            return {"body": GOOD}
        return script
    stub = serve(root_pool(8, 2, random.Random(5)))
    res = survey([target(stub, "/rp/MapServer")], opts(rounds=17, needed=17),
                 make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and exit_code([res]) == 1
          and root_of(res)[0] == SERVER_ERROR
          and all(s.failed == 0 for s in res.stats)
          and res.requests == 17 + 17
          and "root: SERVER_ERROR" in "\n".join(describe([res], ctx)),
          "a service root that fails on 2 of 8 instances fails the run "
          "though every layer query passes  <-- pinned defect")
    stub = serve(root_pool(1, 0, None, nth=3))
    res = survey([target(stub, "/rp/MapServer")], opts(rounds=5),
                 make_fetcher(None, 5))[0]
    check(res.verdict == FAIL and root_of(res)[0] == SERVER_ERROR
          and res.requests == 10,
          "a root that fails only on the third round is still a FAIL")
    stub = serve(root_pool(1, 0, None, nth=2))
    res = survey([target(stub, "/rp/MapServer")], opts(rounds=5),
                 make_fetcher(None, 5), stop_on_fail=True)[0]
    check(res.verdict == FAIL and res.requests == 4,
          "a gate stops at the round a failed root shows in")

    # A map service that lists Map and Data is queried, and its export was
    # never asked. An export that fails on 2 of 8 instances passed with exit 0.
    data_root = json.dumps({
        "capabilities": "Map,Query,Data", "fullExtent": EXTENT,
        "layers": [{"id": 0, "subLayerIds": None}]}).encode()

    def data_pool(m, bad, rng, image=PNG):
        def script(path, params, headers):
            if path.endswith("/MapServer"):
                return {"body": data_root}
            if path.endswith("/query"):
                return {"body": GOOD}
            if int(rng.random() * m) < bad:
                return {"body": ERR}
            return {"body": image, "ctype": "image/png"}
        return script
    stub = serve(data_pool(8, 2, random.Random(5)))
    res = survey([target(stub, "/dx/MapServer")], opts(rounds=17, needed=17),
                 make_fetcher(None, 5))[0]
    by_name = dict((s.name, s) for s in res.stats)
    check(res.verdict == FAIL and exit_code([res]) == 1
          and by_name["layer 0"].failed == 0
          and by_name["view overview"].failed > 0
          and by_name["view overview"].kinds == {NOT_IMAGE: by_name[
              "view overview"].failed}
          and res.requests == 17 + 17 * 3,
          "a map service with Data whose export fails on 2 of 8 instances "
          "fails  <-- pinned defect")
    stub = serve(data_pool(1, 0, random.Random(5), image=blank))
    res = survey([target(stub, "/db/MapServer")], opts(rounds=2),
                 make_fetcher(None, 5))[0]
    check(res.verdict == PASS and res.requests == 8,
          "a valid blank map export is not a failed probe, because a sparse "
          "view draws one  <-- pinned defect")

    # Every extent above is centred on 0. A real Web Mercator extent is not.
    views, why = views_from_root({"extent": {
        "xmin": -9200000, "ymin": 3300000, "xmax": -9100000, "ymax": 3500000,
        "spatialReference": {"wkid": 3857}}})
    check([v.bbox for v in views]
          == [(-9250000.0, 3300000.0, -9050000.0, 3500000.0),
              (-9151000.0, 3399000.0, -9149000.0, 3401000.0)],
          "a tall extent away from the origin gets a square overview and a "
          "1/100 detail around its centre  <-- pinned defect")
    views, why = views_from_root({"extent": {
        "xmin": -9200000, "ymin": 3300000, "xmax": -9000000, "ymax": 3350000,
        "spatialReference": {"wkid": 3857}}})
    check([v.bbox for v in views]
          == [(-9200000.0, 3225000.0, -9000000.0, 3425000.0),
              (-9101000.0, 3324000.0, -9099000.0, 3326000.0)],
          "a wide extent away from the origin is squared on its width")

    # The report text, the CSV and the trailing lines, pinned whole.
    plain = describe([good, bad], ctx)
    check("nothing probed" not in "\n".join(plain)
          and "root:" not in "\n".join(plain),
          "a target with a plan prints no 'nothing probed' or 'root' line"
          "  <-- pinned defect")
    lines = describe([good], ctx)
    check(lines[-2] == "" and lines[-1].startswith("VERDICT: PASS. ")
          and lines[-1].endswith("could have answered repeated requests."),
          "the cache note ends the VERDICT line, not the blank line before it"
          "  <-- pinned defect")
    stat_two = ProbeStat("p")
    for outcome in ((OK, "", 200), (NOT_JSON, "first", 200),
                    (SERVER_ERROR, "second", 500)):
        stat_two.add(outcome)
    check(stat_two.first == (NOT_JSON, "first", 200)
          and (stat_two.requests, stat_two.failed) == (3, 2)
          and stat_two.kinds == {NOT_JSON: 1, SERVER_ERROR: 1},
          "the first failure of a probe is kept, not replaced by the last"
          "  <-- pinned defect")
    rooted = result(0, root=(NOT_JSON, "not JSON, page titled 'Down'", 503))
    rooted.verdict = FAIL
    row = report_rows([rooted])[0]
    check(row["first_failure"] == "not JSON, page titled 'Down'"
          and (row["failed"], row["kinds"]) == (1, NOT_JSON),
          "a failed root writes its failure text to first_failure, not its "
          "status  <-- pinned defect")
    ok_stub = serve(pool(1, 0, random.Random(3)))
    code, out, err = run([ok_stub.url("/svc/MapServer")])
    check(code == 0 and "Check only" not in out and "not written" not in out
          and out.rstrip().endswith("It says nothing about a smaller share."),
          "a run without --out prints no 'not written' line  "
          "<-- pinned defect")
    code, out, err = run(["--before", "app"])
    check(code == 64 and "--tiers and --before go together" in err,
          "--before alone, with no URL, is refused for that reason"
          "  <-- pinned defect")

    # A Location header that carries user:password@ must not print it.
    reply = make_fetcher(None, 5)(serve(lambda path, params, headers: {
        "status": 302, "headers": {
            "Location": "http://alice:hunter2pw@127.0.0.1:1/login"}}).url("/x"))
    check(reply.error == REDIRECT
          and reply.detail == "redirected to 127.0.0.1:1/login"
          and "hunter2pw" not in reply.detail and "alice" not in reply.detail,
          "a redirect to an address with a password does not print it"
          "  <-- pinned defect")
    kind, detail, status = judge(IMAGE_SERVER, Reply(
        200, "x" * 30 + long_token, HTML), 1, long_token)
    check(kind == NOT_IMAGE and "eyJ0b2t" not in detail
          and "[token]" in detail,
          "a token echoed in the Content-Type header is removed before the "
          "type is cut  <-- pinned defect")
    # A Content-Length of a superscript two passes isdigit() and fails int().
    odd = _reply(Canned(200, {"Content-Type": "image/png",
                              "Content-Length": "\u00b2"}, PNG), MAX_BODY)
    check(odd.error is None and odd.body == PNG,
          "a Content-Length that is not ASCII digits is ignored, not a "
          "crash  <-- pinned defect")
    check(pick_layers({"layers": [{"id": 0}, {"id": 1}, {"id": 0}]}, [])
          == [0, 1],
          "a layer id the root lists twice is probed once  <-- pinned defect")

    # ---- the token forms the README Limits section states
    slash = "TOK/abc9"
    escaped = json.dumps({"error": {"message": "bad " + slash}}).encode(
    ).replace(b"/", b"\\/")
    check(b"TOK\\/abc9" in escaped
          and "TOK" not in judge(MAP_SERVER, Reply(200, "", escaped), 1,
                                 slash)[1],
          "a token the server echoes with its slash JSON-escaped is still "
          "removed")
    cut_token = 'ab/cd"ef' + chr(92) + 'gh1234567890XYZ'
    json_form = json.dumps(cut_token)[1:-1]
    for what, echoed in (
            ("a slash", json_form.replace("/", chr(92) + "/")),
            ("a quote and a backslash", json_form),
            ("every character as a lower case unicode escape", "".join(
                chr(92) + "u%04x" % ord(c) for c in cut_token)),
            ("every character as an upper case unicode escape", "".join(
                chr(92) + "u%04X" % ord(c) for c in cut_token))):
        body = ('{"error": {"message": "bad token %s"' % echoed).encode()
        detail = judge(MAP_SERVER, Reply(200, "", body), 1, cut_token)[1]
        check("1234567890" not in detail and "[token]" in detail,
              "a token written with JSON escapes inside a body that is cut "
              "off is removed, %s  <-- pinned defect" % what)
    check(token_forms(None) == []
          and token_forms("a/b")[-1] == "a/b"
          and len(token_forms("a/b")) == 4,
          "the token forms are empty with no token and longest first")
    quoted = json.dumps({"error": {"message": "bad TOK%2Fabc9"}}).encode()
    check("TOK%2Fabc9" in judge(MAP_SERVER, Reply(200, "", quoted), 1,
                                slash)[1],
          "a token the server echoes URL-encoded is not removed")

    # ---- boundaries: the value on each side of every limit
    check(parse_faulty("4/4") == 1.0 and parse_faulty("10000/10000") == 1.0
          and parse_faulty("1/10000") == 0.0001,
          "--faulty accepts K equal to M, and M of 10000")
    check(classify_image("image/png", PNG[:1000], 1000)[0] == OK
          and classify_image("image/png", PNG[:999], 1000)[0] == SMALL_IMAGE,
          "an image of exactly --min-image-bytes passes, one byte less fails")
    check(make_fetcher(None, 5, max_body=100)(big.url("/x")).error is None
          and make_fetcher(None, 5, max_body=99)(big.url("/x")).error
          == TOO_LARGE,
          "a body of exactly the cap is read, one byte over it is TOO_LARGE")
    check([_reply(Canned(status, {"Location": "/a"}), MAX_BODY).error
           for status in (299, 300, 399, 400)] == [None, REDIRECT, REDIRECT,
                                                   None],
          "a 3xx status, 300 through 399, is a redirect and no other is")
    stub = serve(pool(1, 0, random.Random(1)))
    check(len(survey([target(stub, "/svc/MapServer")],
                     opts(rounds=3, max_requests=6), make_fetcher(None, 5))
              [0].stats) == 1,
          "a plan exactly equal to --max-requests is sampled")
    raises(lambda: survey([target(stub, "/svc/MapServer")],
                          opts(rounds=3, max_requests=5),
                          make_fetcher(None, 5)),
           "and a plan one over it is refused")
    code, out, err = run([ok_stub.url("/svc/MapServer"), "--max-requests",
                          "1"])
    check(code == 64 and "Nothing was sampled" in err
          and "must be at least 1" not in err,
          "--max-requests 1 is a valid limit, and the plan is what is "
          "refused")
    code, out, err = run(["--tiers", tier_path, "--before", "app", "--wait",
                          "86400", "--interval", "86400", "--timeout",
                          "86400"])
    check(code == 0 and "GATE: OPEN" in out,
          "--wait, --interval and --timeout accept exactly 86400 seconds")
    check(check_target("http://h.example/!/MapServer", None)[1] == MAP_SERVER
          and check_target("http://h.example/~/MapServer", None)[1]
          == MAP_SERVER,
          "the printable ASCII characters '!' and '~' are allowed in a URL")
    raises(lambda: check_target("http://h.example/\x7f/MapServer", None),
           "DEL is refused in a URL")
    raises(lambda: check_target("http://h.example/ /MapServer", None),
           "a space is refused in a URL")
    raises(lambda: check_target("http://h.example/x/MapServer?", None),
           "a bare question mark is refused in a URL  <-- pinned defect")
    raises(lambda: check_target("http://h.example/x/MapServer#", None),
           "a bare fragment mark is refused in a URL  <-- pinned defect")
    code, out, err = run([ok_stub.url("/svc/MapServer")], token="!tok~")
    check(code == 0 and ok_stub.requests[-1:] != []
          and ok_stub.requests[-1][2].get("X-Esri-Authorization")
          == "Bearer !tok~",
          "a token of '!' through '~' is sent as it is")
    code, out, err = run([ok_stub.url("/svc/MapServer")], token="tok\x7f")
    check(code == 64 and "SVCSMOKE_TOKEN may hold only" in err,
          "a token with DEL is refused")

    # ---- messages and small limits that the first sweep showed unpinned
    check(MAX_BODY == 16 * 1024 * 1024 and parse_faulty("1/1") == 1.0,
          "the body cap is 16 MB, and --faulty 1/1 is the smallest valid pool")
    check(tidy("a\x7fb") == "a?b" and tidy("x" * 100) == "x" * 100
          and tidy("x" * 101) == "x" * 97 + "...",
          "tidy replaces DEL, keeps a line of exactly its limit and cuts one "
          "byte over it")
    try:
        tiers_before(tiers, "nope")
    except ValueError as exc:
        check(str(exc) == "no tier has that name. The file has: db, app, web",
              "an unknown tier is refused, with the tiers the file has, and "
              "the name typed is not echoed")
    numbered = "\n".join(describe([good, bad], ctx))
    check("\n1. PASS " in "\n" + numbered and "\n2. FAIL " in numbered,
          "the report numbers its targets from 1")
    code, out, err = run([ok_stub.url("/svc/MapServer"), "--max-requests",
                          "5"])
    check("the plan is 34 request(s) (1 probe(s) over 17 round(s), plus 17 to "
          "read the service roots), over --max-requests 5." in err,
          "a refused plan says how many requests it was and why")
    code, out, err = run([ok_stub.url("/svc/MapServer"), "--layers", "a,1"])
    check(code == 64 and "--layers must be comma-separated layer ids" in err,
          "a bad --layers value is refused by name")
    gone = os.path.join(tmp, "not-yet.txt")
    code, out, err = run(["--tiers", gone, "--before", "app", "--out", gone,
                          "--apply"])
    check(code == 64 and "also the --tiers file" in err
          and not os.path.exists(gone),
          "--out spelled as a --tiers file that does not exist yet is "
          "refused before anything is read or written")
    code, out, err = run([ok_stub.url("/svc/MapServer"), "--timeout", "0.5",
                          "--min-image-bytes", "0"])
    check(code == 0, "--timeout 0.5 and --min-image-bytes 0 are accepted")
    ascii_out = io.TextIOWrapper(io.BytesIO(), encoding="ascii",
                                  newline="\n")
    saved_stdout, sys.stdout = sys.stdout, ascii_out
    try:
        _tolerate_odd_characters()
        print("caf" + chr(233))
        ascii_out.flush()
    finally:
        sys.stdout = saved_stdout
    check(ascii_out.buffer.getvalue() == b"caf?\n",
          "a console that cannot encode a character prints a replacement and "
          "not a traceback")

    # ---- the harness, the crash exit and the import
    _restore_env("SVCSMOKE_SELFTEST_PROBE", "kept")
    kept = os.environ.get("SVCSMOKE_SELFTEST_PROBE")
    _restore_env("SVCSMOKE_SELFTEST_PROBE", None)
    check(kept == "kept" and "SVCSMOKE_SELFTEST_PROBE" not in os.environ,
          "the environment is put back as it was, set or unset")
    table = globals()
    original = original_survey = table["survey"]

    def explode(*args, **kwargs):
        raise RuntimeError("boom")
    table["survey"] = explode
    try:
        code, out, err = run([stub.url("/svc/MapServer")])
    finally:
        table["survey"] = original
    check(code == 70 and "unexpected RuntimeError: boom" in err
          and "fault in the tool" in err,
          "an unexpected exception exits 70, not the 1 that means a service "
          "failed  <-- pinned defect")
    original = table["self_test"]
    table["self_test"] = lambda: 7
    try:
        code = run(["--self-test"])[0]
    finally:
        table["self_test"] = original
    check(code == 7,
          "main returns the exit status of --self-test, so a red self-test "
          "fails CI  <-- pinned defect")
    for crash in (RuntimeError, ValueError):
        def leak(*args, **kwargs):
            raise crash("went wrong near SECRETXYZ789")
        table["survey"] = leak
        try:
            code, out, err = run([stub.url("/svc/MapServer")],
                                 token="SECRETXYZ789")
        finally:
            table["survey"] = original_survey
        check(code in (64, 70) and "SECRETXYZ789" not in out + err
              and "[token]" in err,
              "%s text that holds the token is scrubbed before it is "
              "printed  <-- pinned defect" % crash.__name__)

    _site_assertions(check, raises, serve, run, tmp)

    quiet = sys.stdout
    sys.stdout = io.StringIO()
    mark = len(failed)
    try:
        check(False, "probe: a false condition must be recorded as a failure")
        raises(lambda: None, "probe: a call that raises nothing must fail")
        raises(lambda: [][0], "probe: the wrong exception must fail")
    finally:
        sys.stdout = quiet
    probe = failed[mark:]
    del failed[mark:]
    check(len(probe) == 3,
          "check() and raises() really do record a failure  <-- pinned defect")
    raises(lambda: (_ for _ in ()).throw(ValueError("x")),
           "and raises() accepts the ValueError it is looking for")

    def summary(passed_count, failures):
        print("-" * 68)
        total = passed_count + len(failures)
        if failures:
            print("%d assertions, %d failed" % (total, len(failures)))
            for f in failures:
                print("  FAILED: %s" % f)
            return 1
        print("%d assertions, 0 failed" % total)
        return 0

    # The footer on its red path. A footer that could only print 0 failed
    # would hide every FAIL line above it from anyone who reads the last line.
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        red = summary(1, ["probe one", "probe two"])
    check(red == 1 and "3 assertions, 2 failed" in buf.getvalue()
          and "  FAILED: probe two" in buf.getvalue(),
          "the footer reports failures by count and by name, and exits 1"
          "  <-- pinned defect")

    # Importing the module runs nothing and opens no socket.
    spec = importlib.util.spec_from_file_location(
        "svcsmoke_imported", os.path.abspath(__file__))
    imported = importlib.util.module_from_spec(spec)
    buf = io.StringIO()
    cache_before = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        with contextlib.redirect_stdout(buf):
            spec.loader.exec_module(imported)
    finally:
        sys.dont_write_bytecode = cache_before
    check(buf.getvalue() == "" and imported.miss_probability(0.5, 1) == 0.5,
          "importing the module prints nothing and exposes the core")

    return summary(passed[0], failed)


def _png(rows, colour, depth=8, method=0, clear=None, interlace=0):
    """A PNG from rows of raw bytes. With a method, each row is filtered."""
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[colour]
    step = max(1, channels * depth // 8)

    def chunk(name, data):
        return (struct.pack(">I", len(data)) + name + data
                + struct.pack(">I", zlib.crc32(name + data) & 0xffffffff))

    raw, above = b"", bytes(len(rows[0]))
    for row in rows:
        out = bytearray()
        for i, value in enumerate(row):
            left = row[i - step] if i >= step else 0
            corner = above[i - step] if i >= step else 0
            near = left + above[i] - corner
            guess = (0, left, above[i], (left + above[i]) // 2,
                     min((left, above[i], corner),
                         key=lambda v: abs(near - v)))[method]
            out.append((value - guess) & 255)
        raw += bytes([method]) + bytes(out)
        above = row
    width = len(rows[0]) * 8 // (channels * depth)
    head = struct.pack(">IIBBBBB", width, len(rows), depth, colour, 0, 0,
                       interlace)
    return (IMAGE_SIGNATURES[0] + chunk(b"IHDR", head)
            + (chunk(b"tRNS", clear) if clear else b"")
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _site_assertions(check, raises, serve, run, tmp):
    """Baseline, folder walk, blank test, time limit and the other operations."""
    white = _png([b"\xff" * 12] * 4, 2)
    drawn = _png([b"\xff" * 12] * 3 + [b"\xff" * 11 + b"\0"], 2)

    # ---- is this export blank
    check(png_is_blank(white) and not png_is_blank(drawn),
          "a white PNG is blank and one with a single other pixel is not"
          "  <-- pinned defect")
    flat = [bytes([9, 8, 7] * 5)] * 5
    # Few values, so the ties that filter 4 must break in order do occur.
    rng = random.Random(5)
    mixed = [bytes(rng.randrange(4) for _ in range(15)) for _ in range(5)]
    check(all(png_is_blank(_png(flat, 2, method=m)) for m in range(5)),
          "a flat image is blank under each of the five PNG row filters"
          "  <-- pinned defect")
    late = flat[:4] + [bytes([9, 8, 7] * 4 + [9, 8, 6])]
    check(not any(png_is_blank(_png(rows, 2, method=m)) for m in range(5)
                  for rows in (mixed, late)),
          "and a drawn image is not blank under any of them")
    for m in range(5):
        raw, above, same = zlib.decompress(_png(mixed, 2, method=m)[41:-16]), \
            bytes(15), True
        for y in range(5):
            above = _unfilter(m, bytearray(raw[y * 16 + 1:y * 16 + 16]), above, 3)
            same = same and bytes(above) == mixed[y]
        check(same, "row filter %d gives back the pixels that went in" % m)
    check(png_is_blank(_png([bytes([1, 2, 3, 0, 9, 9, 9, 0])] * 2, 6))
          and not png_is_blank(_png([bytes([1, 2, 3, 0, 1, 2, 3, 9])], 6)),
          "pixels that are all fully transparent are blank whatever colour "
          "they hold  <-- pinned defect")
    check(png_is_blank(_png([bytes([1, 0, 2, 0])], 4)),
          "grey pixels with zero alpha are blank too")
    check(png_is_blank(_png([bytes([0, 1])], 3, clear=b"\0\0"))
          and not png_is_blank(_png([bytes([0, 1])], 3, clear=b"\0"))
          and not png_is_blank(_png([bytes([0, 1])], 3)),
          "a palette image is blank when each colour it uses is transparent")
    check(png_is_blank(_png([b"\x55"], 3, depth=2))
          and not png_is_blank(_png([b"\x56"], 3, depth=2)),
          "pixels packed four to a byte are told apart")
    check(png_is_blank(_png([bytes([5, 5])], 0, clear=b"\0\5"))
          and png_is_blank(_png([bytes([1, 5, 1, 5])], 0, depth=16,
                                clear=b"\1\5")),
          "a grey transparent colour is read in 8 and 16 bits")
    for body, what in (
            (b"\xff\xd8\xff\xe0" + b"\0" * 90, "a JPEG"),
            (_png([b"\xff" * 3], 2, interlace=1), "an interlaced PNG"),
            (white[:46], "a PNG cut inside its pixel data"),
            (white[:8], "a PNG with no header"),
            (white.replace(b"IDAT", b"IDAX"), "a PNG with no pixel data"),
            (IMAGE_SIGNATURES[0] + struct.pack(">I4sIIBBBBB", 13, b"IHDR",
                                               90000, 90000, 8, 2, 0, 0, 0),
             "a PNG too large to decode")):
        raises(lambda b=body: png_is_blank(b),
               "%s cannot be called blank or drawn" % what)
    head = white[:33]
    junk = zlib.compress(b"\7\0\0\0" * 4)
    raises(lambda: png_is_blank(_png([b"\0" * 3], 2)[:33] + struct.pack(
        ">I4s", len(junk), b"IDAT") + zlib.compress(b"\7\0\0\0")
        + b"\0" * 20), "a PNG with an unknown row filter is refused")
    raises(lambda: png_is_blank(head + struct.pack(">I4s", 4, b"IDAT")
                                + b"junk" + b"\0" * 4),
           "a PNG whose pixel data is not compressed data is refused")

    # ---- a site whose answers the test changes
    extent = {"xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
              "spatialReference": {"wkid": 3857}}
    layers = [{"id": 0, "name": "Parcels", "type": "Feature Layer"},
              {"id": 1, "name": "Hydrants", "type": "Feature Layer"}]
    state = {}

    def fresh():
        state.clear()
        state.update(
            root={"folders": ["Water Works"],
                  "services": [{"name": "Base", "type": "MapServer"},
                               {"name": "Tools", "type": "GPServer"}, 7,
                               {"name": "Base", "type": "MapServer"},
                               {"name": 7, "type": "MapServer"}]},
            folder={"folders": [], "services": [
                {"name": "Water Works/Mains", "type": "FeatureServer"},
                {"name": "Water Works/Find", "type": "GeocodeServer"}]},
            layers=layers, image=drawn, capabilities="Map,Query,Data",
            count={"count": 3}, identify={"results": []}, slow=0, extent=extent,
            candidates={"candidates": [{"address": "1 Main St"}]},
            locator={"singleLineAddressField": {"name": "SingleLine"}},
            later=None, roots=0)

    def script(path, params, headers):
        doc = None
        if path.endswith("/services"):
            doc = state["root"]
        elif path.endswith("/Water%20Works"):
            doc = state["folder"]
        elif path.endswith("/GeocodeServer"):
            doc = state["locator"]
        elif path.endswith("/findAddressCandidates"):
            doc = (state["candidates"] if params.get("SingleLine")
                   else {"error": {"code": 400, "message": "no address"}})
        elif path.endswith("/export"):
            return {"body": state["image"], "ctype": "image/png",
                    "delay": state["slow"]}
        elif path.endswith("/identify"):
            doc = (state["identify"] if params["geometry"] ==
                   "50.000000,50.000000" else {"error": {"code": 400}})
        elif path.endswith("/query"):
            doc = (state["count"] if params.get("returnCountOnly") == "true"
                   else {"features": [{"attributes": {"OBJECTID": 1}}]})
        else:
            state["roots"] += 1
            shown = state["layers"]
            if state["later"] is not None and state["roots"] > 1:
                shown = state["later"]
            doc = {"layers": shown, "extent": state["extent"],
                   "tables": [{"id": 9, "name": "Log"}, {"name": "no id"}],
                   "capabilities": state["capabilities"]}
        return {"body": json.dumps(doc).encode()}

    stub = serve(script)
    site = stub.url("/arcgis/rest/services")
    base = site + "/Base/MapServer"
    saved = os.path.join(tmp, "site.json")
    quick = ["--rounds", "1", "--max-miss", "0.76"]

    def go(*argv, **changes):
        fresh()
        state.update(changes)
        return run(list(argv) + quick)

    # ---- the baseline
    code, out, err = go(base, "--baseline", saved, "--save-baseline")
    check(code == 0 and "check only" in out and not os.path.exists(saved),
          "--save-baseline without --apply writes nothing")
    code, out, err = go(base, "--baseline", saved, "--save-baseline",
                        "--apply", layers=[])
    check(code == 4 and "was not saved" in out and not os.path.exists(saved),
          "a run that did not pass is not saved as the baseline"
          "  <-- pinned defect")
    code, out, err = go(base, "--baseline", saved, "--save-baseline", "--apply")
    check(code == 0 and "saved 1 service(s) and 3 layer(s)" in out
          and read_baseline(saved) == {base: [[0, "Parcels"], [1, "Hydrants"],
                                              [9, "Log"]]}
          and not os.path.exists(saved + ".new"),
          "the saved baseline holds every layer and table by id and name")
    code, out, err = go(base, "--baseline", saved)
    check(code == 0 and "PASS" in out, "an unchanged service passes against it")
    check(go(base, layers=layers[:1])[0] == 0,
          "with no baseline a service that lost a layer passes")
    code, out, err = go(base, "--baseline", saved, layers=layers[:1])
    check(code == 1 and "layer 1 'Hydrants' is gone" in out
          and "1 of 3 saved layer(s)" in out,
          "with one it fails and names the layer  <-- pinned defect")
    code, out, err = go(base, "--baseline", saved, layers=[
        layers[0], {"id": 1, "name": "Valves"}])
    check(code == 1 and "layer 1 was 'Hydrants' and is 'Valves'" in out,
          "a layer id that now holds another layer fails  <-- pinned defect")
    code, out, err = go(base, "--baseline", saved, layers=layers + [
        {"id": 2, "name": "New"}])
    check(code == 0, "a layer that was added is not a loss")
    fresh()
    state["later"] = layers[:1]
    code, out, err = run([base, "--baseline", saved, "--rounds", "2",
                          "--max-miss", "0.76"])
    check(code == 1 and "is gone" in out,
          "a layer missing from only some instances is caught on a later "
          "round  <-- pinned defect")
    report = os.path.join(tmp, "lost.csv")
    code, out, err = go(base, "--baseline", saved, "--out", report, "--apply",
                        layers=layers[:1])
    check(code == 1 and "root,1,1,LOST" not in out
          and ",root," in read_text(report) and "LOST" in read_text(report),
          "the report file names the lost layer beside the passing probes"
          "  <-- pinned defect")
    code, out, err = go(site + "/Other/MapServer", "--baseline", saved)
    check(code == 1 and "NO_BASELINE" in out,
          "a service the baseline does not name cannot pass against it"
          "  <-- pinned defect")
    for text in ("{", "[]", '{"services": {"u": [["0", "x"]]}}',
                 '{"services": {"u": [[0, 1]]}}', '{"services": [1]}',
                 '{"services": {"u": [1]}}'):
        bad = os.path.join(tmp, "bad.json")
        with open(bad, "w") as handle:
            handle.write(text)
        code, out, err = go(base, "--baseline", bad)
        check(code == 64 and "is not a baseline" in err,
              "a baseline that holds %s is refused" % text)
    code, out, err = go(base, "--baseline", os.path.join(tmp, "none.json"))
    check(code == 2, "a baseline that does not exist exits 2")
    code, out, err = go(base, "--baseline", os.path.join(tmp, "no", "x.json"),
                        "--save-baseline", "--apply")
    check(code == 2 and "could not save" in err and "VERDICT: PASS" in out,
          "a baseline that cannot be written exits 2 after the report")
    folder = os.path.join(tmp, "folder")
    os.mkdir(folder)
    code, out, err = go(base, "--baseline", folder, "--save-baseline",
                        "--apply")
    check(code == 2 and not os.path.exists(folder + ".new"),
          "and leaves no half-written file beside it")

    # ---- the folder walk
    find = ["--geocode", "1 Main St"]
    code, out, err = go("--walk", site)
    check(code == 0 and "walk: 4 service(s) listed, kinds not probed: "
          "GPServer, GeocodeServer" in out
          and "Water%20Works/Mains/FeatureServer" in out,
          "--walk probes the services of every folder and names the kinds it "
          "left out  <-- pinned defect")
    code, out, err = go("--walk", site, "--baseline", saved, "--save-baseline",
                        "--apply", *find)
    check(code == 0 and len(read_baseline(saved)) == 3,
          "a walk saves every service it probed")
    code, out, err = go("--walk", site, "--baseline", saved)
    check(code == 0, "a service listed but not probed this time is not lost")
    fresh()
    state["folder"]["services"] = []
    code, out, err = run(["--walk", site, "--baseline", saved] + quick)
    check(code == 1 and out.count("does not list it") == 2,
          "a saved service that the site no longer lists fails"
          "  <-- pinned defect")
    code, out, err = go("--walk", site, "--baseline", saved,
                        folder={"error": {"code": 500, "message": "x"}})
    check(code == 1 and "SERVER_ERROR" in out and "does not list it" not in out,
          "a folder that cannot be read fails, and its services are not called "
          "lost  <-- pinned defect")
    code, out, err = go("--walk", site, root={"folders": None})
    check(code == 1 and "NOT_A_SITE" in out,
          "a page that lists no services is not a site with none")
    code, out, err = go("--walk", site, root={"folders": None, "services": []})
    check(code == 4, "a site with no service exits 4, never 0")
    code, out, err = go("--walk", site, "--max-requests", "9")
    check(code == 64 and "the plan is 10 request(s)" in err,
          "the two requests of the walk count toward the limit")
    fresh()
    code, out, err = run([base, "--skip", "base/mapserver/1", "--baseline",
                          saved] + quick)
    asked = [p for p, _, _ in stub.requests[-5:]]
    check(code == 0 and base[len(stub.url("")):] + "/0/query" in asked
          and not any("/1/query" in p for p in asked),
          "--skip leaves out one layer by the end of its URL")
    code, out, err = go("--walk", site, "--skip", "Water%20Works/Mains/FeatureServer")
    check(code == 0 and "Mains" not in out, "and a whole service")
    code, out, err = go(base, "--skip", "ase/MapServer")
    check(code == 0 and "MapServer  " in out,
          "a --skip that ends inside a name matches nothing")

    # ---- count, identify, geocode
    code, out, err = go(base, "--also", "count, identify")
    check(code == 0 and "7 probe(s)" in out,
          "--also adds a count for each layer and one identify")
    check(go(base, count={"error": {"code": 500, "message": "x"}})[0] == 0,
          "without --also a service whose counts all fail passes")
    for name, change in (("count", {"error": {"code": 500, "message": "x"}}),
                         ("count", {"count": 0}), ("count", {"count": True}),
                         ("identify", {"error": {"code": 500, "message": "x"}}),
                         ("identify", {})):
        code, out, err = go(base, "--also", name, **{name: change})
        check(code == 1, "%s that answers %s fails  <-- pinned defect"
              % (name, json.dumps(change)))
    check(classify_also(b"<html>", "count")[0] == NOT_JSON,
          "a page is not a count")
    code, out, err = go(site + "/Water%20Works/Mains/FeatureServer", "--also",
                        "identify")
    check(code == 0 and "3 probe(s)" not in out and "NOT PROBED" not in out,
          "identify is not asked of a feature service")
    code, out, err = go(base, "--also", "identify", "--blank", extent=None)
    check(code == 0 and "NOT PROBED: identify, blank." in out,
          "an operation that could not be asked is named  <-- pinned defect")
    locator = site + "/Water%20Works/Find/GeocodeServer"
    check(go(locator)[0] == 64, "a locator needs --geocode")
    check(go(locator, *find)[0] == 0, "an address with a candidate passes")
    for change in ({"candidates": []}, {}, {"error": {"code": 500}}):
        check(go(locator, *find, candidates=change)[0] == 1,
              "a locator that answers %s fails  <-- pinned defect"
              % json.dumps(change))
    code, out, err = go(locator, *find, locator={})
    check(code == 4 and "singleLineAddressField" in out,
          "a locator with no single-line field cannot be probed")

    # ---- blank and slow
    check(go(base, image=white)[0] == 0,
          "without --blank a map that draws nothing passes")
    code, out, err = go(base, "--blank", image=white)
    check(code == 1 and "view overview: 1 of 1 failed" in out and "BLANK" in out
          and "view detail" not in out,
          "with it the overview fails and the detail view does not"
          "  <-- pinned defect")
    check(go(base, "--blank")[0] == 0, "a drawn map passes --blank")
    code, out, err = go(base, "--blank", image=white[:46])
    check(code == 1 and "cannot look for a blank" in out,
          "an image that cannot be decoded fails --blank")
    check(all("format=png&" in probe_url("u", Probe(
        "v", bbox=(0, 0, 1, 1), wkid=1, blank=b)) for b in (True,))
        and "format=jpgpng" in probe_url("u", Probe("v", bbox=(0, 0, 1, 1),
                                                    wkid=1)),
          "an image service is asked for a PNG only when --blank must read it")
    check(go(base, slow=0.3)[0] == 0, "with no limit a slow reply passes")
    code, out, err = go(base, "--max-seconds", "0.15", slow=0.3)
    check(code == 1 and "SLOW" in out and "view overview" in out,
          "a reply over --max-seconds fails  <-- pinned defect")

    class Trickle(object):
        """A reply that never leaves a read waiting long enough to time out."""
        headers = {}

        def getcode(self):
            return 200

        def read1(self, size):
            time.sleep(0.02)
            return b"x"

    began = time.monotonic()
    reply = _reply(Trickle(), MAX_BODY, began + 0.1, 0.1)
    check(reply.error == SLOW and time.monotonic() - began < 5,
          "a server that sends one byte at a time is cut off at the limit"
          "  <-- pinned defect")
    check(_read_body(io.BytesIO(b"abcdef"), 4, time.monotonic() + 60) == b"abcd"
          and _read_body(io.BytesIO(b"ab"), 4, time.monotonic() + 60) == b"ab",
          "a timed read stops at the size limit and at the end")

    # ---- flags that do not fit together
    for argv in ([base, "--walk", site], [base, "--save-baseline"],
                 [base, "--also", "sum"], [base, "--geocode", " "],
                 [base, "--skip", "/"], [base, "--max-seconds", "0"],
                 [base, "--max-seconds", "nan"], ["--walk", "ftp://x/y"],
                 ["--walk", site + "?token=x"],
                 [base, "--out", saved, "--baseline", saved],
                 ["--tiers", "t", "--before", "b", "--baseline", saved,
                  "--save-baseline"]):
        check(go(*argv)[0] == 64, "%s is a usage error"
              % " ".join(a for a in argv if a.startswith("--")))


# ----------------------------------------------------------------------- cli

_FLAG_NAME = re.compile(r"--[A-Za-z][A-Za-z-]{0,23}$")
_QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")


class _Parser(argparse.ArgumentParser):
    """argparse echoes the offending argument in its message. A secret typed
    after the wrong flag, or into a numeric flag, must not reach stderr, so
    the message keeps flag names and drops every other typed value."""

    def error(self, message):
        head, sep, rest = message.partition("unrecognized arguments: ")
        if sep:
            given = rest.split()
            names = [a.split("=")[0] for a in given
                     if _FLAG_NAME.match(a.split("=")[0])]
            message = "%sunrecognized arguments: %s (%d value(s) not shown)" % (
                head, " ".join(names), len(given) - len(names))
        else:
            message = _QUOTED.sub("(value not shown)", message)
        self.print_usage(sys.stderr)
        self.exit(2, "%s: error: %s\n" % (
            self.prog, scrub(message, _env_token())))


def _parse(argv):
    ap = _Parser(
        prog="svcsmoke.py",
        description="Sample each ArcGIS Server service instance repeatedly "
                    "and pass it only on features or image bytes.",
        epilog="The token is read from %s. Nothing is written without "
               "--apply." % TOKEN_ENV,
        allow_abbrev=False,
    )
    ap.add_argument("urls", nargs="*", metavar="URL",
                    help="a MapServer, FeatureServer or ImageServer URL. One "
                         "per machine to sample.")
    ap.add_argument("--faulty", default=DEFAULT_FAULTY,
                    help="the smallest share of instances with a fault to be "
                         "caught, as K/M (default %s)" % DEFAULT_FAULTY)
    ap.add_argument("--max-miss", dest="max_miss", type=float,
                    default=DEFAULT_MAX_MISS,
                    help="the largest chance of a clean run when that share "
                         "is faulty (default %g)" % DEFAULT_MAX_MISS)
    ap.add_argument("--rounds", type=int,
                    help="rounds per probe. Default: the fewest that meet "
                         "--max-miss. Fewer ends in UNDERSAMPLED, exit 3.")
    ap.add_argument("--layers",
                    help="comma-separated layer ids to query instead of "
                         "every layer. Use it to leave out a layer that is "
                         "meant to be empty. Ignored for an ImageServer. For "
                         "a map service probed through its export it picks "
                         "the layer resources that are read.")
    ap.add_argument("--layer-resources", dest="layer_resources",
                    action="store_true",
                    help="also read each layer's own description before it "
                         "is queried, and fail a layer whose description is "
                         "an error or names another layer. A map service "
                         "probed through its export always does this.")
    ap.add_argument("--also", metavar="LIST",
                    help="more operations to probe: count, identify, or "
                         "both as count,identify. Identify is asked of map "
                         "services only.")
    ap.add_argument("--geocode", metavar="ADDRESS",
                    help="an address that must return a candidate from each "
                         "GeocodeServer. A locator is not probed without it.")
    ap.add_argument("--blank", action="store_true",
                    help="fail an overview export whose pixels are all the "
                         "same. Do not use it on a service that draws nothing "
                         "at its full extent.")
    ap.add_argument("--max-seconds", dest="max_seconds", type=float,
                    help="fail a request whose whole reply takes longer than "
                         "this. --timeout limits one read only.")
    ap.add_argument("--walk", metavar="SITE",
                    help="probe every service of a services directory, such "
                         "as https://host/arcgis/rest/services, and of each "
                         "folder in it")
    ap.add_argument("--skip", action="append", default=[], metavar="PATH",
                    help="leave out a service or a layer, named by the end of "
                         "its URL, such as Folder/Name/MapServer/3. Repeat "
                         "it.")
    ap.add_argument("--baseline", metavar="FILE",
                    help="fail a service or layer that this saved file has "
                         "and the server does not")
    ap.add_argument("--save-baseline", dest="save_baseline",
                    action="store_true",
                    help="write --baseline from this run instead of comparing "
                         "with it. Needs --apply. A failed run is not saved.")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                    help="seconds to wait for one response (default %g)"
                         % DEFAULT_TIMEOUT)
    ap.add_argument("--min-image-bytes", dest="min_image_bytes", type=int,
                    default=DEFAULT_MIN_IMAGE_BYTES,
                    help="an image service export smaller than this counts as blank "
                         "(default %d)" % DEFAULT_MIN_IMAGE_BYTES)
    ap.add_argument("--no-bust-cache", dest="no_bust_cache",
                    action="store_true",
                    help="do not add a different throwaway parameter to each "
                         "round. With it a cache keyed on the URL can "
                         "answer every round, and a PASS says so.")
    ap.add_argument("--max-requests", dest="max_requests", type=int,
                    default=DEFAULT_MAX_REQUESTS,
                    help="refuse a plan larger than this (default %d)"
                         % DEFAULT_MAX_REQUESTS)
    ap.add_argument("--tiers", help="a file with one 'name: url url' line "
                                    "per tier, in dependency order")
    ap.add_argument("--before",
                    help="the tier about to restart. The gate opens only when "
                         "every tier above it in --tiers passes.")
    ap.add_argument("--wait", type=float, default=0.0,
                    help="poll the gate for up to this many seconds. Exit 5 "
                         "if it is still closed.")
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                    help="seconds between polls (default %g)"
                         % DEFAULT_INTERVAL)
    ap.add_argument("--out", help="path for the report CSV")
    ap.add_argument("--apply", action="store_true",
                    help="write --out and the saved baseline. Without this "
                         "nothing is written.")
    ap.add_argument("--self-test", dest="self_test", action="store_true",
                    help="run the offline assertions and exit")
    return ap.parse_args(argv)


def _layer_ids(text):
    """'0, 3,3' -> [0, 3]. ValueError on anything that is not an id."""
    ids = []
    for piece in text.split(","):
        piece = piece.strip()
        if not piece.isdigit():
            raise ValueError("--layers must be comma-separated layer ids "
                             "such as 0,3")
        if int(piece) not in ids:
            ids.append(int(piece))
    return ids


def _also_list(text):
    """'count, identify' -> ['count', 'identify']. ValueError on another word."""
    names = [piece.strip() for piece in text.split(",")]
    if not all(name in ("count", "identify") for name in names):
        raise ValueError("--also takes count, identify or count,identify")
    return names


def _same_file(a, b):
    """True when two paths name one file, through a link or an alias."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        # One of them does not exist yet, so compare the spelling.
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(
            os.path.realpath(b))


def _env_token():
    """The token from the environment, without a trailing newline, or None."""
    return (os.environ.get(TOKEN_ENV) or "").strip() or None


def _progress(line):
    """Gate progress goes to stderr, so stdout holds only the report."""
    print(line, file=sys.stderr)


def _tolerate_odd_characters():
    """Make print() unable to fail on a character the console cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="replace")


def _usage(message):
    print(scrub("error: %s" % message, _env_token()), file=sys.stderr)
    return 64


def main(argv=None):
    """Run the CLI. An error this code did not anticipate exits 70, because 1
    is the code a scheduled job reads as 'a service failed'."""
    _tolerate_odd_characters()
    try:
        return _run(argv)
    except Exception as exc:
        token = _env_token()
        print(scrub("error: unexpected %s: %s. This is a fault in the tool, "
                    "not a finding about the services."
                    % (type(exc).__name__, exc), token), file=sys.stderr)
        print(scrub(traceback.format_exc(), token), file=sys.stderr)
        return 70


def _run(argv):
    try:
        args = _parse(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        # argparse exits 2 on a flag it refuses, and 2 here means a file
        # could not be read or written. A mistyped --ap is a usage error.
        return 64 if exc.code == 2 else exc.code

    if args.self_test:
        return self_test()

    gate = bool(args.tiers or args.before)
    if gate and not (args.tiers and args.before):
        return _usage("--tiers and --before go together.")
    if bool(args.urls) + gate + bool(args.walk) > 1:
        return _usage("name URLs, --walk or --tiers, and only one of them.")
    if not gate and not args.urls and not args.walk:
        return _usage("give at least one service URL, --walk, or --tiers with "
                      "--before. Use --self-test to verify the tool without "
                      "a server.")
    if args.wait and not gate:
        return _usage("--wait needs --tiers and --before.")
    if not all(math.isfinite(v) and v <= MAX_SECONDS
               for v in (args.wait, args.interval, args.timeout,
                         args.max_seconds or 0)):
        return _usage("--wait, --interval, --timeout and --max-seconds must "
                      "be numbers of seconds, at most %d." % MAX_SECONDS)
    if args.max_seconds is not None and args.max_seconds <= 0:
        return _usage("--max-seconds must be above zero.")
    if args.wait < 0 or args.interval <= 0 or args.timeout <= 0:
        return _usage("--wait cannot be negative, and --interval and "
                      "--timeout must be above zero.")
    if args.rounds is not None and args.rounds < 1:
        return _usage("--rounds must be at least 1.")
    if args.max_requests < 1 or args.min_image_bytes < 0:
        return _usage("--max-requests must be at least 1 and "
                      "--min-image-bytes cannot be negative.")
    if args.apply and not args.out and not args.save_baseline:
        return _usage("--apply needs --out or --save-baseline.")
    if args.save_baseline and (gate or not args.baseline):
        return _usage("--save-baseline needs --baseline, and cannot be used "
                      "with --tiers.")
    if args.out and args.baseline and _same_file(args.out, args.baseline):
        return _usage("--out %s is also the --baseline file. Name a new file."
                      % args.out)
    if args.geocode is not None and not args.geocode.strip():
        return _usage("--geocode needs an address.")
    if not all(s.strip("/ ") for s in args.skip):
        return _usage("--skip needs the end of a service or layer URL.")
    if gate and args.out and _same_file(args.out, args.tiers):
        return _usage("--out %s is also the --tiers file. Name a new file."
                      % args.out)

    token = _env_token()
    if token and not all(33 <= ord(c) < 127 for c in token):
        # The value is not quoted: it is the secret.
        return _usage("%s may hold only printable ASCII characters and no "
                      "spaces." % TOKEN_ENV)
    try:
        fraction = parse_faulty(args.faulty)
        needed = rounds_needed(fraction, args.max_miss)
        layers = _layer_ids(args.layers) if args.layers is not None else []
        also = _also_list(args.also) if args.also is not None else []
    except ValueError as exc:
        return _usage(str(exc))

    kinds = SERVICE_KINDS + ((GEOCODE_SERVER,) if args.geocode else ())
    try:
        baseline = None
        if args.baseline and not args.save_baseline:
            baseline = read_baseline(args.baseline)
        site = check_target(args.walk, token, None)[0] if args.walk else None
        if gate:
            tiers = parse_tiers(read_text(args.tiers))
            earlier = tiers_before(tiers, args.before)
            pairs = [(name, url) for name, urls in earlier for url in urls]
        else:
            pairs = [(None, url) for url in args.urls]
        targets = []
        for tier, url in pairs:
            checked, kind = check_target(url, token, kinds)
            targets.append(Target(checked, kind, tier))
    except ValueError as exc:
        return _usage(str(exc))
    except (IOError, OSError) as exc:
        print(scrub("error: %s" % exc, token), file=sys.stderr)
        return 2

    rounds = args.rounds or needed
    options = {"rounds": rounds, "needed": needed, "layers": layers,
               "bust": not args.no_bust_cache, "min_bytes": args.min_image_bytes,
               "max_requests": args.max_requests, "token": token,
               "resources": args.layer_resources, "also": also,
               "geocode": args.geocode, "blank": args.blank,
               "skip": args.skip, "baseline": baseline}
    context = {"rounds": rounds, "needed": needed, "fraction": fraction,
               "faulty": args.faulty.replace(" ", ""),
               "max_miss": args.max_miss, "bust": not args.no_bust_cache,
               "rounds_note": (" (set by --rounds)" if args.rounds else
                               " (the fewest that meet --max-miss)")}
    fetch = make_fetcher(token, args.timeout, max_seconds=args.max_seconds)
    missing, notes = [], []
    if site:
        services, missing, options["walked"] = walk(
            site, fetch, options["bust"], token, new_run_id())
        # A folder that could not be read hides its services, so nothing is
        # called lost until every folder answers.
        if baseline and not missing:
            missing = lost_services(baseline, site, services)
        left_out = sorted(set(k for _, k in services if k not in kinds))
        notes.append("walk: %d service(s) listed%s" % (
            len(services), ", kinds not probed: " + tidy(", ".join(left_out))
            if left_out else ""))
        targets = [Target(u, k) for u, k in services if k in kinds]
    targets = [t for t in targets if not names_one(t.url, args.skip)]

    try:
        if gate:
            results, code = run_gate(
                lambda: survey(targets, dict(options, run=new_run_id()),
                               fetch, True), args.wait,
                args.interval, time.monotonic, time.sleep, _progress)
        else:
            results = missing + survey(
                targets, dict(options, run=new_run_id()), fetch)
            code = exit_code(results)
    except ValueError as exc:
        return _usage(scrub(str(exc), token))

    # The report is written before the gate line, so a gate never reads OPEN
    # when the evidence for it could not be saved.
    failure = None
    if args.out and args.apply:
        # A traceback here would exit 1, the code for "a service failed".
        try:
            write_report(args.out, results)
        except (IOError, OSError, csv.Error) as exc:
            failure = exc
    for line in notes + describe(results, context):
        print(line)
    if args.save_baseline and args.apply and code in (0, 3):
        try:
            write_baseline(args.baseline, results)
        except (IOError, OSError) as exc:
            print(scrub("error: could not save %s: %s" % (args.baseline, exc),
                        token), file=sys.stderr)
            return 2
    if args.save_baseline:
        print("\nbaseline: " + (
            "%s was not saved, because this run did not pass." % args.baseline
            if code not in (0, 3) else
            "check only, %s was not saved. Re-run with --apply." % args.baseline
            if not args.apply else
            "saved %d service(s) and %d layer(s) to %s." % (
                len(results), sum(len(r.layers) for r in results),
                args.baseline)))
    if gate:
        print(_gate_line(args.before, 2 if failure else code))
    if failure:
        print(scrub("error: could not write %s: %s" % (args.out, failure),
                    token), file=sys.stderr)
        return 2

    if args.out:
        if args.apply:
            print(scrub("\nwrote %s" % args.out, token))
        else:
            print(scrub("\nCheck only. %s was not written. Re-run with "
                        "--apply." % args.out, token))
    return code


def _gate_line(name, code):
    """The one line a restart script greps for."""
    if code == 0:
        return "GATE: OPEN. Tier '%s' may restart." % name
    if code == 2:
        return ("GATE: CLOSED. Do not restart '%s': the report could not be "
                "written." % name)
    if code == 5:
        return ("GATE: CLOSED. The tiers before '%s' were not proven healthy "
                "when --wait ran out." % name)
    return ("GATE: CLOSED. Do not restart '%s' yet; the tiers before it are "
            "not proven healthy." % name)


if __name__ == "__main__":
    sys.exit(main())
