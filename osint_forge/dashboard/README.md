# OSINT Forge dashboard

Open `index.html` in a browser. It needs no server and no network.

The top of the page is real: 55 earthquakes from one US Geological Survey feed, saved on
12 October 2026 and replayed through Forge's own ingestion. It is not live.
The case below it is invented, to show how events, claims and missions fit together.

| File | What it holds |
| --- | --- |
| `usgs-day.js` | The 55 records. Rebuild with `python -m osint_forge.dashboard.build_usgs_day`. A test fails if it differs from the saved feed. |
| `lead.js` | The world map and the record beside it. |
| `coastlines.js` | Simplified coastlines from Natural Earth 5.1.2, public domain. |
| `app.js` | The invented case, its filters and the inspector. |
