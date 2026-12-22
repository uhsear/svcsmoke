# svcsmoke

Sample each ArcGIS Server service repeatedly and state how likely the sampling was to miss a
fault. Pass a service only on evidence in the reply: a feature, the bytes of an image, or a
layer's own valid description.

A service reads STARTED. Nothing alerts. For hours, every `exportImage` call on an
imagery service fails. The service description answers. The admin page is green. Everything a
check can read says the service is up, because the status says what state the service is in, and
it does not say whether a request returns anything. Esri's service status operation returns two
fields, `configuredState` and `realTimeState`. Its example shows them as state names, and
the page does not document either one as the result of a request for a feature or an image
([Service status][status]).

The first fix is a sweep: ask every layer once, and run the sweep after each restart. It finds
nothing. Say the fault sits on 2 of the 8 instances in the pool. One request is answered by one
instance. A request that lands on a good instance passes. The sweep says the service is fine,
and a quarter of the people using it still get the error.

The second fix is to repeat the sweep. Eight rounds feels like plenty. It is not. If each request
lands on a random instance, eight rounds all land on the 6 good instances with probability
(6/8) to the power 8, which is 10 percent. One run in ten passes a service that is broken for a
quarter of its users. A sweep does not print that figure. This tool prints it, and it refuses to
call a run healthy when the number of rounds does not support the claim.

The third trap is the pass condition. Esri says a request that completes with HTTP status 200
"has been processed", and that the client needs "to check for the presence of an error property"
in the body. A check that reads the status passes an error. So this tool passes a probe only on
evidence: a feature in the body of a query, image bytes in the body of an export, or a layer's own
description in the body of a layer resource. A service that would have no probe except layer
descriptions is exported when its root gives an extent, and otherwise ends as NOTHING. The status is
recorded on the first failure of each probe and on a failed service root, and it never decides.

The fourth trap is a layer that did not load. The service starts. Its root lists every layer, and
so does the map. One layer was published against a data source that this machine cannot open, so
a request for that layer returns an error or a page, and only on the instances that failed to load
it. An export still draws, because a map with a missing layer is still a map. A check that
exports the map, or that reads the list of layers, reports a healthy service. So this tool asks
each layer that can be queried for its own data, on every round, and names the layer that failed. Where a layer cannot
be queried, it asks for the layer's own description instead (see "A layer that did not load").

```
$ python svcsmoke.py --self-test
svcsmoke self-test: loopback stub only, no network, no credentials
--------------------------------------------------------------------
PASS  2/8 and 1/4 are the same quarter of the instances
...
PASS  eight rounds against a fault on 2 of 8 instances miss it 10 percent of the time  <-- pinned defect
...
PASS  eight rounds do not meet a 10 percent limit, nine do  <-- pinned defect
...
PASS  a count with no feature is not a pass  <-- pinned defect
...
PASS  HTTP 200 with an error body fails, and the 200 is recorded  <-- pinned defect
...
PASS  a token is never sent over plain http to another host  <-- pinned defect
...
PASS  a redirect is a failed probe, is not followed, and its query is dropped  <-- pinned defect
...
PASS  a body shorter than its Content-Length fails, so a half-sent image cannot pass  <-- pinned defect
...
PASS  the nonce names the run and the service root is busted too, so a cache that kept an earlier run cannot answer  <-- pinned defect
...
PASS  a service whose only layer is a group probed nothing, exit 4  <-- pinned defect
PASS  a clean run with too few rounds is UNDERSAMPLED, not a pass  <-- pinned defect
...
PASS  a prefix of a flag is refused, not read as the flag: --ap  <-- pinned defect
...
PASS  a token the server echoes back is removed from the screen and from the report  <-- pinned defect
...
PASS  and it never probes the tier being restarted or any tier after it  <-- pinned defect
...
PASS  a gate does not open on an undersampled pass  <-- pinned defect
...
PASS  a 251 character token echoed in an error message is removed whole, not cut to a prefix first  <-- pinned defect
...
PASS  a token written with a slash sent as a JSON escape is removed before the message is cut  <-- pinned defect
PASS  a token written with every character sent as a unicode escape is removed before the message is cut  <-- pinned defect
PASS  a token echoed in the error code with JSON escapes is removed before the code is cut  <-- pinned defect
PASS  a secret typed after the wrong flag is not echoed in the usage error, with a token set: --token  <-- pinned defect
...
PASS  a map service without Data is probed through export as image bytes, never through a layer query  <-- pinned defect
...
PASS  a layer resource passes only when its id is the layer asked for  <-- pinned defect
...
PASS  a healthy map service with a raster layer in its root passes, and the raster layer is not queried  <-- pinned defect
...
PASS  a layer that fails to load on 2 of 8 instances fails a map service whose export still draws  <-- pinned defect
...
PASS  with --layer-resources a layer whose resource fails while its query still reads is FAILED  <-- pinned defect
...
PASS  a URL that holds only a user name is refused  <-- pinned defect
...
PASS  a FeatureServer is queried layer by layer and never exported  <-- pinned defect
...
PASS  a feature service is never exported, and a map service that lists Map and Data is queried and exported  <-- pinned defect
PASS  a map service with Data whose export fails on 2 of 8 instances fails  <-- pinned defect
PASS  a valid blank map export is not a failed probe, because a sparse view draws one  <-- pinned defect
...
PASS  a redirect to an address with a password does not print it  <-- pinned defect
PASS  a token echoed in the Content-Type header is removed before the type is cut  <-- pinned defect
...
PASS  a token written with JSON escapes inside a body that is cut off is removed, a slash  <-- pinned defect
...
PASS  importing the module prints nothing and exposes the core
--------------------------------------------------------------------
426 assertions, 0 failed
```

The full run prints all 426 assertions. Each `...` line above is where this block is cut.

## What already exists

Monitoring a service is a solved problem, and the products below do it well. This tool adds a
few things that the pages I read do not describe, and it does not replace any of them.

- **Esri Health Check.** `/rest/info/healthcheck` reports "whether the responding machine in the
  ArcGIS Server site is able to receive and process requests"
  ([Health Check][health]). It is the right probe for a load balancer. It speaks for the machine,
  and it cannot say that a given service draws an image.
- **ArcGIS Monitor.** Esri's monitoring product raises alerts and calculates availability from
  critical alerts ([ArcGIS Monitor 10.8, data analysis][monitor]). It can read a response body.
  The 10.8 HTTP counter has optional "Find String" and "Find String Not" fields for text that
  should or should not appear in the response ([Add an HTTP counter][httpcounter]). Current
  Monitor documents a Check - Service observer for ArcGIS Server services. Its optional metrics
  are Check Response Code, Check Response Time, Check Response Size and Check Response Matches,
  "the total number of matches returned by the regular expression defined in the observer"
  ([Metrics reference, 2025.0][metrics]). I read the last two on 2026-10-15. They do not
  describe repeated sampling of one URL, a stated miss probability or an ordered-restart gate,
  and I make no claim about what Monitor does beyond them. Use Monitor for the alerts, the
  history and the body match. Use this tool when you want the number of rounds to come from a
  stated miss probability.
- **con terra Service Monitor.** A commercial monitor that lists MapServer, FeatureServer and
  ImageServer among its service types. Each check "is based on a request to the service and the subsequent
  verification of the response" ([Registering a new service][conterra], the "latest" page, read
  on 2026-10-15). It tests reachability, status code, an optional response time and the
  content. That is the same idea as this tool's pass condition. The page I read does not
  describe repeating the request or stating a miss probability.
- **Open-source scripts.** On 2026-10-13, before this repository was public, `gh search repos`
  found no repository named `svcsmoke`. That search now returns this repository, so it cannot be
  repeated. The queries `arcgis health`, `arcgis monitor` and `arcgis service check` returned
  results, and the repositories below exist (I confirmed each with `gh api` on 2026-10-13). Among
  them are
  [diaznoed/Service-Check-Scripts](https://github.com/diaznoed/Service-Check-Scripts) (monitors
  the health of an ArcGIS Server, validates a datastore, checks for stopped services),
  [OsmanKozen/python-arcgis-service-check](https://github.com/OsmanKozen/python-arcgis-service-check),
  [WestonSF/ArcGISServerMonitor](https://github.com/WestonSF/ArcGISServerMonitor) and
  [kapitigis/ArcGISMonitoringDashboard](https://github.com/kapitigis/ArcGISMonitoringDashboard).
  I read the README of the first and the last, and only the descriptions of the others. I did not
  run any of them. Search results change from day to day, so this list shows what I found and is
  not a survey.

What this tool adds is narrow. The number of rounds comes from a stated miss probability, and the
tool prints that probability. A run with too few rounds is not a pass. And the ordered-restart
gate (below) reuses the same proof to decide whether the next tier may restart. A probe that
passes only on returned data, never on a status, is the same idea as the body checks above.

## Requirements

Python 3.9 or newer and nothing else. No `arcpy`, no third-party package. The tool sends plain
`GET` requests with `urllib`.

```
git clone https://github.com/uhsear/svcsmoke.git
```

The self-test starts small HTTP servers on `127.0.0.1` and sends them requests. It needs no
network and no credentials. It takes about 10 seconds on Windows (Python 3.13) and 3 seconds on
Linux (Python 3.12), because a few cases wait on a timeout. Those times depend on the machine. It prints the same 426
assertions on Windows (Python 3.13.2), on Python 3.9.25 and on Ubuntu (Python 3.12.3). All three
outputs are identical line for line, apart from the line endings.
`coverage run --branch svcsmoke.py --self-test` reports 100 percent of lines and branches.

## Usage

Give one URL for each machine, or each address, that you want sampled. The URL ends in
`MapServer`, `FeatureServer` or `ImageServer`, spelled exactly so. A layer URL such as
`.../MapServer/0`, or a lowercase `.../mapserver`, is a usage error (exit 64) and is not probed.

```
python svcsmoke.py --self-test
python svcsmoke.py https://gis.example.com/arcgis/rest/services/Roads/MapServer
python svcsmoke.py URL1 URL2 URL3
python svcsmoke.py URL --faulty 2/8 --max-miss 0.01
python svcsmoke.py URL --rounds 8
python svcsmoke.py URL --layers 0,3
python svcsmoke.py URL --layer-resources
python svcsmoke.py URL --also count,identify --blank --max-seconds 10
python svcsmoke.py URL --out report.csv --apply
python svcsmoke.py --walk https://gis.example.com/arcgis/rest/services --baseline site.json
python svcsmoke.py --tiers tiers.txt --before app --wait 600
```

| Flag | Default | What it does |
|---|---|---|
| `URL` | none | A service URL. Give one per machine. Required unless `--self-test`, `--walk` or `--tiers`. |
| `--faulty` | `1/4` | The smallest share of instances with a fault that you want to catch, as K/M. `2/8` is the same share. |
| `--max-miss` | `0.01` | The largest chance that a run passes when that share is faulty. |
| `--rounds` | the fewest that meet `--max-miss` | Rounds per probe. A clean run with fewer rounds ends in UNDERSAMPLED. |
| `--layers` | every layer that is not a group | Comma-separated layer ids to query. Use it to leave out a layer that is meant to be empty. An ImageServer ignores it. On a map service probed through its export it picks the layer resources that are read. An empty value is a usage error. |
| `--layer-resources` | off | Also read each layer's own description before it is queried, and fail a layer whose description is an error, a page, or names another layer. A map service that cannot be queried always does this. |
| `--also` | off | More operations to probe: `count`, `identify` or `count,identify`. Identify is asked of map services only. |
| `--geocode` | off | An address that must return a candidate from each `GeocodeServer`. Without it a locator URL is refused. |
| `--blank` | off | Fail an overview export whose pixels are all the same. |
| `--max-seconds` | no limit | Fail a request whose whole reply takes longer than this. At most 86400. |
| `--walk` | off | Probe every service in a services directory and in each of its folders. |
| `--skip` | none | Leave out a service or a layer, named by the end of its URL. Repeat it. |
| `--baseline` | off | Fail a service or a layer that this saved file has and the server does not. |
| `--save-baseline` | off | Write `--baseline` from this run and compare nothing. Needs `--apply`. |
| `--timeout` | `30` | Seconds to wait for one read of a response. At most 86400. |
| `--min-image-bytes` | `1000` | An ImageServer export smaller than this counts as blank. A map export is not held to it. A guess; see Limits. |
| `--no-bust-cache` | busting on | Do not add a different throwaway parameter to each round. With it a PASS says that no cache was ruled out. |
| `--max-requests` | `2000` | Refuse a plan larger than this, before sending any sample. |
| `--tiers` | none | A file of tiers in dependency order. Needs `--before`. |
| `--before` | none | The tier about to restart. The gate opens only when every tier above it passes. |
| `--wait` | `0` | Poll the gate for up to this many seconds. At most 86400. |
| `--interval` | `10` | Seconds between polls. At most 86400. |
| `--out` | off | Path for the report CSV. Needs `--apply` to be written. |
| `--apply` | off | Write `--out` and the saved baseline. Without it the tool writes nothing. `--self-test` is the one exception (see Limits). |
| `--self-test` | off | Run the assertions and exit. Other flags are ignored. |

The token, when a service needs one, comes from the environment variable `SVCSMOKE_TOKEN`. There
is no flag for it, because a flag shows in the process list and in shell history.

Every flag must be spelled in full. The parser sets `allow_abbrev=False`, so `--ap` is refused
with exit 64 instead of being read as `--apply`, `--ou` is refused instead of `--out`, and
`--round` is refused instead of `--rounds`.

```
$ python svcsmoke.py http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer --ap
usage: svcsmoke.py [-h] [--faulty FAULTY] [--max-miss MAX_MISS]
                   [--rounds ROUNDS] [--layers LAYERS] [--layer-resources]
                   [--also LIST] [--geocode ADDRESS] [--blank]
                   [--max-seconds MAX_SECONDS] [--walk SITE] [--skip PATH]
                   [--baseline FILE] [--save-baseline] [--timeout TIMEOUT]
                   [--min-image-bytes MIN_IMAGE_BYTES] [--no-bust-cache]
                   [--max-requests MAX_REQUESTS] [--tiers TIERS]
                   [--before BEFORE] [--wait WAIT] [--interval INTERVAL]
                   [--out OUT] [--apply] [--self-test]
                   [URL ...]
svcsmoke.py: error: unrecognized arguments: --ap (0 value(s) not shown)
$ echo $?
64
```

Exit codes:

| Code | Meaning |
|---|---|
| 0 | Every probe passed, and the rounds support the miss probability. For the gate: open. |
| 1 | At least one probe failed. For the gate: closed. |
| 2 | A file could not be read or written. |
| 3 | Nothing failed, but too few rounds ran to call the service healthy (UNDERSAMPLED). |
| 4 | Nothing was probed: a service listed no layer or no usable extent, or only layers that are not known to return a feature and no extent to export. |
| 5 | The gate was still closed when `--wait` ran out. |
| 64 | Usage error. Nothing is printed to stdout. The gate's "gate closed" progress lines go to stderr, so this holds after a gate has polled. |
| 70 | An unexpected crash. This is a fault in the tool, never a finding. |

When targets disagree, the worst wins in this order: 1, then 4, then 3.

## How many rounds

A service runs as a pool of instances. Esri documents a minimum and a maximum number of instances
for each machine ([Configure service instance settings][instances]). A request is answered by one
of them, and a REST request has no parameter that picks one. I found none in the documentation.
So this tool cannot ask each instance. It asks the same URL again and again, and it works out
how often that reaches a faulty instance.

Take a share `f` of the instances that carry the fault. Take `n` rounds, with each request landing
on a random instance, independent of the one before. A round reaches only good instances with
probability `1 - f`. All `n` rounds do, and so miss the fault, with probability `(1 - f) ** n`.

The fewest rounds that keep that under a limit are `ceil(ln(limit) / ln(1 - f))`. The tool
checks the result by calculation and does not trust the logarithm. At an exact boundary the
logarithm rounds up. For `f = 0.25` and a limit of `0.75 ** 3` it gives 4, and the answer is 3.

| Faulty share | limit 0.10 | limit 0.05 | limit 0.01 | limit 0.001 |
|---|---|---|---|---|
| 1/2 | 4 | 5 | 7 | 10 |
| 1/4 | 9 | 11 | 17 | 25 |
| 1/8 | 18 | 23 | 35 | 52 |
| 1/16 | 36 | 47 | 72 | 108 |

The row for 1/4 is the case in the story. Eight rounds miss it 10.01 percent of the time, and
the tool says 9 rounds are the fewest for a 10 percent limit. The self-test checks both numbers.
It also simulates a pool of 8 with 2 bad. In 20,000 trials, 8 rounds miss the fault within one
point of 10.01 percent of the time, and 17 rounds miss it under 1.2 percent of the time.

The default is 17 rounds. Each round asks every probe once, so a service with 20 layers costs
341 requests, including one to read the service root. The `--max-requests` limit refuses a
larger plan before it sends any sample:

```
$ python svcsmoke.py http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer --max-requests 10
error: the plan is 35 request(s) (2 probe(s) over 17 round(s), plus 1 to read the service roots), over --max-requests 10. Nothing was sampled. Name fewer layers with --layers, or raise the limit.
$ echo $?
64
```

**The assumption.** The model needs each request to land on a random instance. I could not find
documentation that says how a request is assigned to an instance. A dispatcher that rotates through
the instances needs fewer rounds than the table says. A dispatcher that sends one client to the
same instance every time makes repeated sampling from one client prove nothing. The printed
probability is exact under the model and only as good as the model. The model also takes a bad
instance to fail every request it answers. A fault that fails only some of the requests on a bad
instance needs more rounds than the table gives.

Ask for fewer rounds than the limit needs and the tool says so:

```
$ python svcsmoke.py http://127.0.0.1:8802/arcgis/rest/services/Pool/MapServer --rounds 8
svcsmoke: 1 target(s), 8 round(s) per probe (set by --rounds)
sampling: 8 round(s) miss a fault on 1/4 of the instances with probability 0.1001 (limit 0.0100), if each request lands on a random instance
1. UNDERSAMPLED http://127.0.0.1:8802/arcgis/rest/services/Pool/MapServer  2 probe(s), 17 request(s)

VERDICT: UNDERSAMPLED. Every request passed, but 8 round(s) leave a 0.1001 chance of missing a fault on 1/4 of the instances, over the limit of 0.0100. Run at least 17.
$ echo $?
3
```

That run is real. The stub (see "Try it without a server") had 2 of 8 instances failing layer 1, and 8 rounds did not
reach one. The 8-round run passed every request and the tool still refused to call it healthy.
The same stub with the default 17 rounds:

```
$ python svcsmoke.py http://127.0.0.1:8803/arcgis/rest/services/Pool/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8803/arcgis/rest/services/Pool/MapServer  2 probe(s), 35 request(s)
     layer 1: 2 of 17 failed (11.8%): SERVER_ERROR x2. First: error property: Unable to complete operation. (code 500) (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

Two of 17 requests failed, and the tool names the layer. The stub's rate was one in four, and a
small sample shows 2 of 17. The count is a sample, not a measurement of the pool. The failure
counts in these transcripts vary with the stub seed and with the requests the stub has already
answered. The verdict and the probe and request totals do not.

## What counts as a pass

A probe passes only when the response holds the thing the service exists to return.

**A MapServer or FeatureServer layer.** The tool asks for one feature: `where=1=1`,
`outFields=*`, `returnGeometry=false`, `resultRecordCount=1` ([Query (Map Service/Layer)][querymap],
[Query (Feature Service/Layer)][queryfeature]). The body must be a JSON object with no `error`
property and a `features` array that holds at least one feature. A count alone does not pass,
because a count says a table has rows and not that a feature reads. A layer that is empty on
purpose fails; leave it out with `--layers` or `--skip`. Add `--also count` to fail a layer whose
count fails while its features read.

Esri says `resultRecordCount` "only applies if `supportsPagination` is `true`". I infer that a
layer without pagination ignores it and returns up to its `maxRecordCount` features for each
probe. Esri does not say so, and no stub here exercises it. A body over 16 MB fails with the kind
`TOO_LARGE`.

Group layers hold no rows, so the tool skips any layer with sub-layers. It reads the layer list
from the service root ([Map Service][mapservice]). If the root lists no layer to query, the target
is NOTHING and the exit code is 4:

```
$ python svcsmoke.py http://127.0.0.1:8805/arcgis/rest/services/Empty/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. NOTHING      http://127.0.0.1:8805/arcgis/rest/services/Empty/MapServer  0 probe(s), 1 request(s)
     nothing probed: the service lists no layer to query

VERDICT: NOTHING PROBED. At least one target had no layer or view to ask, so a clean exit would mean nothing.
$ echo $?
4
```

**A map service without the Data capability.** Esri lists `Data` as the capability that Query
(Map Service/Layer) requires, and `Map` as the capability that Export Map requires ([Query (Map
Service/Layer)][querymap], [Export Map][exportmap]). By those pages, a map service published with
`Map` alone draws maps and should refuse every layer query. A layer probe would call it failed. So when the root's
`capabilities` string leaves out `Data` and the root has an extent, the tool asks `export` for the
same two views as for an ImageServer (`format=png`, because `jpgpng` is an `exportImage` format) and
judges them on image bytes. It also reads each layer's own description, because an export cannot
see a layer that failed to load (next section). The root lists one layer here, so 3 probes means
the two views and that layer's description:

```
$ python svcsmoke.py http://127.0.0.1:8830/arcgis/rest/services/Draw/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8830/arcgis/rest/services/Draw/MapServer  3 probe(s), 52 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
$ echo $?
0
```

The self-test checks the requests that this sends and that no layer query is sent. It cannot
check Esri's own error text for a missing `Data` capability, which I did not verify. The stub
answers with an invented error body. Another server may list a map service as `Map,Query`, as
restfake does, so the tool switches to `export` only when the root also gives an extent. With no
extent it queries the layers as for any other map service.

**A map service with Data.** A map service that lists `Map,Query,Data` is queried layer by layer
and exported in the same two views. A layer query passes on an instance whose export fails, so
before this the run below read PASS (1 probe, 18 requests). The `Dataexport` stub answers every
layer query and returns an HTML page for `export` on 2 of 8 instances:

```
$ python svcsmoke.py http://127.0.0.1:8835/arcgis/rest/services/Dataexport/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8835/arcgis/rest/services/Dataexport/MapServer  3 probe(s), 52 request(s)
     view overview: 6 of 17 failed (35.3%): NOT_IMAGE x6. First: content type 'text/html', page titled 'Service Error' (HTTP 200, recorded only)
     view detail: 5 of 17 failed (29.4%): NOT_IMAGE x5. First: content type 'text/html', page titled 'Service Error' (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

A map export gets no byte minimum, because a sparse view of a healthy service is a valid blank
image. Only the signature and the content type are checked.

**A layer that is not a feature layer.** Esri's Map Service example responses show `type` and
`geometryType` on a root `layers` entry, with the value `Feature Layer` ([Map
Service][mapservice], read on 2026-11-10). The page's schema lists only `id`, `name`,
`defaultVisibility`, `parentLayerId`, `subLayerIds`, `minScale` and `maxScale`, and no other
`type` value appears. A root entry whose
`type` is a string other than `Feature Layer`, such as a raster layer, is not known to answer a
query. The tool reads its own description (`layer N resource`) in each round and sends it no
query. An entry with no `type` is queried as before. The rule also applies to ids named with
`--layers`. A healthy service with a raster layer in its root passes, and the self-test pins that.
The stub fails the service when a raster layer's description is an error. I did not check
that a live server answers that way for a raster layer that failed to load. If it answers with a
valid description, nothing draws or reads that layer, and a service with a broken raster layer
passes.

**A layer that did not load.** Esri's pages for the map service and for a layer or table
describe the layer resource and its `id`, `name`, `type` and `capabilities`. They do not say what a
layer that failed to load returns, either from its resource or from a query ([Map
Service][mapservice], [Layer or table][layer], read on 2026-11-10). I could not verify that, so the
tool does not depend on it. It fails any answer that is not the layer's own description. That is an
error property, a page, JSON that is not an object, or an `id` that is missing or is not the layer
asked for (`BAD_LAYER`). The query that every layer already gets covers a service that can be
queried, so on that path this check is off by default and `--layer-resources` turns it on: each
round then reads the layer's description and then queries it, and a layer whose description fails
while its query still returns a feature is FAILED. A map service that cannot be queried has no
query to fail, so it reads each layer's description by default, next to the two export views. The
`Drawfault` stub is such a service. Its export always draws, and layer 1 fails to load on 2 of 8
pretend instances:

```
$ python svcsmoke.py http://127.0.0.1:8830/arcgis/rest/services/Drawfault/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8830/arcgis/rest/services/Drawfault/MapServer  4 probe(s), 69 request(s)
     layer 1 resource: 4 of 17 failed (23.5%): SERVER_ERROR x4. First: error property: Unable to complete operation. (code 500) (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

The two views passed on all 17 rounds, so a check that only exported the map would have called this
service healthy. `--layers 0` leaves layer 1 out, and the same service then passes (3 probes, 52
requests; run on a fresh stub). On a queried service the flag adds a second request for each
layer. The `Pool` stub fails layer 1 on 2 of 8 instances, in its description and in its query:

```
$ python svcsmoke.py http://127.0.0.1:8831/arcgis/rest/services/Pool/MapServer --layer-resources
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8831/arcgis/rest/services/Pool/MapServer  4 probe(s), 69 request(s)
     layer 1 resource: 5 of 17 failed (29.4%): SERVER_ERROR x5. First: error property: Unable to complete operation. (code 500) (HTTP 200, recorded only)
     layer 1: 6 of 17 failed (35.3%): SERVER_ERROR x6. First: error property: Unable to complete operation. (code 500) (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

Against restfake (`restfake.py --port 8873 --image-server --layers 3 --count-fault 1 --apply`), whose
layer resources have the shape Esri documents, a healthy service passes with 6 probes and 103
requests, and its `id` values match:

```
$ python svcsmoke.py http://127.0.0.1:8873/rest/services/Basemap/MapServer --layer-resources
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8873/rest/services/Basemap/MapServer  6 probe(s), 103 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
$ echo $?
0
```

The self-test covers the same paths against its own stub: the error, the page, the wrong `id`, a
good description under HTTP 503, a token echoed by a failing description, the request budget, the
report rows, and the layer that fails on 2 of 8 instances.

**An ImageServer.** The tool asks `exportImage` for a 400 by 400 image in two views. One view is
the whole extent of the service. The other is a window 1/100 as wide at its centre, so a fault
that shows only at a fine scale is sampled too. The extent and its spatial reference come from the
service root ([Image Service][imageservice], [Export Image][exportimage]).

The response must pass three tests. Its content type starts with `image/`. Its first bytes are the
signature of PNG, JPEG, GIF, BMP or TIFF ([PNG signature][png], [other
signatures][signatures]). It is at least `--min-image-bytes` long. (A map service export gets the first two tests only: a sparse view draws a valid blank image,
so a small one is not a fault.) An HTML page that arrives with
HTTP 200 fails and is named:

```
$ python svcsmoke.py http://127.0.0.1:8804/arcgis/rest/services/Imagery/ImageServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8804/arcgis/rest/services/Imagery/ImageServer  2 probe(s), 35 request(s)
     view overview: 7 of 17 failed (41.2%): NOT_IMAGE x7. First: content type 'text/html', page titled 'Service Error' (HTTP 200, recorded only)
     view detail: 4 of 17 failed (23.5%): NOT_IMAGE x4. First: content type 'text/html', page titled 'Service Error' (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

**The status.** A good body under a status other than 200 also fails. Esri says any status other
than 200 "indicates that there has been a problem"
([Error handling with sync operations][errors]). The status never passes a probe by itself.

**Other failures.** A refused connection, a timeout, a hang-up and a body shorter than its
`Content-Length` are `TRANSPORT`, and the line gives the exception name and the operating system's
error number. The number differs between systems, for example 10061 on Windows and 111 on Linux
for a refused connection. A redirect is `REDIRECT` and is not followed, even when its `Location`
header is malformed. An HTML page where JSON was expected is `NOT_JSON`. A JSON `error` property
is `SERVER_ERROR`, and the report quotes its message. A JSON body that starts with a byte order
mark is read as JSON.

```
$ python svcsmoke.py http://127.0.0.1:1/arcgis/rest/services/Gone/MapServer --rounds 1
svcsmoke: 1 target(s), 1 round(s) per probe (set by --rounds)
sampling: 1 round(s) miss a fault on 1/4 of the instances with probability 0.7500 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:1/arcgis/rest/services/Gone/MapServer  0 probe(s), 1 request(s)
     root: TRANSPORT, no response: ConnectionRefusedError (errno 10061)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

## Lost layers and whole sites

A service that lost a layer passes every probe, because the layers that are left all answer. So
save what the site has while it is healthy, and compare every later run with it:

```
$ python svcsmoke.py --walk http://127.0.0.1:8873/rest/services --baseline site.json --save-baseline --apply
walk: 3 service(s) listed
...
baseline: saved 3 service(s) and 6 layer(s) to site.json.
```

The same site with one layer fewer in two services:

```
$ python svcsmoke.py --walk http://127.0.0.1:8873/rest/services --baseline site.json
walk: 3 service(s) listed
svcsmoke: 3 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8873/rest/services/Parcels/FeatureServer  2 probe(s), 51 request(s)
     root: LOST, 1 of 3 saved layer(s): layer 2 'Parcels Layer 2' is gone
2. FAIL         http://127.0.0.1:8873/rest/services/Basemap/MapServer  2 probe(s), 51 request(s)
     root: LOST, 1 of 3 saved layer(s): layer 2 'Basemap Layer 2' is gone
3. PASS         http://127.0.0.1:8873/rest/services/Elevation/ImageServer  2 probe(s), 51 request(s)
```

- The baseline holds the id and name of every layer and table in the service root. A layer fails
  when its id is gone, or when its id now carries another name.
- The root is compared again in each round, so a layer that only some instances lack is caught.
- With `--walk`, a saved service that the site no longer lists fails too. A folder that cannot be
  read fails the run, and its services are not reported as lost.
- A service that the baseline does not name fails with `NO_BASELINE`. After you publish or remove
  something on purpose, save the baseline again.
- A run that failed, or that probed nothing in one service, is not saved. `--save-baseline`
  replaces the whole file with the services of that run.

`--walk` probes map, feature and image services, and locators when you give `--geocode`. It prints
the kinds that it left out. One layer that is empty on purpose fails the whole walk, so name it
with `--skip`, such as `--skip Water/Mains/MapServer/3`. A large site needs a higher
`--max-requests`.

## Count, identify, geocode, blank and slow

- **`--also count`** asks each queried layer for `returnCountOnly`. A count of zero fails.
- **`--also identify`** sends one identify request to each map service, at the centre of its
  extent. An error or a reply with no `results` array fails. An empty array passes, because a
  healthy map can have nothing at that point.
- **`--geocode "1 Main St"`** sends the address to `findAddressCandidates`, in the field that the
  locator names as `singleLineAddressField`. No candidate fails.
- **`--blank`** decodes the overview export and fails it when every pixel is the same or fully
  transparent. It is off by default because a map whose layers draw only at a close scale is
  blank at its full extent. The detail view is not held to it.
- **`--max-seconds`** fails a reply that takes longer in total, headers and body.

When a map service gives nothing to ask an operation of, the report says `NOT PROBED` and names
the operation. That line does not change the exit code.

## The token

A service that needs a token gets it from `SVCSMOKE_TOKEN`, in the `X-Esri-Authorization` header.
Esri recommends the header over a query parameter. The header "prevents intermediaries on the
network, such as proxies, gateways or load-balancers from being able to obtain the token"
([Accessing ArcGIS token secured web services][tokenheader]).

The stub's `Secure` service answers a token error until it sees that header:

```
$ python svcsmoke.py http://127.0.0.1:8806/arcgis/rest/services/Secure/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8806/arcgis/rest/services/Secure/MapServer  0 probe(s), 1 request(s)
     root: SERVER_ERROR, error property: Token Required (code 499) (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

With the variable set, the same URL passes:

```
$ export SVCSMOKE_TOKEN=demo-token-0001
$ python svcsmoke.py http://127.0.0.1:8806/arcgis/rest/services/Secure/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8806/arcgis/rest/services/Secure/MapServer  2 probe(s), 35 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
$ echo $?
0
```

The tool takes these steps so that the token reaches the server and nobody else:

- A URL may carry no user name, password, query string or fragment. A URL with a space, a control
  character or a non-ASCII character is refused too, and you percent-encode it. The refusal for a
  credential, a query string or a bad character does not quote the URL. Other refusals quote at
  most its first 60 characters, with any `token=` value hidden. A URL that holds an `@` is never
  quoted, so `user:password@host/...` typed without a scheme does not leak the password.
- With a token set, a plain `http` URL to a host other than this machine is refused, because the
  token would cross the network in the clear.
- Redirects are never followed, so the header cannot be sent on to the host that `Location`
  names. The self-test points one stub at another and checks that the second sees no request.
  A `Location` that holds `user:password@` is shown without the user name and password.
- No proxy is used. The tool passes `urllib` an empty proxy table, which the Python documentation
  gives as the way to disable a detected proxy ([urllib.request][urllib]). The self-test sets
  `http_proxy` to a dead port and checks that the request still arrives.
- The token value, in its literal and JSON-escaped forms, and any `token=` parameter are removed from every line the tool prints and
  from the report. The tool removes them from the whole reply body before it cuts the text to a
  length, so a token longer than the cut does not survive as a prefix. It scrubs the decoded text of
  an error message again before the cut, so a token that the body writes with JSON escapes (`\/` or `\uXXXX`) does not survive as a prefix either. The whole-body scrub also removes the token as a JSON string writes it (a quote or a backslash escaped, a slash as `\/`, or every character as `\uXXXX`), so a JSON body that is cut off does not show it in the `body starts` line. The self-test has servers
  that echo a 251 character token back in an error message and in an HTML page, and in both
  escaped forms, and greps the screen and the report for it. A token that a server echoes in a `Content-Type` header is
  removed before the type is cut to 40 characters. An unexpected error and a usage error are
  scrubbed the same way. So is every other error line that quotes typed text: the URL refusal,
  `--layers`, `--before`, `--tiers`, `--out` and a bad port. That includes the message that argparse prints for a flag it refuses or
  a value it cannot read, which quotes the argument. A token typed after `--token` or into
  `--rounds` is not printed: argparse's message shows `(1 value(s) not shown)` or `(value not shown)`. The error code of a REST error is scrubbed before it
  is cut to 12 characters, like the message.
- Whitespace at either end of the token, such as the newline from a token file, is stripped. A token
  with a space, a control character or a non-ASCII character is refused at the start, and the
  message does not quote it.

## The ordered-restart gate

Restarting a tier before the tier it depends on is healthy leaves servers holding connections to
machines that are going away. A fixed `sleep` does not help, because it does not know when the
tier answers.

`--tiers` names a file with one tier per line, in dependency order. The first line is the tier
the others depend on most. `--before` names the tier you are about to restart.

```
db: http://127.0.0.1:8808/arcgis/rest/services/Healthy/MapServer
app: http://127.0.0.1:8808/arcgis/rest/services/Pool/MapServer
web: http://127.0.0.1:8808/arcgis/rest/services/Healthy/MapServer
```

A tier can name several URLs on one line, separated by spaces. Give one URL for each machine in
the tier. The gate then probes each of them:

```
db: https://db1.example.com/arcgis/rest/services/Roads/MapServer https://db2.example.com/arcgis/rest/services/Roads/MapServer
app: https://app1.example.com/arcgis/rest/services/Roads/MapServer
```

The self-test uses this form: its `db` tier has two targets, and the gate for `app` opens only
when both pass.

The gate probes every tier above the one named and nothing else. It never probes the tier being
restarted or a tier after it. It opens, with exit 0, only when every target in those tiers
passes at the full number of rounds. A gate that passed on too few rounds would be the weak
evidence this tool exists to refuse, so UNDERSAMPLED closes it.

```
$ python svcsmoke.py --tiers tiers.txt --before app
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         [db] http://127.0.0.1:8808/arcgis/rest/services/Healthy/MapServer  2 probe(s), 35 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
GATE: OPEN. Tier 'app' may restart.
$ echo $?
0
```

The `app` tier here is a pool with a fault, so the gate for `web` stays closed:

```
$ python svcsmoke.py --tiers tiers.txt --before web
svcsmoke: 2 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         [db] http://127.0.0.1:8808/arcgis/rest/services/Healthy/MapServer  2 probe(s), 35 request(s)
2. FAIL         [app] http://127.0.0.1:8808/arcgis/rest/services/Pool/MapServer  2 probe(s), 9 request(s)
     layer 1: 1 of 4 failed (25.0%): SERVER_ERROR x1. First: error property: Unable to complete operation. (code 500) (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
GATE: CLOSED. Do not restart 'web' yet; the tiers before it are not proven healthy.
$ echo $?
1
```

In a gate, a target stops sampling at the end of the round where a failure appears. The gate is
already closed, and there is no value in sending the rest of the rounds to a tier that is coming
back up.

The first tier has no tier above it. A gate for it would open without checking anything, so the
tool refuses:

```
$ python svcsmoke.py --tiers tiers.txt --before db
error: tier 'db' is the first, so no tier comes before it and the gate would open without checking anything
$ echo $?
64
```

`--wait` polls until the gate opens. `Flaky` here fails its first three requests, as a tier does
while it restarts:

```
$ python svcsmoke.py --tiers tiers2.txt --before app --wait 60 --interval 1
gate closed on attempt 1 (exit 1). Trying again in 1 s.
gate closed on attempt 2 (exit 1). Trying again in 1 s.
gate closed on attempt 3 (exit 1). Trying again in 1 s.
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         [db] http://127.0.0.1:8809/arcgis/rest/services/Flaky/MapServer  2 probe(s), 35 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
GATE: OPEN. Tier 'app' may restart.
$ echo $?
0
```

If the gate is still closed when the wait runs out, the exit code is 5, and the gate line says
the tiers were not proven healthy. A `--wait` shorter than `--interval` is one look and then
exit 5, because there is no time left for a second poll. A restart script can use the exit code
as a guard:

```
python svcsmoke.py --tiers tiers.txt --before app --wait 900 && restart-app
```

The progress lines ("gate closed on attempt N") go to stderr. The report and the `GATE:` line go
to stdout. A run without `--tiers` never prints a `GATE:` line.

When `--out` and `--apply` are given and the report cannot be written, the gate is closed even
if every tier passed, and the exit code is 2. A gate must not read OPEN when the evidence for it
was lost:

```
$ python svcsmoke.py --tiers tiers3.txt --before app --out nodir/r.csv --apply
error: could not write nodir/r.csv: [Errno 2] No such file or directory: 'nodir/r.csv'
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         [db] http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer  2 probe(s), 35 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
GATE: CLOSED. Do not restart 'app': the report could not be written.
$ echo $?
2
```

(The `error:` line comes first only because stderr is not buffered. The same run on a terminal
shows it last.)

This tool restarts nothing. It reads and it reports.

## The report file

The tool writes nothing without `--apply`, apart from the self-test's own temporary directory
(see Limits). A run with `--out` alone says so:

```
$ python svcsmoke.py http://127.0.0.1:8807/arcgis/rest/services/Healthy/MapServer --out r.csv
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8807/arcgis/rest/services/Healthy/MapServer  2 probe(s), 35 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.

Check only. r.csv was not written. Re-run with --apply.
$ echo $?
0
```

With `--apply` it writes one row for each probe, and one row for a target that could not be
probed:

```
$ python svcsmoke.py http://127.0.0.1:8807/arcgis/rest/services/Healthy/MapServer --out r.csv --apply
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8807/arcgis/rest/services/Healthy/MapServer  2 probe(s), 35 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.

wrote r.csv
$ echo $?
0
$ cat r.csv
tier,target,verdict,probe,requests,failed,kinds,first_failure
,http://127.0.0.1:8807/arcgis/rest/services/Healthy/MapServer,PASS,layer 0,17,0,,
,http://127.0.0.1:8807/arcgis/rest/services/Healthy/MapServer,PASS,layer 1,17,0,,
```

The text in the `first_failure` column always starts with words the tool chose, never with text
the server sent, so a spreadsheet will not read it as a formula. The `tier` column is the tier
name as you typed it in the tiers file, so a tier named `=1+1` opens as a formula in a
spreadsheet. Name tiers with letters. The target URL is whatever you typed. A report holds service URLs, so `.gitignore` lists `*.csv`. A report with another name is
not covered.

`--apply` overwrites an existing file named by `--out`, and the tool does not ask. In a gate it
refuses a file that is the `--tiers` file. It compares file identity, so a hard link or a symbolic
link to that file is refused too. The self-test makes a hard link only, because Windows cannot
make a symbolic link without a privilege. I checked the symbolic-link case by hand on Linux
(Python 3.12), where the run exits 64. It does not refuse any other existing file, including the tool
itself.

## Other flags

`--faulty` and `--max-miss` change the rounds:

```
$ python svcsmoke.py http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer --faulty 1/8 --max-miss 0.05
svcsmoke: 1 target(s), 23 round(s) per probe (the fewest that meet --max-miss)
sampling: 23 round(s) miss a fault on 1/8 of the instances with probability 0.0464 (limit 0.0500), if each request lands on a random instance
1. PASS         http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer  2 probe(s), 47 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 23 round(s). That bounds the chance of missing a fault on 1/8 of the instances at 0.0464. It says nothing about a smaller share.
$ echo $?
0
```

`--layers` queries the named layers and nothing else:

```
$ python svcsmoke.py http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer --layers 0 --rounds 17
svcsmoke: 1 target(s), 17 round(s) per probe (set by --rounds)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer  1 probe(s), 18 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
$ echo $?
0
```

Every request carries a throwaway parameter, `_svcsmoke=<run>-<round>`, counted from 0. The run
part is new for every run and for every `--wait` poll, and the service root request carries it
too (`<run>-root`). It is for a cache that sits in front of the server, such as a reverse proxy,
which would answer a repeated URL itself. A parameter that restarted at 0 on every run would let a
cache that kept the answers of an earlier run serve them again, so a service that broke since then
would pass. The self-test checks that the parameter changes every round and every run, that the
root is busted, and that the parameter is absent with `--no-bust-cache`. I did not test it against a real server, and I did not check that a server
ignores an unknown parameter.

With `--no-bust-cache` the tool cannot tell a cached answer from a fresh one. A cache that answers
every round from one reply makes a PASS meaningless, and the printed miss probability does not
apply. So a PASS with the flag ends with a sentence that says so. Every other PASS in this file
runs with busting on and has no such sentence:

```
$ python svcsmoke.py http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer --no-bust-cache
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8809/arcgis/rest/services/Healthy/MapServer  2 probe(s), 35 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share. Cache busting was off, so a cache in front of the server could have answered repeated requests.
$ echo $?
0
```

## Try it without a server

`svcsmoke.py` holds the small HTTP server that its self-test uses, as the class `Stub`. Save
this file next to `svcsmoke.py` as `stub.py`. It serves pretend services on 8 pretend instances.
Run it as `python stub.py 8803 33`, where the second number seeds which requests hit a bad
instance. The `Pool` service has 2 of 8 instances failing layer 1. `Imagery` has 2 of 8 returning
an HTML page for `exportImage`. `Draw` is a map service published with the `Map` capability
only. `Drawfault` is the same with a second layer that fails to load on 2 of 8 instances.
`Dataexport` lists `Map,Query,Data`, answers every layer query, and returns an HTML page for
`export` on 2 of 8 instances.

Each output in this README came from a stub started for that example. Examples that ran one after
another against the same port shared a stub, and ran in the order they appear. The gate examples
under port 8808 are one such series.

```
# stub.py: serves pretend ArcGIS Server services on 127.0.0.1 for trying svcsmoke.
# python stub.py PORT SEED
import json
import random
import sys
import time

import svcsmoke

port, seed = int(sys.argv[1]), int(sys.argv[2])
rng = random.Random(seed)
GOOD = json.dumps({"features": [{"attributes": {"OBJECTID": 1}}]}).encode()
BAD = json.dumps({"error": {"code": 500, "details": [],
                            "message": "Unable to complete operation."}}).encode()
PAGE = b"<html><head><title>Service Error</title></head></html>"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 2000
EXTENT = {"xmin": -1000.0, "ymin": -1000.0, "xmax": 1000.0, "ymax": 1000.0,
          "spatialReference": {"wkid": 3857}}
LAYERS = [{"id": 0, "name": "roads", "subLayerIds": None},
          {"id": 1, "name": "parcels", "subLayerIds": None}]
roots = {"count": 0}


def script(path, params, headers):
    parts = path.strip("/").split("/")
    name = parts[3]          # arcgis/rest/services/<name>/<Kind>[/<id>/query]
    instance = int(rng.random() * 8)      # which pretend instance answered
    if path.endswith("/ImageServer"):
        return {"body": json.dumps({"extent": EXTENT}).encode()}
    if path.endswith("/export"):        # Export Map, on the Draw service
        if name == "Dataexport" and instance < 2:
            return {"body": PAGE, "ctype": "text/html"}
        return {"body": PNG, "ctype": "image/png"}
    if path.endswith("exportImage"):
        if name == "Imagery" and instance < 2:
            return {"body": PAGE, "ctype": "text/html"}
        return {"body": PNG, "ctype": "image/png"}
    if path.endswith("/MapServer"):
        if name == "Flaky":
            roots["count"] += 1
            if roots["count"] < 4:
                return {"status": 503, "body": PAGE, "ctype": "text/html"}
        if name == "Secure" and "X-Esri-Authorization" not in headers:
            return {"body": json.dumps({"error": {"code": 499, "details": [],
                    "message": "Token Required"}}).encode()}
        if name in ("Draw", "Drawfault"):   # the Map capability only
            return {"body": json.dumps({"capabilities": "Map",
                                        "fullExtent": EXTENT,
                                        "layers": LAYERS[:1] if name == "Draw"
                                        else LAYERS}).encode()}
        if name == "Dataexport":            # Map, Query and Data
            return {"body": json.dumps({"capabilities": "Map,Query,Data",
                                        "fullExtent": EXTENT,
                                        "layers": LAYERS[:1]}).encode()}
        if name == "Empty":
            return {"body": json.dumps({"layers": [
                {"id": 0, "name": "group", "subLayerIds": [1]}]}).encode()}
        return {"body": json.dumps({"layers": LAYERS}).encode()}
    if parts[-1].isdigit():     # a layer resource: the layer describes itself
        layer = int(parts[-1])
        if name in ("Drawfault", "Pool") and layer == 1 and instance < 2:
            return {"body": BAD}
        return {"body": json.dumps({"id": layer, "name": "L%d" % layer,
                                    "type": "Feature Layer"}).encode()}
    layer = int(parts[-2])
    if name in ("Draw", "Drawfault"):      # no Data capability, so a layer query is refused
        return {"body": BAD}
    return {"body": BAD if name == "Pool" and layer == 1 and instance < 2
            else GOOD}


stub = svcsmoke.Stub(script, port)
print("serving on %d" % stub.port, flush=True)
time.sleep(3600)
```

The examples use fixed ports 8802 to 8835. Pick free ports for your own runs: a port that another
process already holds can answer with that process's replies. The seed was 33 for the runs on
ports 8802, 8803 and 8808, and 5 for all the others. Seed 33 is
the one where 8 rounds miss the fault on a fresh `Pool` and 17 rounds catch it.

## Also run against restfake

[restfake](https://github.com/uhsear/restfake) is a mock ArcGIS REST server that fails the way
ArcGIS fails. It is a second, separately written server, so the tool was run against it too. With
`--export-image-fault` the ImageServer description reads healthy and every `exportImage` returns
a 200 with an error envelope:

```
$ python svcsmoke.py http://127.0.0.1:8871/rest/services/Elevation/ImageServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. FAIL         http://127.0.0.1:8871/rest/services/Elevation/ImageServer  2 probe(s), 35 request(s)
     view overview: 17 of 17 failed (100.0%): NOT_IMAGE x17. First: content type 'application/json; charset=utf-8', body starts '{"error": {"code": 500, "message": "Unable to complete o... (HTTP 200, recorded only)
     view detail: 17 of 17 failed (100.0%): NOT_IMAGE x17. First: content type 'application/json; charset=utf-8', body starts '{"error": {"code": 500, "message": "Unable to complete o... (HTTP 200, recorded only)

VERDICT: FAILED. 1 target(s) returned no feature, no image or an invalid layer on at least one request, or lost a layer. They are not healthy, whatever their state says.
$ echo $?
1
```

## Limits

- **No real ArcGIS Server.** This was built and tested without access to a live ArcGIS Server.
  Every network path ran against the loopback stub and against restfake. The request shapes come
  from the Esri pages cited here.
- **It cannot address an instance.** It samples a URL. The miss probability rests on the
  assumption stated under "How many rounds". One URL per machine is the tool's idea of an
  "instance" to sample.
- **A count fault is not seen without `--also count`.** The default probe asks for a feature, not a
  count. restfake
  `--count-fault 1` makes layer 1 fail `returnCountOnly` while its features still read. The tool
  passes that service, and a client that calls `returnCountOnly` still fails on it. The evidence
  follows the list.

- **Blank images.** The 1000 byte minimum applies to an ImageServer export only, and it is a guess
  that stands for "a blank export is small". A real raster with no data at the centre of the extent
  can draw a blank detail view and fail. A transparent blank 400 by 400 PNG built with zlib is
  about 700 bytes, so an empty detail view of a healthy image service fails under the default.
  Measure an export of your own imagery, and lower `--min-image-bytes` if a real tile is smaller.
  A map export has no minimum, because a sparse view of a healthy map service draws exactly such
  an image, so a map service that draws blank passes its export probes. Without `--blank` the tool
  does not decode an image. A blank PNG of at least the minimum passes. So does an image with a valid header and
  truncated pixel data, when the server sends no `Content-Length` to compare with. A solid-colour
  400 by 400 JPEG is about 3 KB, and a solid opaque white PNG of that size is about 1.4 KB
  (measured with Pillow 12.3.0), so a blank opaque export passes the byte minimum. Only a
  transparent blank PNG, about 700 bytes, falls under it.
- **Timeouts.** `--timeout` goes to the socket, so it is a limit on each blocking operation and
  not on the whole response ([urllib.request][urllib]). A server that sends one byte every few
  seconds can outlast it, so a trickling server can hold the run open.
  `--max-seconds` ends the reply when its body trickles. It cannot interrupt headers that trickle,
  so such a reply fails only after they arrive.
- **`--blank` reads PNG only.** It asks for `format=png`. An interlaced or damaged image, or
  another format, fails as `NOT_IMAGE` because it cannot be judged. The decoder agreed with Pillow
  on 360 generated images in six colour modes. That comparison is not in the self-test.
- **Identify, geocode and folders ran against the stub only.** restfake serves no folder, no
  locator and no identify. The count probe, the walk of a site root and the baseline also ran
  against restfake.
- **The baseline compares URLs as text.** A site saved under one host name does not match the same
  site under another name. It holds layer names and service URLs, so keep it out of a public
  repository.
- **TLS.** The default certificate checks apply, and no flag turns them off. A failed handshake
  is a `TRANSPORT` failure. A private certificate authority is a matter of Python's and
  OpenSSL's own configuration, and I did not test one.
- **Sequential.** Requests go out one at a time. A plan of 17 rounds over 20 layers takes as long
  as 341 round trips.
- **The report file** is written in place, not through a temporary file. A failed write can leave
  a partial file, and the exit code is 2 even when the services failed. Read the printed
  `VERDICT`, which is above the error.
- **A features list** passes when it is not empty, even if its entries are `null` or `{}`. The
  tool checks that a feature came back and not that its content is valid.
- **A healthy layer with no features** fails its probe, by design: the failure this tool exists to
  catch is a request that returns nothing, and an empty answer cannot be told from that fault. The
  failure line names the cause and `--layers` leaves the layer out. A new layer that is still empty
  needs that flag until it holds a row. A layer whose own resource returns an error while its
  query still reads a feature passes by default, so "invalid layer" here means a layer that cannot
  answer a query. Add `--layer-resources` to fail on the description too.
- **The URL form.** The URL must end in `MapServer`, `FeatureServer` or `ImageServer` with exactly
  that capitalisation, so a layer URL or a lowercase kind is a usage error and nothing is probed.
- **A group layer** is not probed itself, only its sub-layers.
- **Stand-alone tables** in the root `tables` array are never probed, although a baseline reports a
  table that is gone. A service that holds only
  tables ends as NOTHING with exit 4. A table that fails to load is not seen.
- **Layer types.** Esri's page shows only `Feature Layer` as a root layer `type`. Any other string
  value is read by description and never queried, and I did not check what a live server lists
  for a raster layer. A childless entry (`subLayerIds` empty) is treated as a leaf. If its `type`
  is `Group Layer` it is read by description and never queried, like any other type. With no
  `type` key it is queried. Esri does not document that case, and I did not check it.
- **Layer descriptions are read by default only for map services that cannot be queried.** Without
  `--layer-resources`, a queried map service or a FeatureServer passes a layer whose own
  description is an error but whose query still returns a feature.
- **Map services without Data.** The tool probes such a service through `export` and through
  each layer's description. That shows it draws and that each layer describes itself. It does not
  show that the data reads. `--layers` picks the descriptions that are read and does not change
  the views. The switch rests on the Query (Map Service/Layer) page, which names Data as the required
  capability. The Map Service page does not define the capabilities values. I did not test the
  switch against a live server.
- **Layer resources.** Esri does not document what a layer that failed to load returns, so the
  check fails every answer that is not the layer's own `id`. Whether a live server answers a broken
  layer that way, or describes it normally and fails only the query, I did not verify, and no
  live server was available. The query on a queried service does not depend on that.
  Stand-alone tables get no description probe either.
- **No cache control with `--no-bust-cache`.** With that flag a cache or CDN in front of the
  server can answer every round from one cached reply. The printed miss probability then does not
  apply.
- **The miss probability** holds only for a fault that fails every request on a bad instance.
- **Compressed bodies.** A body that a proxy gzip-compressed, although the tool sent no
  `Accept-Encoding` header, is read as `NOT_JSON`. A healthy service behind such a proxy shows as
  FAIL.
- **Token forms.** The tool removes the token in its literal form. It also removes a token
  that a JSON body echoes with `/` sent as `\/`, or with every character sent as `\uXXXX`,
  because the decoded message is scrubbed before it is cut. A server that echoes the token
  URL-encoded (`/` as `%2F`), with only some characters percent-encoded, in base64, or with its
  letters in another case is not scrubbed. The self-test shows the literal and escaped forms.
  I did not see a real Esri error body echo the token, but I had no live server to check. A token
  that a server writes with only some characters as `\uXXXX` escapes inside a body that is not
  valid JSON, such as a cut-off body, is not removed, because the decoded-text scrub runs only on JSON that parses. The
  text would show in the `body starts` line. The service URL is printed as typed, with no scrub,
  so do not put a token in the URL path.
- **Proxies.** A service that is reachable only through a mandatory HTTP proxy fails every probe
  with `TRANSPORT`, because the tool ignores the proxy environment variables on purpose.
- **Report timing.** The report file is opened only after all sampling ends, so a path that
  cannot be written is reported after the run and not before it.
- **The self-test writes** about ten tier and report files into a temporary directory that it
  creates and removes at the end. That is the one write outside `--apply`, and it never touches a
  path that you name.
- **A new connection for every request.** The tool opens a new connection for each request. On
  Windows each closed connection keeps its port in TIME_WAIT for a few minutes. A burst of runs
  can use every ephemeral port (the length of TIME_WAIT and the meaning of errno 10048 are
  unverified here, because I cite no Microsoft page for them), and a request then shows
  `OSError (errno 10048)` as a false
  TRANSPORT failure. The self-test sends more than 600 requests to its stubs and makes the same demand. Wait a
  minute and run again. A self-test that fails for this reason prints FAIL lines and exits 1.
- **Stub ports.** Windows lets several processes listen on one loopback port when a server sets
  address reuse, and the stub does. Pick a free port for `stub.py`. A taken port can still bind
  and answer with another server's replies, which shows as a wrong error text and not as a bind
  failure.
- **CI.** Read the last line of the self-test (`N assertions, 0 failed`) as well as the exit
  code. A CI step must require the text `0 failed`, because a self-test that printed nothing
  would also exit 0. A red self-test exits 1, the same code as a failed service.
- **No mutation sweep ships.** An earlier version was swept with a scratch script that is not in
  this repository, and I do not quote its figures because nobody can re-run them here. A
  mutation that replaces the return value of `main()` or the `__name__` guard stops the
  self-test from running, so a CI step must require the text `0 failed`.
- **The estimate in `rounds_needed`.** The logarithm only sets where the search starts. The loop
  that follows decides the answer.
- **Huge numbers.** A `--rounds` of more than 308 digits ends in exit 70 against a service with
  no plan (the text `1e308` is a usage error, exit 64). So does a root extent corner with an
  integer of more than about 308 digits. Both end with an `OverflowError` traceback and exit 70.
  Both fail closed, and neither is a finding. Neither is a realistic input. Against a service
  that has a plan, the same huge `--rounds` is refused with exit 64 by the `--max-requests`
  check, and the error line prints the whole number.
- **The restfake transcripts** in this README were re-run after the layer type rule, and every
  line matched. The restfake root lists no layer `type`, so the plans they show did not change.
- **A closed output pipe.** If stdout is closed before the tool exits, Python fails
  to flush stdout at exit and the process ends with exit 120 and an "Exception ignored" line on
  stderr, with no traceback. I measured 120 on Windows with Python 3.13 by closing the read end of
  the pipe. A short report piped to `head -1` is flushed before `head` closes, and exited 1 in
  every run. The verdict or gate code is lost, but 120 is not zero, so `svcsmoke ... && restart-app`
  still stops. Read the whole output when the exit code gates a restart.
- **No floor on `--interval`.** Any value above zero is accepted. `--max-requests` caps one survey
  and not the polls, so `--wait 3600 --interval 0.001` repeats the whole survey as fast as the
  tier answers, against a tier that is restarting. Keep the interval at seconds.
- **Secrets typed after a wrong flag.** The usage error keeps the flag names and drops every other
  typed value, with or without `SVCSMOKE_TOKEN` set, so argparse never prints it. The flag name
  itself is printed, so do not use a secret as a flag name.
- **A very short token** is scrubbed out of the tool's own words too, so an error line can read
  oddly. That hides text and leaks nothing. Use a real token.
- **Interrupts.** A Ctrl-C during `--wait` is not caught. The process ends with Python's own
  interrupt status, which is not in the exit code table.
- **The image signature `BM`.** A body that starts with those two bytes, under an `image/` content
  type and at or above the byte minimum, passes as a BMP.
- **Bad host names.** A host name with an empty label, or a label over 63 characters, ends the
  run with exit 64 and an `idna` message. It is not reported as a failed service.
- **Map services with Data.** A map service that lists `Map` and `Data` is queried layer by layer
  and exported in the same two views, so an export that fails on bad instances fails the run.
  A FeatureServer whose capabilities leave out `Query` is still queried and fails, because only a
  MapServer root is checked for `Data`.
  A `capabilities` string that has `Data` and not `Map` is only queried. A root with no
  `capabilities` string is only queried, because nothing says export works. A root with no extent
  is only queried. Which strings a live server lists, I did not check.
- **Redirects to https.** A server that redirects `http` to `https` makes a healthy service FAIL
  with `REDIRECT`. Give the `https` URL.
- **One token for every tier.** The same token goes to every URL in a `--tiers` file, including
  the `https` hosts you wrote there.
- **`--max-requests` is per survey.** With `--wait` the gate runs a new survey on each poll, so
  the total over the wait is not capped.
- **Custom coordinate systems.** An ImageServer root whose spatial reference has only `wkt`, with
  no `wkid` or `latestWkid`, ends as NOTHING with exit 4, so a healthy service in a custom
  coordinate system cannot be probed.
- **No network.** A workstation that has lost its network sends every probe to TRANSPORT and
  exits 1, the same as a service outage. A DNS failure, a refused connection and a failed TLS
  handshake end the same way. A gate closes in each case.
- **A dead token reads as a dead service.** An expired or missing token makes the server return
  an `error` property, so the probe fails (SERVER_ERROR) and the run exits 1, as for an outage.
  Check the `first_failure` text for code 498 or 499 before you treat it as an outage.
- **An HTTP 304** is read as any 3xx and shows as `REDIRECT` with an empty place name
  (`redirected to `). The verdict is still FAIL.
- **Loopback addresses other than `localhost`, `127.0.0.1` and `::1`**, such as `127.0.0.2`, are
  refused for a plain `http` URL when a token is set. That fails closed.
- **A tier name that starts with `=`, `+`, `-` or `@`** is written to the report as
  typed, so a spreadsheet reads it as a formula. Name tiers with letters. A tab or CR cannot
  start a tier name, because the tiers file parser refuses it.
- **A tier name is printed and written as typed.** The tool does not scrub it or remove terminal
  escape characters from it, so do not use the token as a tier name, and do not put control codes
  in a tiers file you did not write. Every text that comes from a server is scrubbed and made
  printable ASCII.
- **Exit 1 does not tell a failed service from a probe the tool could not make.** A refused
  connection, a DNS failure, a TLS failure and a dead token all exit 1, as a real fault does.
- **The plain-http token check trusts the name `localhost`,** not the address it resolves to.
- **A layer that fails to load only on a stand-alone table** is never seen, because tables are
  not probed. "Each layer" in this tool means each layer in the root `layers` array.
- **Usage text** wraps to the width of the terminal, so the `--ap` block above can wrap
  differently on your screen.
- **A port that is not a number.** A URL such as `https://host:text/x/MapServer` is refused
  with a fixed message that does not quote the port text. A service URL that ends in a slash is
  accepted and probed as the URL without it. Only a layer URL or a wrongly cased kind is a usage
  error.
- **A bad tier line is quoted.** The refusal for a tier URL that is not a URL quotes up to 60
  characters of that line, so do not point `--tiers` at a file that holds secrets.
- **Trust the tiers file.** The tool sends the one token to every `https` host in the file and
  checks no allow list, so a tiers file from an untrusted source can send the token to a host of
  its author's choice.
- **The gate line and the cache.** With `--no-bust-cache`, a PASS and an open gate can come
  from a cache. The VERDICT line says so, and the `GATE: OPEN` line does not repeat it.
- **A group layer** is detected by its `subLayerIds`. The Map Service page does not say how a
  group layer is identified, and the examples suggest sub-layers. Name layers with `--layers` if a
  server lists them differently.
- **Unreachable lines:** none. The branch coverage is 100 percent, with the stub's own
  server code included.

The count fault, run against `restfake.py --port 8873 --image-server --layers 3
--count-fault 1 --apply`. The tool passes the service. A count request on layer 1 fails, and a feature request on the same
layer reads:

```
$ python svcsmoke.py http://127.0.0.1:8873/rest/services/Basemap/MapServer
svcsmoke: 1 target(s), 17 round(s) per probe (the fewest that meet --max-miss)
sampling: 17 round(s) miss a fault on 1/4 of the instances with probability 0.0075 (limit 0.0100), if each request lands on a random instance
1. PASS         http://127.0.0.1:8873/rest/services/Basemap/MapServer  3 probe(s), 52 request(s)

VERDICT: PASS. Every probe returned a feature, image bytes or a valid layer description on all 17 round(s). That bounds the chance of missing a fault on 1/4 of the instances at 0.0075. It says nothing about a smaller share.
$ echo $?
0

$ curl -s "http://127.0.0.1:8873/rest/services/Basemap/MapServer/1/query?where=1%3D1&returnCountOnly=true&f=json"
{"error": {"code": 500, "message": "Unable to complete operation.", "details": ["Error performing query operation", "restfake --count-fault 1"]}}
$ curl -s "http://127.0.0.1:8873/rest/services/Basemap/MapServer/1/query?where=1%3D1&resultRecordCount=1&returnGeometry=false&outFields=*&f=json" | python -c "import sys, json; print(len(json.load(sys.stdin)[\"features\"]), \"feature(s)\")"
1 feature(s)
```

## Contributing

Open an issue or pull request on GitHub.

## Author

Built by [Asir Khan](https://www.linkedin.com/in/asir-khan-310317264/).

## License

MIT.

## Related

Other single-file tools in this portfolio that pair with this one:

- [restfake](https://github.com/uhsear/restfake) - a mock ArcGIS REST server that fails the way
  ArcGIS fails: an `exportImage` that answers 200 with an error, a layer whose count fails, a
  dropped connection. This tool was run against it.
- [svcguard](https://github.com/uhsear/svcguard) - guarantee a service restarts around risky
  maintenance, even on failure. It restarts services. Run this tool after it, to prove the
  restarted service returns data.
- [svcsource](https://github.com/uhsear/svcsource) - report the database and dataset behind every
  service. When this tool names a failing service, that tool says what it reads.
- [svcdrift](https://github.com/uhsear/svcdrift) - diff a published service against the dataset
  it came from. It checks the schema, and this tool checks that a request returns data.
- [ghostsvc](https://github.com/uhsear/ghostsvc) - reconcile portal items against federated
  services.

[health]: https://developers.arcgis.com/rest/services-reference/enterprise/health-check/
[monitor]: https://enterprise.arcgis.com/en/monitor/10.8/reports/data-analysis.htm
[httpcounter]: https://enterprise.arcgis.com/en/monitor/10.8/administration/add-an-http-counter.htm
[metrics]: https://doc.arcgis.com/en/monitor/2025.0/get-started/windows/metrics-reference.htm
[conterra]: https://docs.conterra.de/en/servicemonitor/latest/monitoring/service-job/new.html
[instances]: https://enterprise.arcgis.com/en/server/12.0/administer/linux/configure-service-instance-settings.htm
[exportmap]: https://developers.arcgis.com/rest/services-reference/enterprise/export-map/
[querymap]: https://developers.arcgis.com/rest/services-reference/enterprise/query-map-service-layer/
[queryfeature]: https://developers.arcgis.com/rest/services-reference/enterprise/query-feature-service-layer/
[mapservice]: https://developers.arcgis.com/rest/services-reference/enterprise/map-service/
[layer]: https://developers.arcgis.com/rest/services-reference/enterprise/layer-table/
[imageservice]: https://developers.arcgis.com/rest/services-reference/enterprise/image-service/
[exportimage]: https://developers.arcgis.com/rest/services-reference/enterprise/export-image/
[errors]: https://developers.arcgis.com/rest/services-reference/enterprise/error-handling-with-sync-operations/
[tokenheader]: https://enterprise.arcgis.com/en/server/12.0/administer/linux/accessing-arcgis-token-secured-web-services.htm
[status]: https://developers.arcgis.com/rest/enterprise-administration/server/service-status/
[png]: https://www.w3.org/TR/png-3/
[signatures]: https://en.wikipedia.org/wiki/List_of_file_signatures
[urllib]: https://docs.python.org/3.9/library/urllib.request.html
