#!/usr/bin/env python3
"""Serve the stock Avian Visitors web frontend from a BirdWeather frame Pi."""
import argparse
import json
import math
import mimetypes
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

import birdweather
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "avian/frontend"
ASSETS = ROOT / "avian/assets"
SCI = re.compile(r"[A-Za-z]{2,40}(?: [a-z]{2,40}){1,3}\Z")
HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?\Z", re.I)
MEDIA = re.compile(r"https://media\.birdweather\.com/soundscapes/[A-Za-z0-9_./-]{1,250}\Z")
STATIC_SUFFIX = {".html", ".js", ".css", ".json", ".svg", ".png", ".webp", ".jpg", ".jpeg", ".avif",
                 ".ico", ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".wav", ".gif"}
UA = "AvianVisitors/1.0 (+https://github.com/AlexaLindberg/AvianVisitors)"
HISTORY = datetime(2018, 1, 1, tzinfo=timezone.utc)
SCOPE = "$stations: [ID!], $ne: InputLocation, $sw: InputLocation"
FILTER = "stationIds: $stations, ne: $ne, sw: $sw"
IDENT = "species { id scientificName commonName }"

def graph(query, args):
    for timeout in (12, 12):
        try:
            return birdweather._graphql(query, timeout, variables=args, strict=True)["data"]
        except birdweather.BirdWeatherError as e:
            if not isinstance(e.__cause__, TimeoutError):
                raise
            last = e
    raise last

def bounded(values, name, default, ceiling):
    return max(1, min(ceiling, int(values.get(name, default))))

def period(start, end):
    return {"from": start.isoformat(), "to": end.isoformat()}

def stamp(x):
    return x.isoformat(sep=" ", timespec="seconds")

def at(x):
    return datetime.fromisoformat(x.replace("Z", "+00:00"))

def clock(value=None):
    now = datetime.now().astimezone()
    day = date.fromisoformat(value) if value else now.date()
    if day < HISTORY.date() or day > now.date():
        raise ValueError("Invalid date")
    # Use local system timezone for picked days, including the offset on that date.
    midnight = datetime.combine(day, datetime.min.time()).astimezone()
    end = now if day == now.date() else (datetime.combine(day + timedelta(days=1), datetime.min.time()).astimezone()
                                       - timedelta(seconds=1))
    return midnight, end, {"date": day.isoformat(), "station_date": now.date().isoformat(),
                           "is_today": day == now.date(), "anchor": stamp(end), "as_of": stamp(now)}

@lru_cache(maxsize=32)
def locator(station, postal, country):
    if station and postal:
        raise ValueError("Set one BirdWeather location, not two")
    if station:
        return "station", str(birdweather.station_id(station)), {"stations": [str(birdweather.station_id(station))]}
    if not postal:
        raise ValueError("Set a BirdWeather ZIP or station in the frame config")
    lat, lon = birdweather.geocode(postal, country, timeout=9)
    ne, sw = birdweather.bbox(lat, lon, 15)
    return "zip", postal, {"ne": dict(zip(("lat", "lon"), ne)), "sw": dict(zip(("lat", "lon"), sw))}

def item(row):
    sp = row.get("species") or {}
    sci, com = sp.get("scientificName"), sp.get("commonName")
    if sci and SCI.fullmatch(sci):
        return {"sci": sci, "com": com or sci, "n": row["count"]}
    return None

@lru_cache(maxsize=256)
def bird(sci):
    return graph("query($sci:String!){species(scientificName:$sci){id scientificName commonName wikipediaUrl wikipediaSummary}}",
                 {"sci": sci})["species"]

@lru_cache(maxsize=256)
def wiki(sci):
    qs = urlencode(dict(action="query", format="json", formatversion=2, redirects=1, prop="extracts",
                        exintro=1, explaintext=1, titles=sci))
    try:
        with urlopen(Request("https://en.wikipedia.org/w/api.php?" + qs, headers={"User-Agent": UA}), timeout=8) as r:
            page = (json.loads(r.read(256000)).get("query", {}).get("pages") or [{}])[0]
        if page.get("extract") and page.get("title"):
            return wiki_result(page["extract"], "https://en.wikipedia.org/wiki/" +
                               quote(page["title"].replace(" ", "_"), safe=""))
    except (OSError, ValueError):
        pass
    sp = bird(sci) or {}
    url = sp.get("wikipediaUrl") or ""
    if url.startswith("https://en.wikipedia.org/wiki/") and sp.get("wikipediaSummary"):
        return wiki_result(sp["wikipediaSummary"], url)
    return {"extract": None}

def wiki_result(extract, url):
    return dict(extract=extract, source=dict(name="Wikipedia", url=url, license="CC BY-SA 4.0"))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None

@lru_cache(maxsize=24)
def mp3_clip(url, start, duration):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg")
    with build_opener(NoRedirect).open(Request(url, headers={"User-Agent": UA}), timeout=8) as resp:
        payload = resp.read(4_000_001)
    if len(payload) > 4_000_000 or not payload:
        raise ValueError("Invalid soundscape")
    return subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", "pipe:0", "-ss", str(start),
                           "-t", str(duration), "-vn", "-ac", "1", "-ar", "32000",
                           "-f", "mp3", "pipe:1"], input=payload, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=8, check=True).stdout

class Source:
    def __init__(self, loc):
        self.kind, self.name, self.filters = loc
        self.lock = threading.RLock()
        self.values = OrderedDict()
        self.clips = OrderedDict()
        self.load_limit = threading.BoundedSemaphore(4)

    def cached(self, key, lifetime, build):
        with self.lock:
            x = self.values.get(key)
            if x and time.monotonic() - x[0] < lifetime:
                return x[1]
        with self.load_limit:
            with self.lock:
                x = self.values.get(key)
                if x and time.monotonic() - x[0] < lifetime:
                    return x[1]
            result = build()
            with self.lock:
                self.values[key] = (time.monotonic(), result)
                if len(self.values) > 192:
                    self.values.popitem(last=False)
            return result

    def query(self, q, **args):
        return graph(q, {**self.filters, **args})

    def top(self, start, end, maximum=200, offset=0):
        q = f"query($p:InputDuration!,$limit:Int!,$offset:Int!,{SCOPE}){{topSpecies(period:$p,limit:$limit,offset:$offset,{FILTER}){{count {IDENT}}}}}"
        return self.query(q, p=period(start, end), limit=maximum, offset=offset)["topSpecies"]

    def lifelist(self):
        def build():
            end = datetime.now(timezone.utc)
            found = {}
            for offset in range(0, 1600, 200):
                rows = self.top(HISTORY, end, offset=offset)
                before = len(found)
                for row in rows:
                    bird_row = item(row)
                    if bird_row:
                        found[bird_row["sci"]] = bird_row
                if len(rows) < 200 or len(found) == before:
                    break
            return {"species": list(found.values()), "as_of": stamp(end)}
        result = self.cached("lifelist", 1800, build)
        with self.lock:
            first = {k[1]: v[1]["summary"].get("first_seen") for k, v in self.values.items()
                     if isinstance(k, tuple) and k[0] == "species"}
        return {**result, "species": [{**r, "first_seen": first.get(r["sci"])} for r in result["species"]]}

    def recent(self, hours, day):
        _, end, dates = clock(day)
        start = max(HISTORY, end - timedelta(hours=hours))
        def build():
            if start == HISTORY and day is None:
                rows = self.lifelist()["species"]
            else:
                query = f"""query($p:InputDuration!,{SCOPE}){{
                    topSpecies(period:$p,limit:200,{FILTER}){{count {IDENT}}}
                    detections(period:$p,first:80,{FILTER}){{nodes{{timestamp {IDENT}}}}}
                }}"""
                data=self.query(query,p=period(start,end))
                rows = [r for raw in data["topSpecies"] if (r := item(raw))]
                stamps={}
                for det in data["detections"]["nodes"] or []:
                    if not det or not det.get("timestamp"):
                        continue
                    sci=(det.get("species") or {}).get("scientificName")
                    dt=at(det["timestamp"])
                    stamps[sci]=max(dt,stamps.get(sci,dt))
                rows.sort(key=lambda r:stamps.get(r["sci"],HISTORY),reverse=True)
                for row in rows:
                    if row["sci"] in stamps:
                        row["last_seen"]=stamp(stamps[row["sci"]])
            return {**dates, "hours": hours, "species": rows, "window_start": stamp(start),
                    "reset_at_midnight": False, "midnight_clamped": False}
        return self.cached(("recent", hours, day), 60, build)

    def stats(self, day):
        start, end, dates = clock(day)
        q = f"""query($history:InputDuration!,$today:InputDuration!,$hour:InputDuration!,$week:InputDuration!,{SCOPE}){{
          totals: counts(period:$history,{FILTER}){{detections species}}
          today: counts(period:$today,{FILTER}){{detections species}}
          last_hour: counts(period:$hour,{FILTER}){{detections}}
          week: counts(period:$week,{FILTER}){{detections species}}
        }}"""
        return self.cached(("stats", day), 180, lambda: {**dates, **self.query(
            q, history=period(HISTORY,end), today=period(start,end), hour=period(end-timedelta(hours=1),end),
            week=period(end-timedelta(days=7),end))})

    def local_stations(self):
        if self.kind == "station":
            return self.filters["stations"]
        def build():
            cursor = None
            ids = []
            for _ in range(6):
                result = graph("""query($after:String,$ne:InputLocation,$sw:InputLocation){
                    stations(first:100,after:$after,ne:$ne,sw:$sw){
                      nodes{id} pageInfo{hasNextPage endCursor}
                    }}""", {**self.filters, "after": cursor})["stations"]
                ids.extend(str(n["id"]) for n in result["nodes"] if n)
                page = result["pageInfo"]
                if not page["hasNextPage"]:
                    return sorted(set(ids))
                next_cursor = page["endCursor"]
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
            raise ValueError("Station list did not fit")
        return self.cached("stations", 1800, build)

    def days(self, n):
        _, end, _ = clock()
        ids = self.local_stations()
        if not ids:
            return []
        q = """query($p:InputDuration!,$stations:[ID!]!){
                 dailyDetectionCounts(period:$p,stationIds:$stations){date total counts{count speciesId}}
               }"""
        first_day=end.date()-timedelta(days=n-1)
        start=datetime.combine(first_day,datetime.min.time()).astimezone()
        data = graph(q, {"p":period(start,end), "stations":ids})["dailyDetectionCounts"]
        return sorted(({"date":r["date"],"detections":r["total"],
                        "species":sum(c["count"]>0 for c in r["counts"])} for r in data
                       if first_day.isoformat()<=r["date"]<=end.date().isoformat()), key=lambda r:r["date"])

    def hourly(self, day, limit=15):
        start, end, dates = clock(day)
        def build():
            rows = self.hour_bins(start, end)
            birds = []
            for row in rows:
                sp = item(row)
                if not sp:
                    continue
                bins = {}
                for cell in row["bins"]:
                    h = int(float(cell["key"]))
                    if 0 <= h < 24:
                        bins[h] = bins.get(h, 0) + cell["count"]
                birds.append({"sci":sp["sci"],"com":sp["com"],"total":sp["n"],
                              "hours":[{"hour":h,"n":n} for h,n in sorted(bins.items())]})
            return {**dates,"anchor_hour":end.hour,"species":sorted(birds,key=lambda r:-r["total"])[:limit]}
        return self.cached(("hourly",day,limit), 180, build)

    def hour_bins(self, start, end):
        q=f"""query($p:InputDuration!,{SCOPE}){{
            timeOfDayDetectionCounts(period:$p,{FILTER}){{count {IDENT} bins{{key count}}}}
        }}"""
        return self.query(q,p=period(start,end))["timeOfDayDetectionCounts"]

    def series(self,n):
        _, end, _ = clock()
        daily = self.days(n)
        by = {}
        for row in self.hour_bins(end-timedelta(days=n), end):
            for b in row["bins"]:
                h=int(float(b["key"]))
                if 0 <= h < 24:
                    by[h] = by.get(h,0) + b["count"]
        return {"days":n,"daily":daily,"by_hour":[{"hour":h,"detections":v} for h,v in sorted(by.items())],
                "as_of":stamp(end)}

    def species(self, sci):
        def build():
            sp = bird(sci)
            if not sp or sp["scientificName"].casefold() != sci.casefold():
                return {"sci": sci, "summary": {}, "detections": []}
            q = f"""query($id:ID!,$p:InputDuration!,$sound:InputDuration!,{SCOPE}){{
              species(id:$id){{detectionCounts(period:$p,group:1440,{FILTER}){{count bins{{key count}}}}}}
              detections(speciesId:$id,period:$sound,first:24,validSoundscape:true,{FILTER}) {{
                nodes {{timestamp confidence station{{id}} soundscape{{url duration startTime endTime}}}}
              }}
            }}"""
            end = datetime.now(timezone.utc)
            # Restrict listed clips to the most recent available year; statistics use full history.
            data = self.query(q, id=str(sp["id"]), p=period(HISTORY,end), sound=period(end-timedelta(days=365),end))
            cnt = data["species"]["detectionCounts"]
            bins = sorted(b["key"] for b in cnt["bins"] if b["count"] > 0 and isinstance(b["key"], str))
            if cnt["count"] and not bins:
                raise ValueError("Missing dates")
            summary = {"com": sp["commonName"], "total": cnt["count"],
                       "first_seen": stamp(at(bins[0])) if bins else None,
                       "last_seen": stamp(at(bins[-1])) if bins else None}
            detections = []
            for row in data["detections"]["nodes"] or []:
                det = self.recording(row)
                if det:
                    detections.append(det)
                if len(detections) == 10:
                    break
            return {"sci": sci, "summary": summary, "detections":detections}
        return self.cached(("species",sci), 600, build)

    def recording(self, row):
        r = (row or {}).get("soundscape") or {}
        url = r.get("url") or ""
        if not MEDIA.fullmatch(url) or ".." in urlsplit(url).path.split("/"):
            return None
        if self.kind == "station" and str((row.get("station") or {}).get("id")) != self.name:
            return None
        try:
            length, start, end = map(float,(r["duration"],r["startTime"],r["endTime"]))
            if not 0 <= start < end <= length+.1 or end-start>15 or not all(map(math.isfinite,(length,start,end))):
                return None
            clock_value=at(row["timestamp"])
            conf=max(0,min(1,float(row["confidence"])))
        except (ValueError, TypeError, KeyError):
            return None
        key = secrets.token_urlsafe(18)
        with self.lock:
            self.clips[key]=(url,start,end-start)
            if len(self.clips)>512:
                self.clips.popitem(last=False)
        return {"file":key,"d":clock_value.date().isoformat(),"t":clock_value.isoformat(timespec="seconds").split("T",1)[1],"conf":conf}

    def audio(self, q):
        key = q.get("file")
        if not key:
            sci = q.get("sci","")
            if not SCI.fullmatch(sci):
                raise KeyError("No recording")
            rows=self.species(sci)["detections"]
            key=rows[0]["file"] if rows else None
        with self.lock:
            asset=self.clips.get(key)
        if not asset:
            raise KeyError("No recording")
        return mp3_clip(*asset)

    def api(self, q):
        action, day = q.get("action","stats"),q.get("date")
        if action=="recent":
            return self.recent(bounded(q,"hours",24,1000000),day)
        if action=="lifelist":
            return self.lifelist()
        if action=="stats":
            return self.stats(day)
        if action=="species" and SCI.fullmatch(q.get("sci","")):
            return self.species(q["sci"])
        if action=="timeseries":
            n=bounded(q,"days",30,90)
            return self.cached(("timeseries",n), 600,lambda:self.series(n))
        if action=="hourly":
            return self.hourly(day,bounded(q,"limit",15,30))
        if action=="calendar":
            _, end, dates = clock()
            rows=self.cached("calendar",900,lambda:self.days(90))
            return {**dates,"days":rows,"first_date":None,"last_date":rows[-1]["date"] if rows else None}
        raise KeyError(action)

class Site(ThreadingHTTPServer):
    def __init__(self, port, config):
        super().__init__(("127.0.0.1",port), Handler)
        self.config=config
        self.key=None
        self.provider=None
        self.lock=threading.Lock()
    def doc(self):
        return tomllib.loads(self.config.read_text(encoding="utf-8"))
    def source(self):
        doc=self.doc()
        if doc.get("species_source")!="birdweather":
            raise ValueError("Not in BirdWeather mode")
        key=(str(doc.get("bw_station_id") or ""),str(doc.get("zip") or "").strip(),str(doc.get("bw_country") or "us"))
        with self.lock:
            if key!=self.key:
                self.provider=Source(locator(*key))
                self.key=key
            return self.provider

class Handler(BaseHTTPRequestHandler):
    def reply(self,status,body,ctype="text/plain; charset=utf-8",extra=()):
        self.send_response(status)
        self.send_header("Content-Type",ctype)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Cache-Control","no-store")
        for k,v in extra:
            self.send_header(k,v)
        self.end_headers()
        if self.command!="HEAD":
            self.wfile.write(body)

    def json(self,value):
        self.reply(200,json.dumps(value).encode(),"application/json")

    def static(self, root, rel):
        p=(root/rel).resolve()
        if not p.is_relative_to(root.resolve()) or p.suffix.lower() not in STATIC_SUFFIX or not p.is_file():
            raise KeyError(rel)
        ctype=mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        self.reply(200,p.read_bytes(),ctype)

    def media(self, data):
        total=len(data)
        hdr=self.headers.get("Range")
        if not hdr:
            return self.reply(200,data,"audio/mpeg",(("Accept-Ranges","bytes"),))
        m=re.fullmatch(r"bytes=(\d*)-(\d*)",hdr)
        if not m or not any(m.groups()) or len(hdr)>48:
            return self.reply(416,b"",extra=(("Content-Range",f"bytes */{total}"),))
        a,b=m.groups()
        start=max(0,total-int(b)) if not a else int(a)
        end=min(total-1,int(b)) if a and b else total-1
        if start>end:
            return self.reply(416,b"",extra=(("Content-Range",f"bytes */{total}"),))
        self.reply(206,data[start:end+1],"audio/mpeg",(("Accept-Ranges","bytes"),("Content-Range",f"bytes {start}-{end}/{total}")))

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not HOST.fullmatch(self.headers.get("Host","")):
            return self.reply(403,b"Forbidden")
        try:
            target=urlsplit(self.path)
            path=unquote(target.path)
            q={k:v[0] for k,v in parse_qs(target.query,max_num_fields=24).items()}
            if path in ("/","/index.html"):
                doc=self.server.doc()
                if doc.get("species_source")!="birdweather" and doc.get("shoot"):
                    base=doc.get("base_url","http://birdnet.local")
                    u=urlsplit(base)
                    if (u.scheme in ("http","https") and u.hostname and not u.username and not u.password
                        and not u.query and not u.fragment and re.fullmatch(r"[!-~]+",base) and "\\" not in base):
                        return self.reply(302,b"",extra=(("Location",base),))
                return self.static(FRONT,"index.html")
            if path=="/avian/api/menu.php" and not q:
                return self.json({"items":[],"auth":{}})
            if path=="/avian/api/birdnet-api.php":
                return self.json(self.server.source().api(q))
            if path=="/avian/api/wiki.php" and SCI.fullmatch(q.get("sci","")):
                return self.json(wiki(q["sci"]))
            if path=="/avian/api/recording.php":
                return self.media(self.server.source().audio(q))
            if path=="/avian/api/cutout.php" and SCI.fullmatch(q.get("sci","")):
                pose=int(q.get("pose","1"))
                if not 1<=pose<=32:
                    raise ValueError("Invalid pose")
                stem=birdweather.slugify(q["sci"])
                try:
                    return self.static(ASSETS/"illustrations",stem+(f"-{pose}" if pose!=1 else "")+".png")
                except KeyError:
                    return self.static(ASSETS/"illustrations",stem+".png")
            if path.startswith("/avian/api/"):
                raise KeyError(path)
            if path.startswith("/avian/frontend/"):
                return self.static(FRONT,path.removeprefix("/avian/frontend/"))
            if path.startswith("/avian/assets/"):
                return self.static(ASSETS,path.removeprefix("/avian/assets/"))
            return self.static(FRONT,path.lstrip("/"))
        except (KeyError, FileNotFoundError, NotImplementedError):
            self.reply(404,b"Not found")
        except (ValueError,TypeError):
            self.reply(400,b"Bad request")
        except (OSError,RuntimeError,subprocess.SubprocessError):
            self.reply(503,b"Unavailable")

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port",type=int,default=8765)
    ap.add_argument("--config",type=Path,default=Path("~/.birdframe/config.toml"))
    a=ap.parse_args()
    with Site(a.port,a.config.expanduser().resolve(strict=True)) as s:
        print(f"http://localhost:{s.server_port}/",flush=True)
        try:
            s.serve_forever()
        except KeyboardInterrupt:
            pass

if __name__=="__main__":
    main()
