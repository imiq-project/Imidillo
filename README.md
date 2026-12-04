![Imidillo](Imidillo.png)

# Imidillo: The Magdeburg Campus Assistant


Imidillo is an AI assistant that knows Magdeburg: the buildings on the OVGU campus, the tram stops, the parking garages, what the Mensa is serving today and other city related questions. It answers in natural language and draws routes on a live map.

Under the hood it is a single LLM agent wired to a knowledge graph and a live IoT sensor network through MCP. The result is part chatbot, part digital twin.

## What it can do

* **"Where is Building 5?"** Resolves campus buildings, lecture halls, POIs, and streets from a Neo4j knowledge graph built from OpenStreetMap data, and drops a pin on the map.
* **"How do I get from Hauptbahnhof to the university?"** Plans transit routes over the tram and bus network graph, plus walking, cycling, and driving routes via the IMIQ city routing service (GraphHopper, whole-Magdeburg coverage), rendered as route cards on the map. The graph itself has no timetable, so a tram trip comes with an *estimated* duration (from stop distances, without the wait).
* **"When does it leave?"** With live departures switched on (see *Keeping it running*), a tram or bus route is planned by the live timetable itself: the real connection for right now, door to door — which stop to walk to, which line, where to change (also when the change is a short walk to another stop), when to set off, and when you arrive. Of the connections the timetable offers, the one with the least effort is taken: a minute on foot counts like two minutes of riding and a change like five minutes, so "walk twelve minutes to arrive four minutes sooner" loses; when the chosen trip still has a long walk, one with clearly less walking is kept at hand for rain, cold or luggage. Lines the graph does not hold (the night network) are used as well. If the timetable cannot plan the trip, the route comes from the graph as before and carries the next real departure of its first line, in the right direction and only if you can still reach it, and the real arrival time across every change; a line that is not running at that hour, or a connection the live timetable does not know, then makes it pick the next-best route the timetable confirms. "When is the next tram from Hasselbachplatz?" gets a short departure board. Whenever the departures service is off or silent, the answer falls back to the estimate and names no clock times.
* **Live conditions, only when they matter.** A route answer mentions the weather, the air, the traffic or the parking only when it changes what you would do: it is raining, it is too cold to cycle, the garage at your destination is full, a stretch of your route is crawling. What counts as notable is decided in code (`mcp_servers/_conditions.py`), not left to the model. A milder reading — it is cool (up to 8 °C), or dry and mild (15–25 °C) — is no news on its own, but when the assistant chooses the way itself it may use it as the reason: "walking the whole way is 23 minutes and it's only 7 °C out, so the tram is the easier choice". On an in-between day the weather argues for nothing and is not mentioned. The assistant is only handed the live facts of a way that can be part of its answer: ask about the bike and it never sees that the garage is full; ask how long the walk is and it gets no temperature.
* **"Which trams stop at Universitätsplatz?"** Looks stops up by name and lists every line there, including stops the graph stores under two names.
* **"What's the temperature right now?"** Live weather, parking availability, air quality, traffic flow, and Elbe water levels straight from the city's FIWARE IoT context broker.
* **"What's in the Mensa today?"** Yes, including the daily menu.
* **It knows where you are.** Share your position and it quietly finds your nearest stop, so "how do I get home from here" just works.

## How it thinks

One ReAct agent (a LLM, `gpt-5.4`) owns the entire tool surface. No supervisor, no agent hand offs. The model's native tool calling loop does the routing, fans out calls in parallel, and composes the final answer.

The tools live in four MCP servers, each a separate stdio subprocess with a single responsibility:

```
                        ┌──────────────────────────────┐
  Browser widget  ───►  │   FastAPI  (api.py)          │
  (SSE token stream)    │   sessions · rate limiting   │
                        │   PII redaction · caching    │
                        └──────────────┬───────────────┘
                                       │
                        ┌──────────────▼───────────────┐
                        │   LangGraph ReAct agent      │
                        │   (one LLM, all the tools)   │
                        └──┬─────────┬─────────┬───────┘
                           │   MCP   │  (stdio)│
            ┌──────────────▼──┐ ┌────▼─────┐ ┌─▼──────────────┐ ┌────────────────┐
            │  neo4j-campus   │ │ fiware-  │ │    routing     │ │ context-bridge │
            │  buildings,     │ │ sensors  │ │ IMIQ walking / │ │ "what's near   │
            │  stops, POIs,   │ │ weather, │ │  cycling /     │ │  X?": graph +  │
            │  transit lines  │ │ parking, │ │  driving       │ │  sensors +     │
            │                 │ │ traffic  │ │                │ │ router, 1 call │
            └───────┬─────────┘ └────┬─────┘ └───────┬────────┘ └───────┬────────┘
                    │                │               │                  │
               Neo4j graph      FIWARE Orion     IMIQ routing      (all three)
              (knowledge)      (live city IoT)  (GraphHopper)
```

The division of labor is strict and deliberate. The graph server answers *"what exists and where"* (static knowledge), FIWARE answers *"what's happening right now"* (live readings), routing answers *"how do I get there"*, and the context bridge fuses all three for *"what's around X?"* questions in a single call. Place names resolve through one canonical resolver — Neo4j full-text with a name-similarity confidence gate, falling back to a city-wide geocoder chain (the in-house IMIQ geocoder first, OSM Nominatim as backup) for off-graph places — so every tool agrees on where a place is.

## The supporting cast

| Piece | What it does |
|---|---|
| **Token streaming** | Answers stream word by word over SSE. The model's `<think>…</think>` reasoning spans are stripped on the fly, and heartbeats keep the connection warm during tool calls. |
| **Semantic cache** | Optional and off by default (`SEMANTIC_CACHE_ENABLED=false`). When on, a repeated or paraphrased question skips the LLM, but only on the non-streaming `/chat` path. The widget always streams, so its answers are never cached: most of them carry live data or depend on the conversation. Entries are kept per conversation, 100 m location bucket and hour. |
| **Embeddings** | One shared `BAAI/bge-base-en-v1.5` sentence transformer per process, loaded only when the semantic cache is on. |
| **Place resolver** | Neo4j full-text search with one-edit fuzziness plus a name-similarity gate (no embeddings), so "hauptbanhof" (typo and all) still finds the Hauptbahnhof, and a café named after the town hall does not pass for the town hall. |
| **Session security** | Each session gets its own bearer token, compared in constant time. Sessions expire after 30 minutes of inactivity. Requests are rate limited per client: by address, by the forwarded client address behind a reverse proxy, or per conversation when the proxy forwards none (backed by Redis when available). Open sessions are snapshotted to a local file every few seconds (`session_store/`, tokens only as hashes), so a restart does not end a conversation; the app still runs as a single worker. |
| **PII hygiene** | Emails, phone numbers, and street addresses are redacted before anything is logged. Emails and phone numbers are also removed from the conversation history replayed to the model; street addresses stay there, because in a navigation assistant they are the content. |
| **Map widget** | An embeddable JavaScript widget with zero dependencies (`static/dashbot-widget.js`): chat bubble, streaming text, map pins, route polylines. Drop it into any page. A route answer shows ONE open card, for the way the answer recommends; the other ways fold into a row of buttons ("Walk · 24 min") that open on a tap. A live reading (weather, air, traffic, parking) gets a chip on a route card only when it is worth acting on right now, by the same rule the answer text follows; a reading the answer may use as its reason for a choice (cool; dry and mild) gets a plain temperature chip. |
| **Voice** | Ask by mic, hear the answer (ElevenLabs, proxied server-side so the key never reaches the browser). The moment you ask, a cached acknowledgment plays ("Hmm, okay — let me check the city") to cover the agent's tool-calling seconds, then the answer is spoken sentence-by-sentence as it streams. No backup voice by design: if ElevenLabs is unavailable, spoken replies stay silent (the text answer still appears). |

## Where the knowledge comes from

The `ingestion/` pipeline builds the Neo4j graph from raw city data:

1. **`downloaders/`** pull buildings, streets, and POIs from OpenStreetMap.
2. **`loaders/`** load them into Neo4j in batches, embeddings included.
3. **`linkers/`** do the clever part: they spatially link buildings ↔ streets ↔ stops ↔ POIs, detect duplicates, and resolve ambiguous matches so the graph is *connected*, not just populated.

`ingestion/web/` holds crawlers for university and Studentenwerk pages. They collect raw text for a future retrieval index; nothing in the running app reads their output yet.

The cache and resolver cutoffs were calibrated from data, not vibes: threshold sweeps over adversarial test sets, typos, ambiguous place names ("Hauptbahnhof" the stop vs. the building), out-of-domain questions, and cases where the data is simply missing.

## Keeping it running

* **Back the graph up.** The hand-curated campus buildings, stops and lines cannot be rebuilt from OpenStreetMap. `python ingestion/loaders/dump_backup.py` writes every node and relationship to `backups/` (not checked in); `restore_backup.py` loads such a dump.
* **Keep Aura awake.** A Neo4j Aura Free instance pauses after about 72 hours without a query and must then be resumed by hand. `scripts/neo4j_keepalive.py` (with the systemd unit in `scripts/deploy/`) sends a daily ping.
* **Schedule both.** `scripts/deploy/` holds systemd units for the daily keepalive and a weekly dump (`dashbot-backup.timer`, keeps the 8 newest).
* **Behind a reverse proxy,** have it forward the client address (`X-Forwarded-For`); without it the rate limit counts per conversation instead of per client.
* **Embedding the widget on another origin** needs that origin in `CORS_ALLOW_ORIGIN_REGEX` (default: localhost, `*.ovgu.de` and `*.uni-magdeburg.de`).
* **Live departures are opt-in.** Real departure times come from [Transitous](https://transitous.org/api/), a free community API. Its usage policy applies: open-source and non-commercial projects only, light use, a visible link to its data sources wherever the times are shown (the transit card carries it), and every request must identify the application. The feature is therefore off until `DEPARTURES_USER_AGENT` is set to `<application name>/<version> (<e-mail address or website URL>)`; `DEPARTURES_PROVIDER=` (empty) switches it off again. Planning a route is one request to its trip planner (a second one only when the chosen trip has a long walk, to look at nearer stops; 3 seconds timeout) — the service asks to be contacted before going beyond roughly 720 planned trips a day. `DEPARTURES_PLAN_ROUTES=false` keeps the graph's own route and only attaches departure times to it; `DEPARTURES_PLAN_MODES` (default `TRAM,BUS`) says which vehicles a planned trip may use. Departure boards and the graph fallback take one small request per stop (1.5 seconds timeout). Answers are cached for 45 seconds, and nothing is ever retried. Stops are matched by their official stop id (`dhid` on the `Stop` nodes). The service sits behind one small interface (`clients/departures_client.py`): another timetable source is one more class there and a different `DEPARTURES_PROVIDER`.
* **Sessions on disk.** `session_store/sessions.json` holds the text of live conversations (e-mail addresses and phone numbers redacted, nothing older than 30 minutes). Set `SESSION_STORE_PATH=` (empty) to keep them in memory only; in Docker, mount the folder as a volume if conversations should survive a new container.

## Tests

```
python -m unittest discover -s tests -t . -v
```

Fast and offline (no Neo4j, no network, no LLM): the rules for which live conditions are mentioned, which may serve as the reason when ways are compared and which of them the assistant gets to see, how a place name is picked, the guard against tool calls typed as text, the session snapshot, the rate-limit identity, backup pruning, the departure times (which departures belong to a route, connections, lines that are not running, every failure of the service), and the planned route (reading the trip planner's answer, picking one trip, shaping it like a graph route).

---

*Built at OVGU Magdeburg as part of the IMIQ project: a chatbot that doesn't just talk about the city, it's plugged into it.*
